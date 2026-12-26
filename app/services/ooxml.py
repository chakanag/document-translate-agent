"""OOXML(.docx/.xlsx) 파일에서 글자만 읽고 글자만 바꿔 쓰는 공통 도구.

파일을 라이브러리로 다시 저장하면 도형·차트·캐시된 계산값처럼 라이브러리가 모르는
내용이 사라진다. 그래서 ZIP 안의 XML을 직접 고치고, 손대지 않은 항목은 바이트 그대로 옮긴다.
"""
import copy
import posixpath
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from lxml import etree

from app.services.inline_markup import (
    Token, clean_text, has_letters, resolve, snap, to_markup, to_plain,
)

XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def local(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def sibling_tag(el, name: str) -> str:
    """el과 같은 네임스페이스의 태그 이름 (Transitional·Strict 형식 모두 대응)."""
    namespace = etree.QName(el).namespace
    return f"{{{namespace}}}{name}" if namespace else name


def attr(el, name: str) -> Optional[str]:
    for key, value in el.attrib.items():
        if key == name or key.endswith("}" + name):
            return value
    return None


def child(el, name: str):
    return next((c for c in el if local(c) == name), None)


def descendants(el, *names: str) -> Iterator:
    return (d for d in el.iter() if local(d) in names)


# ── ZIP 패키지 ─────────────────────────────────────────────────────────

class Package:
    def __init__(self, path: Path) -> None:
        with zipfile.ZipFile(path) as archive:
            self._entries = [(info, archive.read(info)) for info in archive.infolist()]
        self._data = {info.filename: data for info, data in self._entries}
        self._trees: Dict[str, object] = {}
        self._dirty: set = set()
        self._types = self._read_types()

    def _read_types(self) -> Dict[str, str]:
        root = self.tree("[Content_Types].xml")
        defaults = {attr(e, "Extension").lower(): attr(e, "ContentType") for e in descendants(root, "Default")}
        types = {
            name: defaults.get(name.rsplit(".", 1)[-1].lower(), "")
            for name in self._data
        }
        names = {name.lower(): name for name in self._data}
        for e in descendants(root, "Override"):
            name = names.get(attr(e, "PartName").lstrip("/").lower())
            if name:
                types[name] = attr(e, "ContentType")
        return types

    def tree(self, name: str):
        if name not in self._trees:
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            self._trees[name] = etree.fromstring(self._data[name], parser)
        return self._trees[name]

    def parts(self, *suffixes: str) -> List[str]:
        """콘텐츠 형식이 주어진 접미사로 끝나는 파트 목록 (접미사 순서 → 파일 순서)."""
        return [n for s in suffixes for n, t in self._types.items() if t.endswith(s)]

    def relations(self, part: str) -> Dict[str, Tuple[str, str]]:
        """{관계 id: (관계 종류, 대상 파트)}"""
        folder, base = posixpath.split(part)
        rels = posixpath.join(folder, "_rels", base + ".rels")
        if rels not in self._data:
            return {}
        result = {}
        for e in descendants(self.tree(rels), "Relationship"):
            if attr(e, "TargetMode") == "External":
                continue
            target = attr(e, "Target")
            full = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
            result[attr(e, "Id")] = (attr(e, "Type").rsplit("/", 1)[-1], full)
        return result

    def touch(self, name: str) -> None:
        self._dirty.add(name)

    def save(self, out_path: Path) -> None:
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for info, data in self._entries:
                if info.filename in self._dirty:
                    data = etree.tostring(
                        self._trees[info.filename], xml_declaration=True, encoding="UTF-8", standalone=True,
                    )
                archive.writestr(info, data, compress_type=info.compress_type)


# ── 문단 모델 ──────────────────────────────────────────────────────────

TEXT, OBJECT, SILENT, SEPARATOR = "text", "object", "silent", "separator"


@dataclass
class Item:
    """문단을 이루는 조각.

    TEXT: 글자 / OBJECT: 번역하지 않지만 문장 안에 자리가 있는 것(각주, 그림, 필드)
    SILENT: 책갈피처럼 보이지 않는 것 / SEPARATOR: 탭·쪽 나누기 (앞뒤를 따로 번역)
    """
    kind: str
    text: str = ""                      # OBJECT는 화면에 보이는 글자(예: 쪽 번호)
    props: object = None                # 글자 서식 요소 (rPr)
    path: tuple = ()                    # 감싸고 있는 요소(하이퍼링크 등)
    node: object = None
    in_run: bool = False                # node가 run 안에 있던 요소인지
    parts: List["Item"] = field(default_factory=list)   # 여러 조각을 묶은 OBJECT(필드)


@dataclass
class Style:
    path: tuple
    props: object


class Segment:
    """한 번에 번역하는 단위. 앞뒤 공백과 개체는 떼어 두고 가운데만 번역한다."""

    def __init__(self, items: Sequence[Item], paragraph: "RichText") -> None:
        self.items = list(items)
        self.lead: List[Item] = []
        self.trail: List[Item] = []
        self.styles: List[Style] = []
        self.objects: Dict[int, Item] = {}
        self.silent: List[Tuple[int, Item]] = []
        self.tokens: List[Token] = []
        self.links: set = set()

        inked = [i for i, item in enumerate(items) if item.kind == TEXT and item.text.strip()]
        if not inked:
            self.lead = list(items)
            return
        core = list(items[inked[0]:inked[-1] + 1])
        self.lead, self.trail = list(items[:inked[0]]), list(items[inked[-1] + 1:])

        first = core[0]
        margin = len(first.text) - len(first.text.lstrip())
        if margin:
            self.lead.append(_with_text(first, first.text[:margin]))
            core[0] = first = _with_text(first, first.text[margin:])
        last = core[-1]
        keep = len(last.text.rstrip())
        if keep < len(last.text):
            self.trail.insert(0, _with_text(last, last.text[keep:]))
            core[-1] = _with_text(last, last.text[:keep])
        self._read(core, paragraph)

    def _read(self, core: List[Item], paragraph: "RichText") -> None:
        keys: List[tuple] = []
        weight: Dict[int, int] = {}
        raw: List[Token] = []
        previous: Optional[int] = None
        for item in core:
            if item.kind == TEXT:
                key = (tuple(id(c) for c in item.path), paragraph.props_key(item.props))
                blank = not item.text.strip()
                if (
                    blank and previous is not None and key != keys[previous]
                    and self.styles[previous].path == item.path
                    and not paragraph.shows_on_blank(item.props)
                    and not paragraph.shows_on_blank(self.styles[previous].props)
                ):
                    number = previous        # 눈에 안 보이는 서식 차이로 구간을 쪼개지 않는다
                elif key in keys:
                    number = keys.index(key)
                else:
                    number = len(keys)
                    keys.append(key)
                    self.styles.append(Style(item.path, item.props))
                previous = number
                weight[number] = weight.get(number, 0) + len(item.text)
                raw.extend(("c", ch, number) for ch in item.text)
            elif item.kind == OBJECT:
                number = len(self.objects) + 1
                self.objects[number] = item
                raw.append(("x", number, None))
            else:
                self.silent.append((len(raw), item))

        # 가장 긴 서식을 기본 서식(0번)으로 삼아 표식 수를 줄인다.
        base = max(weight, key=lambda n: (weight[n], -n))
        order = [base] + [n for n in range(len(self.styles)) if n != base]
        rank = {n: i for i, n in enumerate(order)}
        self.styles = [self.styles[n] for n in order]
        self.tokens = [(k, v, rank[s] if k == "c" else None) for k, v, s in raw]
        self.links = {
            i for i, style in enumerate(self.styles)
            if i and (style.path or paragraph.is_link(style.props))
        }

    @property
    def object_text(self) -> Dict[int, str]:
        return {n: item.text for n, item in self.objects.items() if item.text}

    @property
    def text(self) -> str:
        return to_plain(self.tokens, self.object_text)

    @property
    def translatable(self) -> bool:
        return has_letters("".join(str(v) for k, v, _ in self.tokens if k == "c"))

    @property
    def metadata(self) -> dict:
        """번역 블록에 함께 저장할 정보. 서식이 섞인 문단만 표식을 담는다."""
        if not self.translatable:
            return {"translatable": False}
        if len(self.styles) < 2 and not self.objects:
            return {}
        return {
            "markup": to_markup(self.tokens),
            "objectText": {str(n): t for n, t in self.object_text.items()},
        }

    def translated(self, text: str, markup: Optional[str]) -> List[Item]:
        tokens = resolve(self.tokens, text, markup, self.object_text, sorted(self.links))
        inserts: List[Tuple[int, Item]] = []
        floor = 0
        for at, item in self.silent:
            place = snap(tokens, round(at / len(self.tokens) * len(tokens)))
            floor = max(floor, place)
            inserts.append((floor, item))

        out: List[Item] = []
        for index, (kind, value, style) in enumerate(tokens):
            while inserts and inserts[0][0] <= index:
                out.append(inserts.pop(0)[1])
            if kind == "x":
                out.append(self.objects[value])
                continue
            look = self.styles[style or 0]
            if out and out[-1].kind == TEXT and out[-1].props is look.props and out[-1].path is look.path:
                out[-1].text += str(value)
            else:
                out.append(Item(TEXT, str(value), look.props, look.path))
        out.extend(item for _, item in inserts)
        return self.lead + out + self.trail


def _with_text(item: Item, text: str) -> Item:
    return Item(TEXT, text, item.props, item.path)


class RichText:
    """서식 있는 글자 묶음 하나(문단 또는 셀 문자열). 형식별 하위 클래스가 읽고 쓴다."""

    ignored_props: frozenset = frozenset()       # 모양에 영향이 없는 서식
    ignored_attrs: frozenset = frozenset()
    blank_marks: frozenset = frozenset()         # 공백에도 보이는 서식(밑줄 등)

    def __init__(self, element) -> None:
        self.element = element
        self.items = self.read()
        self.segments: List[Segment] = []
        self.separators: List[Item] = []
        group: List[Item] = []
        for item in self.items:
            if item.kind == SEPARATOR:
                self.segments.append(Segment(group, self))
                self.separators.append(item)
                group = []
            else:
                group.append(item)
        self.segments.append(Segment(group, self))

    def read(self) -> List[Item]:
        raise NotImplementedError

    def write(self, items: List[Item]) -> None:
        raise NotImplementedError

    def translate(self, changes: Dict[int, Tuple[str, Optional[str]]]) -> bool:
        """{조각 번호: (번역문, 표식 있는 번역문)}을 적용한다. 바뀐 것이 없으면 원본을 건드리지 않는다."""
        changes = {
            i: c for i, c in changes.items()
            if i < len(self.segments) and self.segments[i].tokens
            and clean_text(c[0]).strip() != self.segments[i].text
        }
        if not changes:
            return False
        items: List[Item] = []
        for index, segment in enumerate(self.segments):
            if index:
                items.append(self.separators[index - 1])
            items.extend(segment.translated(*changes[index]) if index in changes else segment.items)
        self.write(items)
        return True

    def props_key(self, props) -> bytes:
        if props is None:
            return b""
        clone = copy.deepcopy(props)
        for el in list(clone.iter()):
            if local(el) in self.ignored_props and el.getparent() is not None:
                el.getparent().remove(el)
        for el in clone.iter():
            for key in [k for k in el.attrib if etree.QName(k).localname in self.ignored_attrs]:
                del el.attrib[key]
        if not len(clone) and not clone.attrib:
            return b""
        clone.tail = None
        return etree.tostring(clone, method="c14n")

    def shows_on_blank(self, props) -> bool:
        return props is not None and any(local(c) in self.blank_marks for c in props)

    def is_link(self, props) -> bool:
        return False


# ── Word 문단 (w:p) ────────────────────────────────────────────────────

class _Wrapper:
    """하이퍼링크·콘텐츠 컨트롤·변경 추적 삽입처럼 run을 감싸는 요소."""

    def __init__(self, element) -> None:
        self.element = element
        self.uses = 0

    def open(self, parent, writer: "WordParagraph"):
        shell = etree.SubElement(parent, self.element.tag, dict(self.element.attrib))
        for c in self.element:
            if local(c).endswith("Pr"):
                clone = copy.deepcopy(c)
                if self.uses:
                    for duplicate in list(descendants(clone, "id")):
                        duplicate.getparent().remove(duplicate)
                shell.append(clone)
        self.uses += 1
        if local(self.element) == "sdt":
            return etree.SubElement(shell, sibling_tag(shell, "sdtContent"))
        return shell

    def close(self, parent, writer: "WordParagraph") -> None:
        pass


class _FieldWrapper(_Wrapper):
    """필드 코드로 만든 하이퍼링크: 시작·끝 표시 사이의 글자만 번역한다."""

    def __init__(self, prefix: List[Item], suffix: List[Item]) -> None:
        self.prefix, self.suffix = prefix, suffix

    def open(self, parent, writer: "WordParagraph"):
        for item in self.prefix:
            writer.place(parent, item)
        return parent

    def close(self, parent, writer: "WordParagraph") -> None:
        for item in self.suffix:
            writer.place(parent, item)


_WORD_WRAPPERS = {"hyperlink", "ins", "moveTo", "smartTag", "sdt", "customXml", "dir", "bdo"}
_WORD_VISIBLE = {"fldSimple", "oMath", "oMathPara", "subDoc"}


class WordParagraph(RichText):
    ignored_props = frozenset({"lang", "noProof", "rPrChange", "webHidden"})
    ignored_attrs = frozenset({"hint"})
    blank_marks = frozenset({"u", "highlight", "shd", "strike", "dstrike", "bdr", "em"})

    def read(self) -> List[Item]:
        items: List[Item] = []
        self._walk(self.element, (), items)
        return self._fold_fields(items)

    def _walk(self, parent, path: tuple, items: List[Item]) -> None:
        for el in parent:
            name = local(el)
            if name == "r":
                self._read_run(el, path, items)
            elif name in _WORD_WRAPPERS:
                inner = child(el, "sdtContent") if name == "sdt" else el
                if inner is not None:
                    self._walk(inner, path + (_Wrapper(el),), items)
            elif name in _WORD_VISIBLE:
                shown = "".join(t.text or "" for t in descendants(el, "t"))
                items.append(Item(OBJECT, shown, None, path, el))
            elif name and not name.endswith("Pr") and name != "proofErr":
                items.append(Item(SILENT, "", None, path, el))

    def _read_run(self, run, path: tuple, items: List[Item]) -> None:
        props = child(run, "rPr")
        for el in run:
            name = local(el)
            if name == "t":
                items.append(Item(TEXT, el.text or "", props, path))
            elif name == "cr" or (name == "br" and attr(el, "type") in (None, "textWrapping")):
                items.append(Item(TEXT, "\n", props, path))
            elif name == "noBreakHyphen":
                items.append(Item(TEXT, "\u2011", props, path))
            elif name == "ruby":
                # 후리가나는 번역문에 의미가 없으므로 본문 글자만 남긴다.
                base = child(el, "rubyBase")
                text = "".join(t.text or "" for t in descendants(base, "t")) if base is not None else ""
                items.append(Item(TEXT, text, props, path))
            elif name in ("tab", "ptab", "br"):
                items.append(Item(SEPARATOR, "", props, path, el, True))
            elif name in ("fldChar", "instrText"):
                items.append(Item(SILENT, "", props, path, el, True))
            elif name and name not in ("rPr", "softHyphen", "lastRenderedPageBreak"):
                items.append(Item(OBJECT, "", props, path, el, True))

    def _fold_fields(self, items: List[Item]) -> List[Item]:
        out: List[Item] = []
        index = 0
        while index < len(items):
            item = items[index]
            if _field_mark(item) != "begin":
                out.append(item)
                index += 1
                continue
            depth, split, end = 0, None, None
            for j in range(index, len(items)):
                mark = _field_mark(items[j])
                depth += (mark == "begin") - (mark == "end")
                if mark == "separate" and depth == 1 and split is None:
                    split = j
                if mark == "end" and depth == 0:
                    end = j
                    break
            if end is None or items[end].path != item.path:
                out.append(item)            # 여러 문단에 걸친 필드(목차 등)는 표시만 제자리에 둔다
                index += 1
                continue
            code = "".join(
                i.node.text or "" for i in items[index:split if split is not None else end]
                if i.node is not None and local(i.node) == "instrText"
            )
            result = items[split + 1:end] if split is not None else []
            if code.strip().upper().startswith("HYPERLINK") and result:
                wrapper = _FieldWrapper(items[index:split + 1], [items[end]])
                cut = len(item.path)
                for inner in result:
                    inner.path = inner.path[:cut] + (wrapper,) + inner.path[cut:]
                out.extend(self._fold_fields(result))
            else:
                shown = "".join(i.text for i in result if i.kind in (TEXT, OBJECT))
                out.append(Item(OBJECT, shown, parts=items[index:end + 1], path=item.path))
            index = end + 1
        return out

    def write(self, items: List[Item]) -> None:
        for el in [c for c in self.element if local(c) != "pPr"]:
            self.element.remove(el)
        self._placed: set = set()
        flat = [part for item in items for part in _flatten(item)]
        opened: List[Tuple[_Wrapper, object]] = []      # (감싼 요소, 그 안의 부모)
        for item in flat:
            keep = 0
            while keep < len(opened) and keep < len(item.path) and opened[keep][0] is item.path[keep]:
                keep += 1
            self._close(opened, keep)
            for wrapper in item.path[keep:]:
                parent = opened[-1][1] if opened else self.element
                opened.append((wrapper, wrapper.open(parent, self)))
            self.place(opened[-1][1] if opened else self.element, item)
        self._close(opened, 0)

    def _close(self, opened: list, keep: int) -> None:
        while len(opened) > keep:
            wrapper, _ = opened.pop()
            wrapper.close(opened[-1][1] if opened else self.element, self)

    def place(self, parent, item: Item) -> None:
        node = item.node
        if node is not None:
            if id(node) in self._placed:
                node = copy.deepcopy(node)
            self._placed.add(id(node))
            node.tail = None
            if not item.in_run:
                parent.append(node)
                return
        elif not item.text:
            return
        run = etree.SubElement(parent, sibling_tag(self.element, "r"))
        if item.props is not None:
            run.append(copy.deepcopy(item.props))
        if node is not None:
            run.append(node)
            return
        buffer = ""
        for ch in item.text + "\0":
            if ch not in "\n\t\u2011\0":
                buffer += ch
                continue
            if buffer:
                text = etree.SubElement(run, sibling_tag(run, "t"))
                text.text = buffer
                if buffer != buffer.strip():
                    text.set(XML_SPACE, "preserve")
                buffer = ""
            if ch != "\0":
                etree.SubElement(run, sibling_tag(run, {"\n": "br", "\t": "tab"}.get(ch, "noBreakHyphen")))


def _field_mark(item: Item) -> Optional[str]:
    if item.node is not None and local(item.node) == "fldChar":
        return attr(item.node, "fldCharType")
    return None


def _flatten(item: Item) -> List[Item]:
    return [p for part in item.parts for p in _flatten(part)] if item.parts else [item]


# ── 도형·차트 문단 (a:p) ───────────────────────────────────────────────

class DrawingParagraph(RichText):
    ignored_attrs = frozenset({"lang", "altLang", "dirty", "err", "smtClean", "noProof", "smtId", "bmk"})

    def read(self) -> List[Item]:
        items: List[Item] = []
        for el in self.element:
            name = local(el)
            if name == "r":
                text = child(el, "t")
                items.append(Item(TEXT, (text.text or "") if text is not None else "", child(el, "rPr")))
            elif name == "br":
                items.append(Item(TEXT, "\n", child(el, "rPr")))
            elif name == "fld":
                text = child(el, "t")
                items.append(Item(OBJECT, (text.text or "") if text is not None else "", node=el))
            elif name and name not in ("pPr", "endParaRPr"):
                items.append(Item(OBJECT, node=el))
        return items

    def write(self, items: List[Item]) -> None:
        ending = child(self.element, "endParaRPr")
        for el in [c for c in self.element if local(c) not in ("pPr", "endParaRPr")]:
            self.element.remove(el)

        def add(node) -> None:
            node.tail = None
            ending.addprevious(node) if ending is not None else self.element.append(node)

        for item in items:
            if item.node is not None:
                add(item.node)
                continue
            for index, line in enumerate(item.text.split("\n")):
                for name, wanted in (("br", index > 0), ("r", bool(line))):
                    if not wanted:
                        continue
                    node = etree.Element(sibling_tag(self.element, name))
                    if item.props is not None:
                        node.append(copy.deepcopy(item.props))
                    if name == "r":
                        etree.SubElement(node, sibling_tag(node, "t")).text = line
                    add(node)

    def shows_on_blank(self, props) -> bool:
        return props is not None and attr(props, "u") not in (None, "none")

    def is_link(self, props) -> bool:
        return props is not None and child(props, "hlinkClick") is not None


# ── 엑셀 문자열 (si / is / 메모 text) ──────────────────────────────────

class SheetString(RichText):
    blank_marks = frozenset({"u", "strike"})

    def read(self) -> List[Item]:
        items: List[Item] = []
        for el in self.element:
            # rPh(후리가나)는 읽지 않는다.
            if local(el) == "t":
                items.append(Item(TEXT, el.text or ""))
            elif local(el) == "r":
                text = child(el, "t")
                items.append(Item(TEXT, (text.text or "") if text is not None else "", child(el, "rPr")))
        return items

    def write(self, items: List[Item]) -> None:
        for el in list(self.element):
            self.element.remove(el)
        items = [i for i in items if i.text]
        if not items:
            etree.SubElement(self.element, sibling_tag(self.element, "t")).text = ""
            return
        plain = all(i.props is None for i in items)
        if plain:
            items = [Item(TEXT, "".join(i.text for i in items))]
        for item in items:
            parent = self.element
            if not plain:
                parent = etree.SubElement(self.element, sibling_tag(self.element, "r"))
                if item.props is not None:
                    parent.append(copy.deepcopy(item.props))
            node = etree.SubElement(parent, sibling_tag(parent, "t"))
            node.text = item.text
            if item.text != item.text.strip():
                node.set(XML_SPACE, "preserve")

    def full_text(self) -> str:
        return "".join(i.text for i in self.read())


class PlainText(RichText):
    """서식 없는 글자 요소 하나 (차트 항목 이름, 대화형 메모)."""

    def read(self) -> List[Item]:
        return [Item(TEXT, self.element.text or "")]

    def write(self, items: List[Item]) -> None:
        self.element.text = "".join(i.text for i in items)


def paragraphs(root) -> Iterator[RichText]:
    """XML 파트 안의 모든 Word·도형 문단을 문서 순서대로 돌려준다 (글상자·중첩 표 포함)."""
    for el in [e for e in root.iter() if local(e) == "p"]:
        namespace = etree.QName(el).namespace or ""
        if "wordprocessingml" in namespace:
            yield WordParagraph(el)
        elif "drawingml" in namespace:
            yield DrawingParagraph(el)


def inside(el, *names: str) -> bool:
    return any(local(a) in names for a in el.iterancestors())
