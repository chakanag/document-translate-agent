"""스캔 PDF: 글자 인식, 문단·표 나누기, 번역문이 빠지지 않는 내보내기.

실제 인식 시험은 Tesseract와 언어팩이 있을 때만 돈다. 시험용 스캔본은 여기서 그림으로 만든다.
"""
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.models import DocumentBlock, TranslationJob
from app.services import export, extraction, ocr
from app.services.language import detect_blocks_language
from app.services.pipeline import qa_warnings

try:
    import fitz
    from PIL import Image, ImageDraw
    import pytesseract
except ImportError:
    fitz = None

try:
    import docx
except ImportError:
    docx = None

HAS_OCR = bool(fitz and shutil.which("tesseract"))
PACKS = set(pytesseract.get_languages()) if HAS_OCR else set()
DPI = 200


def scan(draw_page, turn=0):
    """글자를 그림으로만 담은 PDF 한 쪽."""
    source = fitz.open()
    page = source.new_page(width=595, height=842)
    draw_page(page)
    pix = page.get_pixmap(dpi=DPI)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    if turn:
        image = image.rotate(turn, expand=True)
    data = io.BytesIO()
    image.save(data, "JPEG", quality=88)
    out = fitz.open()
    width, height = image.width * 72 / DPI, image.height * 72 / DPI
    out.new_page(width=width, height=height).insert_image(fitz.Rect(0, 0, width, height), stream=data.getvalue())
    return out


def english_page(page):
    page.insert_text((60, 80), "Annual Safety Notice", fontsize=20)
    page.insert_text((60, 120), "All visitors must sign in at the front desk before entering the main", fontsize=12)
    page.insert_text((60, 138), "building and must return the badge when they leave.", fontsize=12)
    for row, (left, right) in enumerate([("Item", "Price"), ("Helmet", "$18.50"), ("Gloves", "$6.20")]):
        y = 200 + row * 24
        page.insert_text((66, y + 16), left, fontsize=11)
        page.insert_text((266, y + 16), right, fontsize=11)
        page.draw_rect(fitz.Rect(60, y, 260, y + 24))
        page.draw_rect(fitz.Rect(260, y, 460, y + 24))


def job_for(path, output_format):
    return TranslationJob(
        id="scan", originalFileName="scan.pdf", fileType="pdf", sourceLanguage="en", targetLanguage="ko",
        outputFormat=output_format, aiProvider="demo", status="verified", createdAt="", updatedAt="",
        originalPath=str(path),
    )


class ScanCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        patcher = patch.object(export, "EXPORTS_DIR", self.folder)
        patcher.start()
        self.addCleanup(patcher.stop)

    def save(self, document, name="in.pdf"):
        path = self.folder / name
        document.save(path)
        return path


@unittest.skipUnless(HAS_OCR and "eng" in PACKS, "Tesseract가 필요합니다")
class ReadScanTests(ScanCase):
    def test_reads_paragraph_as_one_block_and_table_by_cell(self):
        blocks = extraction.extract_blocks(self.save(scan(english_page)), "pdf", "tesseract")
        texts = [b.sourceText for b in blocks]
        self.assertIn(
            "All visitors must sign in at the front desk before entering the main "
            "building and must return the badge when they leave.", texts)
        cells = {b.sourceText: b.metadata["table"][1:] for b in blocks if "table" in b.metadata}
        self.assertEqual(cells, {"Item": [0, 0], "Price": [0, 1], "Helmet": [1, 0], "$18.50": [1, 1],
                                 "Gloves": [2, 0], "$6.20": [2, 1]})
        self.assertEqual(detect_blocks_language(blocks), "en")

    def test_sideways_scan_comes_out_upright(self):
        path = self.save(scan(english_page, turn=90))
        blocks = extraction.extract_blocks(path, "pdf", "tesseract")
        self.assertIn("Annual Safety Notice", [b.sourceText for b in blocks])
        for block in blocks:
            block.translatedText = f"번역 {block.order}"
        with fitz.open(export.export_job(job_for(path, "pdf"), blocks)) as result:
            self.assertLess(result[0].rect.width, result[0].rect.height)
            self.assertEqual(result[0].rotation, 0)
            title = result[0].search_for("번역 0")[0]
        self.assertLess(title.y0, 120)

    def test_only_scanned_pages_are_recognized(self):
        document = fitz.open()
        document.new_page().insert_text((60, 80), "This page already has real text inside.", fontsize=12)
        document.insert_pdf(scan(english_page))
        document.new_page()
        blocks = extraction.extract_blocks(self.save(document), "pdf", "tesseract")
        self.assertEqual({(b.pageNumber, b.type) for b in blocks}, {(1, "pdf_text_span"), (2, "pdf_ocr_span")})
        self.assertEqual([b.order for b in blocks], list(range(len(blocks))))

    def test_scan_with_scanner_footer_is_still_a_scan(self):
        document = scan(english_page)
        document[0].insert_text((250, 820), "Scanned 2026-10-12 by office scanner page 1", fontsize=8)
        blocks = extraction.extract_blocks(self.save(document), "pdf", "tesseract")
        self.assertIn("Annual Safety Notice", [b.sourceText for b in blocks])

    @unittest.skipUnless({"jpn", "kor", "chi_sim"} <= PACKS, "언어팩이 필요합니다")
    def test_picks_the_language_by_itself(self):
        for language, font, text in (
            ("ja", "japan", "会議室の予約方法が変わりますのでご確認ください。"),
            ("ko", "korea", "이번 달부터 도서관 운영 시간이 늘어납니다."),
            ("zh", "china-s", "各部门请在每月二十五日之前提交采购申请。"),
        ):
            with self.subTest(language):
                document = scan(lambda page: [
                    page.insert_text((60, 90 + i * 40), text, fontsize=16, fontname=font) for i in range(3)])
                blocks = extraction.extract_blocks(self.save(document, f"{language}.pdf"), "pdf", "tesseract")
                self.assertEqual(detect_blocks_language(blocks), language)
                self.assertNotIn(" ", blocks[0].sourceText if language != "ko" else "")

    def test_white_text_on_a_dark_band(self):
        def page(page):
            english_page(page)
            page.draw_rect(fitz.Rect(0, 0, 595, 50), fill=(0.1, 0.2, 0.4))
            page.insert_text((60, 34), "Visitor Handbook", fontsize=20, color=(1, 1, 1))

        blocks = extraction.extract_blocks(self.save(scan(page)), "pdf", "tesseract")
        title = next(b for b in blocks if b.sourceText == "Visitor Handbook")
        self.assertLess(sum(title.metadata["paper"]), 300)
        self.assertGreater(sum(title.metadata["ink"]), 600)

    def test_leftover_timeout_keeps_what_was_read(self):
        real = pytesseract.image_to_data

        def slow(image, **options):
            if "--psm 11" in options["config"]:
                raise RuntimeError("Tesseract process timeout")
            return real(image, **options)

        def page_with_photo(page):
            english_page(page)
            page.draw_rect(fitz.Rect(60, 400, 300, 600), fill=(0.2, 0.2, 0.2))

        with patch.object(pytesseract, "image_to_data", slow):
            blocks = extraction.extract_blocks(self.save(scan(page_with_photo)), "pdf", "tesseract")
        self.assertIn("Annual Safety Notice", [b.sourceText for b in blocks])


@unittest.skipUnless(fitz, "PyMuPDF와 Pillow가 필요합니다")
class ScanMessageTests(ScanCase):
    def test_turned_off_says_how_to_turn_on(self):
        with self.assertRaisesRegex(RuntimeError, "스캔 PDF 인식"):
            extraction.extract_blocks(self.save(scan(english_page)), "pdf", "none")

    def test_missing_tesseract_is_reported(self):
        path = self.save(scan(english_page))
        with patch.object(ocr, "ScanReader", side_effect=RuntimeError("Tesseract 없음")):
            with self.assertRaisesRegex(RuntimeError, "Tesseract 없음"):
                extraction.extract_blocks(path, "pdf", "tesseract")
            document = fitz.open()
            document.new_page().insert_text((60, 80), "This page already has real text inside.", fontsize=12)
            document.insert_pdf(scan(english_page))
            notes = []
            blocks = extraction.extract_blocks(self.save(document, "mixed.pdf"), "pdf", "tesseract", notes)
        self.assertEqual(len(blocks), 1)
        self.assertIn("2쪽", notes[0])

    def test_blank_document(self):
        document = fitz.open()
        document.new_page()
        with self.assertRaisesRegex(RuntimeError, "글자를 찾지 못했습니다"):
            extraction.extract_blocks(self.save(document), "pdf", "none")


def scanned_block(order, box, source, translated, **metadata):
    return DocumentBlock(
        id=f"b{order}", type="pdf_ocr_span", sourceText=source, translatedText=translated, order=order,
        pageNumber=1, bbox=box, fontSize=11,
        metadata={"lines": [list(box)], "room": [60, box[1], 300, box[3] + 4], "align": "left",
                  "paper": [255, 255, 255], "ink": [0, 0, 0], **metadata},
    )


@unittest.skipUnless(fitz, "PyMuPDF와 Pillow가 필요합니다")
class ExportScanTests(ScanCase):
    def export_text(self, blocks, output_format="pdf"):
        path = export.export_job(job_for(self.save(scan(english_page)), output_format), blocks)
        with fitz.open(path) as result:
            return "".join(result[0].get_text().split())

    def test_long_translation_is_never_dropped(self):
        long_text = "아주 긴 번역문이 좁은 자리에 들어가야 합니다. " * 12
        text = self.export_text([scanned_block(0, (60, 110, 140, 121), "short", long_text)])
        self.assertEqual(text, "".join(long_text.split()))

    def test_long_word_and_line_breaks(self):
        source = "https://example.com/" + "a" * 90 + "\n둘째 줄"
        self.assertEqual(self.export_text([scanned_block(0, (60, 110, 140, 121), "x", source)]), "".join(source.split()))

    def test_vietnamese_and_symbols_are_drawn(self):
        text = self.export_text([scanned_block(0, (60, 110, 280, 121), "x", "Hướng dẫn mua ※")])
        self.assertEqual(text, "Hướngdẫnmua※")

    def test_unchanged_numbers_keep_the_original_scan(self):
        self.assertEqual(self.export_text([scanned_block(0, (266, 230, 300, 241), "$18.50", "$18.50")]), "")

    def test_next_paragraph_does_not_erase_the_previous_translation(self):
        first = scanned_block(0, (60, 110, 200, 121), "a", "첫 문단 번역이 아래로 넘칩니다 " * 6, room=[60, 110, 300, 200])
        second = scanned_block(1, (60, 126, 200, 137), "b", "둘째")
        path = export.export_job(job_for(self.save(scan(lambda page: None)), "pdf"), [first, second])
        with fitz.open(path) as result:
            order = [kind for kind, _ in result[0].get_bboxlog() if kind in ("fill-path", "fill-text")]
        self.assertNotIn("fill-path", order[order.index("fill-text"):])

    @unittest.skipUnless(docx, "python-docx가 필요합니다")
    def test_pdf_to_docx_keeps_paragraphs_and_table(self):
        blocks = [
            scanned_block(0, (200, 60, 400, 80), "t", "제목", align="center"),
            scanned_block(1, (60, 200, 90, 211), "a", "품목", table=[0, 0, 0]),
            scanned_block(2, (260, 200, 290, 211), "b", "가격", table=[0, 0, 1]),
            scanned_block(3, (60, 230, 90, 241), "c", "장갑", table=[0, 1, 0]),
            scanned_block(4, (60, 300, 90, 311), "d", "끝\x0b"),
        ]
        path = export.export_job(job_for(self.save(scan(english_page)), "docx"), blocks)
        document = docx.Document(str(path))
        self.assertEqual([p.text for p in document.paragraphs if p.text], ["제목", "끝"])
        self.assertEqual([[c.text for c in r.cells] for r in document.tables[0].rows], [["품목", "가격"], ["장갑", ""]])
        self.assertEqual(round(document.sections[0].page_width.pt), 595)


class WarningTests(unittest.TestCase):
    def test_unsure_pages_are_named(self):
        blocks = [scanned_block(0, (0, 0, 1, 1), "a", "b", ocr_unsure=True)]
        warnings = " ".join(qa_warnings(job_for("x", "pdf"), blocks))
        self.assertIn("1쪽에는 흐리게", warnings)
        self.assertNotIn("본문에 삽입된", warnings)


if __name__ == "__main__":
    unittest.main()
