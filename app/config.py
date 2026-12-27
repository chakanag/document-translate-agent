import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent.parent
STORAGE_DIR = BASE_DIR / "storage"
ORIGINALS_DIR = STORAGE_DIR / "originals"
BLOCKS_DIR = STORAGE_DIR / "blocks"
EXPORTS_DIR = STORAGE_DIR / "exports"
DB_PATH = STORAGE_DIR / "jobs.sqlite3"

SUPPORTED_INPUT_TYPES = {"pdf", "doc", "docx", "txt", "md", "xls", "xlsx"}
SUPPORTED_OUTPUT_TYPES = {"pdf", "doc", "docx", "txt", "md", "xls", "xlsx"}

DEFAULT_TARGET_LANGUAGE = "ko"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB

# WebAuthn / 세션 설정
RP_ID = os.environ.get("RP_ID", "localhost")
RP_NAME = "Document Translate Agent"
RP_ORIGIN = os.environ.get("RP_ORIGIN", "http://localhost:8010")  # 쉼표로 여러 개 지정 가능

# 모바일 앱 연결 — 값이 비어 있으면 연결 파일은 404이고 웹 로그인만 받는다 (app/app_links.py)
APPLE_APP_IDS = os.environ.get("APPLE_APP_IDS", "")                # TeamID.번들ID
ANDROID_PACKAGE_NAME = os.environ.get("ANDROID_PACKAGE_NAME", "")
ANDROID_CERT_SHA256 = os.environ.get("ANDROID_CERT_SHA256", "")    # 서명 인증서 SHA-256 지문

# 앱 스토어 심사용 로그인 — 코드가 비어 있으면 꺼져 있다 (app/auth/review.py)
REVIEW_USERNAME = os.environ.get("REVIEW_USERNAME", "").strip() or "app-review"
REVIEW_CODE = os.environ.get("REVIEW_CODE", "").strip()

SESSION_DURATION_DAYS = 30
CHALLENGE_TTL_SECONDS = 300  # 5분


def ensure_storage_dirs() -> None:
    for path in (STORAGE_DIR, ORIGINALS_DIR, BLOCKS_DIR, EXPORTS_DIR):
        path.mkdir(parents=True, exist_ok=True)
