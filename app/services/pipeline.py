import json
import logging
import shutil
import uuid
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

from app.ai_consent import missing_consents
from app.config import ORIGINALS_DIR, SUPPORTED_INPUT_TYPES, SUPPORTED_OUTPUT_TYPES
from app.models import DocumentBlock, TranslationJob
from app.services.export_process import export_in_process
from app.services.extraction import extract_blocks
from app.services.language import detect_blocks_language
from app.services.translation import TranslationCancelled, get_translation_provider, is_provider_available, translate_blocks
from app.storage import create_job, get_job, load_blocks, purge_if_job_deleted, save_blocks, update_job, utc_now


def create_translation_job(
    original_file_name: str,
    file_bytes: bytes,
    target_language: str,
    output_format: str,
    ai_provider: str,
    user_id: str = None,
    ocr_engine: str = "tesseract",
) -> TranslationJob:
    file_type = extension_for(original_file_name)
    if file_type not in SUPPORTED_INPUT_TYPES:
        raise ValueError(f"Unsupported input type: {file_type}")
    if output_format not in SUPPORTED_OUTPUT_TYPES:
        raise ValueError(f"Unsupported output format: {output_format}")
    if not is_provider_available(ai_provider):
        raise ValueError(f"AI provider is not available: {ai_provider}")

    job_id = uuid.uuid4().hex
    safe_name = Path(original_file_name).name
    original_path = ORIGINALS_DIR / f"{job_id}-{safe_name}"
    original_path.write_bytes(file_bytes)
    now = utc_now()
    job = TranslationJob(
        id=job_id,
        originalFileName=safe_name,
        fileType=file_type,
        sourceLanguage=None,
        targetLanguage=target_language,
        outputFormat=output_format,
        aiProvider=ai_provider,
        status="queued",
        createdAt=now,
        updatedAt=now,
        originalPath=str(original_path),
        userId=user_id,
        ocrEngine=ocr_engine,
    )
    return create_job(job)


def _should_stop(job: TranslationJob) -> bool:
    """다음 묶음을 보내기 직전에 확인: 작업이 삭제됐거나 전송 동의를 철회했는지."""
    if get_job(job.id) is None:
        return True
    if job.userId and missing_consents(job.userId, job.aiProvider, job.fileType, "none"):
        raise TranslationCancelled("외부 전송 동의를 철회해 번역을 중단했습니다")
    return False


def run_translation_pipeline(job: TranslationJob) -> TranslationJob:
    """번역만 하고 verified로 끝낸다."""
    return _run_pipeline(job, auto_export=False)


def translate_and_export(job: TranslationJob) -> TranslationJob:
    """번역이 끝나면 이어서 문서까지 만든다.

    verified를 거치지 않고 exporting으로 넘어간다. 웹 화면은 verified를 보면 상태 확인을
    멈추므로, 문서가 생기기 전에 멈추지 않게 하기 위해서다.
    """
    return _run_pipeline(job, auto_export=True)


def _run_pipeline(job: TranslationJob, auto_export: bool) -> TranslationJob:
    try:
        update_job(job.id, status="extracting")
        notes: List[str] = []
        blocks = extract_blocks(Path(job.originalPath), job.fileType, ocr_engine=job.ocrEngine, notes=notes)
        if not blocks:
            raise RuntimeError("No extractable text was found")
        save_blocks(job.id, blocks)

        update_job(job.id, status="detecting_language")
        source_language = detect_blocks_language(blocks)
        update_job(job.id, source_language=source_language, status="translating")

        provider = get_translation_provider(job.aiProvider)

        # 진행률 콜백: 25% 단위로 중간 저장해 UI 폴링에 반영
        _last_saved_pct = [-1]

        def on_progress(done: int, total: int) -> None:
            if total == 0:
                return
            pct = done * 100 // total
            if pct >= _last_saved_pct[0] + 25:
                _last_saved_pct[0] = pct - (pct % 25)
                logger.info("[pipeline] 번역 진행: %d%% (%d/%d)", pct, done, total)
                save_blocks(job.id, blocks)   # 부분 결과 저장

        translated_blocks = translate_blocks(
            blocks, source_language, job.targetLanguage, provider, on_progress,
            is_cancelled=lambda: _should_stop(job),
        )
        save_blocks(job.id, translated_blocks)

        warnings = notes + qa_warnings(job, translated_blocks)
        update_job(
            job.id,
            status="exporting" if auto_export else "verified",
            warnings_json=json.dumps(warnings, ensure_ascii=False),
        )
    except Exception as exc:
        # 번역 중에 작업이나 계정이 삭제된 경우: 뒤늦게 저장된 파일을 지우고 끝낸다.
        if purge_if_job_deleted(job.id):
            logger.info("[pipeline] 삭제된 작업이라 번역을 중단함 job=%s", job.id)
            return job
        logger.exception("[pipeline] 번역 실패 job=%s provider=%s: %s", job.id, job.aiProvider, exc)
        return update_job(job.id, status="failed", error_message=str(exc))
    return export_translation_job(job) if auto_export else get_job(job.id) or job


def export_translation_job(job: TranslationJob) -> TranslationJob:
    """문서를 만든다. 실패해도 번역은 남아 있으므로 verified로 되돌려 다시 만들 수 있게 한다."""
    try:
        update_job(job.id, status="exporting")
        blocks = load_blocks(job.id)
        out_path = export_in_process(job, blocks)
        return update_job(
            job.id, status="completed", completed_at=utc_now(), exported_path=str(out_path), error_message=None,
        )
    except Exception as exc:
        # 생성하는 동안 작업이나 계정이 삭제된 경우
        if purge_if_job_deleted(job.id):
            return job
        logger.exception("[pipeline] 문서 생성 실패 job=%s: %s", job.id, exc)
        return update_job(job.id, status="verified", error_message=f"문서 생성 실패: {exc}")


def extension_for(file_name: str) -> str:
    return Path(file_name).suffix.lower().lstrip(".")


def qa_warnings(job: TranslationJob, blocks: List[DocumentBlock]) -> List[str]:
    warnings = []

    # ── 번역문이 완전히 비어있는 블록 ──────────────────────────────────────
    missing = [block.id for block in blocks if block.sourceText.strip() and not (block.translatedText or "").strip()]
    if missing:
        warnings.append(f"{len(missing)}개 블록에 번역문이 없습니다.")

    # ── 번역문 == 원문 인 블록 (API 실패로 원문이 그대로 저장된 경우) ────────
    # 대상 언어가 소스 언어와 다를 때만 체크 (소스 언어 자동 감지 결과 기준)
    if job.sourceLanguage and job.targetLanguage and job.sourceLanguage != job.targetLanguage:
        translatable = [
            b for b in blocks
            if b.sourceText.strip() and (b.translatedText or "").strip()
            and b.metadata.get("translatable") is not False
        ]
        if translatable:
            unchanged = [
                b for b in translatable
                if b.translatedText.strip() == b.sourceText.strip()
            ]
            ratio = len(unchanged) / len(translatable)
            if ratio >= 0.5:
                # 절반 이상이 원문 그대로면 번역 API 전체 실패로 판단
                warnings.append(
                    f"번역 API 오류: 전체 블록의 {round(ratio * 100)}%가 번역되지 않고 원문 그대로입니다. "
                    f"AI 프로바이더 설정(API 키, 모델명)을 확인하세요."
                )
                logger.error(
                    "[qa_warnings] 번역 미적용 비율 %.1f%% — job=%s provider=%s src=%s tgt=%s",
                    ratio * 100, job.id, job.aiProvider, job.sourceLanguage, job.targetLanguage,
                )
            elif unchanged:
                warnings.append(
                    f"{len(unchanged)}개 블록이 번역되지 않고 원문 그대로입니다."
                )

    if job.fileType == "pdf":
        scanned = [b for b in blocks if b.type == "pdf_ocr_span"]
        if scanned:
            pages = len({b.pageNumber for b in scanned})
            unsure = sorted({b.pageNumber for b in scanned if b.metadata.get("ocr_unsure") and b.pageNumber})
            warnings.append(
                f"스캔된 {pages}개 쪽은 이미지에서 글자를 인식해 번역했습니다. "
                "숫자와 고유명사는 원본과 대조해 주세요."
            )
            if unsure:
                shown = ", ".join(str(p) for p in unsure[:10])
                warnings.append(f"{shown}쪽{' 등' if len(unsure) > 10 else ''}에는 흐리게 읽힌 글자가 있습니다.")
        if len(scanned) < len(blocks):
            warnings.append("PDF 본문은 원래 글자 위치에 맞춰 교체됩니다. 본문에 삽입된 그림 속 글자는 번역되지 않습니다.")
    return warnings


def copy_sample_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
