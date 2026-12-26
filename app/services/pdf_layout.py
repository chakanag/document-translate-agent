"""스캔 PDF의 번역문을 문서로 만든다.

- PDF: 원본 스캔 위에서 글자가 있던 자리만 종이색으로 덮고 번역문을 앉힌다. 원문보다 길면
  빈 자리로 넓히고, 그래도 모자라면 글자를 줄인다. 어떤 경우에도 번역문을 빠뜨리지 않는다.
- DOCX: 문단·표·글자 크기·정렬을 옮긴 새 문서를 만든다. 원본의 그림은 들어가지 않는다.
"""
import logging
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from app.models import DocumentBlock

logger = logging.getLogger(__name__)

MIN_READABLE_SIZE = 7.0
_BREAKABLE = r"\u1100-\u11ff\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef"
_NO_LINE_START = set("、。，．,.!?！？:;：；)]）］｝」』】〉》%％ー…")
_LINE_GAPS = (1.45, 1.3, 1.18)

Box = Tuple[float, float, float, float]


class FontSet:
    """기본 글꼴에 없는 글자(베트남어 성조, 특수 기호 등)는 다른 글꼴로 그린다."""

    def __init__(self, cjk_font_path: Optional[str]) -> None:
        import fitz  # type: ignore

        self._fonts = []
        if cjk_font_path:
            try:
                self._fonts.append(fitz.Font(fontfile=cjk_font_path))
            except Exception as exc:
                logger.warning("[export] 글꼴을 열지 못해 내장 글꼴을 씁니다: %s", exc)
        self._fonts.append(fitz.Font("cjk"))
        for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                     "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
            if Path(path).exists() and path != cjk_font_path:
                self._fonts.append(fitz.Font(fontfile=path))
        self._cache: Dict[str, Tuple[int, float]] = {}

    def _glyph(self, char: str) -> Tuple[int, float]:
        """(글꼴 번호, 크기 1일 때 너비)."""
        if char not in self._cache:
            index = next((i for i, f in enumerate(self._fonts) if f.has_glyph(ord(char))), 0)
            self._cache[char] = (index, self._fonts[index].text_length(char, 1))
        return self._cache[char]

    def width(self, text: str) -> float:
        return sum(self._glyph(c)[1] for c in text)

    def runs(self, text: str):
        """같은 글꼴로 이어지는 조각마다 (글꼴, 글자, 너비)."""
        start = 0
        for i in range(1, len(text) + 1):
            if i == len(text) or self._glyph(text[i])[0] != self._glyph(text[start])[0]:
                part = text[start:i]
                yield self._fonts[self._glyph(part[0])[0]], part, self.width(part)
                start = i


def wrap(text: str, max_width: float, fonts: FontSet) -> List[str]:
    """크기 1 기준 너비에 맞춰 줄을 나눈다. 한국어·영어는 단어, 일본어·중국어는 글자 단위."""
    lines: List[str] = []
    for paragraph in text.splitlines() or [""]:
        current, current_width = "", 0.0
        for token in re.findall(rf"\s+|[{_BREAKABLE}]|[^\s{_BREAKABLE}]+", paragraph):
            size = fonts.width(token)
            if current and current_width + size > max_width and not token.isspace() and token not in _NO_LINE_START:
                lines.append(current.rstrip())
                current, current_width = "", 0.0
            if token.isspace() and not current:
                continue
            if size > max_width and not token.isspace():
                for char in token:      # 긴 주소처럼 한 줄에 안 들어가는 단어
                    step = fonts.width(char)
                    if current and current_width + step > max_width:
                        lines.append(current)
                        current, current_width = "", 0.0
                    current += char
                    current_width += step
                continue
            current += token
            current_width += size
        lines.append(current.rstrip())
    return lines


def _candidate_boxes(block: DocumentBlock) -> List[Box]:
    """원래 자리 → 옆으로 넓힌 자리 → 아래까지 넓힌 자리."""
    x0, y0, x1, y1 = block.bbox  # type: ignore[misc]
    room = block.metadata.get("room")
    if not room:
        return [(x0, y0, x1, y1)]
    left, _, right, bottom = room
    align = block.metadata.get("align", "left")
    if align == "center":
        half = min(x0 - left, right - x1)
        wide = (x0 - half, x1 + half)
    elif align == "right":
        wide = (left, x1)
    else:
        wide = (x0, right)
    return [(x0, y0, x1, y1), (wide[0], y0, wide[1], y1), (wide[0], y0, wide[1], bottom)]


def fit(text: str, block: DocumentBlock, fonts: FontSet) -> Tuple[Box, float, float, List[str]]:
    """(상자, 글자 크기, 줄 간격, 줄들). 반드시 전부 들어가는 배치를 돌려준다."""
    size = max(5.0, block.fontSize or 10.0)
    boxes = _candidate_boxes(block)

    def attempt(box: Box, scale: float, gap: float):
        lines = wrap(text, max(1.0, (box[2] - box[0]) / scale), fonts)
        needed = scale * (0.95 + gap * (len(lines) - 1))
        return lines if needed <= box[3] - box[1] + scale * 0.25 else None

    for scale in (size, size * 0.92):
        for box in boxes:
            for gap in _LINE_GAPS:
                lines = attempt(box, scale, gap)
                if lines:
                    return box, scale, gap, lines
    scale = size * 0.92
    while scale > 1:
        scale *= 0.95
        lines = attempt(boxes[-1], scale, _LINE_GAPS[-1])
        if lines:
            return boxes[-1], scale, _LINE_GAPS[-1], lines
    return boxes[-1], scale, _LINE_GAPS[-1], wrap(text, (boxes[-1][2] - boxes[-1][0]) / scale, fonts)


def prepare_page(page, blocks: Sequence[DocumentBlock]) -> None:
    """옆으로 누운 스캔을 바로 세우고, 화면에 보이는 방향과 좌표를 일치시킨다."""
    turn = next((b.metadata.get("rotate") for b in blocks if b.metadata.get("rotate")), 0)
    if turn:
        page.set_rotation((page.rotation + turn) % 360)
    if page.rotation:
        page.remove_rotation()


def draw_scanned_pages(doc, blocks: Sequence[DocumentBlock], cjk_font_path: Optional[str]) -> None:
    pages: Dict[int, List[DocumentBlock]] = {}
    for block in blocks:
        pages.setdefault((block.pageNumber or 1) - 1, []).append(block)
    fonts = FontSet(cjk_font_path)
    for index, page_blocks in pages.items():
        prepare_page(doc[index], page_blocks)
        draw_scanned_blocks(doc[index], page_blocks, fonts)
    try:
        doc.subset_fonts()  # 글꼴 전체(수 MB) 대신 쓴 글자만 넣는다
    except Exception as exc:
        logger.warning("[export] 글꼴 줄이기 생략: %s", exc)


def draw_scanned_blocks(page, blocks: Sequence[DocumentBlock], fonts: FontSet) -> None:
    import fitz  # type: ignore

    # 번역해도 그대로인 숫자·기호는 원본 스캔을 남긴다. 다시 쓰면 인식 오류가 끼어들 뿐이다.
    changed = [b for b in blocks if (b.translatedText or "").strip() and b.translatedText.strip() != b.sourceText.strip()]

    # 모두 덮은 뒤에 쓴다. 번갈아 하면 넓혀 쓴 번역문을 다음 문단의 덮개가 지운다.
    for block in changed:
        color = tuple(v / 255 for v in block.metadata.get("paper", (255, 255, 255)))
        for x0, y0, x1, y1 in block.metadata.get("lines") or [block.bbox]:
            pad = min(2.0, (y1 - y0) * 0.12) if block.metadata.get("lines") else 0
            page.draw_rect(fitz.Rect(x0 - pad, y0 - pad, x1 + pad, y1 + pad), color=None, fill=color, width=0)

    for block in changed:
        box, size, gap, lines = fit(block.translatedText.strip(), block, fonts)
        if size < 5:
            logger.warning("[export] %s: 자리가 좁아 글자를 %.1fpt로 줄였습니다", block.id, size)
        ink = tuple(v / 255 for v in block.metadata.get("ink", (0, 0, 0)))
        align = block.metadata.get("align", "left")
        writer = fitz.TextWriter(page.rect)
        y = box[1] + size * 0.86
        for line in lines:
            spare = box[2] - box[0] - fonts.width(line) * size
            x = box[0] + (spare / 2 if align == "center" else spare if align == "right" else 0)
            for font, part, width in fonts.runs(line):
                writer.append((x, y), part, font=font, fontsize=size)
                x += width * size
            y += size * gap
        writer.write_text(page, color=ink)


# ── DOCX ─────────────────────────────────────────────────────────────────
def pdf_blocks_to_docx(blocks: List[DocumentBlock], out_path: Path, original_path: Optional[str]) -> Path:
    try:
        from docx import Document  # type: ignore
        from docx.enum.text import WD_ALIGN_PARAGRAPH  # type: ignore
        from docx.oxml.ns import qn  # type: ignore
        from docx.shared import Pt, RGBColor  # type: ignore
    except ImportError as exc:
        raise RuntimeError("DOCX 내보내기에는 python-docx가 필요합니다: pip install python-docx") from exc

    document = Document()
    normal = document.styles["Normal"]
    normal.font.name = "맑은 고딕"
    normal.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "맑은 고딕")
    normal.paragraph_format.space_after = Pt(0)
    sizes = _page_sizes(original_path)
    aligns = {"center": WD_ALIGN_PARAGRAPH.CENTER, "right": WD_ALIGN_PARAGRAPH.RIGHT}

    def write(paragraph, block: DocumentBlock) -> None:
        text = _xml_safe((block.translatedText or block.sourceText).strip())
        run = paragraph.add_run(text)
        run.font.size = Pt(round(max(MIN_READABLE_SIZE, min(block.fontSize or 10.5, 48)) * 2) / 2)
        ink = block.metadata.get("ink")
        if ink and max(ink) - min(ink) >= 40:
            run.font.color.rgb = RGBColor(*ink)
        if block.metadata.get("align") in aligns:
            paragraph.alignment = aligns[block.metadata["align"]]

    pages: Dict[int, List[DocumentBlock]] = {}
    for block in sorted(blocks, key=lambda b: b.order):
        if (block.translatedText or block.sourceText).strip():
            pages.setdefault(block.pageNumber or 1, []).append(block)

    for position, (number, page_blocks) in enumerate(sorted(pages.items())):
        section = document.sections[-1] if position == 0 else document.add_section()
        width, height = sizes.get(number, (595.0, 842.0))
        if any(b.metadata.get("rotate", 0) % 180 for b in page_blocks):
            width, height = height, width
        section.page_width, section.page_height = Pt(width), Pt(height)
        boxes = [b.bbox for b in page_blocks if b.bbox]
        left = min((b[0] for b in boxes), default=72)
        right = max((b[2] for b in boxes), default=width - 72)
        section.left_margin = Pt(min(max(left, 28), width / 4))
        section.right_margin = Pt(min(max(width - right, 28), width / 4))
        section.top_margin = section.bottom_margin = Pt(min(max(min((b[1] for b in boxes), default=60), 28), 72))

        bottom: Optional[float] = None
        i = 0
        while i < len(page_blocks):
            block = page_blocks[i]
            cell = block.metadata.get("table")
            if cell:
                group = [b for b in page_blocks[i:] if (b.metadata.get("table") or [None])[0] == cell[0]]
                _spacer(document, bottom, min(b.bbox[1] for b in group), Pt)
                table = document.add_table(
                    rows=max(b.metadata["table"][1] for b in group) + 1,
                    cols=max(b.metadata["table"][2] for b in group) + 1,
                )
                table.style = "Table Grid"
                for item in group:
                    target = table.cell(item.metadata["table"][1], item.metadata["table"][2])
                    paragraph = target.paragraphs[0] if not target.text else target.add_paragraph()
                    write(paragraph, item)
                bottom = max(b.bbox[3] for b in group)
                done = {id(b) for b in group}
                page_blocks = page_blocks[: i] + [b for b in page_blocks[i:] if id(b) not in done]
                continue
            paragraph = document.add_paragraph()
            if block.bbox:
                if bottom is not None:
                    paragraph.paragraph_format.space_before = Pt(min(max(block.bbox[1] - bottom - 4, 0), 36))
                bottom = block.bbox[3]
                indent = block.bbox[0] - left
                if indent >= 12 and block.metadata.get("align", "left") == "left":
                    paragraph.paragraph_format.left_indent = Pt(indent)
            write(paragraph, block)
            i += 1
    document.save(out_path)
    return out_path


def _spacer(document, bottom: Optional[float], top: float, Pt) -> None:
    """표 앞 여백. Word의 표에는 위쪽 간격 설정이 없어 앞 문단의 아래 간격으로 넣는다."""
    if bottom is not None and document.paragraphs:
        document.paragraphs[-1].paragraph_format.space_after = Pt(min(max(top - bottom - 4, 4), 36))


def _page_sizes(original_path: Optional[str]) -> Dict[int, Tuple[float, float]]:
    """쪽 번호 → (너비, 높이). 화면에 보이는 방향 기준."""
    import fitz  # type: ignore

    if not original_path or not Path(original_path).exists():
        return {}
    with fitz.open(original_path) as doc:
        return {i + 1: (page.rect.width, page.rect.height) for i, page in enumerate(doc)}


def _xml_safe(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", text)
