import json
import unittest
from unittest.mock import patch

from app import storage
from app.ai_consent import RECIPIENTS, required_recipients
from app.services import pipeline
from app.services.translation import DemoTranslationProvider, provider_catalog
from tests.support import TempStorageTestCase


class AiConsentTests(TempStorageTestCase):
    def setUp(self) -> None:
        super().setUp()
        # app.main은 불러올 때 DB를 만들므로 임시 저장소로 바꾼 뒤에 불러온다.
        from app import main
        self.app = main.App()
        self.alice = self.add_user("alice")
        # 외부 엔진이 켜진 것처럼 하되 실제 번역은 데모 엔진이 하고, 보낸 글을 기록한다.
        self.sent = []
        outer = self

        class Recorder(DemoTranslationProvider):
            def batch_config(self):
                return 1, 10_000, 1

            def translate_batch(self, texts, source, target):
                outer.sent.extend(texts)
                outer.on_send()
                return super().translate_batch(texts, source, target)

        self.on_send = lambda: None
        self._patch(patch("app.services.pipeline.is_provider_available", return_value=True))
        self._patch(patch("app.services.pipeline.get_translation_provider", return_value=Recorder()))
        # 업로드 응답 뒤의 번역 스레드는 테스트에서 직접 실행한다.
        self._patch(patch("app.main.threading.Thread"))

    def call(self, method, path, body=b"", content_type="application/json", username="alice"):
        scope = {
            "method": method, "path": path, "client": ("127.0.0.1", 1),
            "headers": [(b"cookie", f"session_id=session-{username}".encode()),
                        (b"content-type", content_type.encode())],
        }
        status, _, payload = self.app.handle(scope, body)
        return status, json.loads(payload)

    def upload(self, provider="openai", name="a.txt", content=b"one\n\ntwo\n\nthree", ocr="none", username="alice"):
        parts = "".join(
            f'--X\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
            for k, v in {"aiProvider": provider, "ocrEngine": ocr, "targetLanguage": "ko"}.items()
        ).encode()
        parts += f'--X\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n\r\n'.encode()
        return self.call("POST", "/api/documents", parts + content + b"\r\n--X--\r\n",
                         "multipart/form-data; boundary=X", username)

    def agree(self, *ids, version=None, username="alice"):
        consents = [{"id": i, "version": version or RECIPIENTS[i].version} for i in ids]
        return self.call("POST", "/api/consents", json.dumps({"consents": consents}).encode(), username=username)

    def test_upload_without_consent_is_refused_and_stores_nothing(self) -> None:
        status, data = self.upload("openai")
        self.assertEqual((status, data["code"]), (403, "consent_required"))
        self.assertEqual([r["id"] for r in data["recipients"]], ["openai"])
        self.assertEqual((storage.list_jobs(), self.files(), self.sent), ([], [], []))

    def test_upload_after_consent(self) -> None:
        self.assertEqual(self.agree("openai")[0], 200)
        status, data = self.upload("openai")
        self.assertEqual(status, 202)
        job = pipeline.run_translation_pipeline(storage.get_job(data["job"]["id"]))
        self.assertEqual((job.status, self.sent), ("verified", ["one", "two", "three"]))

    def test_consent_is_per_company_and_per_user(self) -> None:
        self.add_user("bob")
        self.agree("openai")
        self.assertEqual(self.upload("deepl")[0], 403)
        self.assertEqual(self.upload("openai", username="bob")[0], 403)

    def test_claude_ocr_needs_its_own_consent_for_pdf_only(self) -> None:
        self.agree("openai")
        status, data = self.upload("openai", "a.pdf", b"%PDF-1.4", "claude_vision")
        self.assertEqual((status, [r["id"] for r in data["recipients"]]), (403, ["anthropic"]))
        self.assertEqual(self.upload("openai", ocr="claude_vision")[0], 202)

    def test_engines_that_stay_on_the_server_need_no_consent(self) -> None:
        self.add_user("boss", role="admin")
        self.assertEqual(self.upload("demo", username="boss")[0], 202)
        self.assertEqual(self.upload("ollama")[0], 202)

    def test_every_external_engine_has_a_recipient(self) -> None:
        with patch("app.services.translation.ollama_model_names", return_value=[]):
            engines = {p["id"] for p in provider_catalog()}
        for engine in engines - {"demo", "ollama"}:
            self.assertEqual(len(required_recipients(engine, "txt", "none")), 1, engine)

    def test_changed_notice_asks_again(self) -> None:
        self.assertEqual(self.agree("openai", version="old")[0], 409)
        storage.save_consent(self.alice.id, "openai", "old")
        self.assertEqual(self.upload("openai")[0], 403)

    def test_rejects_unknown_company_and_bad_body(self) -> None:
        self.assertEqual(self.agree("unknown", version="x")[0], 400)
        for body in (b"", b"[]", b'{"consents": [1]}', b'{"consents": []}'):
            self.assertEqual(self.call("POST", "/api/consents", body)[0], 400, body)

    def test_withdrawal_blocks_later_uploads(self) -> None:
        self.agree("openai")
        self.assertEqual(self.call("DELETE", "/api/consents/openai"), (200, {"withdrawn": True}))
        _, data = self.call("GET", "/api/consents")
        self.assertFalse(any(r["agreed"] for r in data["recipients"]))
        self.assertEqual(self.upload("openai")[0], 403)

    def test_withdrawal_during_translation_stops_sending(self) -> None:
        self.agree("openai")
        _, data = self.upload("openai")
        self.on_send = lambda: storage.delete_consent(self.alice.id, "openai")
        job = pipeline.run_translation_pipeline(storage.get_job(data["job"]["id"]))
        self.assertEqual((job.status, self.sent), ("failed", ["one"]))
        self.assertIn("철회", job.errorMessage)

    def test_consent_needs_login(self) -> None:
        self.assertEqual(self.call("GET", "/api/consents", username="nobody")[0], 401)


if __name__ == "__main__":
    unittest.main()
