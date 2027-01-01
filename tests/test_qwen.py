"""Tests for the optional local Qwen re-check (no network or Ollama needed)."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from pathlib import Path

from timecard.card_reader import Card, PunchRow
from timecard.qwen_check import (
    OllamaClient,
    QwenError,
    QwenResponse,
    QwenUnavailable,
    _parse_rows,
    flagged_slots,
    recheck_card,
    use_qwen_readings,
)

ROOT = Path(__file__).resolve().parent.parent


def _messy_card() -> Card:
    return Card(
        path=str(ROOT / "card_messy.png"),
        name="JUAN SAMPLE",
        number="0042",
        rows=[
            PunchRow(
                date="01/06",
                day=6,
                slots=["07:56", "12:01", None, None],
                flags=["IN #2 unclear", "OUT #2 unclear"],
            ),
            PunchRow(
                date="01/07",
                day=7,
                slots=["07:56", "12:00", "12:59", "17:01"],
                flags=["IN #2 low confidence"],
            ),
            PunchRow(
                date="01/05",
                day=5,
                slots=["07:58", "12:03", "12:50", "17:01"],
                flags=[],
            ),
        ],
    )


class FakeClient:
    def __init__(
        self,
        content: str = '{"rows":[{"date":"01/06","times":["07:56","12:01","12:53","17:01"]},'
        '{"date":"01/07","times":["07:56","12:00","12:59","17:01"]}]}',
        error: Exception | None = None,
    ) -> None:
        self.content = content
        self.error = error
        self.calls: list[dict] = []

    def choose_model(self, preferred=None) -> str:
        self.calls.append({"op": "choose_model", "preferred": preferred})
        if self.error is not None:
            raise self.error
        return "qwen3-vl:2b-instruct"

    def chat(self, model, prompt, image_b64=None, *, timeout=None) -> QwenResponse:
        self.calls.append(
            {
                "op": "chat",
                "model": model,
                "prompt": prompt,
                "image_len": len(image_b64 or ""),
                "timeout": timeout,
            }
        )
        return QwenResponse(content=self.content, model=model, elapsed_seconds=1.5)


class QwenRecheckTests(unittest.TestCase):
    def test_flagged_slots_are_read_from_flags(self) -> None:
        row = _messy_card().rows[0]
        self.assertEqual(flagged_slots(row), [2, 3])
        self.assertEqual(flagged_slots(_messy_card().rows[1]), [2])

    def test_recheck_stores_qwen_beside_tesseract_without_changing_slots(self) -> None:
        card = _messy_card()
        before_slots = [list(row.slots) for row in card.rows]
        before_flags = [list(row.flags) for row in card.rows]
        client = FakeClient()
        messages: list[str] = []

        result = recheck_card(
            card,
            client=client,
            timeout=42.0,
            progress=messages.append,
        )

        self.assertIs(result, card)
        self.assertEqual(card.qwen_model, "qwen3-vl:2b-instruct")
        self.assertIsNone(card.qwen_error)
        self.assertEqual([list(row.slots) for row in card.rows], before_slots)
        self.assertEqual([list(row.flags) for row in card.rows], before_flags)
        # Flagged rows got Qwen readings; the unflagged row was not touched.
        self.assertEqual(
            card.rows[0].qwen_slots, ["07:56", "12:01", "12:53", "17:01"]
        )
        self.assertEqual(
            card.rows[1].qwen_slots, ["07:56", "12:00", "12:59", "17:01"]
        )
        self.assertIsNone(card.rows[2].qwen_slots)

        chat_calls = [call for call in client.calls if call["op"] == "chat"]
        self.assertEqual(len(chat_calls), 1)
        self.assertEqual(chat_calls[0]["timeout"], 42.0)
        self.assertGreater(chat_calls[0]["image_len"], 100)
        # The prompt asks only about flagged dates, not 01/05.
        self.assertIn("01/06", chat_calls[0]["prompt"])
        self.assertIn("01/07", chat_calls[0]["prompt"])
        self.assertNotIn("01/05", chat_calls[0]["prompt"])
        self.assertTrue(any("finished" in message for message in messages))

        # Round-trips through the session JSON format.
        restored = Card.from_dict(card.as_dict())
        self.assertEqual(
            restored.rows[0].qwen_slots, ["07:56", "12:01", "12:53", "17:01"]
        )
        self.assertEqual(restored.rows[0].tesseract_slots, before_slots[0])
        self.assertIsNone(restored.rows[2].qwen_slots)
        self.assertEqual(restored.qwen_model, "qwen3-vl:2b-instruct")

    def test_use_qwen_readings_only_fills_chosen_flagged_cells(self) -> None:
        card = _messy_card()
        card.rows[0].qwen_slots = ["07:56", "12:01", "12:53", None]
        # Blank 01/07 cell from Qwen must not erase Tesseract's reading.
        card.rows[1].qwen_slots = ["07:56", "12:00", None, "17:01"]
        changed = use_qwen_readings(card)
        self.assertEqual(changed, 1)
        self.assertEqual(card.rows[0].slots, ["07:56", "12:01", "12:53", None])
        self.assertEqual(card.rows[0].flags, ["OUT #2 unclear"])
        self.assertEqual(card.rows[1].slots, ["07:56", "12:00", "12:59", "17:01"])
        self.assertEqual(card.rows[1].flags, ["IN #2 low confidence"])

    def test_clean_card_never_calls_qwen(self) -> None:
        card = Card(
            path=str(ROOT / "card_clean.png"),
            name="JUAN SAMPLE",
            number="0042",
            rows=[PunchRow(date="01/01", day=1, slots=["07:55", "12:02", "12:56", "17:00"])],
        )
        client = FakeClient(error=QwenUnavailable("should not be called"))
        recheck_card(card, client=client)
        self.assertEqual(client.calls, [])
        self.assertIsNone(card.qwen_error)
        self.assertTrue(any("not needed" in note for note in card.qwen_notes))

    def test_unreachable_ollama_leaves_tesseract_usable(self) -> None:
        card = _messy_card()
        client = FakeClient(
            error=QwenUnavailable("Ollama is not running on this computer.")
        )
        recheck_card(card, client=client)
        self.assertIn("Ollama is not running", card.qwen_error)
        self.assertEqual(card.rows[0].slots, ["07:56", "12:01", None, None])
        self.assertIsNone(card.rows[0].qwen_slots)
        self.assertIsNone(card.qwen_model)
        self.assertTrue(card.qwen_notes)

    def test_invalid_json_is_reported_without_changing_readings(self) -> None:
        card = _messy_card()
        client = FakeClient(content="12:53 and 17:01")
        recheck_card(card, client=client)
        self.assertIsNotNone(card.qwen_error)
        self.assertIn("JSON", card.qwen_error)
        self.assertEqual(card.rows[0].slots, ["07:56", "12:01", None, None])
        self.assertIsNone(card.rows[0].qwen_slots)

    def test_parse_rows_handles_null_strings_and_garbage(self) -> None:
        flagged = [row for row in _messy_card().rows if row.flags]
        content = (
            '{"rows":['
            '{"date":"1/6","times":["07:56","12:01","not-a-time",null]},'
            '{"date":"01/07","times":["07:56","12:00",null,"17:01"]},'
            '{"date":"01/05","times":["07:58","12:03","12:50","17:01"]}'
            "]}"
        )
        parsed, notes = _parse_rows(content, flagged)
        self.assertEqual(parsed["01/06"], ["07:56", "12:01", None, None])
        self.assertEqual(parsed["01/07"], ["07:56", "12:00", None, "17:01"])
        self.assertNotIn("01/05", parsed)
        self.assertTrue(any("IN #2" in note for note in notes["01/06"]))

    def test_parse_rows_rejects_non_json_or_wrong_shape(self) -> None:
        flagged = _messy_card().rows
        with self.assertRaises(QwenError):
            _parse_rows("not json", flagged)
        with self.assertRaises(QwenError):
            _parse_rows('{"times":["07:56"]}', flagged)


class FakeResponse:
    def __init__(self, body: dict) -> None:
        self._body = body

    def read(self) -> bytes:
        return json.dumps(self._body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class OllamaClientTests(unittest.TestCase):
    def test_only_local_ollama_urls_are_allowed(self) -> None:
        with self.assertRaises(QwenError):
            OllamaClient(base_url="http://example.com:11434")
        with self.assertRaises(QwenError):
            OllamaClient(base_url="https://192.168.1.50:11434")
        # Localhost variants are accepted.
        OllamaClient(base_url="http://127.0.0.1:11434", urlopen=lambda *a, **k: None)
        OllamaClient(base_url="http://localhost:11434", urlopen=lambda *a, **k: None)

    def test_list_models_and_choose_model(self) -> None:
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append((request.full_url, timeout))
            return FakeResponse(
                {
                    "models": [
                        {"name": "qwen3-vl:2b-instruct"},
                        {"name": "qwen3-vl:2b"},
                    ]
                }
            )

        client = OllamaClient(
            base_url="http://127.0.0.1:11434", timeout=5.0, urlopen=fake_urlopen
        )
        self.assertEqual(client.list_models(), ["qwen3-vl:2b-instruct", "qwen3-vl:2b"])
        self.assertEqual(client.choose_model(), "qwen3-vl:2b-instruct")
        self.assertEqual(captured[0][0], "http://127.0.0.1:11434/api/tags")

    def test_missing_instruct_model_explains_thinking_variant(self) -> None:
        def fake_urlopen(request, timeout=None):
            return FakeResponse({"models": [{"name": "qwen3-vl:2b"}]})

        client = OllamaClient(
            base_url="http://127.0.0.1:11434", timeout=5.0, urlopen=fake_urlopen
        )
        with self.assertRaises(QwenUnavailable) as ctx:
            client.choose_model()
        self.assertIn("qwen3-vl:2b-instruct", str(ctx.exception))
        self.assertIn("thinking", str(ctx.exception))

    def test_connection_refused_becomes_qwen_unavailable(self) -> None:
        def fake_urlopen(request, timeout=None):
            raise urllib.error.URLError(ConnectionRefusedError("refused"))

        client = OllamaClient(
            base_url="http://127.0.0.1:11434", timeout=5.0, urlopen=fake_urlopen
        )
        with self.assertRaises(QwenUnavailable) as ctx:
            client.list_models()
        self.assertIn("Ollama is not running", str(ctx.exception))

    def test_http_error_is_reported_clearly(self) -> None:
        def fake_urlopen(request, timeout=None):
            body = io.BytesIO(b'{"error":"model not found"}')
            self.addCleanup(body.close)
            raise urllib.error.HTTPError(
                request.full_url,
                404,
                "Not Found",
                {},
                body,
            )

        client = OllamaClient(
            base_url="http://127.0.0.1:11434", timeout=5.0, urlopen=fake_urlopen
        )
        with self.assertRaises(QwenError) as ctx:
            client.list_models()
        self.assertIn("HTTP 404", str(ctx.exception))

    def test_chat_returns_content_and_flags_thinking_only_answer(self) -> None:
        replies = [
            {"message": {"content": '{"rows":[]}'}},
            {"message": {"content": "", "thinking": "let me think..."}},
        ]

        def fake_urlopen(request, timeout=None):
            payload = json.loads(request.data.decode("utf-8"))
            self.assertFalse(payload["stream"])
            self.assertEqual(payload["format"], "json")
            self.assertEqual(payload["model"], "qwen3-vl:2b-instruct")
            return FakeResponse(replies.pop(0))

        client = OllamaClient(
            base_url="http://127.0.0.1:11434", timeout=5.0, urlopen=fake_urlopen
        )
        response = client.chat("qwen3-vl:2b-instruct", "read this", "aGVsbG8=")
        self.assertEqual(response.content, '{"rows":[]}')
        with self.assertRaises(QwenError) as ctx:
            client.chat("qwen3-vl:2b-instruct", "read this", "aGVsbG8=")
        self.assertIn("thinking", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
