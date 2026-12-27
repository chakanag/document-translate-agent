import json
from unittest.mock import patch

from app import storage
from tests.support import TempStorageTestCase

OPENAI_ONLY = {"OPENAI_API_KEY": "test-only"}


class DemoEngineTests(TempStorageTestCase):
    """번역하지 않는 Demo 엔진은 관리자만 보고 쓸 수 있다."""

    def setUp(self) -> None:
        super().setUp()
        from app import main  # 불러올 때 DB를 만들므로 임시 저장소로 바꾼 뒤에 불러온다
        self.app = main.App()
        self.add_user("admin", role="admin")
        self.add_user("alice")
        self._patch(patch("app.services.translation.ollama_model_names", return_value=[]))
        self._patch(patch("app.services.translation.provider_secret", side_effect=lambda p, k, env: OPENAI_ONLY.get(env, "")))
        self._patch(patch("app.main.threading.Thread"))

    def call(self, method, path, username, body=b"", content_type="application/json"):
        scope = {"method": method, "path": path, "client": ("127.0.0.1", 1),
                 "headers": [(b"cookie", f"session_id=session-{username}".encode()),
                             (b"content-type", content_type.encode())]}
        status, _, payload = self.app.handle(scope, body)
        return status, json.loads(payload)

    def engines(self, username):
        return [p["id"] for p in self.call("GET", "/api/providers", username)[1]["providers"]]

    def upload(self, username, provider):
        field = "" if provider is None else (
            f'--X\r\nContent-Disposition: form-data; name="aiProvider"\r\n\r\n{provider}\r\n')
        body = (field + '--X\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\nhi\r\n--X--\r\n').encode()
        return self.call("POST", "/api/documents", username, body, "multipart/form-data; boundary=X")

    def test_only_admins_see_it(self) -> None:
        self.assertEqual(self.engines("alice"), ["openai"])
        self.assertEqual(self.engines("admin"), ["openai", "demo"])

    def test_list_is_empty_for_users_when_nothing_else_is_set_up(self) -> None:
        with patch.dict(OPENAI_ONLY, clear=True):
            self.assertEqual(self.engines("alice"), [])
            self.assertEqual(self.engines("admin"), ["demo"])

    def test_direct_request_is_refused_and_stores_nothing(self) -> None:
        for provider in ("demo", "", None):
            with self.subTest(provider=provider):
                self.assertEqual(self.upload("alice", provider)[0], 400)
        self.assertEqual((storage.list_jobs(), self.files()), ([], []))

    def test_missing_engine_is_refused_for_admins_too(self) -> None:
        self.assertEqual(self.upload("admin", None)[0], 400)
        self.assertEqual(self.upload("admin", "demo")[0], 202)

    def test_other_engines_still_ask_for_consent(self) -> None:
        self.assertEqual(self.upload("alice", "openai")[1]["code"], "consent_required")
        storage.save_consent(storage.get_user_by_username("alice").id, "openai", self._openai_version())
        self.assertEqual(self.upload("alice", "openai")[0], 202)

    @staticmethod
    def _openai_version() -> str:
        from app.ai_consent import RECIPIENTS
        return RECIPIENTS["openai"].version
