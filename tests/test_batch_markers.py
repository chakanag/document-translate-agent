"""여러 문단을 묶어 번역할 때 인용 번호 [1]과 블록 마커가 섞이지 않는지 확인한다."""
import io
import json
import re
import unittest
from unittest.mock import patch

from app.models import DocumentBlock
from app.services import translation
from app.services.translation import (
    AnthropicTranslationProvider, GeminiTranslationProvider, OllamaTranslationProvider,
    OpenAITranslationProvider, _batch_token, translate_blocks,
)

MARKER = re.compile(r"^\[\[(b[0-9a-f]{6})-(\d+)\]\]$", re.MULTILINE)
CITED = [
    "Smith [2] shows growth.",
    "Lee shows decline [1], see [3].",
    "[1] Smith, 2020.",
    "[3]",
    "Plain text.",
]


def fake(text):
    return f"번역:{text}"


class FakeModel(OpenAITranslationProvider):
    """실제 호출 대신, 요청의 블록을 번역한 응답을 edit으로 망가뜨려 돌려준다."""

    def __init__(self, edit=lambda blocks: blocks, single=fake):
        self.edit, self.single, self.retried = edit, single, []

    def _call(self, system, user, max_tokens=0):
        parts = MARKER.split(user)
        token = parts[1]
        blocks = [(int(n), fake(t.strip())) for n, t in zip(parts[2::3], parts[3::3])]
        return "\n\n".join(
            t if n is None else f"[[{token}-{n}]]\n{t}" for n, t in self.edit(blocks)
        )

    def translate(self, text, source_language, target_language):
        self.retried.append(text)
        return self.single(text)


class BatchMarkerTests(unittest.TestCase):
    def check(self, edit, retried, texts=CITED):
        model = FakeModel(edit)
        self.assertEqual(model.translate_batch(texts, "en", "ko"), [fake(t) for t in texts])
        self.assertEqual(model.retried, [texts[i] for i in retried])

    def test_citations_stay_in_their_paragraph(self):
        self.check(lambda b: b, [])

    def test_reordered_blocks_return_to_their_place(self):
        self.check(lambda b: b[::-1], [])

    def test_missing_block_is_translated_again(self):
        self.check(lambda b: b[:1] + b[2:], [0, 1])

    def test_dropped_marker_does_not_merge_two_paragraphs(self):
        self.check(lambda b: [b[0], (None, b[1][1])] + b[2:], [0, 1])

    def test_dropped_first_marker(self):
        self.check(lambda b: [(None, b[0][1])] + b[1:], [0])

    def test_answer_cut_off_midway(self):
        self.check(lambda b: b[:2] + [(3, "번역:[1] Smi")], [2, 3, 4])

    def test_repeated_marker_is_not_trusted(self):
        self.check(lambda b: b[:2] + [(2, b[2][1])] + b[3:], [1, 2])

    def test_marker_repeated_on_top_of_complete_answer(self):
        self.check(lambda b: b + [(1, "다른 내용")], [0])

    def test_empty_block_is_translated_again(self):
        self.check(lambda b: [(1, "")] + b[1:], [0])

    def test_unknown_marker_number_is_ignored(self):
        self.check(lambda b: b + [(99, "덧붙인 말")], [])

    def test_answer_without_markers(self):
        self.check(lambda b: [(None, t) for _, t in b], range(len(CITED)))

    def test_failed_retry_keeps_the_source_text(self):
        def broken(text):
            raise RuntimeError("연결 오류")

        model = FakeModel(lambda b: b[1:], single=broken)
        with self.assertLogs(translation.logger, "ERROR"):
            result = model.translate_batch(CITED, "en", "ko")
        self.assertEqual(result, [CITED[0]] + [fake(t) for t in CITED[1:]])

    def test_token_never_appears_in_the_document(self):
        first = _batch_token(CITED)
        with patch.object(translation.hashlib, "sha256") as sha:
            sha.return_value.hexdigest.side_effect = [first[1:] + "0", "abcdef0"]
            token = _batch_token([f"See [[{first.upper()}-1]]"])
        self.assertEqual(token, "babcdef")

    def test_inline_format_marks_survive_with_citations(self):
        blocks = [
            DocumentBlock(
                id=str(i), type="paragraph", order=i, sourceText=plain,
                metadata={"markup": markup} if markup else {},
            )
            for i, (plain, markup) in enumerate([
                ("Smith [2] grows.", "<g1>Smith</g1> [<g2>2</g2>] grows."),
                ("[1] Lee.", "[1] <g1>Lee</g1>.<x1/>"),
                ("Plain [1].", None),
            ])
        ]
        translate_blocks(blocks, "en", "ko", FakeModel())
        self.assertEqual([b.translatedText for b in blocks], [fake(b.sourceText) for b in blocks])
        self.assertEqual(
            [b.metadata.get("translatedMarkup") for b in blocks],
            [fake("<g1>Smith</g1> [<g2>2</g2>] grows."), fake("[1] <g1>Lee</g1>.<x1/>"), None],
        )


class ProviderRequestTests(unittest.TestCase):
    """네 가지 AI 번역기가 모두 같은 마커를 보내고 읽는지, 통신만 가짜로 바꿔 확인한다."""

    WRAP = {
        OpenAITranslationProvider: lambda t: {"choices": [{"message": {"content": t}}]},
        GeminiTranslationProvider: lambda t: {"candidates": [{"content": {"parts": [{"text": t}]}}]},
        AnthropicTranslationProvider: lambda t: {"content": [{"type": "text", "text": t}]},
        OllamaTranslationProvider: lambda t: {"response": t},
    }

    def test_citations_with_every_provider(self):
        for cls, wrap in self.WRAP.items():
            calls = []

            def urlopen(request, timeout=None):
                calls.append(request)
                body = json.loads(request.data)
                prompt = (
                    body["messages"][-1]["content"] if "messages" in body
                    else body.get("prompt") or body["contents"][0]["parts"][0]["text"]
                )
                parts = MARKER.split(prompt)
                answer = "\n\n".join(
                    f"[[{token}-{n}]]\n{fake(text.strip())}"
                    for token, n, text in zip(parts[1::3], parts[2::3], parts[3::3])
                )
                return io.BytesIO(json.dumps(wrap(answer)).encode())

            provider = cls.__new__(cls)
            provider.api_key, provider.model = "test", "test"
            provider.base_url, provider.timeout = "http://test", 1
            with self.subTest(cls.__name__), patch.object(translation.urllib.request, "urlopen", urlopen):
                self.assertEqual(provider.translate_batch(CITED, "en", "ko"), [fake(t) for t in CITED])
                self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
