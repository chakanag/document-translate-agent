"""외부 AI·번역 회사로 문서를 보내기 전에 받는 동의.

동의는 사용자별, 받는 회사별로 기록한다. 안내 내용이 바뀌면 version이 바뀌어
다시 동의를 받는다.
"""
import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional, Tuple

from app.storage import list_consents

TEXT_ITEM = "문서에서 추출한 글"


@dataclass(frozen=True)
class Recipient:
    id: str
    name: str
    service: str
    providers: Tuple[str, ...]          # 이 회사로 보내는 aiProvider 값
    items: str = TEXT_ITEM
    purpose: str = "문서 번역"
    ocrEngines: Tuple[str, ...] = ()    # 이 회사로 PDF를 보내는 ocrEngine 값
    # 아래 세 항목은 사용하는 요금제와 계약을 확인한 뒤 개인정보처리방침과 똑같이 채운다.
    # 비어 있으면 화면에 표시하지 않는다.
    country: str = ""
    retention: str = ""
    contact: str = ""

    @property
    def version(self) -> str:
        notice = {k: v for k, v in asdict(self).items() if k not in ("id", "providers", "ocrEngines")}
        raw = json.dumps(notice, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    def to_dict(self) -> Dict[str, object]:
        return {**asdict(self), "version": self.version}


# demo와 서버에서 직접 돌리는 ollama는 외부 회사로 보내지 않으므로 대상이 아니다.
RECIPIENTS: Dict[str, Recipient] = {
    r.id: r
    for r in (
        Recipient("openai", "OpenAI", "OpenAI API", ("openai",)),
        Recipient("google", "Google", "Gemini API", ("gemini",)),
        Recipient(
            "anthropic", "Anthropic", "Claude API", ("anthropic",),
            items="문서에서 추출한 글. Claude Vision OCR을 고르면 PDF 페이지 전체",
            purpose="문서 번역, 스캔한 PDF의 글자 인식",
            ocrEngines=("claude_vision",),
        ),
        Recipient("deepl", "DeepL", "DeepL API", ("deepl",)),
        Recipient("naver", "네이버클라우드", "Papago 번역 API", ("papago",)),
    )
}


def required_recipients(ai_provider: str, file_type: str, ocr_engine: str) -> List[Recipient]:
    # OCR은 PDF에서만 실행된다.
    engine = ocr_engine if file_type == "pdf" else "none"
    return [r for r in RECIPIENTS.values() if ai_provider in r.providers or engine in r.ocrEngines]


def agreed_ids(user_id: str) -> set:
    """지금 안내 내용에 동의한 회사. 예전 안내에 한 동의는 치지 않는다."""
    saved = {c["recipient_id"]: c["version"] for c in list_consents(user_id)}
    return {r.id for r in RECIPIENTS.values() if saved.get(r.id) == r.version}


def missing_consents(user_id: Optional[str], ai_provider: str, file_type: str, ocr_engine: str) -> List[Recipient]:
    needed = required_recipients(ai_provider, file_type, ocr_engine)
    if not needed:
        return []
    agreed = agreed_ids(user_id) if user_id else set()
    return [r for r in needed if r.id not in agreed]
