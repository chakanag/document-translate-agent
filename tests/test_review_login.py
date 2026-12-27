import json
from types import SimpleNamespace
from unittest.mock import patch

from app import config, storage
from app.admin.routes import AdminRouter
from app.auth import rate_limit, review
from app.auth.routes import AuthRouter
from tests.support import FUTURE, TempStorageTestCase

CODE = "test-code-only-0123456789"


class ReviewLoginTests(TempStorageTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._patch(patch.object(config, "REVIEW_USERNAME", "app-review"))
        self._patch(patch.object(config, "REVIEW_CODE", CODE))
        self.admin = self.add_user("admin", role="admin")

    def post(self, path: str, data: dict, user=None):
        scope = {"method": "POST", "path": f"/api/auth/{path}", "headers": [], "client": ("127.0.0.1", 1), "user": user}
        status, headers, payload = AuthRouter().handle(scope, json.dumps(data).encode())
        return status, headers, json.loads(payload)

    def login(self, username="app-review", code=CODE):
        rate_limit._windows.clear()
        return self.post("review/login", {"username": username, "code": code})

    # ── 로그인 ────────────────────────────────────────────────────────

    def test_code_signs_in_to_one_approved_normal_account(self) -> None:
        status, _, data = self.post("login/begin", {"username": "app-review"})
        self.assertEqual((status, data["codeRequired"]), (403, True))

        status, headers, data = self.login()
        self.assertEqual(status, 200)
        self.assertEqual((data["user"]["role"], data["user"]["isActive"]), ("user", True))
        session_id = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        self.assertEqual(storage.get_session(session_id).userId, review.REVIEW_USER_ID)

        self.assertEqual(self.login()[0], 200)
        self.assertEqual(self.count("users"), 2)

    def test_wrong_or_missing_code_is_refused(self) -> None:
        for code in ("", "wrong", CODE[:-1], CODE + "x", None, 1, [CODE], "틀린 코드"):
            with self.subTest(code=code):
                status, headers, _ = self.login(code=code)
                self.assertEqual(status, 401)
                self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.count("users"), 1)

    def test_code_does_not_open_any_other_account(self) -> None:
        self.add_user("alice")
        for name in ("admin", "alice", "nobody", "APP-REVIEW", "", None):
            with self.subTest(name=name):
                self.assertEqual(self.login(username=name)[0], 401)
                self.assertEqual(self.post("review/delete", {"username": name, "code": CODE})[0], 401)
                rate_limit._windows.clear()
        self.assertEqual(self.count("users"), 2)

    def test_passkey_login_still_works_for_others(self) -> None:
        alice = self.add_user("alice")
        storage.create_challenge("c1", alice.id, "alice", "authentication", FUTURE)
        status, headers, data = self.post("login/complete", {"challenge": "c1", "credential": {"id": "cred-alice"}})
        self.assertEqual((status, data["user"]["username"]), (200, "alice"))
        self.assertIn("session_id=", headers["Set-Cookie"])

    def test_off_without_a_long_enough_code(self) -> None:
        self.login()
        for code in ("", "x" * (review.MIN_CODE_LENGTH - 1)):
            with self.subTest(code=code), patch.object(config, "REVIEW_CODE", code):
                self.assertEqual(self.login(code=code)[0], 401)
                self.assertEqual(self.post("review/delete", {"username": "app-review", "code": code})[0], 401)
                status, _, data = self.post("login/begin", {"username": "app-review"})
                self.assertEqual(status, 404)
                self.assertNotIn("codeRequired", data)

    def test_an_existing_account_with_the_same_name_stays_passkey_only(self) -> None:
        self.add_user("app-review")
        self.assertEqual(self.login()[0], 401)
        with patch("app.auth.routes.generate_authentication_options", side_effect=RuntimeError("passkey path")):
            self.assertEqual(self.post("login/begin", {"username": "app-review"})[2], {"error": "passkey path"})

    def test_not_created_before_the_first_admin(self) -> None:
        storage.delete_user(self.admin.id)
        self.assertEqual(self.login()[0], 401)
        self.assertEqual(self.count("users"), 0)

    def test_name_cannot_be_registered(self) -> None:
        self.assertEqual(self.post("register/begin", {"username": "app-review"})[0], 409)

    def test_attempts_are_limited(self) -> None:
        codes = [self.post("review/login", {"username": "app-review", "code": "wrong"})[0] for _ in range(6)]
        self.assertEqual(codes, [401] * 5 + [429])

    # ── 권한 ──────────────────────────────────────────────────────────

    def test_cannot_gain_admin_or_a_lasting_passkey(self) -> None:
        self.login()
        user = storage.get_user_by_id(review.REVIEW_USER_ID)
        scope = {"method": "PATCH", "path": f"/api/admin/users/{user.id}", "user": self.admin}
        self.assertEqual(AdminRouter().handle(scope, b'{"role": "admin"}')[0], 400)
        self.assertEqual(self.post("passkeys/begin", {}, user=user)[0], 403)
        self.assertEqual(self.post("passkeys/complete", {"credential": {"id": "x"}, "challenge": "y"}, user=user)[0], 403)
        self.assertEqual(self.post("passkeys/begin", {}, user=SimpleNamespace(id=user.id, isActive=False))[0], 401)

    def test_admin_can_stop_the_account(self) -> None:
        self.login()
        storage.update_user(review.REVIEW_USER_ID, is_active=0)
        self.assertEqual(self.login()[0], 403)

    def test_restart_ends_old_review_sessions_only(self) -> None:
        self.login()
        self.assertEqual(self.count("sessions"), 2)
        with patch.object(config, "REVIEW_CODE", ""):
            review.on_startup()
        self.assertEqual(self.count("sessions"), 1)
        self.assertIsNotNone(storage.get_session("session-admin"))

    def test_code_is_not_logged(self) -> None:
        short = "short-code"
        with patch.object(config, "REVIEW_CODE", short), self.assertLogs("app.auth.review", "WARNING") as logs:
            review.on_startup()
        self.assertNotIn(short, "".join(logs.output))

    # ── 탈퇴 ──────────────────────────────────────────────────────────

    def test_reviewer_can_delete_the_account_and_sign_in_again(self) -> None:
        self.login()
        kept = self.finished_job(self.admin)
        self.finished_job(storage.get_user_by_id(review.REVIEW_USER_ID))
        storage.save_consent(review.REVIEW_USER_ID, "openai", "v1")

        self.assertTrue(self.post("delete/begin", {"username": "app-review"})[2]["codeRequired"])
        self.assertEqual(self.post("review/delete", {"username": "app-review", "code": "wrong"})[0], 401)
        self.assertIsNotNone(storage.get_user_by_id(review.REVIEW_USER_ID))

        status, headers, data = self.post("review/delete", {"username": "app-review", "code": CODE})
        self.assertEqual((status, data), (200, {"deleted": True}))
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual([j.id for j in storage.list_jobs()], [kept.id])
        self.assertEqual(len(self.files()), 3)
        self.assertEqual((self.count("ai_consents"), self.count("sessions")), (0, 1))
        self.assertEqual(self.post("review/delete", {"username": "app-review", "code": CODE})[0], 404)

        self.assertEqual(self.login()[0], 200)
        self.assertEqual(storage.list_jobs(review.REVIEW_USER_ID), [])
