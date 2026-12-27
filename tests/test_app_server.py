import asyncio
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

from app import config, storage
from app.auth import rate_limit
from app.models import Session, User
from app.services import export, export_process, pipeline

WEB_ORIGIN = "https://doc.example.com"
FINGERPRINT = ":".join(["AB"] * 32)
ANDROID_ORIGIN = "android:apk-key-hash:" + bytes_to_base64url(bytes.fromhex("AB" * 32))
FUTURE = "2999-01-01T00:00:00+00:00"


class SoftPasskey:
    """진짜 서명을 만드는 소프트웨어 인증기. webauthn 검증을 모의 객체 없이 통과시킨다."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.id = os.urandom(16)

    def _client_data(self, kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def _credential(self, response: dict) -> dict:
        cred_id = bytes_to_base64url(self.id)
        encoded = {k: bytes_to_base64url(v) for k, v in response.items()}
        return {"id": cred_id, "rawId": cred_id, "type": "public-key", "response": encoded}

    def create(self, options: dict, origin: str) -> dict:
        numbers = self.key.public_key().public_numbers()
        public_key = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})
        auth_data = (
            hashlib.sha256(options["rp"]["id"].encode()).digest() + b"\x45" + bytes(4)
            + bytes(16) + len(self.id).to_bytes(2, "big") + self.id + public_key
        )
        return self._credential({
            "clientDataJSON": self._client_data("webauthn.create", options["challenge"], origin),
            "attestationObject": cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data}),
        })

    def get(self, options: dict, origin: str) -> dict:
        client_data = self._client_data("webauthn.get", options["challenge"], origin)
        auth_data = hashlib.sha256(options["rpId"].encode()).digest() + b"\x05" + bytes(4)
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return self._credential({
            "clientDataJSON": client_data, "authenticatorData": auth_data, "signature": signature,
        })


class AppServerTests(unittest.TestCase):
    """임시 디렉터리의 DB와 파일만 쓰고, 요청은 ASGI 앱에 직접 보낸다."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        paths = {
            "STORAGE_DIR": self.root,
            "ORIGINALS_DIR": self.root / "originals",
            "BLOCKS_DIR": self.root / "blocks",
            "EXPORTS_DIR": self.root / "exports",
            "DB_PATH": self.root / "jobs.sqlite3",
        }
        for module in (config, storage, pipeline, export):
            for name, value in paths.items():
                if hasattr(module, name):
                    self.patch(module, name, value)
        for name, value in {
            "RP_ORIGIN": WEB_ORIGIN, "APPLE_APP_IDS": "", "ANDROID_PACKAGE_NAME": "", "ANDROID_CERT_SHA256": "",
        }.items():
            self.patch(config, name, value)
        self.patch(__import__("app.auth.webauthn_helpers", fromlist=["x"]), "RP_ID", "doc.example.com")
        rate_limit._windows.clear()
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        # app.main은 불러올 때 DB를 만들므로 임시 저장소로 바꾼 뒤에 불러온다.
        from app import main
        self.main = main
        storage.ensure_storage_dirs()
        storage.init_db()

    def patch(self, target, name, value):
        patcher = patch.object(target, name, value)
        self.addCleanup(patcher.stop)
        return patcher.start()

    # ── 도우미 ────────────────────────────────────────────────────────

    async def call(self, method: str, path: str, data=None, session: str = "", body: bytes = b"", content_type=""):
        headers = [(b"cookie", f"session_id={session}".encode())] if session else []
        if content_type:
            headers.append((b"content-type", content_type.encode()))
        scope = {"type": "http", "method": method, "path": path, "headers": headers, "client": ("127.0.0.1", 1)}
        sent = []

        async def receive():
            return {"type": "http.request", "body": json.dumps(data).encode() if data is not None else body}

        async def send(message):
            sent.append(message)

        await self.main.app(scope, receive, send)
        response_headers = {k.decode(): v.decode() for k, v in sent[0]["headers"]}
        return sent[0]["status"], response_headers, sent[1]["body"]

    def request(self, method: str, path: str, data=None, **kwargs):
        status, headers, body = asyncio.run(self.call(method, path, data, **kwargs))
        return status, headers, json.loads(body)

    def start_server(self) -> None:
        """uvicorn처럼 lifespan 시작 이벤트를 보낸다."""
        async def run():
            events = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
            sent = []

            async def receive():
                return next(events)

            async def send(message):
                sent.append(message["type"])

            await self.main.app({"type": "lifespan"}, receive, send)
            self.assertEqual(sent, ["lifespan.startup.complete", "lifespan.shutdown.complete"])
        asyncio.run(run())

    def add_user(self, username: str, active: bool = True, role: str = "user") -> User:
        now = storage.utc_now()
        user = storage.create_user(User(
            id=str(uuid.uuid4()), username=username, role=role, isActive=active, createdAt=now, updatedAt=now,
        ))
        storage.create_session(Session(f"session-{username}", user.id, now, FUTURE))
        return user

    def new_job(self, user: User):
        return pipeline.create_translation_job("a.txt", b"Hello\n\nWorld", "ko", "txt", "demo", user.id)

    def sign_up(self, passkey: SoftPasskey, username: str, origin: str = WEB_ORIGIN):
        _, _, options = self.request("POST", "/api/auth/register/begin", {"username": username})
        return self.request("POST", "/api/auth/register/complete", {
            "username": username, "challenge": options["challenge"], "credential": passkey.create(options, origin)})

    def log_in(self, passkey: SoftPasskey, username: str, origin: str = WEB_ORIGIN):
        _, _, options = self.request("POST", "/api/auth/login/begin", {"username": username})
        return self.request("POST", "/api/auth/login/complete", {
            "username": username, "challenge": options["challenge"], "credential": passkey.get(options, origin)})

    def add_passkey(self, passkey: SoftPasskey, begin_as: str, complete_as: str = "", origin: str = WEB_ORIGIN):
        status, _, options = self.request("POST", "/api/auth/passkeys/begin", session=begin_as)
        self.assertEqual(status, 200)
        return self.request("POST", "/api/auth/passkeys/complete", {
            "challenge": options["challenge"], "credential": passkey.create(options, origin), "deviceName": "새 폰",
        }, session=complete_as or begin_as)

    # ── 앱 연결 파일 ──────────────────────────────────────────────────

    def test_association_files_are_public_json_when_configured(self) -> None:
        config.APPLE_APP_IDS = "ABCDE12345.com.example.app"
        config.ANDROID_PACKAGE_NAME = "com.example.app"
        config.ANDROID_CERT_SHA256 = FINGERPRINT.lower()

        status, headers, data = self.request("GET", "/.well-known/apple-app-site-association")
        self.assertEqual((status, headers["content-type"]), (200, "application/json"))
        self.assertEqual(data, {"webcredentials": {"apps": ["ABCDE12345.com.example.app"]}})

        status, headers, data = self.request("GET", "/.well-known/assetlinks.json")
        self.assertEqual((status, headers["content-type"]), (200, "application/json"))
        self.assertEqual(data[0]["target"], {
            "namespace": "android_app", "package_name": "com.example.app", "sha256_cert_fingerprints": [FINGERPRINT]})

    def test_empty_or_malformed_settings_give_404(self) -> None:
        paths = ("/.well-known/apple-app-site-association", "/.well-known/assetlinks.json")
        self.assertEqual([self.request("GET", p)[0] for p in paths], [404, 404])
        config.APPLE_APP_IDS, config.ANDROID_PACKAGE_NAME, config.ANDROID_CERT_SHA256 = "com.example", "com.example", "AB"
        self.assertEqual([self.request("GET", p)[0] for p in paths], [404, 404])
        self.start_server()  # 잘못된 값이 서버를 막지 않는다
        self.assertEqual(self.request("GET", "/.well-known/other")[0], 401)

    # ── 패스키 origin ─────────────────────────────────────────────────

    def test_web_origin_works_and_others_are_refused_by_default(self) -> None:
        passkey = SoftPasskey()
        self.assertEqual(self.sign_up(passkey, "alice")[0], 200)
        status, headers, _ = self.log_in(passkey, "alice")
        self.assertEqual(status, 200)
        self.assertIn("session_id=", headers["set-cookie"])
        self.assertEqual(self.log_in(passkey, "alice", "https://evil.example.com")[0], 400)
        self.assertEqual(self.log_in(passkey, "alice", ANDROID_ORIGIN)[0], 400)

    def test_android_origin_works_once_its_certificate_is_configured(self) -> None:
        config.ANDROID_CERT_SHA256 = FINGERPRINT
        passkey = SoftPasskey()
        self.assertEqual(self.sign_up(passkey, "alice")[0], 200)
        self.assertEqual(self.log_in(passkey, "alice", ANDROID_ORIGIN)[0], 200)
        self.assertEqual(self.log_in(passkey, "alice", "android:apk-key-hash:other")[0], 400)

    # ── 패스키 추가 ───────────────────────────────────────────────────

    def test_user_adds_a_passkey_and_both_work(self) -> None:
        first, second = SoftPasskey(), SoftPasskey()
        _, headers, _ = self.sign_up(first, "alice")
        session = headers["set-cookie"].split(";")[0].split("=", 1)[1]
        status, _, data = self.add_passkey(second, session)
        self.assertEqual((status, data), (201, {"added": True, "passkeyCount": 2}))
        self.assertEqual(self.log_in(first, "alice")[0], 200)
        self.assertEqual(self.log_in(second, "alice")[0], 200)
        self.assertEqual(self.add_passkey(second, session)[0], 409)

    def test_adding_needs_an_active_signed_in_user(self) -> None:
        self.add_user("paused", active=False)
        for path in ("/api/auth/passkeys/begin", "/api/auth/passkeys/complete"):
            self.assertEqual(self.request("POST", path, {})[0], 401)
            self.assertEqual(self.request("POST", path, {}, session="session-paused")[0], 401)

    def test_another_users_or_purposes_challenge_is_refused(self) -> None:
        alice, _ = self.add_user("alice"), self.add_user("bob")
        self.assertEqual(self.add_passkey(SoftPasskey(), "session-alice", complete_as="session-bob")[0], 400)

        _, _, options = self.request("POST", "/api/auth/register/begin", {"username": "carol"})
        status, _, _ = self.request("POST", "/api/auth/passkeys/complete", {
            "challenge": options["challenge"], "credential": SoftPasskey().create(options, WEB_ORIGIN),
        }, session="session-alice")
        self.assertEqual(status, 400)
        self.assertEqual(storage.get_credentials_by_user(alice.id), [])

    # ── 문서 생성 ─────────────────────────────────────────────────────

    def test_other_requests_are_answered_while_a_document_is_being_made(self) -> None:
        job = self.new_job(self.add_user("alice"))
        pipeline.run_translation_pipeline(job)
        started, release = threading.Event(), threading.Event()

        def slow_export(*_):
            started.set()
            release.wait(10)
            return self.root / "exports" / "done.txt"

        self.patch(pipeline, "export_in_process", slow_export)

        async def run():
            exporting = asyncio.create_task(self.call("POST", f"/api/jobs/{job.id}/export", session="session-alice"))
            while not started.is_set():
                await asyncio.sleep(0.01)
            before = time.monotonic()
            health = await self.call("GET", "/api/health")
            edit = await self.call("PATCH", f"/api/jobs/{job.id}/blocks", [], session="session-alice")
            waited, still_running = time.monotonic() - before, not exporting.done()
            release.set()
            return health[0], edit[0], waited, still_running, (await exporting)[0]

        health, edit, waited, still_running, exported = asyncio.run(run())
        self.assertEqual((health, edit, still_running, exported), (200, 409, True, 200))
        self.assertLess(waited, 1)

    def test_upload_ends_with_a_document_without_passing_through_verified(self) -> None:
        self.add_user("alice", role="admin")  # Demo 엔진은 관리자만 쓸 수 있다
        seen = []
        original = pipeline.update_job
        self.patch(pipeline, "update_job", lambda job_id, **c: (seen.append(c.get("status")), original(job_id, **c))[1])
        body = (b'--X\r\nContent-Disposition: form-data; name="aiProvider"\r\n\r\ndemo\r\n'
                b'--X\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\nHello\r\n--X--\r\n')
        status, _, data = self.request("POST", "/api/documents", session="session-alice", body=body,
                                       content_type="multipart/form-data; boundary=X")
        self.assertEqual(status, 202)
        job_id = data["job"]["id"]
        deadline = time.monotonic() + 20
        while storage.get_job(job_id).status not in {"completed", "failed", "verified"} and time.monotonic() < deadline:
            time.sleep(0.05)
        job = storage.get_job(job_id)
        self.assertEqual(job.status, "completed")
        self.assertTrue(Path(job.exportedPath).exists())
        self.assertNotIn("verified", seen)

    def test_failed_document_keeps_the_translation_and_can_be_retried(self) -> None:
        job = self.new_job(self.add_user("alice"))
        with patch.object(pipeline, "export_in_process", side_effect=RuntimeError("boom")):
            failed = pipeline.translate_and_export(job)
        self.assertEqual(failed.status, "verified")
        self.assertIn("boom", failed.errorMessage)
        status, _, data = self.request("POST", f"/api/jobs/{job.id}/export", session="session-alice")
        self.assertEqual((status, data["job"]["status"], data["job"]["errorMessage"]), (200, "completed", None))

    def test_crash_or_error_of_the_process_is_reported(self) -> None:
        job = self.new_job(self.add_user("alice"))
        job.outputFormat = "unknown"
        with self.assertRaisesRegex(RuntimeError, "UNKNOWN"):
            export_process.export_in_process(job, [])
        self.patch(export_process, "_child", os.abort)  # 인수가 맞지 않아 자식이 답 없이 끝난다
        with self.assertRaisesRegex(RuntimeError, "종료"):
            export_process.export_in_process(job, [])

    def test_deleting_while_the_document_is_made_leaves_nothing(self) -> None:
        job = self.new_job(self.add_user("alice"))
        pipeline.run_translation_pipeline(job)

        def deleted_meanwhile(job, _):
            storage.delete_job(job.id)
            path = self.root / "exports" / f"{job.id}.txt"
            path.write_text("late")
            return path

        self.patch(pipeline, "export_in_process", deleted_meanwhile)
        self.assertEqual(self.request("POST", f"/api/jobs/{job.id}/export", session="session-alice")[0], 404)
        self.assertEqual(storage.job_files(job.id), [])

    def test_editing_a_finished_document_requires_making_it_again(self) -> None:
        job = pipeline.translate_and_export(self.new_job(self.add_user("alice")))
        self.assertEqual(job.status, "completed")
        edit = [{"id": storage.load_blocks(job.id)[0].id, "translatedText": "고침"}]
        self.request("PATCH", f"/api/jobs/{job.id}/blocks", edit, session="session-alice")
        self.assertEqual(storage.get_job(job.id).status, "verified")
        self.assertEqual(self.request("GET", f"/api/jobs/{job.id}/download", session="session-alice")[0], 404)
        self.request("POST", f"/api/jobs/{job.id}/export", session="session-alice")
        self.assertIn("고침", Path(storage.get_job(job.id).exportedPath).read_text(encoding="utf-8"))

    # ── 재시작 ────────────────────────────────────────────────────────

    def test_restart_settles_interrupted_jobs_only(self) -> None:
        alice = self.add_user("alice")
        expected = {
            "queued": "failed", "extracting": "failed", "detecting_language": "failed", "translating": "failed",
            "exporting": "verified", "verified": "verified", "completed": "completed", "failed": "failed",
        }
        jobs = {status: self.new_job(alice).id for status in expected}
        for status, job_id in jobs.items():
            storage.update_job(job_id, status=status)
        self.start_server()
        self.assertEqual({s: storage.get_job(i).status for s, i in jobs.items()}, expected)
        self.assertIn("다시 시작", storage.get_job(jobs["translating"]).errorMessage)
        self.assertIsNone(storage.get_job(jobs["completed"]).errorMessage)


if __name__ == "__main__":
    unittest.main()
