"""DOCX·XLSX 추출과 원위치 교체.

추출과 내보내기가 같은 순서로 같은 요소를 훑기 때문에 block.id가 양쪽에서 일치한다.
"""
import re
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from lxml import etree

from app.models import DocumentBlock
from app.services.inline_markup import clean_text, has_letters
from app.services.ooxml import (
    Package, PlainText, RichText, SheetString, attr, child, descendants, inside, local, paragraphs, sibling_tag,
)

# 블록이 이 방식으로 만들어졌다는 표시. 없으면 이전 버전에서 추출한 작업이다.
ENGINE = "ooxml"

Changes = Dict[str, Tuple[str, Optional[str]]]      # {block.id: (번역문, 표식 있는 번역문)}


def _changes(blocks: Iterable[DocumentBlock]) -> Changes:
    # translatedText가 None이면 번역 전이므로 원문을 유지하고, ""이면 사용자가 지운 것으로 본다.
    return {
        b.id: (b.translatedText, b.metadata.get("translatedMarkup"))
        for b in blocks if b.translatedText is not None
    }


class _Mirror:
    """같은 글자의 사본(구버전용 글상자, 도식 캐시)에 이미 정한 번역을 똑같이 적용한다."""

    def __init__(self) -> None:
        self._known: Dict[Tuple[str, Optional[str]], Tuple[str, Optional[str]]] = {}

    def learn(self, text: RichText, changes: Dict[int, Tuple[str, Optional[str]]]) -> None:
        for index, change in changes.items():
            segment = text.segments[index]
            self._known.setdefault((segment.text, None), (change[0], None))
            self._known.setdefault((segment.text, segment.metadata.get("markup")), change)

    def find(self, text: RichText) -> Dict[int, Tuple[str, Optional[str]]]:
        found = {}
        for index, segment in enumerate(text.segments):
            if segment.tokens:
                change = self._known.get((segment.text, segment.metadata.get("markup"))) \
                    or self._known.get((segment.text, None))
                if change:
                    found[index] = change
        return found


# ── 공통: 문단이 들어 있는 파트 ────────────────────────────────────────

def _part_texts(package: Package, part: str) -> Iterator[Tuple[str, RichText, bool]]:
    """(id 앞부분, 글자 묶음, 사본 여부)"""
    root = package.tree(part)
    for index, text in enumerate(paragraphs(root)):
        yield f"{part}#p{index}", text, inside(text.element, "Fallback")


def _extract_texts(
    texts: Iterable[Tuple[str, RichText, bool]], blocks: List[DocumentBlock], kind: str, sheet: Optional[str] = None,
) -> None:
    for key, text, is_copy in texts:
        if is_copy:
            continue
        in_table = inside(text.element, "tc")
        for index, segment in enumerate(text.segments):
            if not segment.tokens:
                continue
            blocks.append(DocumentBlock(
                id=f"{key}-s{index}",
                type="docx_table_cell" if in_table else kind,
                sourceText=segment.text,
                sheetName=sheet,
                order=len(blocks),
                metadata={"engine": ENGINE, "part": key.split("#")[0], **segment.metadata},
            ))


def _apply_texts(
    texts: Iterable[Tuple[str, RichText, bool]], changes: Changes, mirror: _Mirror,
) -> bool:
    touched = False
    copies = []
    for key, text, is_copy in texts:
        if is_copy:
            copies.append(text)
            continue
        own = {
            i: changes[f"{key}-s{i}"] for i in range(len(text.segments))
            if f"{key}-s{i}" in changes and text.segments[i].tokens
        }
        mirror.learn(text, own)
        touched |= text.translate(own)
    for text in copies:
        touched |= text.translate(mirror.find(text))
    return touched


def _chart_labels(package: Package, part: str) -> Iterator[Tuple[str, RichText, bool]]:
    """차트가 저장해 둔 항목·계열 이름."""
    values = [v for cache in descendants(package.tree(part), "strCache") for v in descendants(cache, "v")]
    for index, el in enumerate(values):
        yield f"{part}#v{index}", PlainText(el), False


# ── DOCX ───────────────────────────────────────────────────────────────

_DOCX_PARTS = (
    "document.main+xml", "header+xml", "footer+xml", "footnotes+xml", "endnotes+xml",
    "wordprocessingml.comments+xml", "drawingml.chart+xml", "diagramData+xml",
)
_DIAGRAM_COPY = "diagramDrawing+xml"


def _docx_texts(package: Package, part: str) -> Iterator[Tuple[str, RichText, bool]]:
    yield from _part_texts(package, part)
    if part in package.parts("drawingml.chart+xml"):
        yield from _chart_labels(package, part)


def extract_docx(path: Path) -> List[DocumentBlock]:
    package = Package(path)
    blocks: List[DocumentBlock] = []
    for part in package.parts(*_DOCX_PARTS):
        _extract_texts(_docx_texts(package, part), blocks, "docx_paragraph")
    return blocks


def export_docx(path: Path, blocks: List[DocumentBlock], out_path: Path) -> None:
    if not _is_current(blocks):
        blocks = _adopt_legacy(extract_docx(path), blocks)
    package = Package(path)
    changes, mirror = _changes(blocks), _Mirror()
    for part in package.parts(*_DOCX_PARTS):
        if _apply_texts(_docx_texts(package, part), changes, mirror):
            package.touch(part)
    _translate_diagram_copies(package, mirror)
    package.save(out_path)


def _translate_diagram_copies(package: Package, mirror: _Mirror) -> None:
    for part in package.parts(_DIAGRAM_COPY):
        if _apply_texts(((k, t, True) for k, t, _ in _part_texts(package, part)), {}, mirror):
            package.touch(part)


def _is_current(blocks: List[DocumentBlock]) -> bool:
    return any(b.metadata.get("engine") == ENGINE for b in blocks)


def _adopt_legacy(fresh: List[DocumentBlock], old: List[DocumentBlock]) -> List[DocumentBlock]:
    """이전 버전에서 번역해 둔 작업: 원문이 같은 문단에 저장된 번역문을 옮겨 준다."""
    known: Dict[str, str] = {}
    for block in old:
        if block.translatedText is None:
            continue
        source, target = block.sourceText, block.translatedText
        known.setdefault(source.strip(), target)
        for divider in ("\n", "\t"):
            left, right = source.split(divider), target.split(divider)
            if len(left) > 1 and len(left) == len(right):
                for a, b in zip(left, right):
                    known.setdefault(a.strip(), b.strip())
    for block in fresh:
        block.translatedText = known.get(block.sourceText)
    return fresh


# ── XLSX ───────────────────────────────────────────────────────────────

_CELL = re.compile(r"([A-Z]+)(\d+)")
_HEADER_CODE = re.compile(r'(&(?:"[^"]*"|\d+|K(?:[0-9A-Fa-f]{6}|\d\d[+-]\d{3})|[^"\dK]))')
_LITERAL = re.compile(r'"((?:[^"]|"")*)"')
# 문자열 인수가 셀 내용이 아니라 형식·주소를 뜻하는 함수. 이런 수식의 문자열은 바꾸지 않는다.
_LITERAL_UNSAFE = re.compile(
    r"\b(?:INDIRECT|TEXT|DATEDIF|CELL|INFO|CONVERT|HYPERLINK|GETPIVOTDATA|CUBE\w+|RTD|FILTERXML|WEBSERVICE|NUMBERVALUE)\s*\(",
    re.IGNORECASE,
)


def _column_number(letters: str) -> int:
    number = 0
    for ch in letters:
        number = number * 26 + ord(ch) - 64
    return number


def _column_letters(number: int) -> str:
    letters = ""
    while number:
        number, rest = divmod(number - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


class _Workbook:
    def __init__(self, path: Path) -> None:
        self.package = Package(path)
        self.part = self.package.parts("sheet.main+xml")[0]
        relations = self.package.relations(self.part)
        self.sheets: List[Tuple[str, str]] = []         # (시트 이름, 파트)
        for el in descendants(self.package.tree(self.part), "sheet"):
            kind, part = relations.get(attr(el, "id"), ("", ""))
            if kind == "worksheet":
                self.sheets.append((attr(el, "name"), part))
        shared = [p for k, p in relations.values() if k == "sharedStrings"]
        self.shared_part = shared[0] if shared else None
        self.strings: List[SheetString] = []
        if self.shared_part:
            root = self.package.tree(self.shared_part)
            self.strings = [SheetString(e) for e in root if local(e) == "si"]

    def cells(self, part: str) -> Iterator[Tuple[str, object]]:
        row_number = 0
        for row in descendants(self.package.tree(part), "row"):
            row_number = int(attr(row, "r") or row_number + 1)
            column = 0
            for cell in row:
                if local(cell) != "c":
                    continue
                match = _CELL.fullmatch(attr(cell, "r") or "")
                column = _column_number(match.group(1)) if match else column + 1
                yield f"{_column_letters(column)}{row_number}", cell

    def string_of(self, cell) -> Optional[SheetString]:
        """셀이 글자 셀이면 그 문자열. 숫자·날짜·수식 셀이면 None."""
        if child(cell, "f") is not None:
            return None
        if attr(cell, "t") == "inlineStr":
            holder = child(cell, "is")
            return SheetString(holder) if holder is not None else None
        value = child(cell, "v")
        if attr(cell, "t") != "s" or value is None:
            return None
        return self.strings[int(value.text)]

    def header_texts(self, part: str) -> Iterator[Tuple[str, List[str], object]]:
        """머리글·바닥글을 서식 코드(&C, &P 등)와 글자로 나눈다. 홀수 번째가 코드."""
        for holder in descendants(self.package.tree(part), "headerFooter"):
            for el in holder:
                if local(el) and el.text:
                    yield f"{part}#{local(el)}", _HEADER_CODE.split(el.text), el

    def other_texts(self) -> Iterator[Tuple[str, List[Tuple[str, RichText, bool]]]]:
        """셀 밖의 글자: 도형, 차트 제목, 메모."""
        package = self.package
        for part in package.parts("drawing+xml", "drawingml.chart+xml", "diagramData+xml"):
            yield part, list(_part_texts(package, part))
        for part in package.parts("spreadsheetml.comments+xml"):
            root = package.tree(part)
            authors = [e.text or "" for e in descendants(root, "author")]
            yield part, [
                (f"{part}#c{i}", SheetString(child(e, "text")), False)
                for i, e in enumerate(descendants(root, "comment"))
                # 대화형 메모의 안내용 사본은 원본(threadedComments) 쪽에서 번역한다.
                if child(e, "text") is not None and not authors[int(attr(e, "authorId") or 0)].startswith("tc=")
            ]
        for part in package.parts("threadedcomments+xml"):
            yield part, [
                (f"{part}#c{i}", PlainText(e), False)
                for i, e in enumerate(descendants(package.tree(part), "text"))
            ]


def _display_values(path: Path) -> Dict[str, Dict[str, str]]:
    """숫자·날짜 셀을 미리보기에 보여 줄 글자. 읽지 못하면 파일에 적힌 값을 그대로 쓴다."""
    try:
        import openpyxl  # type: ignore

        workbook = openpyxl.load_workbook(path, data_only=True)
        return {
            ws.title: {c.coordinate: str(c.value) for row in ws.iter_rows() for c in row if c.value is not None}
            for ws in workbook.worksheets
        }
    except Exception:
        return {}


def extract_xlsx(path: Path) -> List[DocumentBlock]:
    book = _Workbook(path)
    shown = _display_values(path)
    blocks: List[DocumentBlock] = []

    for name, part in book.sheets:
        for coordinate, cell in book.cells(part):
            text = book.string_of(cell)
            if text is not None:
                segment = text.segments[0]
                source, extra = segment.text, segment.metadata
            else:
                value = child(cell, "v")
                raw = value.text if value is not None else None
                source = shown.get(name, {}).get(coordinate, raw or "").strip()
                kind = "formula" if child(cell, "f") is not None else "value"
                extra = {"translatable": False, "cell": kind}
            if not source:
                continue
            column, row = _CELL.fullmatch(coordinate).groups()
            blocks.append(DocumentBlock(
                id=f"sheet-{name}-{coordinate}",
                type="xlsx_cell",
                sourceText=source,
                sheetName=name,
                order=len(blocks),
                metadata={
                    "engine": ENGINE, "sheet": name, "coordinate": coordinate,
                    "row": int(row), "col": _column_number(column), **extra,
                },
            ))
        for key, pieces, _ in book.header_texts(part):
            for index in range(0, len(pieces), 2):
                if has_letters(pieces[index]):
                    blocks.append(DocumentBlock(
                        id=f"{key}-s{index}", type="xlsx_text", sourceText=pieces[index].strip(),
                        sheetName=name, order=len(blocks), metadata={"engine": ENGINE, "part": part},
                    ))

    for _, texts in book.other_texts():
        _extract_texts(texts, blocks, "xlsx_text")
    return blocks


def export_xlsx(path: Path, blocks: List[DocumentBlock], out_path: Path) -> None:
    book = _Workbook(path)
    package = book.package
    changes = _changes(blocks)
    edited_values = {
        b.id: b.translatedText for b in blocks
        if b.metadata.get("cell") == "value" and b.translatedText not in (None, b.sourceText)
    }
    tables = _read_tables(book)
    _keep_headers_unique(book, tables, changes)
    names = _write_cells(book, changes, edited_values)

    mirror = _Mirror()
    for part, texts in book.other_texts():
        if _apply_texts(texts, changes, mirror):
            package.touch(part)
    _translate_diagram_copies(package, mirror)
    for _, part in book.sheets:
        _write_header_texts(book, part, changes)

    renamed = _rename_table_columns(book, tables)
    _update_references(book, names, renamed)
    package.save(out_path)


def _write_cells(book: _Workbook, changes: Changes, edited_values: Dict[str, str]) -> Dict[str, str]:
    """글자 셀을 번역문으로 바꾸고 {원문: 번역문} 사전을 돌려준다."""
    package = book.package
    names: Dict[str, Optional[str]] = {}
    users: Dict[int, List[Tuple[object, str, Optional[Tuple[str, Optional[str]]]]]] = {}

    for name, part in book.sheets:
        for coordinate, cell in book.cells(part):
            block_id = f"sheet-{name}-{coordinate}"
            text = book.string_of(cell)
            if text is None:
                if block_id in edited_values and child(cell, "f") is None:
                    _write_value(cell, edited_values[block_id])
                    package.touch(part)
                continue
            source = text.segments[0].text
            change = changes.get(block_id) if text.segments[0].tokens else None
            if change:
                target = clean_text(change[0]).strip()
                # 같은 원문이 셀마다 다르게 번역됐다면 수식 속 글자에 쓸 수 없다.
                names[source] = target if names.get(source, target) == target else None
            if attr(cell, "t") == "inlineStr":
                if change and text.translate({0: change}):
                    package.touch(part)
            else:
                users.setdefault(int(child(cell, "v").text), []).append((cell, part, change))

    # 여러 셀이 문자열 하나를 함께 쓴다. 번역이 갈리는 셀에는 새 문자열을 만들어 준다.
    for index, cells in users.items():
        variants: Dict[object, List[Tuple[object, str]]] = {}
        for cell, part, change in cells:
            variants.setdefault(change, []).append((cell, part))
        original = etree.tostring(book.strings[index].element, with_tail=False)
        for position, (change, group) in enumerate(variants.items()):
            target = book.strings[index]
            if position:
                element = etree.fromstring(original)
                package.tree(book.shared_part).append(element)
                target = SheetString(element)
                for cell, part in group:
                    child(cell, "v").text = str(len(book.strings))
                    package.touch(part)
                book.strings.append(target)
                package.touch(book.shared_part)
            if change and target.translate({0: change}):
                package.touch(book.shared_part)
    if book.shared_part:
        root = package.tree(book.shared_part)
        if root.get("uniqueCount"):
            root.set("uniqueCount", str(len(book.strings)))
    return {s: t for s, t in names.items() if t and t != s}


def _write_value(cell, text: str) -> None:
    """사용자가 미리보기에서 직접 고친 숫자 셀. 숫자로 읽히면 숫자로 저장한다."""
    text = clean_text(text).strip()
    value = child(cell, "v")
    plain = text.replace(",", "")
    if attr(cell, "t") in (None, "n") and value is not None and re.fullmatch(r"[+-]?\d+(\.\d+)?", plain):
        value.text = plain
        return
    for el in list(cell):
        cell.remove(el)
    cell.set("t", "inlineStr")
    holder = etree.SubElement(cell, sibling_tag(cell, "is"))
    etree.SubElement(holder, sibling_tag(cell, "t")).text = text


def _write_header_texts(book: _Workbook, part: str, changes: Changes) -> None:
    for key, pieces, el in book.header_texts(part):
        for index in range(0, len(pieces), 2):
            change = changes.get(f"{key}-s{index}")
            piece = pieces[index]
            if not change or change[0].strip() == piece.strip():
                continue
            start = len(piece) - len(piece.lstrip())
            text = clean_text(change[0]).strip().replace("&&", "&").replace("&", "&&")
            if not start and text[:1].isdigit() and index and pieces[index - 1][-1].isdigit():
                text = " " + text        # 글자 크기 코드(&14) 뒤에 숫자가 붙지 않게 한다
            pieces[index] = piece[:start] + text + piece[len(piece.rstrip()):]
        updated = "".join(pieces)
        if updated != el.text:
            el.text = updated
            book.package.touch(part)


# ── 표(ListObject)와 수식 ──────────────────────────────────────────────

class _Table:
    def __init__(self, part: str, root, sheet: str, sheet_part: str) -> None:
        self.part, self.root, self.sheet, self.sheet_part = part, root, sheet, sheet_part
        self.columns = list(descendants(root, "tableColumn"))
        first, row = _CELL.match(attr(root, "ref")).groups()
        left = _column_number(first)
        has_header = attr(root, "headerRowCount") != "0"
        self.headers = [f"{_column_letters(left + i)}{row}" for i in range(len(self.columns))] if has_header else []


def _read_tables(book: _Workbook) -> List[_Table]:
    return [
        _Table(target, book.package.tree(target), name, part)
        for name, part in book.sheets
        for kind, target in book.package.relations(part).values() if kind == "table"
    ]


def _keep_headers_unique(book: _Workbook, tables: List[_Table], changes: Changes) -> None:
    """표의 열 이름은 서로 달라야 한다. 번역이 겹치면 엑셀처럼 뒤에 번호를 붙인다."""
    for table in tables:
        used: set = set()
        for coordinate, column in zip(table.headers, table.columns):
            block_id = f"sheet-{table.sheet}-{coordinate}"
            text, markup = changes.get(block_id, (attr(column, "name"), None))
            base = clean_text(text).strip() or attr(column, "name")
            unique, number = base, 2
            while unique.casefold() in used:
                unique, number = f"{base}{number}", number + 1
            used.add(unique.casefold())
            if block_id in changes and unique != text:
                changes[block_id] = (unique, markup)


def _rename_table_columns(book: _Workbook, tables: List[_Table]) -> Dict[str, Dict[str, str]]:
    """표 정의의 열 이름을 머리글 셀과 맞춘다. 어긋나면 엑셀이 파일을 손상된 것으로 본다."""
    renamed: Dict[str, Dict[str, str]] = {}
    for table in tables:
        cells = dict(book.cells(table.sheet_part))
        for coordinate, column in zip(table.headers, table.columns):
            text = book.string_of(cells[coordinate]) if coordinate in cells else None
            if text is None:
                continue
            # string_of는 바꾼 뒤의 셀을 다시 읽으므로 번역된 글자가 나온다.
            name = text.full_text().replace("\n", "_x000a_")
            old = attr(column, "name")
            if name and name != old:
                column.set("name", name)
                renamed.setdefault(attr(table.root, "displayName"), {})[old] = name
                book.package.touch(table.part)
    return renamed


def _escape_column(name: str) -> str:
    return re.sub(r"(['#\[\]@])", r"'\1", name.replace("_x000a_", "\n"))


def _update_references(book: _Workbook, names: Dict[str, str], renamed: Dict[str, Dict[str, str]]) -> None:
    """수식·조건부 서식·목록·필터가 가리키는 글자를 번역된 셀 글자와 맞춘다."""
    package = book.package
    folded = {source.casefold(): target for source, target in names.items()}

    def lookup(text: str) -> Optional[str]:
        return names.get(text) or folded.get(text.casefold())

    def literal(match) -> str:
        target = lookup(match.group(1).replace('""', '"'))
        return '"' + target.replace('"', '""') + '"' if target else match.group(0)

    def formula(text: str) -> str:
        for table, columns in renamed.items():
            if f"{table}[" in text:
                swap = {f"[{_escape_column(a)}]": f"[{_escape_column(b)}]" for a, b in columns.items()}
                text = re.sub("|".join(map(re.escape, swap)), lambda m: swap[m.group(0)], text)
        return text if _LITERAL_UNSAFE.search(text) else _LITERAL.sub(literal, text)

    def choices(text: str) -> str:
        """입력 목록 "Yes,No": 항목 모두의 번역을 알 때만 바꾼다."""
        options = [o.strip() for o in text[1:-1].split(",")]
        targets = [lookup(o) or (None if has_letters(o) else o) for o in options]
        joined = ",".join(t or "" for t in targets)
        if None in targets or any("," in t for t in targets) or len(joined) > 255:
            return text
        return '"' + joined.replace('"', '""') + '"'

    def update(part: str, el, convert) -> None:
        if el.text:
            text = convert(el.text)
            if text != el.text:
                el.text = text
                package.touch(part)

    has_formula = False
    sheet_parts = [part for _, part in book.sheets]
    for part in sheet_parts + [p for p in package.parts("spreadsheetml.table+xml")]:
        root = package.tree(part)
        for el in descendants(
            root, "f", "formula", "formula1", "formula2", "calculatedColumnFormula", "totalsRowFormula",
        ):
            is_choice = (
                local(el) == "formula1" and attr(el.getparent(), "type") == "list" and (el.text or "").startswith('"')
            )
            update(part, el, choices if is_choice else formula)
            if local(el) == "f" and local(el.getparent()) == "c":
                has_formula = True
                value = child(el.getparent(), "v")
                if value is not None and attr(el.getparent(), "t") == "str":
                    update(part, value, lambda text: lookup(text) or text)
        for el in descendants(root, "cfRule", "filter", "tableColumn"):
            key = {"cfRule": "text", "filter": "val", "tableColumn": "totalsRowLabel"}[local(el)]
            target = lookup(el.get(key) or "")
            if target:
                el.set(key, target)
                package.touch(part)

    for part in package.parts("drawingml.chart+xml"):
        for _, text, _ in _chart_labels(package, part):
            update(part, text.element, lambda value: lookup(value.strip()) or value)

    root = package.tree(book.part)
    for el in descendants(root, "definedName"):
        update(book.part, el, formula)
    if has_formula and names:
        # 글자가 바뀌었으니 엑셀이 파일을 열 때 수식을 다시 계산하게 한다.
        calc = child(root, "calcPr")
        if calc is None:
            calc = etree.Element(sibling_tag(root, "calcPr"))
            before = [e for e in root if local(e) in {
                "sheets", "functionGroups", "externalReferences", "definedNames",
            }]
            before[-1].addnext(calc)
        calc.set("fullCalcOnLoad", "1")
        package.touch(book.part)
