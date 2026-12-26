import json
import threading
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from app import storage
from app.admin.routes import AdminRouter
from app.auth.routes import AuthRouter
from app.models import User
from app.services import pipeline
from app.services.translation import DemoTranslationProvider
from tests.support import FUTURE, TempStorageTestCase


class AccountDeletionTests(TempStorageTestCase):
    def post(self, path: str, data: dict):
        scope = {"method": "POST", "path": path, "headers": [], "client": ("127.0.0.1", 1)}
        status, headers, payload = AuthRouter().handle(scope, json.dumps(data).encode())
        return status, headers, json.loads(payload)

    def challenge(self, user: User, kind: str = "account_deletion", expires: str = FUTURE) -> str:
        value = uuid.uuid4().hex
        storage.create_challenge(value, user.id, user.username, kind, expires)
        return value

    def complete(self, challenge: str, username: str):
        return self.post("/api/auth/delete/complete",
                         {"challenge": challenge, "credential": {"id": f"cred-{username}"}})

    # ── 삭제 범위 ─────────────────────────────────────────────────────

    def test_removes_everything_of_the_user_and_nothing_of_others(self) -> None:
        self.add_user("admin", role="admin")
        alice, bob = self.add_user("alice"), self.add_user("bob")
        self.finished_job(alice)
        kept = self.finished_job(bob)
        self.challenge(alice, "authentication")
        storage.save_consent(alice.id, "openai", "v1")
        self.assertEqual(len(self.files()), 6)

        status, headers, data = self.complete(self.challenge(alice), "alice")

        self.assertEqual((status, data), (200, {"deleted": True}))
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertIsNone(storage.get_user_by_id(alice.id))
        self.assertIsNone(storage.get_session("session-alice"))
        self.assertIsNone(storage.get_credential_by_id("cred-alice"))
        self.assertEqual(self.count("webauthn_challenges"), 0)
        self.assertEqual(self.count("ai_consents"), 0)
        self.assertEqual([j.id for j in storage.list_jobs()], [kept.id])
        self.assertEqual(len(self.files()), 3)
        self.assertTrue(all(p.name.startswith(kept.id) for p in self.files()))
        self.assertIsNotNone(storage.get_session("session-bob"))

    def test_removes_files_the_job_row_does_not_record(self) -> None:
        job = self.finished_job(self.add_user("alice"))
        (self.root / "exports" / f"{job.id}.docx").write_bytes(b"left by a failed export")
        storage.delete_job(job.id)
        self.assertEqual(self.files(), [])

    def test_admin_deletion_also_removes_documents(self) -> None:
        admin, alice = self.add_user("admin", role="admin"), self.add_user("alice")
        self.finished_job(alice)
        scope = {"method": "DELETE", "path": f"/api/admin/users/{alice.id}", "user": admin}
        self.assertEqual(AdminRouter().handle(scope, b"")[0], 200)
        self.assertEqual((self.files(), storage.list_jobs()), ([], []))

    def test_deletion_during_translation_stops_sending_and_leaves_no_files(self) -> None:
        self.add_user("admin", role="admin")
        alice = self.add_user("alice")
        job = self.new_job(alice, "one\n\ntwo\n\nthree")
        started, resume, sent = threading.Event(), threading.Event(), []

        class SlowProvider(DemoTranslationProvider):
            def batch_config(self):
                return 1, 10_000, 1

            def translate_batch(self, texts, source, target):
                sent.extend(texts)
                started.set()
                resume.wait(5)
                return super().translate_batch(texts, source, target)

        with patch("app.services.pipeline.get_translation_provider", return_value=SlowProvider()):
            worker = threading.Thread(target=pipeline.run_translation_pipeline, args=(job,))
            worker.start()
            self.assertTrue(started.wait(5))
            status, _, _ = self.complete(self.challenge(alice), "alice")
            resume.set()
            worker.join(5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(status, 200)
        self.assertEqual(sent, ["one"])
        self.assertEqual((self.files(), storage.list_jobs()), ([], []))

    # ── 본인 확인 ─────────────────────────────────────────────────────

    def test_begin_issues_a_deletion_challenge(self) -> None:
        self.add_user("alice")
        with patch("app.auth.routes.generate_authentication_options",
                   return_value=SimpleNamespace(challenge=b"abc")), \
             patch("app.auth.routes.webauthn.options_to_json", return_value='{"challenge": "YWJj"}'):
            status, _, data = self.post("/api/auth/delete/begin", {"username": "alice"})
        self.assertEqual((status, data["challenge"]), (200, "YWJj"))
        self.assertEqual(storage.get_challenge("YWJj")["type"], "account_deletion")
        self.assertIsNotNone(storage.get_user_by_username("alice"))

    def test_user_waiting_for_approval_can_delete(self) -> None:
        self.add_user("admin", role="admin")
        waiting = self.add_user("waiting", active=False)
        self.assertEqual(self.complete(self.challenge(waiting), "waiting")[0], 200)
        self.assertIsNone(storage.get_user_by_id(waiting.id))

    def test_rejects_wrong_challenge_passkey_or_signature(self) -> None:
        self.add_user("admin", role="admin")
        alice = self.add_user("alice")
        self.add_user("mallory")
        self.finished_job(alice)

        login = self.challenge(alice, "authentication")
        self.assertEqual(self.complete(login, "alice")[0], 400)
        expired = self.challenge(alice, expires="2000-01-01T00:00:00+00:00")
        self.assertEqual(self.complete(expired, "alice")[0], 400)
        self.assertEqual(self.complete(self.challenge(alice), "mallory")[0], 400)
        self.verify.side_effect = ValueError("bad signature")
        used = self.challenge(alice)
        self.assertEqual(self.complete(used, "alice")[0], 400)
        self.verify.side_effect = None
        self.assertEqual(self.complete(used, "alice")[0], 400)  # 재사용 불가

        self.assertIsNotNone(storage.get_user_by_id(alice.id))
        self.assertEqual(len(self.files()), 3)

    def test_deletion_challenge_cannot_be_used_to_log_in(self) -> None:
        alice = self.add_user("alice")
        status, _, _ = self.post("/api/auth/login/complete", {
            "challenge": self.challenge(alice), "credential": {"id": "cred-alice"}})
        self.assertEqual(status, 400)

    def test_login_still_works(self) -> None:
        alice = self.add_user("alice")
        status, headers, data = self.post("/api/auth/login/complete", {
            "challenge": self.challenge(alice, "authentication"), "credential": {"id": "cred-alice"}})
        self.assertEqual((status, data["user"]["username"]), (200, "alice"))
        self.assertIn("session_id=", headers["Set-Cookie"])

    def test_last_active_admin_is_kept(self) -> None:
        admin = self.add_user("admin", role="admin")
        self.add_user("alice")
        self.add_user("paused", role="admin", active=False)
        self.assertEqual(self.complete(self.challenge(admin), "admin")[0], 409)
        self.assertIsNotNone(storage.get_user_by_id(admin.id))

        self.add_user("second", role="admin")
        self.assertEqual(self.complete(self.challenge(admin), "admin")[0], 200)


if __name__ == "__main__":
    unittest.main()
