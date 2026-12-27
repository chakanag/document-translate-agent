import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

from app.config import BLOCKS_DIR, DB_PATH, EXPORTS_DIR, ORIGINALS_DIR, ensure_storage_dirs
from app.models import DocumentBlock, Session, TranslationJob, User


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect() -> sqlite3.Connection:
    ensure_storage_dirs()
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db() -> None:
    with connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS translation_jobs (
                id TEXT PRIMARY KEY,
                original_file_name TEXT NOT NULL,
                file_type TEXT NOT NULL,
                source_language TEXT,
                target_language TEXT NOT NULL,
                output_format TEXT NOT NULL,
                ai_provider TEXT NOT NULL DEFAULT 'demo',
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                error_message TEXT,
                original_path TEXT,
                exported_path TEXT,
                warnings_json TEXT NOT NULL DEFAULT '[]',
                user_id TEXT
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                email TEXT UNIQUE,
                role TEXT NOT NULL DEFAULT 'user',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS webauthn_credentials (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                public_key BLOB NOT NULL,
                sign_count INTEGER NOT NULL DEFAULT 0,
                device_name TEXT,
                created_at TEXT NOT NULL,
                last_used_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS webauthn_challenges (
                challenge TEXT PRIMARY KEY,
                user_id TEXT,
                username TEXT,
                type TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_consents (
                user_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL,
                version TEXT NOT NULL,
                agreed_at TEXT NOT NULL,
                PRIMARY KEY (user_id, recipient_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        # 마이그레이션: 기존 테이블에 컬럼 추가
        _migrate(con)


def _migrate(con: sqlite3.Connection) -> None:
    job_cols = {r["name"] for r in con.execute("PRAGMA table_info(translation_jobs)").fetchall()}
    if "ai_provider" not in job_cols:
        con.execute("ALTER TABLE translation_jobs ADD COLUMN ai_provider TEXT NOT NULL DEFAULT 'demo'")
    if "user_id" not in job_cols:
        con.execute("ALTER TABLE translation_jobs ADD COLUMN user_id TEXT")
    if "ocr_engine" not in job_cols:
        con.execute("ALTER TABLE translation_jobs ADD COLUMN ocr_engine TEXT NOT NULL DEFAULT 'none'")


# ── Jobs ──────────────────────────────────────────────────────────────

def row_to_job(row: sqlite3.Row) -> TranslationJob:
    return TranslationJob(
        id=row["id"],
        originalFileName=row["original_file_name"],
        fileType=row["file_type"],
        sourceLanguage=row["source_language"],
        targetLanguage=row["target_language"],
        outputFormat=row["output_format"],
        aiProvider=row["ai_provider"],
        status=row["status"],
        createdAt=row["created_at"],
        updatedAt=row["updated_at"],
        completedAt=row["completed_at"],
        errorMessage=row["error_message"],
        originalPath=row["original_path"],
        exportedPath=row["exported_path"],
        warnings=json.loads(row["warnings_json"] or "[]"),
        userId=row["user_id"] if "user_id" in row.keys() else None,
        ocrEngine=row["ocr_engine"] if "ocr_engine" in row.keys() else "none",
    )


def create_job(job: TranslationJob) -> TranslationJob:
    with connect() as con:
        con.execute(
            """
            INSERT INTO translation_jobs (
                id, original_file_name, file_type, source_language, target_language,
                output_format, ai_provider, status, created_at, updated_at, completed_at,
                error_message, original_path, exported_path, warnings_json, user_id, ocr_engine
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.id,
                job.originalFileName,
                job.fileType,
                job.sourceLanguage,
                job.targetLanguage,
                job.outputFormat,
                job.aiProvider,
                job.status,
                job.createdAt,
                job.updatedAt,
                job.completedAt,
                job.errorMessage,
                job.originalPath,
                job.exportedPath,
                json.dumps(job.warnings, ensure_ascii=False),
                job.userId,
                job.ocrEngine,
            ),
        )
    return job


def update_job(job_id: str, **changes: object) -> TranslationJob:
    allowed = {
        "source_language": "source_language",
        "status": "status",
        "updated_at": "updated_at",
        "completed_at": "completed_at",
        "error_message": "error_message",
        "exported_path": "exported_path",
        "warnings_json": "warnings_json",
    }
    assignments = []
    values = []
    for key, value in changes.items():
        if key not in allowed:
            raise ValueError(f"Unsupported job update field: {key}")
        assignments.append(f"{allowed[key]} = ?")
        values.append(value)
    assignments.append("updated_at = ?")
    values.append(utc_now())
    values.append(job_id)
    with connect() as con:
        con.execute(f"UPDATE translation_jobs SET {', '.join(assignments)} WHERE id = ?", values)
    job = get_job(job_id)
    if job is None:
        raise KeyError(job_id)
    return job


def get_job(job_id: str) -> Optional[TranslationJob]:
    with connect() as con:
        row = con.execute("SELECT * FROM translation_jobs WHERE id = ?", (job_id,)).fetchone()
    return row_to_job(row) if row else None


def list_jobs(user_id: Optional[str] = None) -> List[TranslationJob]:
    with connect() as con:
        if user_id is not None:
            rows = con.execute(
                "SELECT * FROM translation_jobs WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,),
            ).fetchall()
        else:
            rows = con.execute("SELECT * FROM translation_jobs ORDER BY created_at DESC").fetchall()
    return [row_to_job(row) for row in rows]


def recover_interrupted_jobs() -> int:
    """서버가 꺼지면서 멈춘 작업을 정리하고 그 수를 반환. 시작할 때 한 번 부른다.

    번역은 자동으로 다시 돌리지 않는다. 유료 번역 비용이 또 나가고, 서버를 죽게 한 문서라면
    재시작이 되풀이되기 때문이다. 문서 생성 중이던 작업은 번역이 남아 있어 다시 만들 수 있다.
    """
    now = utc_now()
    with connect() as con:
        exporting = con.execute(
            "UPDATE translation_jobs SET status = 'verified', error_message = ?, updated_at = ? "
            "WHERE status = 'exporting'",
            ("서버가 다시 시작되어 문서 생성이 중단되었습니다. 문서를 다시 생성해 주세요.", now),
        ).rowcount
        translating = con.execute(
            "UPDATE translation_jobs SET status = 'failed', error_message = ?, updated_at = ? "
            "WHERE status IN ('queued', 'extracting', 'detecting_language', 'translating')",
            ("서버가 다시 시작되어 번역이 중단되었습니다. 문서를 다시 올려 주세요.", now),
        ).rowcount
    return exporting + translating


def job_files(job_id: str) -> List[Path]:
    """작업 ID로 시작하는 저장 파일 전부 (원본, 추출 블록, 내보낸 문서).

    DB에 기록된 경로만 지우면 다른 형식으로 내보낸 파일이나, 기록 전에 실패한
    파일이 남을 수 있어 디렉터리를 직접 조회한다. ID는 uuid4 hex(32자)라 접두어가
    다른 작업과 겹치지 않는다.
    """
    if not job_id:
        return []
    found: List[Path] = []
    for directory, separator in ((ORIGINALS_DIR, "-"), (BLOCKS_DIR, "."), (EXPORTS_DIR, ".")):
        if directory.exists():
            prefix = f"{job_id}{separator}"
            found.extend(p for p in directory.iterdir() if p.is_file() and p.name.startswith(prefix))
    return found


def purge_job_files(job_id: str, *recorded_paths: Optional[str]) -> None:
    for path in {*job_files(job_id), *(Path(raw) for raw in recorded_paths if raw)}:
        if path.is_file():
            path.unlink()


def purge_if_job_deleted(job_id: str) -> bool:
    """작업이 이미 삭제됐으면 뒤늦게 생긴 파일까지 지우고 True를 반환."""
    if get_job(job_id) is not None:
        return False
    purge_job_files(job_id)
    return True


def delete_job(job_id: str) -> bool:
    job = get_job(job_id)
    if job is None:
        return False
    # 파일 삭제가 실패하면 행이 남아 다시 시도할 수 있게 파일부터 지운다.
    purge_job_files(job_id, job.originalPath, job.exportedPath)
    with connect() as con:
        con.execute("DELETE FROM translation_jobs WHERE id = ?", (job_id,))
    # 그 사이 번역 스레드가 다시 쓴 파일을 지운다. 이후에 쓰는 파일은
    # purge_if_job_deleted()로 번역 스레드가 직접 정리한다.
    purge_job_files(job_id)
    return True


def blocks_path(job_id: str) -> Path:
    return BLOCKS_DIR / f"{job_id}.json"


def save_blocks(job_id: str, blocks: Iterable[DocumentBlock]) -> None:
    payload = [block.to_dict() for block in blocks]
    blocks_path(job_id).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_blocks(job_id: str) -> List[DocumentBlock]:
    path = blocks_path(job_id)
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    blocks = []
    for item in payload:
        bbox = tuple(item["bbox"]) if item.get("bbox") else None
        blocks.append(
            DocumentBlock(
                id=item["id"],
                type=item["type"],
                sourceText=item["sourceText"],
                translatedText=item.get("translatedText"),
                pageNumber=item.get("pageNumber"),
                sheetName=item.get("sheetName"),
                bbox=bbox,
                fontSize=item.get("fontSize"),
                order=item["order"],
                metadata=item.get("metadata") or {},
            )
        )
    return blocks


# ── Users ─────────────────────────────────────────────────────────────

def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        email=row["email"],
        role=row["role"],
        isActive=bool(row["is_active"]),
        createdAt=row["created_at"],
        updatedAt=row["updated_at"],
    )


def create_user(user: User) -> User:
    with connect() as con:
        con.execute(
            "INSERT INTO users (id, username, email, role, is_active, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (user.id, user.username, user.email, user.role, int(user.isActive), user.createdAt, user.updatedAt),
        )
    return user


def get_user_by_id(user_id: str) -> Optional[User]:
    with connect() as con:
        row = con.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_to_user(row) if row else None


def get_user_by_username(username: str) -> Optional[User]:
    with connect() as con:
        row = con.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    return _row_to_user(row) if row else None


def count_users() -> int:
    with connect() as con:
        return con.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def list_users() -> List[User]:
    with connect() as con:
        rows = con.execute("SELECT * FROM users ORDER BY created_at ASC").fetchall()
    return [_row_to_user(r) for r in rows]


def update_user(user_id: str, **changes: object) -> bool:
    allowed = {"role", "is_active", "email"}
    assignments, values = [], []
    for key, val in changes.items():
        if key not in allowed:
            raise ValueError(f"Unsupported user update field: {key}")
        assignments.append(f"{key} = ?")
        values.append(val)
    if not assignments:
        return False
    assignments.append("updated_at = ?")
    values.extend([utc_now(), user_id])
    with connect() as con:
        cur = con.execute(f"UPDATE users SET {', '.join(assignments)} WHERE id = ?", values)
    return cur.rowcount > 0


def is_last_admin(user_id: str) -> bool:
    """이 사용자를 지우면 활성 관리자가 한 명도 남지 않는지."""
    user = get_user_by_id(user_id)
    if user is None or user.role != "admin":
        return False
    return not any(u.role == "admin" and u.isActive and u.id != user_id for u in list_users())


def delete_user(user_id: str) -> bool:
    """계정과 그 계정에 딸린 데이터를 모두 삭제.

    작업 행, 디스크의 원본/블록/내보내기 파일, 미사용 challenge, 패스키, 세션이
    대상이다. 패스키, 세션, 외부 AI 전송 동의는 외래 키 CASCADE로 함께 지워진다.
    """
    user = get_user_by_id(user_id)
    if user is None:
        return False
    for job in list_jobs(user_id):
        delete_job(job.id)
    with connect() as con:
        con.execute(
            "DELETE FROM webauthn_challenges WHERE user_id = ? OR username = ?",
            (user_id, user.username),
        )
        cur = con.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return cur.rowcount > 0


# ── WebAuthn Credentials ──────────────────────────────────────────────

def create_credential(credential_id: str, user_id: str, public_key: bytes,
                      sign_count: int, device_name: Optional[str]) -> None:
    now = utc_now()
    with connect() as con:
        con.execute(
            "INSERT INTO webauthn_credentials (id, user_id, public_key, sign_count, device_name, created_at) VALUES (?,?,?,?,?,?)",
            (credential_id, user_id, public_key, sign_count, device_name, now),
        )


def get_credentials_by_user(user_id: str) -> List[dict]:
    with connect() as con:
        rows = con.execute(
            "SELECT * FROM webauthn_credentials WHERE user_id = ? ORDER BY created_at ASC",
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_credential_by_id(credential_id: str) -> Optional[dict]:
    with connect() as con:
        row = con.execute("SELECT * FROM webauthn_credentials WHERE id = ?", (credential_id,)).fetchone()
    return dict(row) if row else None


def update_credential_sign_count(credential_id: str, sign_count: int) -> None:
    with connect() as con:
        con.execute(
            "UPDATE webauthn_credentials SET sign_count = ?, last_used_at = ? WHERE id = ?",
            (sign_count, utc_now(), credential_id),
        )


# ── Sessions ──────────────────────────────────────────────────────────

def create_session(session: Session) -> Session:
    with connect() as con:
        con.execute(
            "INSERT INTO sessions (id, user_id, created_at, expires_at) VALUES (?,?,?,?)",
            (session.id, session.userId, session.createdAt, session.expiresAt),
        )
    return session


def get_session(session_id: str) -> Optional[Session]:
    with connect() as con:
        row = con.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if not row:
        return None
    return Session(id=row["id"], userId=row["user_id"], createdAt=row["created_at"], expiresAt=row["expires_at"])


def delete_session(session_id: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


def delete_user_sessions(user_id: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def delete_expired_sessions() -> None:
    with connect() as con:
        con.execute("DELETE FROM sessions WHERE expires_at < ?", (utc_now(),))


# ── WebAuthn Challenges ───────────────────────────────────────────────

def create_challenge(challenge: str, user_id: Optional[str], username: Optional[str],
                     challenge_type: str, expires_at: str) -> None:
    with connect() as con:
        con.execute(
            "INSERT OR REPLACE INTO webauthn_challenges (challenge, user_id, username, type, expires_at) VALUES (?,?,?,?,?)",
            (challenge, user_id, username, challenge_type, expires_at),
        )


def get_challenge(challenge: str) -> Optional[dict]:
    with connect() as con:
        row = con.execute("SELECT * FROM webauthn_challenges WHERE challenge = ?", (challenge,)).fetchone()
    return dict(row) if row else None


def delete_challenge(challenge: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM webauthn_challenges WHERE challenge = ?", (challenge,))


def delete_expired_challenges() -> None:
    with connect() as con:
        con.execute("DELETE FROM webauthn_challenges WHERE expires_at < ?", (utc_now(),))


# ── 외부 AI 전송 동의 ─────────────────────────────────────────────────

def save_consent(user_id: str, recipient_id: str, version: str) -> None:
    with connect() as con:
        con.execute(
            "INSERT OR REPLACE INTO ai_consents (user_id, recipient_id, version, agreed_at) VALUES (?,?,?,?)",
            (user_id, recipient_id, version, utc_now()),
        )


def list_consents(user_id: str) -> List[dict]:
    with connect() as con:
        rows = con.execute("SELECT * FROM ai_consents WHERE user_id = ?", (user_id,)).fetchall()
    return [dict(r) for r in rows]


def delete_consent(user_id: str, recipient_id: str) -> bool:
    with connect() as con:
        cur = con.execute(
            "DELETE FROM ai_consents WHERE user_id = ? AND recipient_id = ?", (user_id, recipient_id)
        )
    return cur.rowcount > 0


# ── Admin Stats ───────────────────────────────────────────────────────

def get_stats() -> dict:
    with connect() as con:
        total_users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active_users = con.execute("SELECT COUNT(*) FROM users WHERE is_active = 1").fetchone()[0]
        total_jobs = con.execute("SELECT COUNT(*) FROM translation_jobs").fetchone()[0]
        status_rows = con.execute(
            "SELECT status, COUNT(*) as cnt FROM translation_jobs GROUP BY status"
        ).fetchall()
    jobs_by_status = {r["status"]: r["cnt"] for r in status_rows}
    return {
        "totalUsers": total_users,
        "activeUsers": active_users,
        "totalJobs": total_jobs,
        "jobsByStatus": jobs_by_status,
    }
