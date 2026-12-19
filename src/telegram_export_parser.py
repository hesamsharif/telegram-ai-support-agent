"""Parser for Telegram Desktop JSON exports (`result.json`) into Q&A training pairs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MOBILE_RE = re.compile(r"(?:\+?98|0)9\d{9}\b")
_CARD_RE = re.compile(r"\b(?:\d{4}[-\s]?){3}\d{4}\b")
_CODE_RE = re.compile(r"((?:کد|code|otp|رمز)[^\d\n]{0,15})(\d{4,6})\b", re.IGNORECASE)


@dataclass(slots=True)
class RawQAPair:
    """A paired student question + supporter answer extracted from Telegram export."""

    chat_name: str
    chat_type: str  # "group" | "dm"
    question_text: str
    answer_text: str
    student_name: str = ""
    timestamp: str = ""


def flatten_tg_text(text_field: Any) -> str:
    """Flatten Telegram Desktop's string-or-mixed-list `text` field into clean plain text."""
    if isinstance(text_field, str):
        return text_field.strip()
    if isinstance(text_field, list):
        parts: list[str] = []
        for item in text_field:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
        return "".join(parts).strip()
    return ""


def scrub_pii(text: str) -> str:
    """Redact phone numbers, bank card numbers, and verification codes."""
    if not text:
        return ""
    cleaned = _MOBILE_RE.sub("[شماره-حذف-شد]", text)
    cleaned = _CARD_RE.sub("[کارت-حذف-شد]", cleaned)
    cleaned = _CODE_RE.sub(r"\1[کد-حذف-شد]", cleaned)
    return cleaned.strip()


def _is_supporter_message(
    msg: dict[str, Any],
    my_name: str,
    my_id: str,
) -> bool:
    from_name = str(msg.get("from") or "").strip().lower()
    from_id = str(msg.get("from_id") or "").strip().lower()

    if my_id and from_id:
        norm_my_id = my_id.strip().lower()
        if from_id == norm_my_id or from_id == f"user{norm_my_id}" or from_id.lstrip("user") == norm_my_id.lstrip("user"):
            return True
    if my_name and from_name and my_name.strip().lower() in from_name:
        return True
    return False


def _extract_pairs_from_chat(
    chat: dict[str, Any],
    my_name: str,
    my_id: str,
) -> list[RawQAPair]:
    chat_name = str(chat.get("name") or "Unknown Chat")
    raw_type = str(chat.get("type") or "").lower()
    is_dm = "personal_chat" in raw_type or raw_type == "private"
    chat_type = "dm" if is_dm else "group"

    messages = [m for m in (chat.get("messages") or []) if m.get("type") == "message"]
    by_id: dict[int, dict[str, Any]] = {}
    for m in messages:
        mid = m.get("id")
        if isinstance(mid, int):
            by_id[mid] = m

    pairs: list[RawQAPair] = []

    if not is_dm:
        # Group / Supergroup: pair via reply_to_message_id (or immediate previous student msg)
        for idx, msg in enumerate(messages):
            if not _is_supporter_message(msg, my_name, my_id):
                continue
            ans_text = scrub_pii(flatten_tg_text(msg.get("text")))
            if len(ans_text) < 6:
                continue

            reply_id = msg.get("reply_to_message_id")
            q_msg = by_id.get(reply_id) if isinstance(reply_id, int) else None
            if q_msg is None and idx > 0 and not _is_supporter_message(messages[idx - 1], my_name, my_id):
                q_msg = messages[idx - 1]

            if q_msg is None or _is_supporter_message(q_msg, my_name, my_id):
                continue

            q_text = scrub_pii(flatten_tg_text(q_msg.get("text")))
            if q_msg.get("photo") and not q_text:
                q_text = "[اسکرین‌شات خطا / تصویر]"
            elif q_msg.get("photo") and q_text:
                q_text = f"{q_text} [همراه با اسکرین‌شات]"

            if len(q_text) < 4:
                continue

            pairs.append(
                RawQAPair(
                    chat_name=chat_name,
                    chat_type=chat_type,
                    question_text=q_text,
                    answer_text=ans_text,
                    student_name=str(q_msg.get("from") or ""),
                    timestamp=str(msg.get("date") or ""),
                )
            )
        return pairs

    # DM: group consecutive student messages followed by consecutive supporter messages
    i = 0
    while i < len(messages):
        if _is_supporter_message(messages[i], my_name, my_id):
            i += 1
            continue

        q_parts: list[str] = []
        student_name = str(messages[i].get("from") or chat_name)
        while i < len(messages) and not _is_supporter_message(messages[i], my_name, my_id):
            t = scrub_pii(flatten_tg_text(messages[i].get("text")))
            if messages[i].get("photo"):
                t = f"{t} [اسکرین‌شات]".strip()
            if t:
                q_parts.append(t)
            i += 1

        a_parts: list[str] = []
        last_date = ""
        while i < len(messages) and _is_supporter_message(messages[i], my_name, my_id):
            t = scrub_pii(flatten_tg_text(messages[i].get("text")))
            if t:
                a_parts.append(t)
            last_date = str(messages[i].get("date") or "")
            i += 1

        q_text = "\n".join(q_parts).strip()
        a_text = "\n".join(a_parts).strip()
        if len(q_text) >= 4 and len(a_text) >= 6:
            pairs.append(
                RawQAPair(
                    chat_name=chat_name,
                    chat_type="dm",
                    question_text=q_text,
                    answer_text=a_text,
                    student_name=student_name,
                    timestamp=last_date,
                )
            )

    return pairs


def load_telegram_exports(
    input_path: Path,
    my_name: str = "",
    my_id: str = "",
) -> list[RawQAPair]:
    """Load one JSON file or a directory of Telegram Desktop `result.json` exports."""
    if not my_name and not my_id:
        raise ValueError("At least one of `my_name` or `my_id` is required to identify your own replies.")

    json_files: list[Path] = []
    if input_path.is_file():
        json_files = [input_path]
    elif input_path.is_dir():
        json_files = sorted(input_path.rglob("*.json"))
    else:
        raise FileNotFoundError(f"Export path not found: {input_path}")

    all_pairs: list[RawQAPair] = []
    for jf in json_files:
        data = json.loads(jf.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "chats" in data and isinstance(data["chats"], dict):
            chats = data["chats"].get("list") or []
            for chat in chats:
                if isinstance(chat, dict):
                    all_pairs.extend(_extract_pairs_from_chat(chat, my_name, my_id))
        elif isinstance(data, dict) and "messages" in data:
            all_pairs.extend(_extract_pairs_from_chat(data, my_name, my_id))

    return all_pairs
