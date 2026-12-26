"""문단 안의 부분 서식을 번역 전후로 이어 주는 인라인 표식(markup).

한 문단에 굵은 글씨·링크·각주처럼 서로 다른 서식이 섞여 있으면 번역기에
``<g1>…</g1>``(서식 구간)과 ``<x1/>``(번역하지 않는 개체) 표식을 함께 보낸다.
번역문에서 표식이 옮겨 간 자리를 읽어 같은 서식을 다시 입힌다.

내부에서는 문단을 토큰 리스트로 다룬다.
  ("c", 글자, 서식번호)   서식번호 0 = 문단의 기본 서식
  ("x", 개체번호, None)
"""
import difflib
import html
import re
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

Token = Tuple[str, object, Optional[int]]

_TAG = re.compile(r"<\s*(/?)\s*([gx])\s*(\d+)\s*(/?)\s*>", re.IGNORECASE)
# XML 1.0에서 허용하지 않는 제어 문자
_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")

MARKUP_RULE = (
    " The text may contain inline tags such as <g1>...</g1> and <x1/>. They mark formatting "
    "and embedded objects. Keep every tag exactly once, wrap the translation of the same words "
    "in the same <gN>...</gN> pair, and place each <xN/> where it belongs in the translated "
    "sentence. Never translate, renumber, add, or drop tags."
)


def clean_text(text: str) -> str:
    return _ILLEGAL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def has_markup(text: str) -> bool:
    return bool(_TAG.search(text))


def escape_for_xml(text: str) -> str:
    """표식은 그대로 두고 본문의 &, <, >만 XML로 이스케이프한다."""
    parts = _TAG.split(text)
    tags = [m.group(0) for m in _TAG.finditer(text)]
    plain = parts[::_TAG.groups + 1]
    return "".join(html.escape(p, quote=False) + t for p, t in zip(plain, tags + [""]))


def has_letters(text: str) -> bool:
    """번역할 글자가 있는지. 숫자·기호뿐인 문자열은 번역하지 않는다."""
    return any(ch.isalpha() for ch in text)


def to_markup(tokens: Sequence[Token]) -> str:
    out: List[str] = []
    current = 0
    for kind, value, style in tokens:
        wanted = current if kind == "x" else (style or 0)
        if wanted != current:
            if current:
                out.append(f"</g{current}>")
            if wanted:
                out.append(f"<g{wanted}>")
            current = wanted
        out.append(f"<x{value}/>" if kind == "x" else str(value))
    if current:
        out.append(f"</g{current}>")
    return "".join(out)


def to_plain(tokens: Iterable[Token], object_text: Dict[int, str]) -> str:
    return "".join(object_text.get(v, "") if k == "x" else str(v) for k, v, _ in tokens)


def parse(markup: str) -> List[Token]:
    """번역기가 돌려준 표식을 읽는다. 짝이 맞지 않거나 겹친 표식도 허용한다."""
    tokens: List[Token] = []
    stack: List[int] = []
    seen: set = set()
    pos = 0
    for match in _TAG.finditer(markup):
        style = stack[-1] if stack else 0
        tokens.extend(("c", ch, style) for ch in markup[pos:match.start()])
        pos = match.end()
        closing, kind, number = match.group(1), match.group(2).lower(), int(match.group(3))
        if kind == "x":
            if not closing and number not in seen:
                seen.add(number)
                tokens.append(("x", number, None))
        elif closing:
            if number in stack:
                del stack[len(stack) - 1 - stack[::-1].index(number):]
        elif not match.group(4):
            stack.append(number)
    style = stack[-1] if stack else 0
    tokens.extend(("c", ch, style) for ch in markup[pos:])
    return _strip(tokens)


def markup_to_plain(markup: str, metadata: dict) -> str:
    return to_plain(parse(markup), object_text_of(metadata)).strip()


def object_text_of(metadata: dict) -> Dict[int, str]:
    # JSON으로 저장되면 키가 문자열이 되므로 정수로 되돌린다.
    return {int(k): v for k, v in (metadata.get("objectText") or {}).items()}


def resolve(
    source: Sequence[Token],
    translated_text: str,
    translated_markup: Optional[str],
    object_text: Dict[int, str],
    links: Iterable[int] = (),
) -> List[Token]:
    """최종 번역문(사용자가 고쳤을 수도 있음)에 원문의 서식을 입힌 토큰을 만든다.

    links: 사라지면 안 되는 서식(하이퍼링크) 번호. 번역기가 빠뜨리면 비슷한 위치에 되살린다.
    """
    text = clean_text(translated_text)
    styles = {t[2] for t in source if t[0] == "c"} | {0}
    objects = [t[1] for t in source if t[0] == "x"]
    if len(styles) == 1 and not objects:
        return [("c", ch, 0) for ch in text]

    if translated_markup:
        tokens = [
            (k, v, s if s in styles else 0) if k == "c" else (k, v, s)
            for k, v, s in parse(clean_text(translated_markup))
            if k == "c" or v in objects
        ]
        tokens = _restore_links(source, tokens, links)
        dropped: set = set()
        if to_plain(tokens, object_text).strip() != text.strip():
            tokens, dropped = _transfer(tokens, text, object_text)
    else:
        tokens = _restore_links(source, _guess(source, text, object_text), links)
        dropped = set()
    return _restore_missing(source, tokens, [o for o in objects if o not in dropped])


def snap(tokens: Sequence[Token], index: int) -> int:
    """단어 중간을 끊지 않도록 가장 가까운 공백 자리로 옮긴다."""
    index = max(0, min(index, len(tokens)))
    for distance in range(0, 9):
        for candidate in (index + distance, index - distance):
            if candidate in (0, len(tokens)):
                return candidate
            if 0 < candidate < len(tokens) and str(tokens[candidate][1]).isspace():
                return candidate
    return index


def _strip(tokens: List[Token]) -> List[Token]:
    start, end = 0, len(tokens)
    while start < end and tokens[start][0] == "c" and str(tokens[start][1]).isspace():
        start += 1
    while end > start and tokens[end - 1][0] == "c" and str(tokens[end - 1][1]).isspace():
        end -= 1
    return tokens[start:end]


def _restore_missing(source: Sequence[Token], tokens: List[Token], objects: List[int]) -> List[Token]:
    """번역기가 빠뜨린 개체(각주 번호, 그림 등)를 원문과 비슷한 위치에 되살린다."""
    present = {v for k, v, _ in tokens if k == "x"}
    result = list(tokens)
    for number in objects:
        if number in present:
            continue
        at = next(i for i, t in enumerate(source) if t[0] == "x" and t[1] == number)
        index = snap(result, round(at / max(1, len(source) - 1) * len(result)))
        result.insert(index, ("x", number, None))
    return result


def _restore_links(source: Sequence[Token], tokens: List[Token], links: Iterable[int]) -> List[Token]:
    result = list(tokens)
    for style in links:
        if not result or any(t[0] == "c" and t[2] == style for t in result):
            continue
        places = [i for i, t in enumerate(source) if t[0] == "c" and t[2] == style]
        if not places:
            continue
        scale = len(result) / len(source)
        begin = snap(result, round(places[0] * scale))
        end = snap(result, round((places[-1] + 1) * scale))
        if end <= begin:
            begin, end = 0, len(result)
        for i in range(begin, end):
            if result[i][0] == "c" and not result[i][2] and not (i == begin and str(result[i][1]).isspace()):
                result[i] = ("c", result[i][1], style)
    return result


def _transfer(tokens: Sequence[Token], text: str, object_text: Dict[int, str]) -> Tuple[List[Token], set]:
    """사용자가 고친 번역문에, 고치기 전 번역문의 서식을 글자 단위로 옮긴다."""
    chars: List[Tuple[str, int, Optional[int]]] = []  # (글자, 서식, 개체번호)
    anchors: List[Tuple[int, int]] = []               # 글자가 없는 개체: (위치, 번호)
    for kind, value, style in tokens:
        if kind == "c":
            chars.append((str(value), style or 0, None))
        elif object_text.get(value):
            chars.extend((ch, 0, value) for ch in object_text[value])
        else:
            anchors.append((len(chars), value))

    old = "".join(c[0] for c in chars)
    matcher = difflib.SequenceMatcher(None, old, text, autojunk=False)
    new_style: List[int] = [0] * len(text)
    new_object: List[Optional[int]] = [None] * len(text)
    position = [0] * (len(old) + 1)
    position[len(old)] = len(text)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        for i in range(i1, i2):
            position[i] = j1 + (i - i1 if op == "equal" else 0)
        for j in range(j1, j2):
            if op == "equal":
                new_style[j], new_object[j] = chars[i1 + j - j1][1], chars[i1 + j - j1][2]
            elif op == "replace":
                new_style[j] = chars[i1][1]
            elif i1 > 0:
                new_style[j] = chars[i1 - 1][1]

    out: List[Token] = []
    done: set = set()
    pending = sorted((position[at], number) for at, number in anchors)
    for j, ch in enumerate(text):
        while pending and pending[0][0] <= j:
            out.append(("x", pending.pop(0)[1], None))
        number = new_object[j]
        if number is None:
            out.append(("c", ch, new_style[j]))
        elif number not in done:
            done.add(number)
            out.append(("x", number, None))
    out.extend(("x", number, None) for _, number in pending)
    # 화면에 보이던 개체 글자(예: 쪽 번호)를 사용자가 지웠다면 되살리지 않는다.
    dropped = {n for k, n, _ in tokens if k == "x" and object_text.get(n) and n not in done}
    return out, dropped


def _guess(source: Sequence[Token], text: str, object_text: Dict[int, str]) -> List[Token]:
    """표식을 지원하지 않는 번역기의 결과에 서식을 추정해 입힌다.

    확실한 경우만 적용한다: 번역문에 그대로 남은 낱말(숫자·이름·주소)과
    "제목:" 꼴의 앞머리. 나머지는 문단의 기본 서식을 따른다.
    """
    out: List[Token] = [("c", ch, 0) for ch in text]
    cursor = 0
    for style, begin, chunk in _spans(source):
        needle = chunk.strip()
        found = text.find(needle, cursor) if len(needle) > 1 else -1
        if found < 0 and len(needle) > 1:
            found = text.find(needle)
        end = found + len(needle)
        if found < 0 and begin == 0 and needle.endswith((":", "：")):
            colon = re.search("[:：]", text)
            if colon:
                found, end = 0, colon.end()
        if found >= 0:
            out[found:end] = [("c", ch, style) for ch in text[found:end]]
            cursor = end

    cursor = 0
    for number in [t[1] for t in source if t[0] == "x"]:
        shown = object_text.get(number, "")
        if not shown:
            continue
        plain = [t[1] if t[0] == "c" else "\0" for t in out]
        match = re.compile(rf"(?<!\w){re.escape(shown)}(?!\d)").search("".join(plain), cursor)
        if match:
            out[match.start():match.end()] = [("x", number, None)]
            cursor = match.start() + 1
    return out


def _spans(tokens: Sequence[Token]) -> List[Tuple[int, int, str]]:
    """기본 서식이 아닌 연속 구간 (서식번호, 시작 위치, 글자)."""
    spans: List[Tuple[int, int, str]] = []
    previous = 0
    for index, (kind, value, style) in enumerate(tokens):
        if kind != "c":
            continue
        if style and spans and previous == style:
            spans[-1] = (style, spans[-1][1], spans[-1][2] + str(value))
        elif style:
            spans.append((style, index, str(value)))
        previous = style or 0
    return spans
