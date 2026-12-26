import re
from typing import Iterable

from app.models import DocumentBlock


JAPANESE_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
KOREAN_RE = re.compile(r"[\uac00-\ud7af]")
LATIN_RE = re.compile(r"[A-Za-z]")


def detect_language(text: str) -> str:
    if KOREAN_RE.search(text):
        return "ko"
    if JAPANESE_RE.search(text):
        return "ja"
    if LATIN_RE.search(text):
        return "en"
    return "unknown"


def detect_blocks_language(blocks: Iterable[DocumentBlock]) -> str:
    blocks = list(blocks)
    # 스캔본은 인식할 때 언어를 이미 골랐다. 글자만 보면 한자뿐인 중국어를 일본어로 판단한다.
    recognized = [b.metadata["ocr_language"] for b in blocks if b.metadata.get("ocr_language")]
    if len(recognized) * 2 > len(blocks):
        return max(set(recognized), key=recognized.count)
    sample = "\n".join(block.sourceText for block in blocks if block.sourceText.strip())[:5000]
    return detect_language(sample)
