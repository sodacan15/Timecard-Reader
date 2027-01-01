"""Optional local Qwen re-check for flagged card rows.

Tesseract always reads the card first.  Only when a row has flags is the card
sent to a local Ollama model, and Qwen never replaces Tesseract silently: its
reading is stored beside the Tesseract reading (``PunchRow.qwen_slots``) so the
review screen can show both and let the user pick.

Ollama is only ever contacted on the local computer.  If Ollama is not running
or the Qwen model is not installed, the card stays usable with Tesseract and a
clear message explains what is missing.

The fast vision model is ``qwen3-vl:2b-instruct``.  The plain
``qwen3-vl:2b`` tag in Ollama is the thinking variant: it produces long
reasoning on every request and is far too slow on a CPU-only computer.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import cv2

from .card_reader import (
    Card,
    PunchRow,
    SLOT_COUNT,
    SLOT_LABELS,
    TIME_RE,
    _rotate_gray,
    normalize_time,
    parse_date,
)

DEFAULT_MODEL = "qwen3-vl:2b-instruct"
DEFAULT_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_TIMEOUT = 180.0
MAX_IMAGE_SIDE = 1400

SYSTEM_PROMPT = (
    "You read printed punch-clock time cards carefully. "
    "Only report what is visible in the image. Never guess. Reply with JSON only."
)


class QwenError(RuntimeError):
    """A Qwen/Ollama request failed or returned unusable output."""


class QwenUnavailable(QwenError):
    """Ollama is not reachable or the vision model is not installed."""


@dataclass
class QwenResponse:
    content: str
    model: str
    elapsed_seconds: float


def _base_url() -> str:
    url = os.environ.get("TIMECARD_OLLAMA_URL", DEFAULT_BASE_URL).strip()
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    url = url.rstrip("/")
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise QwenError(
            "Qwen is only allowed to talk to Ollama on this computer "
            f"(got {host or url!r})."
        )
    return url


def _timeout() -> float:
    raw = os.environ.get("TIMECARD_QWEN_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT
    return max(15.0, min(value, 1800.0))


def flagged_slots(row: PunchRow) -> list[int]:
    """Slots on a flagged row that Qwen should re-read."""
    slots = [
        index
        for index, label in enumerate(SLOT_LABELS)
        if any(label in flag for flag in row.flags)
    ]
    if not slots and row.flags:
        return list(range(SLOT_COUNT))
    return slots


class OllamaClient:
    """Tiny JSON client for the local Ollama HTTP API."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
        urlopen: Optional[Callable[..., object]] = None,
    ) -> None:
        self.base_url = (base_url or _base_url()).rstrip("/")
        parsed = urllib.parse.urlparse(self.base_url)
        if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            raise QwenError("Qwen is only allowed to talk to Ollama on this computer.")
        self.timeout = timeout if timeout is not None else _timeout()
        self._urlopen = urlopen or urllib.request.urlopen

    def _request(
        self,
        path: str,
        payload: Optional[dict] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        method = "GET"
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
            method = "POST"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        wait = self.timeout if timeout is None else timeout
        try:
            with self._urlopen(request, timeout=wait) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    exc.close()
                except Exception:  # noqa: BLE001
                    pass
            raise QwenError(
                f"Ollama returned HTTP {exc.code} for {path}: {detail or exc.reason}"
            ) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise QwenError(
                f"Ollama did not answer within {int(wait)} seconds. "
                "Close other heavy programs and try the Qwen re-check again."
            ) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise QwenError(
                    f"Ollama did not answer within {int(wait)} seconds."
                ) from exc
            raise QwenUnavailable(
                "Ollama is not running on this computer. Start the Ollama app "
                "(or run 'ollama serve') and try the Qwen re-check again."
            ) from exc
        except OSError as exc:
            raise QwenUnavailable(
                "Could not connect to Ollama on this computer. Start the Ollama "
                "app and try the Qwen re-check again."
            ) from exc
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise QwenError("Ollama returned something that was not JSON.") from exc
        if not isinstance(value, dict):
            raise QwenError("Ollama returned an unexpected response.")
        if value.get("error"):
            raise QwenError(f"Ollama error: {value['error']}")
        return value

    def list_models(self) -> list[str]:
        data = self._request("/api/tags", timeout=min(10.0, self.timeout))
        models = data.get("models") or []
        names: list[str] = []
        if isinstance(models, list):
            for item in models:
                if isinstance(item, dict):
                    name = item.get("name")
                    if isinstance(name, str) and name:
                        names.append(name)
        return names

    def choose_model(self, preferred: Optional[str] = None) -> str:
        try:
            installed = self.list_models()
        except QwenUnavailable:
            raise
        except QwenError:
            raise
        candidates: list[str] = []
        for candidate in (
            preferred,
            os.environ.get("TIMECARD_QWEN_MODEL", "").strip() or None,
            DEFAULT_MODEL,
        ):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        for candidate in candidates:
            if candidate in installed:
                return candidate
            for name in installed:
                if name.startswith(candidate + "-"):
                    return name
        if preferred:
            raise QwenUnavailable(
                f"The Qwen model {preferred!r} is not installed in Ollama. "
                f"Run: ollama pull {preferred}"
            )
        thinking_only = "qwen3-vl:2b" in installed
        hint = (
            " The installed qwen3-vl:2b is the slow thinking variant; use the "
            "instruct variant for this computer."
            if thinking_only
            else ""
        )
        raise QwenUnavailable(
            f"The local Qwen vision model {DEFAULT_MODEL!r} is not installed in "
            f"Ollama. Run: ollama pull {DEFAULT_MODEL}.{hint}"
        )

    def chat(
        self,
        model: str,
        prompt: str,
        image_b64: Optional[str] = None,
        *,
        timeout: Optional[float] = None,
    ) -> QwenResponse:
        message: dict = {"role": "user", "content": prompt}
        if image_b64:
            message["images"] = [image_b64]
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                message,
            ],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0, "num_predict": 220},
        }
        started = time.time()
        data = self._request("/api/chat", payload, timeout=timeout)
        elapsed = time.time() - started
        message_data = data.get("message")
        content = ""
        if isinstance(message_data, dict):
            raw = message_data.get("content")
            if isinstance(raw, str):
                content = raw
        if not content.strip():
            thinking = ""
            if isinstance(message_data, dict) and isinstance(
                message_data.get("thinking"), str
            ):
                thinking = message_data["thinking"].strip()
            if thinking:
                raise QwenError(
                    "Qwen spent its answer budget thinking and returned no JSON. "
                    f"Install the instruct model ({DEFAULT_MODEL})."
                )
            raise QwenError("Qwen returned an empty answer.")
        return QwenResponse(content=content, model=model, elapsed_seconds=elapsed)


def _prepare_image_b64(
    image_path: str | os.PathLike, skew: float = 0.0
) -> str:
    """Load the card, undo any deskew rotation, and encode it for Ollama."""
    gray = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise QwenError(f"Cannot open card image for Qwen re-check: {image_path}")
    if abs(skew) > 0.05:
        gray = _rotate_gray(gray, skew)
    height, width = gray.shape[:2]
    longest = max(height, width)
    if longest > MAX_IMAGE_SIDE:
        scale = MAX_IMAGE_SIDE / float(longest)
        gray = cv2.resize(
            gray,
            (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    ok, buffer = cv2.imencode(".png", gray)
    if not ok:
        raise QwenError("Could not prepare the card image for Qwen.")
    return base64.b64encode(buffer.tobytes()).decode("ascii")


def _row_prompt(flagged_rows: list[PunchRow]) -> str:
    dates = [row.date for row in flagged_rows]
    row_examples = ", ".join(
        f'{{"date":"{date}","times":["HH:MM","HH:MM","HH:MM","HH:MM"]}}'
        for date in dates
    )
    return (
        "This image is a printed punch-clock time card. Each row has a printed "
        "date followed by four printed time columns in this order: "
        "IN #1, OUT #1, IN #2, OUT #2.\n"
        f"Read ONLY these flagged date rows: {', '.join(dates)}.\n"
        "Use 24-hour HH:MM. If a time cell is blank, missing, unreadable, or not "
        "a time, use null. Do not copy a time from another row. Do not guess.\n"
        "Return JSON only in exactly this shape:\n"
        '{"rows":[' + row_examples + "]}"
    )


def _clean_json_content(content: str) -> str:
    text = content.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


def _parse_times(value: object) -> tuple[list[Optional[str]], list[str]]:
    notes: list[str] = []
    out: list[Optional[str]] = [None] * SLOT_COUNT
    if not isinstance(value, (list, tuple)):
        notes.append("Qwen did not return a list of times")
        return out, notes
    for index in range(min(len(value), SLOT_COUNT)):
        item = value[index]
        label = SLOT_LABELS[index]
        if item is None:
            continue
        if not isinstance(item, str):
            notes.append(f"Qwen gave an invalid value for {label}: {item!r}")
            continue
        raw = item.strip()
        if raw == "" or raw.lower() in ("null", "none", "n/a", "-", "--:--"):
            continue
        normal = normalize_time(raw)
        if normal is None:
            matches = list(TIME_RE.finditer(raw))
            if len(matches) == 1:
                normal = normalize_time(matches[0].group(0))
        if normal is None:
            notes.append(f"Qwen gave an invalid time for {label}: {raw!r}")
            continue
        out[index] = normal
    if len(value) < SLOT_COUNT:
        notes.append(f"Qwen returned only {len(value)} time column(s)")
    return out, notes


def _parse_rows(
    content: str, flagged_rows: list[PunchRow]
) -> tuple[dict[str, list[Optional[str]]], dict[str, str]]:
    """Parse Qwen JSON into ``{date: slots}`` and ``{date: note}``."""
    try:
        data = json.loads(_clean_json_content(content))
    except ValueError as exc:
        raise QwenError(
            f"Qwen's answer was not valid JSON ({exc}). Nothing was changed."
        ) from exc
    if not isinstance(data, dict):
        raise QwenError("Qwen's answer was not a JSON object. Nothing was changed.")
    rows_value = data.get("rows")
    if not isinstance(rows_value, list):
        raise QwenError("Qwen's answer did not contain a 'rows' list.")
    wanted = {row.date for row in flagged_rows}
    parsed: dict[str, list[Optional[str]]] = {}
    notes: dict[str, list[str]] = {}
    for item in rows_value:
        if not isinstance(item, dict):
            continue
        raw_date = item.get("date")
        if not isinstance(raw_date, str):
            continue
        date_parsed = parse_date(raw_date) or parse_date(raw_date.strip())
        date = date_parsed[0] if date_parsed else raw_date.strip()
        if date not in wanted:
            continue
        times_value = item.get("times")
        if times_value is None:
            times_value = item.get("slots")
        slots, row_notes = _parse_times(times_value)
        parsed[date] = slots
        if row_notes:
            notes[date] = row_notes
    return parsed, notes


def _has_flagged_rows(card: Card) -> bool:
    return any(row.flags for row in card.rows)


def recheck_card(
    card: Card,
    image_path: Optional[str | os.PathLike] = None,
    *,
    model: Optional[str] = None,
    client: Optional[OllamaClient] = None,
    timeout: Optional[float] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> Card:
    """Ask local Qwen to re-read flagged rows of ``card``.

    Results are stored in each row's ``qwen_slots`` and the card's
    ``qwen_model`` / ``qwen_error`` / ``qwen_notes`` fields.  The working
    ``slots`` are never changed here, so nothing is overwritten silently.
    """
    def report(message: str) -> None:
        if progress:
            progress(message)

    for row in card.rows:
        row.qwen_slots = None
        row.qwen_note = None
    card.qwen_model = None
    card.qwen_error = None
    card.qwen_notes = []

    flagged_rows = [row for row in card.rows if row.flags]
    if not flagged_rows:
        card.qwen_notes.append("No flagged rows; Qwen was not needed.")
        return card

    source = image_path if image_path is not None else card.path
    try:
        if client is None:
            client = OllamaClient()
        report("Checking Ollama and the local Qwen model…")
        chosen = client.choose_model(model)
        card.qwen_model = chosen
        report("Preparing the card image for Qwen (stays on this computer)…")
        image_b64 = _prepare_image_b64(source, card.skew)
        report(
            f"Qwen is re-reading {len(flagged_rows)} flagged row(s) locally. "
            "This can take a minute or two on a CPU-only computer…"
        )
        response = client.chat(
            chosen,
            _row_prompt(flagged_rows),
            image_b64,
            timeout=timeout if timeout is not None else _timeout(),
        )
        parsed, notes = _parse_rows(response.content, flagged_rows)
    except QwenError as exc:
        card.qwen_error = str(exc)
        card.qwen_notes.append(f"Qwen re-check did not run: {exc}")
        return card
    except Exception as exc:  # noqa: BLE001 - keep Tesseract reading usable
        card.qwen_error = f"Qwen re-check failed: {exc}"
        card.qwen_notes.append(card.qwen_error)
        return card

    for row in flagged_rows:
        slots = parsed.get(row.date)
        if slots is None:
            row.qwen_note = "Qwen did not return this row"
            card.qwen_notes.append(f"{row.date}: Qwen did not return this row.")
            continue
        row.qwen_slots = slots
        row.qwen_note = "; ".join(notes.get(row.date, [])) or None
        if row.qwen_note:
            card.qwen_notes.append(f"{row.date}: {row.qwen_note}")
    report(
        f"Qwen re-check finished for {len(flagged_rows)} flagged row(s). "
        "Nothing was changed automatically."
    )
    return card


def use_qwen_readings(card: Card) -> int:
    """Explicitly adopt Qwen readings on flagged cells that Qwen filled in.

    This is only called when the user chooses Qwen's readings (for example the
    ``--use-qwen`` command-line flag or the review dialog).  Blank Qwen cells
    never erase a Tesseract reading.  Returns the number of changed cells.
    """
    changed = 0
    for row in card.rows:
        if row.qwen_slots is None:
            continue
        touched = False
        for slot in flagged_slots(row):
            value = row.qwen_slots[slot]
            if value is None or value == row.slots[slot]:
                continue
            row.slots[slot] = value
            label = SLOT_LABELS[slot]
            row.flags = [
                flag
                for flag in row.flags
                if label not in flag
                and flag not in ("times out of order", "no punches read")
            ]
            changed += 1
            touched = True
        if touched:
            values = [value for value in row.slots if value is not None]
            if len(values) > 1 and values != sorted(values):
                row.flags.append("times out of order")
            if not values:
                row.flags.append("no punches read")
    return changed


def qwen_status() -> tuple[bool, str]:
    """Return ``(available, message)`` without changing any card."""
    try:
        client = OllamaClient()
        model = client.choose_model()
    except QwenError as exc:
        return False, str(exc)
    return True, f"Local Qwen model ready: {model}"
