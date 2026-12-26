"""Word·엑셀 번역본이 글자만 바뀌고 나머지는 원본 그대로인지 확인한다."""
import io
import re
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import openpyxl
from docx import Document
from docx.enum.text import WD_BREAK
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import RGBColor
from lxml import etree
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table

from app.models import DocumentBlock, TranslationJob
from app.services import export
from app.services.export import export_job
from app.services.extraction import extract_blocks
from app.services.inline_markup import markup_to_plain, parse, resolve
from app.services.translation import (
    DeepLTranslationProvider, DemoTranslationProvider, TranslationProvider, translate_blocks,
)

SAMPLE = Path(__file__).resolve().parents[1] / "storage" / "sample-en-ai-business.docx"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class Dictionary(TranslationProvider):
    """정해 둔 번역을 돌려주는 가짜 번역기. 없는 글자는 "번역:"을 붙인다."""

    def __init__(self, table=None, supports_markup=True):
        self.table = table or {}
        self.supports_markup = supports_markup
        self.seen = []

    def translate(self, text, source_language, target_language):
        self.seen.append(text)
        return self.table.get(text, f"번역:{text}")

    def batch_config(self):
        return 50, 10_000, 1


class OfficeCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        patcher = patch.object(export, "EXPORTS_DIR", self.dir / "out")
        (self.dir / "out").mkdir()
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_job(self, path, provider=None, edit=None, blocks=None):
        kind = path.suffix.lstrip(".")
        if blocks is None:
            blocks = translate_blocks(extract_blocks(path, kind), "en", "ko", provider or Dictionary())
        if edit:
            for block in blocks:
                block.translatedText = edit.get(block.sourceText, block.translatedText)
        self.blocks = blocks
        job = TranslationJob("job", path.name, kind, "en", "ko", kind, "demo", "verified", "", "",
                             originalPath=str(path))
        return export_job(job, blocks)

    def rewrite(self, path, part, change):
        """fixture 파일의 XML 한 파트를 직접 고친다 (라이브러리로 만들 수 없는 내용)."""
        with zipfile.ZipFile(path) as z:
            data = {i.filename: z.read(i) for i in z.infolist()}
        data[part] = change(data[part].decode("utf-8")).encode("utf-8")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name, content in data.items():
                z.writestr(name, content)

    def assertOnlyChanged(self, before, after, allowed):
        """allowed에 없는 파트는 바이트까지 같아야 한다."""
        with zipfile.ZipFile(before) as a, zipfile.ZipFile(after) as b:
            self.assertEqual(a.namelist(), b.namelist())
            changed = {n for n in a.namelist() if a.read(n) != b.read(n)}
        self.assertLessEqual(changed, set(allowed))


def part(path, name):
    with zipfile.ZipFile(path) as z:
        return z.read(name).decode("utf-8")


def looks(paragraph):
    return [(r.text, bool(r.bold), bool(r.italic)) for r in paragraph.runs if r.text]


class DocxTests(OfficeCase):
    def save(self, doc):
        path = self.dir / "sample.docx"
        doc.save(path)
        return path

    def test_inline_format_follows_the_words_when_order_changes(self):
        doc = Document()
        p = doc.add_paragraph("Please ")
        p.add_run("submit").bold = True
        p.add_run(" the ")
        p.add_run("report").italic = True
        p.add_run(" today.")
        out = self.run_job(self.save(doc), Dictionary({
            "Please <g1>submit</g1> the <g2>report</g2> today.": "오늘 <g2>보고서</g2>를 <g1>제출</g1>해 주세요.",
        }))
        self.assertEqual(looks(Document(out).paragraphs[0]), [
            ("오늘 ", False, False), ("보고서", False, True), ("를 ", False, False),
            ("제출", True, False), ("해 주세요.", False, False),
        ])
        self.assertEqual(self.blocks[0].sourceText, "Please submit the report today.")
        self.assertEqual(self.blocks[0].translatedText, "오늘 보고서를 제출해 주세요.")

    def test_invisible_run_splits_do_not_create_markup(self):
        doc = Document()
        p = doc.add_paragraph("Hel")
        p.add_run("lo world")._r.get_or_add_rPr().append(parse_xml(f'<w:lang {nsdecls("w")} w:val="en-US"/>'))
        provider = Dictionary()
        self.run_job(self.save(doc), provider)
        self.assertEqual(provider.seen, ["Hello world"])

    def test_edit_in_preview_keeps_format(self):
        doc = Document()
        p = doc.add_paragraph("Total is ")
        p.add_run("very high").bold = True
        out = self.run_job(
            self.save(doc),
            Dictionary({"Total is <g1>very high</g1>": "합계가 <g1>매우 높음</g1>"}),
            edit={"Total is very high": "총합계가 매우 높음"},
        )
        self.assertEqual(looks(Document(out).paragraphs[0]), [("총합계가 ", False, False), ("매우 높음", True, False)])

    def test_plain_provider_keeps_what_it_can(self):
        doc = Document()
        p = doc.add_paragraph()
        p.add_run("Scope:").bold = True
        p.add_run(" covers version ")
        p.add_run("2.5").italic = True
        provider = Dictionary({"Scope: covers version 2.5": "범위: 버전 2.5를 다룹니다"}, supports_markup=False)
        out = self.run_job(self.save(doc), provider)
        self.assertEqual(looks(Document(out).paragraphs[0]), [
            ("범위:", True, False), (" 버전 ", False, False), ("2.5", False, True), ("를 다룹니다", False, False),
        ])

    def test_table_cells_with_paragraphs_merges_and_nesting(self):
        doc = Document()
        table = doc.add_table(2, 2)
        table.cell(0, 0).text = "one"
        table.cell(0, 0).add_paragraph("two")
        table.cell(0, 1).merge(table.cell(1, 1)).text = "merged"
        table.cell(1, 0).add_table(1, 1).cell(0, 0).text = "nested"
        out = Document(self.run_job(self.save(doc)))
        cell = out.tables[0].cell(0, 0)
        self.assertEqual([p.text for p in cell.paragraphs], ["번역:one", "번역:two"])
        self.assertEqual(out.tables[0].cell(0, 1).text, "번역:merged")
        self.assertEqual(out.tables[0].cell(1, 0).tables[0].cell(0, 0).text, "번역:nested")

    def test_header_footer_and_page_number(self):
        doc = Document()
        doc.add_paragraph("Body")
        doc.sections[0].header.paragraphs[0].text = "Quarterly report"
        footer = doc.sections[0].footer.paragraphs[0]
        footer.add_run("Page ")
        for xml in ('<w:fldChar w:fldCharType="begin"/>', '<w:instrText>PAGE</w:instrText>',
                    '<w:fldChar w:fldCharType="separate"/>', '<w:t>7</w:t>', '<w:fldChar w:fldCharType="end"/>'):
            footer._p.append(parse_xml(f'<w:r {nsdecls("w")}>{xml}</w:r>'))
        footer.add_run(" of the report")
        out = Document(self.run_job(self.save(doc), Dictionary({
            "Page <x1/> of the report": "보고서 <x1/>쪽",
        })))
        self.assertEqual(out.sections[0].header.paragraphs[0].text, "번역:Quarterly report")
        p = out.sections[0].footer.paragraphs[0]
        self.assertEqual(p.text, "보고서 7쪽")
        self.assertEqual([e.get(qn("w:fldCharType")) for e in p._p.iter(qn("w:fldChar"))], ["begin", "separate", "end"])
        self.assertIn("Page 7 of the report", [b.sourceText for b in self.blocks])

    def test_hyperlink_survives_even_if_translator_drops_the_tag(self):
        doc = Document()
        p = doc.add_paragraph("See ")
        rid = doc.part.relate_to("https://example.com", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink", is_external=True)
        p._p.append(parse_xml(
            f'<w:hyperlink {nsdecls("w", "r")} r:id="{rid}"><w:r><w:rPr><w:u w:val="single"/></w:rPr><w:t>our site</w:t></w:r></w:hyperlink>'))
        p.add_run(" for more.")
        path = self.save(doc)
        source = "See <g1>our site</g1> for more."
        for answer, linked in (("자세한 내용은 <g1>사이트</g1>를 보세요.", "사이트"), ("자세한 내용은 사이트를 보세요.", None)):
            out = Document(self.run_job(path, Dictionary({source: answer})))
            links = out.paragraphs[0].hyperlinks
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0].address, "https://example.com")
            self.assertTrue(links[0].text.strip())
            if linked:
                self.assertEqual(links[0].text, linked)
            self.assertEqual(out.paragraphs[0].text, "자세한 내용은 사이트를 보세요.")

    def test_tabs_breaks_images_bookmarks_and_footnotes_stay(self):
        doc = Document()
        doc.add_paragraph("Name:\tKim Report")
        p = doc.add_paragraph("before")
        p.add_run().add_break(WD_BREAK.PAGE)
        p.add_run("after")
        doc.add_paragraph("line one\nline two")
        p = doc.add_paragraph()
        p._p.append(parse_xml(f'<w:bookmarkStart {nsdecls("w")} w:id="5" w:name="here"/>'))
        p.add_run("picture ")
        p.add_run().add_picture(io.BytesIO(_PNG))
        p.add_run(" note")
        p._p.append(parse_xml(f'<w:r {nsdecls("w")}><w:footnoteReference w:id="1"/></w:r>'))
        p.add_run(" end")
        p._p.append(parse_xml(f'<w:bookmarkEnd {nsdecls("w")} w:id="5"/>'))
        out = Document(self.run_job(self.save(doc), Dictionary({
            "picture <x1/> note<x2/> end": "끝 그림 참고",      # 번역기가 표식을 모두 빠뜨린 경우
            "line one\nline two": "첫 줄\n둘째 줄",
        })))
        self.assertEqual(out.paragraphs[0].text, "번역:Name:\t번역:Kim Report")
        self.assertEqual(len(out.paragraphs[1]._p.findall(f".//{W}br[@{W}type='page']")), 1)
        self.assertEqual(out.paragraphs[2].text, "첫 줄\n둘째 줄")
        p = out.paragraphs[3]._p
        for tag in ("drawing", "footnoteReference", "bookmarkStart", "bookmarkEnd"):
            self.assertEqual(len(list(p.iter(W + tag))), 1, tag)
        self.assertEqual(out.paragraphs[3].text, "끝 그림 참고")

    def test_text_box_copies_match_and_ruby_is_dropped(self):
        doc = Document()
        box = '<w:txbxContent><w:p><w:r><w:t>Boxed text</w:t></w:r></w:p></w:txbxContent>'
        doc.add_paragraph()._p.append(parse_xml(
            f'<w:r {nsdecls("w")} xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
            f'<mc:AlternateContent><mc:Choice Requires="wps">{box}</mc:Choice><mc:Fallback>{box}</mc:Fallback>'
            '</mc:AlternateContent></w:r>'))
        doc.add_paragraph()._p.append(parse_xml(
            f'<w:r {nsdecls("w")}><w:ruby><w:rt><w:r><w:t>かんじ</w:t></w:r></w:rt>'
            '<w:rubyBase><w:r><w:t>漢字</w:t></w:r></w:rubyBase></w:ruby></w:r>'))
        out = self.run_job(self.save(doc), Dictionary({"漢字": "한자"}))
        self.assertEqual([b.sourceText for b in self.blocks], ["Boxed text", "漢字"])
        xml = part(out, "word/document.xml")
        self.assertEqual(xml.count("번역:Boxed text"), 2)
        self.assertIn("한자", xml)
        self.assertNotIn("かんじ", xml)

    def test_everything_but_text_is_identical_in_the_sample(self):
        out = self.run_job(SAMPLE, DemoTranslationProvider())
        self.assertOnlyChanged(SAMPLE, out, {"word/document.xml"})

        def outline(path):
            root = etree.fromstring(part(path, "word/document.xml").encode())
            for p in root.iter(W + "p"):
                for el in [c for c in p if c.tag != W + "pPr"]:
                    p.remove(el)
            return etree.tostring(root, method="c14n")
        self.assertEqual(outline(SAMPLE), outline(out))
        before, after = Document(SAMPLE), Document(out)
        for a, b in zip(before.paragraphs, after.paragraphs):
            self.assertEqual(b.text, f"[ko] {a.text}" if re.search("[A-Za-z]", a.text) else a.text)

    def test_untranslated_job_returns_the_same_document(self):
        blocks = extract_blocks(SAMPLE, "docx")
        out = self.run_job(SAMPLE, blocks=blocks)
        self.assertOnlyChanged(SAMPLE, out, set())

    def test_jobs_translated_before_this_change_can_still_be_exported(self):
        doc = Document()
        doc.add_paragraph("Hello")
        cell = doc.add_table(1, 1).cell(0, 0)
        cell.text = "one"
        cell.add_paragraph("two")
        old = [DocumentBlock("para-0", "docx_paragraph", "Hello", 0, "안녕"),
               DocumentBlock("tbl-0-r0-c0", "docx_table_cell", "one\ntwo", 1, "하나\n둘")]
        out = Document(self.run_job(self.save(doc), blocks=old))
        self.assertEqual(out.paragraphs[0].text, "안녕")
        self.assertEqual(out.tables[0].cell(0, 0).text, "하나\n둘")


class XlsxTests(OfficeCase):
    def save(self, wb):
        path = self.dir / "sample.xlsx"
        wb.save(path)
        self.share_strings(path)
        return path

    def share_strings(self, path):
        """openpyxl은 글자를 셀 안에 쓰므로, 실제 엑셀처럼 공유 문자열 표로 옮긴다."""
        with zipfile.ZipFile(path) as z:
            data = {i.filename: z.read(i).decode("utf-8") for i in z.infolist()}
        strings = []

        def move(match):
            if match.group(2) not in strings:
                strings.append(match.group(2))
            return f'<c {match.group(1)}t="s"><v>{strings.index(match.group(2))}</v></c>'

        for name in [n for n in data if n.startswith("xl/worksheets/sheet")]:
            data[name] = re.sub(r'<c ([^>]*)t="inlineStr"[^>]*><is>(.*?)</is></c>', move, data[name], flags=re.S)
        main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        data["xl/sharedStrings.xml"] = (
            f'<sst xmlns="{main}" uniqueCount="{len(strings)}">' + "".join(f"<si>{t}</si>" for t in strings) + "</sst>")
        kind = "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
        data["[Content_Types].xml"] = data["[Content_Types].xml"].replace(
            "</Types>", f'<Override PartName="/xl/sharedStrings.xml" ContentType="{kind}"/></Types>')
        relation = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings"
        data["xl/_rels/workbook.xml.rels"] = data["xl/_rels/workbook.xml.rels"].replace(
            "</Relationships>", f'<Relationship Id="rIdS" Type="{relation}" Target="sharedStrings.xml"/></Relationships>')
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name, content in data.items():
                z.writestr(name, content)

    def cached(self, path, coordinate, value, kind=""):
        """openpyxl은 계산값을 저장하지 않으므로 실제 엑셀처럼 수식 옆에 넣는다."""
        self.rewrite(path, "xl/worksheets/sheet1.xml", lambda x: re.sub(
            rf'<c r="{coordinate}"([^>]*)><f>(.*?)</f><v\s*/?>(</v>)?',
            rf'<c r="{coordinate}"\1{kind}><f>\2</f><v>{value}</v>', x))

    def test_numbers_dates_and_formulas_keep_their_type(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Sales", 1200, 3.5, datetime(2026, 1, 2), True, "=B1*2", "2026-01"])
        ws["B1"].number_format = "#,##0"
        ws["A1"].font = Font(bold=True)
        path = self.save(wb)
        self.cached(path, "F1", 2400)
        provider = Dictionary()
        out = self.run_job(path, provider)
        self.assertEqual(provider.seen, ["Sales"])
        self.assertIn("2400", [b.sourceText for b in self.blocks])
        row = openpyxl.load_workbook(out).active[1]
        self.assertEqual([c.value for c in row],
                         ["번역:Sales", 1200, 3.5, datetime(2026, 1, 2), True, "=B1*2", "2026-01"])
        self.assertEqual(row[1].number_format, "#,##0")
        self.assertTrue(row[0].font.bold)
        self.assertEqual(openpyxl.load_workbook(out, data_only=True).active["F1"].value, 2400)
        self.assertOnlyChanged(path, out, {"xl/sharedStrings.xml", "xl/workbook.xml"})

    def test_rich_text_cell(self):
        wb = openpyxl.Workbook()
        wb.active["A1"] = CellRichText("Must be done ", TextBlock(InlineFont(b=True, color="FFFF0000"), "today"))
        out = self.run_job(self.save(wb), Dictionary({"Must be done <g1>today</g1>": "<g1>오늘</g1> 마감"}))
        value = openpyxl.load_workbook(out, rich_text=True).active["A1"].value
        self.assertEqual(str(value), "오늘 마감")
        self.assertEqual(value[0].text, "오늘")
        self.assertTrue(value[0].font.b)
        self.assertEqual(value[1], " 마감")

    def test_same_text_edited_differently_per_cell(self):
        wb = openpyxl.Workbook()
        for row in (["Open"], ["Open"], ["Open"]):
            wb.active.append(row)
        path = self.save(wb)
        blocks = translate_blocks(extract_blocks(path, "xlsx"), "en", "ko", Dictionary({"Open": "열림"}))
        blocks[1].translatedText = "=진행"
        ws = openpyxl.load_workbook(self.run_job(path, blocks=blocks)).active
        self.assertEqual([ws["A1"].value, ws["A2"].value, ws["A3"].value], ["열림", "=진행", "열림"])
        self.assertNotIn("<f>", part(self.dir / "out" / "job.xlsx", "xl/worksheets/sheet1.xml"))

    def test_edited_number_stays_a_number(self):
        wb = openpyxl.Workbook()
        wb.active.append(["Price", 1200])
        out = self.run_job(self.save(wb), edit={"1200": "1,300"})
        self.assertEqual(openpyxl.load_workbook(out).active["B1"].value, 1300)

    def test_table_headers_formulas_and_rules_follow_the_translation(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        for row in (["State", "Status", "Amount"], ["Done", "Done", 10], ["Open", "Open", 20]):
            ws.append(row)
        ws.add_table(Table(displayName="Tasks", ref="A1:C3"))
        ws["E1"] = '=COUNTIF(A2:A3,"Done")'
        ws["E2"] = "=SUM(Tasks[Amount])"
        ws["E3"] = '=TEXT(C2,"Done")'
        ws["E4"] = '=IF(C2>5,"Done","Open")'
        ws.conditional_formatting.add("A2:A3", FormulaRule(formula=['A2="Done"'], fill=PatternFill("solid", bgColor="FF00FF00")))
        rule = DataValidation(type="list", formula1='"Done,Open"')
        rule.add("A2:A3")
        ws.add_data_validation(rule)
        path = self.save(wb)
        self.cached(path, "E4", "Done", ' t="str"')
        out = self.run_job(path, Dictionary({
            "State": "상태", "Status": "상태", "Amount": "금액", "Done": "완료", "Open": "진행",
        }))
        ws = openpyxl.load_workbook(out).active
        self.assertEqual([c.value for c in ws[1]][:3], ["상태", "상태2", "금액"])
        self.assertEqual([c.name for c in ws.tables["Tasks"].tableColumns], ["상태", "상태2", "금액"])
        self.assertEqual(ws["E1"].value, '=COUNTIF(A2:A3,"완료")')
        self.assertEqual(ws["E2"].value, "=SUM(Tasks[금액])")
        self.assertEqual(ws["E3"].value, '=TEXT(C2,"Done")')
        self.assertEqual(ws["E4"].value, '=IF(C2>5,"완료","진행")')
        self.assertEqual(openpyxl.load_workbook(out, data_only=True).active["E4"].value, "완료")
        self.assertEqual(next(iter(ws.conditional_formatting)).rules[0].formula, ['A2="완료"'])
        self.assertEqual(ws.data_validations.dataValidation[0].formula1, '"완료,진행"')

    def test_charts_comments_headers_and_unknown_parts_survive(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        for row in (["Month", "Sales"], ["Jan", 3], ["Feb", 5]):
            ws.append(row)
        chart = BarChart()
        chart.title = "Sales by month"
        chart.add_data(Reference(ws, min_col=2, min_row=1, max_row=3), titles_from_data=True)
        ws.add_chart(chart, "D2")
        ws["A1"].comment = Comment("Check this", "Kim")
        ws.oddHeader.center.text = "Annual plan"
        ws.oddHeader.center.size = 14
        path = self.save(wb)
        with zipfile.ZipFile(path, "a") as z:
            z.writestr("xl/custom/unknown.bin", b"\x00keep me")
        out = self.run_job(path)
        self.assertIn("번역:Sales by month", part(out, "xl/charts/chart1.xml"))
        self.assertIn("번역:Check this", part(out, "xl/comments/comment1.xml"))
        sheet = part(out, "xl/worksheets/sheet1.xml")
        self.assertRegex(sheet, r"&amp;C&amp;(amp;)?14 ?번역:Annual plan")
        self.assertOnlyChanged(path, out, {
            "xl/sharedStrings.xml", "xl/charts/chart1.xml", "xl/comments/comment1.xml", "xl/worksheets/sheet1.xml",
        })

    def test_furigana_and_inline_strings(self):
        wb = openpyxl.Workbook()
        wb.active["A1"] = "東京"
        wb.active["B1"] = "INLINE"
        path = self.save(wb)
        self.rewrite(path, "xl/sharedStrings.xml", lambda x: x.replace(
            "<t>東京</t>", '<t>東京</t><rPh sb="0" eb="2"><t>トウキョウ</t></rPh><phoneticPr fontId="1"/>'))
        self.rewrite(path, "xl/worksheets/sheet1.xml", lambda x: re.sub(
            r'<c r="B1"[^>]*>.*?</c>', '<c r="B1" t="inlineStr"><is><t>Inline</t></is></c>', x))
        out = self.run_job(path, Dictionary({"東京": "도쿄", "Inline": "인라인"}))
        self.assertNotIn("トウキョウ", part(out, "xl/sharedStrings.xml"))
        ws = openpyxl.load_workbook(out).active
        self.assertEqual([ws["A1"].value, ws["B1"].value], ["도쿄", "인라인"])

    def test_jobs_translated_before_this_change_keep_numbers(self):
        wb = openpyxl.Workbook()
        wb.active.append(["Sales", 1200])
        old = [DocumentBlock("sheet-Sheet-A1", "xlsx_cell", "Sales", 0, "매출", sheetName="Sheet"),
               DocumentBlock("sheet-Sheet-B1", "xlsx_cell", "1200", 1, "1200개", sheetName="Sheet")]
        ws = openpyxl.load_workbook(self.run_job(self.save(wb), blocks=old)).active
        self.assertEqual([ws["A1"].value, ws["B1"].value], ["매출", 1200])

    def test_xls_export_keeps_number_and_date_types(self):
        blocks = [
            DocumentBlock("sheet-S-A1", "xlsx_cell", "1200", 0, "1200", sheetName="S",
                          metadata={"coordinate": "A1", "translatable": False, "number": 1200}),
            DocumentBlock("sheet-S-B1", "xlsx_cell", "2026-01-02 00:00:00", 1, "2026-01-02 00:00:00", sheetName="S",
                          metadata={"coordinate": "B1", "translatable": False, "datetime": "2026-01-02T00:00:00"}),
        ]
        job = TranslationJob("job", "a.xls", "xls", "en", "ko", "xlsx", "demo", "verified", "", "", originalPath="a.xls")
        ws = openpyxl.load_workbook(export_job(job, blocks)).active
        self.assertEqual([ws["A1"].value, ws["B1"].value], [1200, datetime(2026, 1, 2)])


class MarkupTests(unittest.TestCase):
    def test_broken_tags_never_reach_the_reader(self):
        for raw in ("<g1>가</g1> 나", "<g1>가 나", "가</g1> 나", "< G1 >가</ g1> 나<x9/>", "<g1><g2>가</g1></g2> 나"):
            self.assertEqual(markup_to_plain(raw, {}), "가 나", raw)

    def test_missing_and_repeated_objects(self):
        source = parse("a <x1/> b <x2/> c")
        tokens = resolve(source, "가 나 다", "<x2/>가 나<x2/> 다", {})
        self.assertEqual(sorted(v for k, v, _ in tokens if k == "x"), [1, 2])

    def test_deepl_receives_escaped_xml_only_for_tagged_text(self):
        sent = []

        class Reply(io.BytesIO):
            pass

        def fake(request, timeout):
            import json
            body = json.loads(request.data)
            sent.append(body)
            return Reply(json.dumps({"translations": [{"text": t} for t in body["text"]]}).encode())

        with patch("app.services.translation.provider_secret", return_value="key"), \
                patch("app.services.translation.provider_value", return_value=""), \
                patch("app.services.translation.urllib.request.urlopen", fake):
            result = DeepLTranslationProvider().translate_batch(["R&D <g1>a < b</g1>", "R&D"], "en", "ko")
        self.assertEqual(result, ["R&D <g1>a < b</g1>", "R&D"])
        self.assertEqual(sent[0]["text"], ["R&amp;D <g1>a &lt; b</g1>"])
        self.assertEqual(sent[0]["tag_handling"], "xml")
        self.assertNotIn("tag_handling", sent[1])


_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae426082")


if __name__ == "__main__":
    unittest.main()
