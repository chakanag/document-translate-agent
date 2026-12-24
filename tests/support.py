import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import config, storage
from app.auth import rate_limit
from app.models import Session, User
from app.services import export, pipeline

FUTURE = "2999-01-01T00:00:00+00:00"


class TempStorageTestCase(unittest.TestCase):
    """임시 디렉터리의 DB와 파일만 사용한다. 패스키 서명 검증은 모의 객체로 대신한다."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        dirs = {
            "STORAGE_DIR": self.root,
            "ORIGINALS_DIR": self.root / "originals",
            "BLOCKS_DIR": self.root / "blocks",
            "EXPORTS_DIR": self.root / "exports",
            "DB_PATH": self.root / "jobs.sqlite3",
        }
        for module in (config, storage, pipeline, export):
            for name, value in dirs.items():
                if hasattr(module, name):
                    self._patch(patch.object(module, name, value))
        self.verify = self._patch(patch("app.auth.routes.verify_authentication"))
        self.verify.return_value = SimpleNamespace(new_sign_count=1)
        rate_limit._windows.clear()
        storage.init_db()

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    # ── 도우미 ────────────────────────────────────────────────────────

    def add_user(self, username: str, role: str = "user", active: bool = True) -> User:
        now = storage.utc_now()
        user = storage.create_user(User(
            id=str(uuid.uuid4()), username=username, email=f"{username}@example.com",
            role=role, isActive=active, createdAt=now, updatedAt=now,
        ))
        storage.create_credential(f"cred-{username}", user.id, b"key", 0, None)
        storage.create_session(Session(f"session-{username}", user.id, now, FUTURE))
        return user

    def new_job(self, user: User, text: str = "Hello\n\nWorld"):
        return pipeline.create_translation_job("private.txt", text.encode(), "ko", "txt", "demo", user.id)

    def finished_job(self, user: User):
        job = self.new_job(user)
        pipeline.run_translation_pipeline(job)
        return pipeline.export_translation_job(storage.get_job(job.id))

    def files(self):
        return sorted(p for d in ("originals", "blocks", "exports") for p in (self.root / d).iterdir())

    def count(self, table: str) -> int:
        with storage.connect() as con:
            return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
