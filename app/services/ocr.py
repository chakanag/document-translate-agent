"""스캔(이미지) PDF 페이지에서 글자를 읽어 문단 단위 블록으로 만든다.

Tesseract만 쓰므로 비용이 들지 않고 문서가 서버 밖으로 나가지 않는다.

흐름: 페이지를 300dpi로 그림 → 표 괘선 제거 → 언어를 골라 인식 → 못 읽은 부분 재시도
      → 표 칸 단위로 나누고 이어지는 줄은 문단으로 합침 → 내보내기에 쓸 정보(배경색, 여백 등) 기록

좌표는 모두 화면에 보이는 방향의 PDF 포인트다. 옆으로 누운 스캔은 metadata["rotate"]만큼
페이지를 돌린 뒤의 좌표이며, 내보낼 때 같은 각도로 돌린다.
"""
import logging
import math
import os
import re
import threading
from dataclasses import dataclass
from statistics import median
from typing import List, Optional, Sequence, Tuple

from app.models import DocumentBlock

logger = logging.getLogger(__name__)

OCR_DPI = 300
LAYOUT_DPI = 150            # 괘선·여백 분석용
MAX_PIXELS = 14_000_000     # 큰 도면에서 메모리가 모자라지 않도록 제한 (A4 300dpi = 870만)
PAGE_TIMEOUT_SECONDS = 180
LEFTOVER_TIMEOUT_SECONDS = 30
MAX_CELL_RETRIES = 40
GOOD_CONFIDENCE = 75        # 이 이상이면 언어를 맞게 고른 것으로 본다
MIN_WORD_CONFIDENCE = 50    # 이만큼 확실한 단어가 하나도 없는 줄은 그림을 글자로 잘못 읽은 것으로 보고 원본을 그대로 둔다
UNSURE_CONFIDENCE = 50      # 이보다 낮은 단어가 있는 문단은 사용자에게 확인을 권한다

# 문서 언어 → Tesseract 언어팩. 다섯 언어를 한꺼번에 켜면 느리고 글자가 섞인다.
LANGUAGES = {
    "ja": "jpn+eng+jpn_vert",
    "ko": "kor+eng",
    "zh": "chi_sim+eng",
    "zh-tw": "chi_tra+eng",
    "en": "eng",
}
_SCRIPT_ORDER = {
    "Japanese": ["ja"], "Hiragana": ["ja"], "Katakana": ["ja"],
    "Korean": ["ko"], "Hangul": ["ko"],
    "Han": ["zh", "zh-tw", "ja"], "HanS": ["zh"], "HanT": ["zh-tw"],
    "Latin": ["en"],
}

_CJK = r"\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef"
_CJK_RE = re.compile(f"[{_CJK}]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7a3]")
_WORDLIKE_RE = re.compile(r"\w")
_NUMBERED_RE = re.compile(r"^\s*(?:[•※]|[(（]?\d{1,2}[.)）]|[(（]?[가-하a-zA-Z][.)）]\s|[①-⑳]|第.{1,3}[条章])")
_BULLET_MISREADS = set("*+«»·・•●○■◆▪¢°")
_STRAY_START = set("」』】)]}、。,.;:'\"`")
_STRAY_END = set("「『【([{'\"`")
_SENTENCE_END = tuple(".。!?！？:：")

# 한 쪽에 수백 MB를 쓰므로 여러 사용자가 올려도 한 번에 한 쪽씩 읽는다
_slot = threading.Lock()

Box = Tuple[float, float, float, float]


@dataclass
class Word:
    text: str
    conf: float
    box: Box                 # PDF 포인트
    line: Tuple[int, ...]    # (인식 차수, block, par, line)
    order: int


@dataclass
class Segment:
    """한 줄, 또는 표 한 칸 안의 한 줄."""
    text: str
    conf: float
    box: Box
    order: int
    height: float            # 글자 높이
    size: float              # 글자 크기 추정값(pt)
    first_word: Box
    unsure: bool             # 흐리게 읽힌 단어가 있는지
    has_siblings: bool       # 같은 줄에 떨어져 있는 다른 칸이 있는지
    vertical: bool = False
    group: Tuple[int, ...] = ()


class ScanReader:
    """문서 하나를 읽는 동안 쓴다. 앞 페이지에서 고른 언어를 다음 페이지에서 먼저 시도한다."""

    def __init__(self) -> None:
        try:
            import pytesseract  # type: ignore
            from PIL import Image  # type: ignore  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "스캔 PDF의 글자 인식에는 pytesseract와 Pillow가 필요합니다: pip install pytesseract Pillow"
            ) from exc
        # Tesseract는 스레드를 여럿 쓰면 코어가 적은 서버에서 오히려 몇 배 느려진다
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")
        self._tess = pytesseract
        try:
            self._installed = set(pytesseract.get_languages())
        except pytesseract.TesseractNotFoundError as exc:
            raise RuntimeError("스캔 PDF의 글자 인식 프로그램(Tesseract)이 서버에 설치되어 있지 않습니다") from exc
        self._last_language: Optional[str] = None

    # ── 페이지 읽기 ──────────────────────────────────────────────────────
    def read_page(self, page, page_index: int, order_start: int) -> List[DocumentBlock]:
        with _slot:
            return self._read_page(page, page_index, order_start)

    def _read_page(self, page, page_index: int, order_start: int) -> List[DocumentBlock]:
        turn, script = self._orientation(page)
        view = PageView(page, turn)
        words, language, confidence = self._recognize(view, script)
        if turn and confidence < GOOD_CONFIDENCE:
            # 방향 판단이 틀렸을 수 있으므로 원래 방향으로도 읽어 보고 나은 쪽을 쓴다
            page.set_rotation((page.rotation - turn) % 360)
            upright = PageView(page, 0)
            other = self._recognize(upright, script)
            if other[2] > confidence:
                turn, view = 0, upright
                words, language, confidence = other
            else:
                page.set_rotation((page.rotation + turn) % 360)
        if not words:
            return []
        if confidence >= GOOD_CONFIDENCE:
            self._last_language = language

        words += self._read_leftovers(view, words, language)
        words += self._read_dark_areas(view, words, language)
        segments = build_segments(words, view)
        self._complete_cells(view, segments, language)
        paragraphs = build_paragraphs(segments, view)
        return to_blocks(paragraphs, view, page_index, order_start, language, turn)

    def _orientation(self, page) -> Tuple[int, Optional[str]]:
        """(페이지를 시계 방향으로 돌릴 각도, 문자 종류). 판단하지 못하면 (0, None)."""
        try:
            osd = self._tess.image_to_osd(
                _render(page, LAYOUT_DPI).convert("L"), output_type=self._tess.Output.DICT, timeout=30
            )
        except Exception as exc:  # 글자가 적으면 Tesseract가 오류를 낸다
            logger.info("[OCR] 방향 판단 생략: %s", str(exc).splitlines()[0] if str(exc) else exc)
            return 0, None
        turn = int(osd.get("rotate", 0)) % 360
        if float(osd.get("orientation_conf", 0)) < 1:
            turn = 0
        if turn:
            page.set_rotation((page.rotation + turn) % 360)
        return turn, osd.get("script")

    def _pack(self, language: str) -> Optional[str]:
        packs = LANGUAGES[language].split("+")
        if packs[0] not in self._installed:
            return None
        return "+".join(p for p in packs if p in self._installed)

    def _recognize(self, view: "PageView", script: Optional[str]) -> Tuple[List[Word], str, float]:
        candidates: List[str] = []
        if self._last_language:
            candidates.append(self._last_language)
        # 한자만 있으면 중국어 간체·번체·일본어를 구별할 수 없어 모두 읽어 보고 비교한다
        compare = _SCRIPT_ORDER.get(script or "", [])
        candidates += compare + list(LANGUAGES)
        best: Tuple[List[Word], str, float] = ([], "en", -1.0)
        for position, language in enumerate(dict.fromkeys(candidates)):
            pack = self._pack(language)
            if not pack:
                continue
            words = self._read(view.clean, pack, view, pass_number=0)
            confidence = _mean_confidence(words)
            if confidence > best[2]:
                best = (words, language, confidence)
            enough = position + 1 >= len(compare) or language == self._last_language
            if best[2] >= GOOD_CONFIDENCE and enough:
                break
        if best[1] == "ko" and best[0]:
            best = (self._repair_hangul(view, best[0]), best[1], best[2])
        return best

    def _repair_hangul(self, view: "PageView", words: List[Word]) -> List[Word]:
        """영어를 함께 켜면 한글 단어가 'SSS' 같은 영문으로 읽히곤 한다. 한국어만 켠 결과로 바로잡는다."""
        suspects = [w for w in words if re.fullmatch(r"[A-Za-z0-9.,]*[A-Za-z][A-Za-z0-9.,]*", w.text)]
        if not suspects:
            return words
        korean = self._read(view.clean, "kor", view, pass_number=0)
        result = []
        for word in words:
            if any(word is s for s in suspects):
                inside = [k for k in korean if _center_inside(k.box, word.box)]
                hangul = any(_HANGUL_RE.search(k.text) for k in inside)
                if hangul and min(k.conf for k in inside) >= max(word.conf, 60):
                    result += [Word(k.text, k.conf, k.box, word.line, word.order) for k in inside]
                    continue
            result.append(word)
        return result

    def _read_leftovers(self, view: "PageView", words: List[Word], language: str) -> List[Word]:
        """Tesseract가 통째로 건너뛴 제목이나 외딴 줄을, 읽은 글자를 지운 그림에서 다시 찾는다."""
        from PIL import ImageDraw  # type: ignore

        rest = view.clean.copy()
        draw = ImageDraw.Draw(rest)
        for word in words:
            x0, y0, x1, y1 = (v * view.scale for v in word.box)
            pad = (y1 - y0) * 0.25
            draw.rectangle([x0 - pad, y0 - pad, x1 + pad, y1 + pad], fill=view.paper)
        return self._read_sparse(rest, view, words, language, 1) if view.has_marks(rest) else []

    def _read_dark_areas(self, view: "PageView", words: List[Word], language: str) -> List[Word]:
        """짙은 바탕에 흰 글씨로 쓴 제목 띠나 표 머리글을 명암을 뒤집어 읽는다."""
        image = view.inverted_dark_areas()
        if image is None:
            return []
        found = self._read_sparse(image, view, words, language, 3)
        # 뒤집기 전에 이미 제대로 읽은 자리는 두고, 엉뚱하게 읽힌 조각은 새 결과로 바꾼다
        sure = [w for w in words if w.conf >= MIN_WORD_CONFIDENCE]
        found = [w for w in found if not any(_center_inside(w.box, known.box) for known in sure)]
        words[:] = [w for w in words if w in sure or not any(_center_inside(w.box, new.box) for new in found)]
        return found

    def _read_sparse(self, image, view: "PageView", words: List[Word], language: str, pass_number: int) -> List[Word]:
        try:
            found = self._read(
                image, self._pack(language) or "eng", view, pass_number, psm=11, timeout=LEFTOVER_TIMEOUT_SECONDS
            )
        except RuntimeError as exc:  # 시간 초과: 이미 읽은 글자만으로 계속한다
            logger.warning("[OCR] 남은 부분 재시도 생략: %s", exc)
            return []
        lines: dict = {}
        for word in found:
            lines.setdefault(word.line, []).append(word)
        last = max((w.order for w in words), default=0)
        kept = []
        for line in lines.values():
            letters = sum(len(re.findall(r"\w", w.text)) for w in line)
            if letters < 2 or _mean_confidence(line) < GOOD_CONFIDENCE:
                continue
            # 위치상 바로 앞에 오는 단어 뒤에 끼워 넣는다
            top = min(w.box[1] for w in line)
            before = [w.order for w in words if w.box[3] <= top + 1]
            position = max(before) + 0.5 if before else -0.5
            if not words:
                position = last
            kept += [Word(w.text, w.conf, w.box, w.line, position) for w in line]
        return kept

    def _complete_cells(self, view: "PageView", segments: List[Segment], language: str) -> None:
        """'小会議室'를 '会議'로 읽은 것처럼 양옆에 글자가 남은 칸을 한 줄로 다시 읽는다."""
        pack = self._pack(language) or "eng"
        retries = 0
        for segment in segments:
            if segment.vertical or not segment.has_siblings:
                continue
            box = view.whole_text(segment.box, segment.height)
            if box[2] - box[0] < segment.box[2] - segment.box[0] + segment.height * 0.4:
                continue
            if any(o is not segment and _center_inside(o.box, box) for o in segments):
                continue
            retries += 1
            if retries > MAX_CELL_RETRIES:
                return
            margin = segment.height * 0.5
            area = tuple(int(v * view.scale) for v in (
                box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin))
            try:
                words = self._read(view.clean.crop(area), pack, view, pass_number=2, psm=7, timeout=20, origin=area)
            except RuntimeError as exc:
                logger.warning("[OCR] 칸 재시도 생략: %s", exc)
                return
            again = _make_segment(sorted(words, key=lambda w: w.box[0]), True) if words else None
            if again and again.conf >= segment.conf - 15 and len(again.text) >= len(segment.text):
                segment.text, segment.conf, segment.box, segment.unsure = (
                    again.text, again.conf, again.box, again.unsure)

    def _read(self, image, pack: str, view: "PageView", pass_number: int, psm: int = 3,
              timeout: int = PAGE_TIMEOUT_SECONDS, origin: Sequence[int] = (0, 0)) -> List[Word]:
        data = self._tess.image_to_data(
            image, lang=pack, config=f"--psm {psm} --dpi {round(view.scale * 72)}",
            output_type=self._tess.Output.DICT, timeout=timeout,
        )
        words = []
        for i, raw in enumerate(data["text"]):
            text, conf = raw.strip(), float(data["conf"][i])
            if not text or conf < 0 or set(text) <= set("|¦_—~‾"):
                continue
            x, y = data["left"][i] + origin[0], data["top"][i] + origin[1]
            pixels = (x, y, x + data["width"][i], y + data["height"][i])
            box = view.tighten(pixels) if pass_number != 3 else tuple(v / view.scale for v in pixels)
            line = (pass_number, data["block_num"][i], data["par_num"][i], data["line_num"][i])
            words.append(Word(text, conf, box, line, i))
        return words


# ── 페이지 그림 ──────────────────────────────────────────────────────────
def _render(page, dpi: float):
    from PIL import Image  # type: ignore

    pix = page.get_pixmap(dpi=int(dpi), alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


class PageView:
    """인식용 그림(clean)과 배치 분석용 그림을 함께 들고 있다."""

    def __init__(self, page, turn: int) -> None:
        from PIL import ImageChops, ImageFilter  # type: ignore

        self.width, self.height = page.rect.width, page.rect.height
        area = max(1.0, self.width * self.height)
        dpi = int(min(OCR_DPI, 72 * math.sqrt(MAX_PIXELS / area)))
        self.color = _render(page, dpi)
        self.scale = self.color.width / self.width
        gray = self.color.convert("L")
        self.paper = _percentile(gray.histogram(), 0.5)

        self.small_scale = min(LAYOUT_DPI / 72, self.scale)
        size = (max(1, round(self.width * self.small_scale)), max(1, round(self.height * self.small_scale)))
        self.small = gray.resize(size)
        cut = self.paper * 0.65
        ink = self.small.point(lambda v: 255 if v < cut else 0)

        # 가로·세로로 1cm 넘게 이어지는 획만 남기면 괘선이다 (한 방향 흐림 = 침식, 다시 흐림 = 팽창)
        reach = max(3, round(self.small_scale * 72 * 0.2))

        def runs(radius):
            core = ink.filter(ImageFilter.BoxBlur(radius)).point(lambda v: 255 if v >= 250 else 0)
            return core.filter(ImageFilter.BoxBlur(radius)).point(lambda v: 255 if v > 0 else 0)

        self.h_rules, self.v_rules = runs((reach, 0)), runs((0, reach))
        rules = ImageChops.lighter(self.h_rules, self.v_rules).filter(ImageFilter.MaxFilter(5))
        # 짙게 칠한 띠는 괘선이 아니므로 칸을 나누는 기준에서 뺀다
        blur = ImageFilter.BoxBlur(max(3, round(self.small_scale * 5)))
        self.dark = self.small.filter(blur).point(lambda v: 255 if v < cut else 0)
        solid = self.dark.filter(ImageFilter.MaxFilter(5))
        self.h_rules = ImageChops.subtract(self.h_rules, solid)
        self.v_rules = ImageChops.subtract(self.v_rules, solid)
        self.clean = gray.copy()
        self.clean.paste(self.paper, mask=rules.resize(gray.size))
        # 종이 질감과 스캔 잡티를 지운다. 남겨 두면 Tesseract가 문단을 엉뚱하게 자르거나 멈춘 듯 느려진다
        paper, floor = self.paper, self.paper * 0.82
        self.clean = self.clean.point(lambda v: paper if v > floor else v)

    def tighten(self, pixels: Tuple[int, int, int, int]) -> Box:
        """Tesseract의 단어 상자를 실제 잉크에 맞춘다(픽셀 → 포인트). 글자 크기를 정확히 재기 위해서다."""
        cut = self.paper * 0.65
        area = self.clean.crop(pixels).point(lambda v: 255 if v < cut else 0).getbbox()
        x0, y0, x1, y1 = pixels
        if area and area[3] - area[1] >= (y1 - y0) * 0.2:
            x0, y0, x1, y1 = x0 + area[0], y0 + area[1], x0 + area[2], y0 + area[3]
        return x0 / self.scale, y0 / self.scale, x1 / self.scale, y1 / self.scale

    def inverted_dark_areas(self):
        """짙은 바탕 부분만 명암을 뒤집고 나머지는 흰색으로 둔 그림. 그런 곳이 없으면 None."""
        from PIL import Image, ImageChops  # type: ignore

        dark = self.dark
        if dark.histogram()[255] < dark.width * dark.height * 0.004:
            return None
        gray = self.color.convert("L")
        result = Image.new("L", gray.size, 255)
        result.paste(ImageChops.invert(gray), mask=dark.resize(gray.size))
        return result.point(lambda v: 255 if v > 150 else v)

    def _crop(self, image, box: Box):
        s = self.small_scale
        x0, y0 = max(0, math.floor(box[0] * s)), max(0, math.floor(box[1] * s))
        x1, y1 = min(image.width, math.ceil(box[2] * s)), min(image.height, math.ceil(box[3] * s))
        return image.crop((x0, y0, x1, y1)) if x1 > x0 and y1 > y0 else None

    def has_v_rule(self, box: Box) -> bool:
        area = self._crop(self.v_rules, box)
        return bool(area and area.getbbox())

    def has_h_rule(self, box: Box) -> bool:
        area = self._crop(self.h_rules, box)
        return bool(area and area.getbbox())

    def has_marks(self, image) -> bool:
        cut = self.paper * 0.65
        histogram = image.histogram()
        return sum(histogram[: int(cut)]) > image.width * image.height * 0.00005

    def colors(self, box: Box) -> Tuple[Tuple[int, ...], Tuple[int, ...]]:
        """(배경색, 글자색)."""
        s, pad = self.scale, 1.5
        area = self.color.crop((
            max(0, int((box[0] - pad) * s)), max(0, int((box[1] - pad) * s)),
            min(self.color.width, int((box[2] + pad) * s) + 1), min(self.color.height, int((box[3] + pad) * s) + 1),
        ))
        histogram = area.histogram()
        channels = [histogram[i * 256:(i + 1) * 256] for i in range(3)]
        paper = tuple(_most_common(c) for c in channels)
        dark = tuple(_percentile(c, 0.03) for c in channels)
        light = tuple(_percentile(c, 0.97) for c in channels)
        ink = dark if sum(paper) - sum(dark) >= sum(light) - sum(paper) else light
        if max(ink) < 110 and max(ink) - min(ink) < 30:
            ink = (0, 0, 0)
        return paper, ink

    def evenness(self, box: Box) -> float:
        """상자 둘레까지 포함해 바탕색과 비슷한 점의 비율."""
        area = self._crop(self.small, (box[0] - 4, box[1] - 4, box[2] + 4, box[3] + 4))
        if area is None:
            return 1.0
        histogram = area.histogram()
        base = _most_common(histogram, 8)
        return sum(histogram[max(0, base - 30): base + 31]) / max(1, sum(histogram))

    def free_space(self, box: Box, paper: Sequence[int]) -> Box:
        """글자나 선, 그림에 닿지 않고 넓힐 수 있는 범위. 가로를 먼저 넓히고 아래로 넓힌다."""
        x0, y0, x1, y1 = box
        left = x0 - self._clear((0, y0, x0 - 1, y1), paper, "left")
        right = x1 + self._clear((x1 + 1, y0, self.width, y1), paper, "right")
        bottom = y1 + self._clear((x0, y1 + 1, right, self.height), paper, "down")
        return left, y0, right, bottom

    def whole_text(self, box: Box, height: float) -> Box:
        """같은 줄에서 글자 하나 너비 안쪽으로 이어지는 잉크까지 상자를 넓힌다."""
        x0, y0, x1, y1 = (int(v * self.scale) for v in box)
        cut, step = self.paper * 0.65, max(2, int(height * 0.6 * self.scale))

        def ink(left: int, right: int):
            area = self.clean.crop((max(0, left), y0, min(self.clean.width, right), y1))
            return area.point(lambda v: 255 if v < cut else 0).getbbox()

        while x0 > 0:
            found = ink(x0 - step, x0 - 1)
            if not found or found[2] - found[0] < 2:
                break
            x0 = max(0, x0 - step) + found[0]
        while x1 < self.clean.width:
            found = ink(x1 + 1, x1 + step)
            if not found or found[2] - found[0] < 2:
                break
            x1 = x1 + 1 + found[2]
        return x0 / self.scale, y0 / self.scale, x1 / self.scale, y1 / self.scale

    def _clear(self, box: Box, paper: Sequence[int], direction: str) -> float:
        from PIL import Image  # type: ignore

        area = self._crop(self.small, box)
        if area is None:
            return 0.0
        level = 0.299 * paper[0] + 0.587 * paper[1] + 0.114 * paper[2]
        ink = area.point(lambda v: 255 if abs(v - level) > 60 else 0)
        across = direction != "down"
        size = (ink.width, 1) if across else (1, ink.height)
        values = list(ink.resize(size, Image.Resampling.BOX).convert("L").tobytes())
        if direction == "left":
            values.reverse()
        limit = 255 * (0.06 if across else 0.008)
        steps = next((i for i, v in enumerate(values) if v > limit), len(values))
        return max(0.0, steps / self.small_scale - 1)


def _most_common(histogram: Sequence[int], reach: int = 4) -> int:
    """가장 넓은 면적을 차지하는 밝기. 종이 질감 때문에 이웃한 밝기를 함께 센다."""
    return max(range(256), key=lambda v: sum(histogram[max(0, v - reach): v + reach + 1]))


def _percentile(histogram: Sequence[int], fraction: float) -> int:
    target, seen = sum(histogram) * fraction, 0
    for value, count in enumerate(histogram):
        seen += count
        if seen > target:
            return value
    return 255


# ── 단어 → 줄·칸 ─────────────────────────────────────────────────────────
def _mean_confidence(words: Sequence[Word]) -> float:
    total = sum(len(w.text) for w in words)
    return sum(w.conf * len(w.text) for w in words) / total if total else 0.0


def _is_unsure(words: Sequence[Word]) -> bool:
    return any(w.conf < UNSURE_CONFIDENCE and _WORDLIKE_RE.search(w.text) for w in words)


def _center_inside(inner: Box, outer: Box) -> bool:
    x, y = (inner[0] + inner[2]) / 2, (inner[1] + inner[3]) / 2
    return outer[0] <= x <= outer[2] and outer[1] <= y <= outer[3]


def _union(boxes: Sequence[Box]) -> Box:
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def _glue(left: str, right: str) -> str:
    """두 조각 사이에 띄어쓰기가 필요한지. 일본어·중국어는 글자 사이를 띄우지 않는다."""
    return "" if _CJK_RE.match(left[-1:]) or _CJK_RE.match(right[:1]) else " "


def build_segments(words: List[Word], view: PageView) -> List[Segment]:
    lines: dict = {}
    for word in words:
        lines.setdefault(word.line, []).append(word)

    segments: List[Segment] = []
    rows: List[List[Word]] = []
    for key, line in lines.items():
        box = _union([w.box for w in line])
        if len(line) > 2 and box[3] - box[1] > (box[2] - box[0]) * 3:
            text = "".join(w.text for w in sorted(line, key=lambda w: w.box[1]))
            segments.append(Segment(
                text, _mean_confidence(line), box, min(w.order for w in line),
                box[2] - box[0], (box[2] - box[0]) / 0.92, box, _is_unsure(line), False, vertical=True, group=key[:3],
            ))
            continue

        rows.append(line)

    for line in _reconnect(rows, view):
        line.sort(key=lambda w: w.box[0])
        box, height = _union([w.box for w in line]), _word_height(line)
        parts = [[line[0]]]
        for before, word in zip(line, line[1:]):
            gap = (before.box[2], box[1], word.box[0], box[3])
            if gap[2] - gap[0] > height * 1.6 or (gap[2] > gap[0] and view.has_v_rule(gap)):
                parts.append([])
            parts[-1].append(word)
        for part in parts:
            segment = _make_segment(part, len(parts) > 1)
            if segment and not _from_picture(segment, view):
                segments.append(segment)
    return sorted(segments, key=lambda s: s.order)


def _from_picture(segment: Segment, view: PageView) -> bool:
    """사진의 무늬가 '7', 'tl' 같은 글자로 읽힌 조각인지. 바탕이 고르지 않으면 사진으로 본다."""
    letters = len(re.findall(r"\w", segment.text))
    if letters >= 4 and segment.conf >= 85:
        return False
    return view.evenness(segment.box) < 0.5


def _word_height(words: Sequence[Word]) -> float:
    heights = sorted(w.box[3] - w.box[1] for w in words)
    return heights[int(len(heights) * 0.7)]


def _word_size(word: Word) -> float:
    """잉크 높이로 글자 크기를 어림한다. 영문은 위아래로 뻗는 글자가 있는지에 따라 높이가 다르다."""
    height = word.box[3] - word.box[1]
    if _CJK_RE.search(word.text) or _HANGUL_RE.search(word.text):
        return height / 0.92
    tall = bool(re.search(r"[A-Zbdfhijklt0-9()$%&/]", word.text))
    deep = bool(re.search(r"[gjpqy,;()$Q]", word.text))
    return height / (0.93 if tall and deep else 0.74 if tall or deep else 0.55)


def _reconnect(rows: List[List[Word]], view: PageView) -> List[List[Word]]:
    """Tesseract가 한 줄을 여러 조각으로 나눠 놓은 것을 다시 잇는다. 한글 문서에서 자주 생긴다."""
    result: List[List[Word]] = []
    for row in sorted(rows, key=lambda r: min(w.box[0] for w in r)):
        first = min(row, key=lambda w: w.box[0])
        for other in result:
            last = max(other, key=lambda w: w.box[2])
            height = max(_word_height(row), _word_height(other))
            gap = first.box[0] - last.box[2]
            overlap = min(first.box[3], last.box[3]) - max(first.box[1], last.box[1])
            shorter = min(first.box[3] - first.box[1], last.box[3] - last.box[1])
            if -height * 0.5 <= gap <= height and overlap > shorter * 0.5 and not (
                gap > 0 and view.has_v_rule((last.box[2], first.box[1], first.box[0], first.box[3]))
            ):
                other += row
                break
        else:
            result.append(list(row))
    return result


def _make_segment(part: List[Word], has_siblings: bool) -> Optional[Segment]:
    # 표의 선이 괄호나 점으로 읽힌 조각은 버린다. 남기면 선까지 지우게 된다.
    while len(part) > 1 and not _WORDLIKE_RE.search(part[0].text) and part[0].text[0] in _STRAY_START:
        part = part[1:]
    while len(part) > 1 and not _WORDLIKE_RE.search(part[-1].text) and part[-1].text[0] in _STRAY_END:
        part = part[:-1]
    text, height = part[0].text, _word_height(part)
    if len(part) > 1 and text in _BULLET_MISREADS:
        text = "•"
    elif text[0] in _BULLET_MISREADS and len(text) > 1 and text[1].isalpha():
        text = "• " + text[1:]
    for before, word in zip(part, part[1:]):
        glue = _glue(text, word.text)
        if glue and _HANGUL_RE.search(before.text[-1:] + word.text[:1]):
            # Tesseract는 한글을 음절마다 끊기도 한다. 실제 간격으로 띄어쓰기를 정한다.
            glue = " " if word.box[0] - before.box[2] > height * 0.27 else ""
        text += glue + word.text
    confidence = _mean_confidence(part)
    if not _WORDLIKE_RE.search(text) or max(w.conf for w in part) < MIN_WORD_CONFIDENCE:
        return None
    # 1,200円의 쉼표를 마침표로 읽는 일이 잦다. 원화·엔화·위안화에 소수 셋째 자리는 쓰지 않는다
    text = re.sub(r"(?<![\d.,])(\d{1,3})\.(\d{3})(?=\s*[円圓元원엔])", r"\1,\2", text)
    return Segment(
        text, confidence, _union([w.box for w in part]), min(w.order for w in part),
        height, median(_word_size(w) for w in part), part[0].box, _is_unsure(part), has_siblings,
    )


# ── 줄 → 문단 ────────────────────────────────────────────────────────────
def build_paragraphs(segments: List[Segment], view: PageView) -> List[List[Segment]]:
    """바로 아래 줄로 문장이 이어지면 한 문단으로 합친다. 줄마다 번역하면 문장이 끊긴다."""
    paragraphs: List[List[Segment]] = []
    vertical: dict = {}
    for segment in segments:
        if segment.vertical:
            if segment.group not in vertical:
                vertical[segment.group] = []
                paragraphs.append(vertical[segment.group])
            vertical[segment.group].append(segment)

    # 1) 왼쪽이 맞고 가까이 붙은 줄을 세로로 묶는다
    stacks: List[List[Segment]] = []
    for segment in sorted((s for s in segments if not s.vertical), key=lambda s: (s.box[1], s.box[0])):
        best = None
        for stack in stacks:
            above = stack[-1]
            tall = max(above.height, segment.height)
            shift = above.box[0] - segment.box[0]
            indent = tall * 2.6 if len(stack) == 1 else tall * 1.2
            if not -tall * 1.2 <= shift <= indent:
                continue
            # 기울어진 스캔에서는 줄 전체 상자가 서로 겹치므로 줄 첫머리끼리 잰다
            pitch = segment.first_word[3] - above.first_word[3]
            size = max(above.size, segment.size)
            if not size * 0.7 <= pitch <= size * 2.0 or tall > min(above.height, segment.height) * 1.5:
                continue
            between = (max(above.first_word[0], segment.first_word[0]), above.first_word[3] - 1,
                       min(above.first_word[2], segment.first_word[2]), segment.first_word[1] + 1)
            if view.has_h_rule(between):
                continue
            if best is None or above.box[3] > best[-1].box[3]:
                best = stack
        if best is not None:
            best.append(segment)
        else:
            stacks.append([segment])

    # 2) 줄을 일부러 끊은 곳에서 문단을 나눈다
    for stack in stacks:
        edge = max(s.box[2] for s in stack)
        current = [stack[0]]
        for above, segment in zip(stack, stack[1:]):
            if _continues(above, segment, edge):
                current.append(segment)
            else:
                paragraphs.append(current)
                current = [segment]
        paragraphs.append(current)
    return sorted(paragraphs, key=lambda p: min(s.order for s in p))


def _continues(above: Segment, segment: Segment, edge: float) -> bool:
    if _NUMBERED_RE.match(segment.text):
        return False
    if (above.has_siblings or segment.has_siblings) and above.box[2] - above.box[0] < above.height * 12:
        return False    # 괘선 없는 표의 칸
    room = edge - above.box[2]
    if above.text.rstrip().endswith(_SENTENCE_END) and room > above.height * 0.8:
        return False
    # 다음 줄 첫 단어가 들어갈 자리가 남았는데도 줄을 바꿨다면 문단이 끝난 것이다
    return room < segment.first_word[2] - segment.first_word[0] + above.height * 0.6


def _join_lines(lines: List[Segment]) -> str:
    text = lines[0].text
    for line in lines[1:]:
        if re.search(r"[A-Za-z]-$", text) and re.match(r"[a-z]", line.text):
            text = text[:-1] + line.text
        else:
            text += ("" if line.vertical else _glue(text, line.text)) + line.text
    return text


# ── 문단 → 블록 ──────────────────────────────────────────────────────────
def _even_out(sizes: List[float]) -> List[float]:
    """인식 오차로 조금씩 다른 글자 크기를 비슷한 것끼리 같은 값으로 맞춘다."""
    result = list(sizes)
    group: List[int] = []

    def flush() -> None:
        if group:
            value = round(median(sizes[i] for i in group), 1)
            for i in group:
                result[i] = value

    for i in sorted(range(len(sizes)), key=lambda i: sizes[i]):
        if group and sizes[i] > sizes[group[0]] * 1.22:
            flush()
            group.clear()
        group.append(i)
    flush()
    return result


def to_blocks(
    paragraphs: List[List[Segment]], view: PageView, page_index: int, order_start: int, language: str, turn: int
) -> List[DocumentBlock]:
    if not paragraphs:
        return []
    boxes = [_union([s.box for s in p]) for p in paragraphs]
    cells = _find_tables(boxes, paragraphs)
    # 표를 세로로 읽는 경우가 있으므로 표 안에서는 행 순서로 바로잡는다
    first = [min(s.order for s in p) for p in paragraphs]
    table_start = {t: min(first[j] for j in cells if cells[j][0] == t) for t in {c[0] for c in cells.values()}}
    reading = sorted(range(len(paragraphs)), key=lambda i: (
        (table_start[cells[i][0]], *cells[i][1:]) if i in cells else (first[i], 0, 0)
    ))
    cells = {new: cells[old] for new, old in enumerate(reading) if old in cells}
    paragraphs, boxes = [paragraphs[i] for i in reading], [boxes[i] for i in reading]
    sizes = _even_out([median(s.size for s in p) for p in paragraphs])
    content_left, content_right = min(b[0] for b in boxes), max(b[2] for b in boxes)

    blocks = []
    for i, (lines, box, size) in enumerate(zip(paragraphs, boxes, sizes)):
        paper, ink = view.colors(box)
        left, _, right, bottom = view.free_space(box, paper)
        left, right = max(left, content_left), min(right, max(content_right, box[2]))
        # 옆 칸이나 다음 문단에 바짝 붙지 않게 여백을 남긴다
        right = max(box[2], right - size * (0.3 if i in cells else 0.8)) if right < content_right else right
        bottom = max(box[3], bottom - size * 0.35)
        order = order_start + i
        blocks.append(DocumentBlock(
            id=f"page-{page_index + 1}-ocr-{order + 1}",
            type="pdf_ocr_span",
            sourceText=_join_lines(lines),
            pageNumber=page_index + 1,
            bbox=box,
            fontSize=size,
            order=order,
            metadata={
                "ocr_confidence": round(sum(s.conf * len(s.text) for s in lines) / sum(len(s.text) for s in lines), 1),
                "ocr_language": language.split("-")[0],
                "ocr_unsure": any(s.unsure for s in lines),
                "rotate": turn,
                "lines": [[round(v, 1) for v in s.box] for s in lines],
                "room": [round(v, 1) for v in (left, box[1], max(right, box[2]), max(bottom, box[3]))],
                "align": _alignment(lines, box, left, right, size),
                "paper": list(paper),
                "ink": list(ink),
                **({"table": cells[i]} if i in cells else {}),
            },
        ))
    return blocks


def _alignment(lines: List[Segment], box: Box, left: float, right: float, size: float) -> str:
    before, after = box[0] - left, right - box[2]
    if len(lines) > 1 or before < size * 1.5:
        return "left"
    if abs(before - after) < max(size, (before + after) * 0.12):
        return "center"
    return "right" if after < size * 0.9 else "left"


def _find_tables(boxes: List[Box], paragraphs: List[List[Segment]]) -> dict:
    """나란히 놓인 짧은 문단이 두 줄 이상 이어지면 표로 본다. {문단 번호: [표, 행, 열]}"""
    rows: List[List[int]] = []
    for i in sorted(range(len(boxes)), key=lambda i: (boxes[i][1] + boxes[i][3]) / 2):
        middle = (boxes[i][1] + boxes[i][3]) / 2
        if rows:
            row = _union([boxes[j] for j in rows[-1]])
            if row[1] <= middle <= row[3] and all(
                boxes[i][0] >= boxes[j][2] or boxes[i][2] <= boxes[j][0] for j in rows[-1]
            ):
                rows[-1].append(i)
                continue
        rows.append([i])

    cells: dict = {}
    table_number = 0
    run: List[List[int]] = []

    def flush() -> None:
        nonlocal table_number
        if len(run) >= 2:
            columns: List[List[float]] = []
            for x0, x1 in sorted((boxes[i][0], boxes[i][2]) for row in run for i in row):
                if columns and x0 < columns[-1][1]:
                    columns[-1][1] = max(columns[-1][1], x1)
                else:
                    columns.append([x0, x1])
            for r, row in enumerate(run):
                for i in row:
                    c = next(n for n, col in enumerate(columns) if col[0] <= boxes[i][0] <= col[1])
                    cells[i] = [table_number, r, c]
            table_number += 1
        run.clear()

    for row in rows:
        short = all(len(paragraphs[i]) <= 3 and not paragraphs[i][0].vertical for i in row)
        if len(row) >= 2 and short:
            if run:
                gap = min(boxes[i][1] for i in row) - max(boxes[i][3] for i in run[-1])
                if gap > 3 * max(paragraphs[i][0].height for i in row):
                    flush()
            run.append(row)
        else:
            flush()
    flush()
    return cells
