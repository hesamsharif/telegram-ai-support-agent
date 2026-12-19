"""Live dual-client runner: Telethon Userbot (groups + DMs) + Control Approval Bot."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import random
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from telethon import TelegramClient, events
from telethon.errors import MessageNotModifiedError
from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.functions.photos import DeletePhotosRequest, UploadProfilePhotoRequest
from telethon.tl.types import InputPhoto, ReactionEmoji, User

from src.config import Config
from src.database import PendingDraft, SupportDatabase
from src.rag_engine import SupportBrain

logger = logging.getLogger(__name__)
_TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))


def has_replied_today(msgs: list[Any], now: datetime | None = None) -> bool:
    """Return True if the supporter already sent an outgoing message in this chat today (Tehran time)."""
    ref_now = now.astimezone(_TEHRAN_TZ) if now else datetime.now(_TEHRAN_TZ)
    today = ref_now.date()
    for m in msgs:
        if not getattr(m, "out", False):
            continue
        dt = getattr(m, "date", None)
        if dt is None:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt.astimezone(_TEHRAN_TZ).date() == today:
            return True
    return False


def is_off_hours_tehran(now: datetime | None = None, *, start_hour: int = 23, end_hour: int = 8) -> bool:
    """Return True during off-hours (23:00 <= time < 08:00 Tehran time)."""
    ref = now.astimezone(_TEHRAN_TZ) if now else datetime.now(_TEHRAN_TZ)
    hour = ref.hour
    if start_hour > end_hour:
        return hour >= start_hour or hour < end_hour
    return start_hour <= hour < end_hour


async def sync_night_avatar(
    client: TelegramClient,
    db: SupportDatabase,
    closed_avatar_path: Path,
    *,
    now: datetime | None = None,
    on_db_mutated: Any | None = None,
) -> str:
    """Switch to the off-hours avatar at 23:00 Tehran and remove only that temporary photo at 08:00."""
    should_be_closed = is_off_hours_tehran(now)
    is_active = db.get_meta("night_avatar_active", "0") == "1"
    saved_photo_id = db.get_meta("night_avatar_photo_id", "") or ""

    if should_be_closed and not is_active:
        if not closed_avatar_path.exists():
            logger.warning("Off-hours avatar missing at %s", closed_avatar_path)
            return "missing"
        uploaded = await client.upload_file(str(closed_avatar_path))
        res = await client(UploadProfilePhotoRequest(file=uploaded))
        photo_id = str(getattr(getattr(res, "photo", None), "id", "") or "")
        db.set_meta("night_avatar_active", "1")
        db.set_meta("night_avatar_photo_id", photo_id)
        if on_db_mutated:
            on_db_mutated()
        logger.info("Activated off-hours (closed) profile photo (photo_id=%s)", photo_id)
        return "activated"

    if not should_be_closed and is_active:
        photos = list(await client.get_profile_photos("me", limit=5))
        target_photo: Any = None
        if saved_photo_id:
            for p in photos:
                if str(getattr(p, "id", "")) == saved_photo_id:
                    target_photo = p
                    break
        if target_photo is None and len(photos) >= 2:
            target_photo = photos[0]
        if target_photo is not None and len(photos) >= 2:
            await client(
                DeletePhotosRequest(
                    id=[
                        InputPhoto(
                            id=target_photo.id,
                            access_hash=target_photo.access_hash,
                            file_reference=target_photo.file_reference,
                        )
                    ]
                )
            )
            logger.info("Restored main profile photo by removing temporary off-hours photo (id=%s)", target_photo.id)
        db.set_meta("night_avatar_active", "0")
        db.set_meta("night_avatar_photo_id", "")
        if on_db_mutated:
            on_db_mutated()
        return "restored"

    return "noop"

_NON_THANKS_HINTS = (
    "?",
    "؟",
    "ممنون میشم",
    "سپاسگزار میشم",
    "چرا",
    "چطور",
    "چجوری",
    "مشکل",
    "ارور",
    "خطا",
    "نمیشه",
    "نمیتونم",
    "نمیاد",
    "راه حل",
    "راهنمایی",
    "سوال",
    "کمک",
    "فایل",
    "لینک",
    "دانلود",
    "نصب",
    "ولی",
    "فقط",
    "اما",
    "هنوز",
)

_THANKS_WORDS = (
    "ممنون",
    "مرسی",
    "سپاس",
    "تشکر",
    "متشکر",
    "مچکر",
    "دمت گرم",
    "دمتون گرم",
    "دستت درد نکنه",
    "دستتون درد نکنه",
    "لطف کرد",
    "زحمت کشید",
    "خدا خیر",
    "فدات",
    "قربونت",
    "thanks",
    "thank you",
    "thx",
    "ty",
)

_APPRECIATION_EMOJIS = set("🙏❤️❤🌹🌸👍👌💐✨🌱💙💚💜💛🤍🩵🫶👏🤝😊")


def _normalize_persian(text: str) -> str:
    return (
        text.replace("ي", "ی")
        .replace("ك", "ک")
        .replace("\u200c", " ")
        .strip()
        .lower()
    )


def is_pure_thank_you(text: str) -> bool:
    """Return True only when the message is a short pure thank-you with no question or problem."""
    norm = " ".join(_normalize_persian(text).split())
    if not norm or len(norm) > 90:
        return False
    if any(hint in norm for hint in _NON_THANKS_HINTS):
        return False
    if any(word in norm for word in _THANKS_WORDS):
        return True
    stripped = "".join(ch for ch in norm if not ch.isspace() and ch not in ".,!،؛")
    return bool(stripped) and all(ch in _APPRECIATION_EMOJIS for ch in stripped)


async def react_to_message(client: TelegramClient, peer: Any, msg_id: int, emoticon: str = "\u2764") -> bool:
    """Send or clear an emoji reaction on a Telegram message (idempotent on MessageNotModifiedError)."""
    if emoticon == "":
        try:
            await client(SendReactionRequest(peer=peer, msg_id=int(msg_id), reaction=[]))
            return True
        except MessageNotModifiedError:
            return True
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return True
            logger.warning("Failed to clear reaction on msg %s: %s", msg_id, exc)
            return False

    candidates = ["\u2764", "\u2764\ufe0f"] if emoticon in {"\u2764", "\u2764\ufe0f"} else [emoticon]
    last_exc: Exception | None = None
    for emo in candidates:
        try:
            await client(
                SendReactionRequest(
                    peer=peer,
                    msg_id=int(msg_id),
                    reaction=[ReactionEmoji(emoticon=emo)],
                )
            )
            return True
        except MessageNotModifiedError:
            return True
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return True
            last_exc = exc
    logger.warning("Failed to send reaction %s to msg %s: %s", emoticon, msg_id, last_exc)
    return False


def _describe_message_media(msg: Any) -> str:
    """Return a concise Persian media tag if the Telegram message contains media."""
    if getattr(msg, "photo", None):
        return "[تصویر]"
    if getattr(msg, "voice", None):
        return "[ویس]"
    if getattr(msg, "video", None):
        return "[ویدیو]"
    if getattr(msg, "document", None):
        return "[فایل]"
    return ""


async def inspect_and_draft_chat(
    client: TelegramClient,
    config: Config,
    db: SupportDatabase,
    brain: SupportBrain,
    target: str | int,
    *,
    history_limit: int = 12,
) -> dict[str, Any]:
    """Fetch recent DM messages for a user/chat, draft a reply with SupportBrain, and save PendingDraft."""
    lookup: str | int = target
    if isinstance(target, str):
        stripped = target.strip()
        if stripped.lstrip("-").isdigit():
            lookup = int(stripped)
        else:
            lookup = stripped

    entity = await client.get_entity(lookup)
    msgs = list(await client.get_messages(entity, limit=history_limit))
    msgs.reverse()

    recent_messages: list[dict[str, Any]] = []
    transcript_lines: list[str] = []
    unanswered_incoming: list[Any] = []
    all_incoming: list[Any] = []

    for m in msgs:
        text = (getattr(m, "raw_text", None) or "").strip()
        media_tag = _describe_message_media(m)
        is_out = bool(getattr(m, "out", False))
        sender_label = "پشتیبان" if is_out else "کاربر"
        date_obj = getattr(m, "date", None)
        date_iso = date_obj.isoformat() if date_obj else ""

        recent_messages.append(
            {
                "id": int(m.id),
                "sender": sender_label,
                "date": date_iso,
                "text": text,
                "media": media_tag,
            }
        )
        display_part = f"{text} {media_tag}".strip() or "[پیام بدون متن]"
        transcript_lines.append(f"{sender_label}: {display_part}")

        if is_out:
            unanswered_incoming = []
        else:
            unanswered_incoming.append(m)
            all_incoming.append(m)

    already_replied = len(unanswered_incoming) == 0
    target_msgs = unanswered_incoming if unanswered_incoming else (all_incoming[-1:] if all_incoming else [])

    q_parts: list[str] = []
    photo_msg: Any = None
    for m in target_msgs:
        t = (getattr(m, "raw_text", None) or "").strip()
        tag = _describe_message_media(m)
        if t:
            q_parts.append(f"{t} {tag}".strip() if tag else t)
        elif tag:
            q_parts.append(tag)
        if getattr(m, "photo", None):
            photo_msg = m

    question_text = "\n".join(q_parts).strip() or "[پیام متنی یافت نشد]"
    reply_to_msg_id = int(target_msgs[-1].id) if target_msgs else 0

    img_bytes: bytes | None = None
    has_photo = photo_msg is not None
    if photo_msg is not None:
        img_bytes = await photo_msg.download_media(file=bytes)

    first_name = getattr(entity, "first_name", "") or ""
    last_name = getattr(entity, "last_name", "") or ""
    username = getattr(entity, "username", "") or ""
    student_name = f"{first_name} {last_name}".strip() or (f"@{username}" if username else str(entity.id))
    chat_id = int(entity.id)

    transcript = "\n".join(transcript_lines)
    chat_context = (
        f"DM with {student_name} (@{username}). Manual review requested by supporter — "
        f"draft the best natural Persian reply matching the conversation.\n"
        f"Recent conversation:\n{transcript}"
    )

    greeted_today = has_replied_today(msgs)
    decision = await asyncio.to_thread(
        brain.answer_question,
        question_text,
        image_bytes=img_bytes,
        chat_context=chat_context,
        already_greeted_today=greeted_today,
    )

    draft = PendingDraft(
        draft_id=uuid.uuid4().hex[:10],
        chat_id=chat_id,
        chat_title="DM",
        is_dm=True,
        reply_to_msg_id=reply_to_msg_id,
        student_name=student_name,
        question_text=question_text,
        has_image=has_photo,
        draft_reply=decision.draft_reply,
        confidence=decision.confidence,
        category=decision.matched_category,
        reasoning=decision.reasoning,
    )
    db.save_draft(draft)

    return {
        "chat_id": chat_id,
        "student_name": student_name,
        "username": username,
        "already_replied": already_replied,
        "recent_messages": recent_messages,
        "decision": {
            "is_support_question": decision.is_support_question,
            "confidence": decision.confidence,
            "matched_category": decision.matched_category,
            "detected_app": decision.detected_app,
            "needs_human": decision.needs_human,
            "reasoning": decision.reasoning,
            "draft_reply": decision.draft_reply,
            "recommended_forwards": decision.recommended_forwards,
        },
        "draft": draft,
    }


class ControlBot:
    """Telegram Bot API long-polling controller for approving, editing, and learning."""

    def __init__(
        self,
        config: Config,
        db: SupportDatabase,
        brain: SupportBrain,
        send_reply_callback: Any,
        check_chat_callback: Any | None = None,
        list_unread_callback: Any | None = None,
        on_db_mutated: Any | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.brain = brain
        self.send_reply_callback = send_reply_callback
        self.check_chat_callback = check_chat_callback
        self.list_unread_callback = list_unread_callback
        self.on_db_mutated = on_db_mutated
        self.base_url = f"https://api.telegram.org/bot{config.control_bot_token}"
        self._http = httpx.AsyncClient(timeout=40.0, proxy=config.proxy_url)
        self._offset = 0
        self._awaiting_edit: dict[int, str] = {}  # control_msg_id -> draft_id
        self.webapp_url: str = ""

    async def close(self) -> None:
        await self._http.aclose()

    async def set_webapp_url(self, url: str, *, notify_admin: bool = True) -> None:
        """Register Telegram Chat Menu Button and optionally notify admin with an inline WebApp launch button."""
        self.webapp_url = url.rstrip("/")
        assert self.config.admin_telegram_id is not None
        menu_btn = {
            "type": "web_app",
            "text": "📱 پنل پشتیبانی",
            "web_app": {"url": self.webapp_url},
        }
        for aid in self.config.allowed_admin_ids:
            try:
                await self._api("setChatMenuButton", {"chat_id": aid, "menu_button": menu_btn})
            except Exception:
                pass
        await self._api("setChatMenuButton", {"menu_button": menu_btn})
        if notify_admin:
            await self._api(
                "sendMessage",
                {
                    "chat_id": self.config.admin_telegram_id,
                    "text": "🌐 <b>پنل وب‌اپ پشتیبانی آماده است!</b>\nاز دکمه زیر یا دکمه <b>📱 پنل پشتیبانی</b> کنار کادر تایپ استفاده کنید:",
                    "parse_mode": "HTML",
                    "reply_markup": {
                        "inline_keyboard": [
                            [{"text": "📱 باز کردن پنل پشتیبانی", "web_app": {"url": self.webapp_url}}]
                        ]
                    },
                },
            )

    def get_mode(self) -> str:
        return self.db.get_meta("mode", self.config.default_mode) or "approve"

    def set_mode(self, mode: str) -> None:
        self.db.set_meta("mode", mode)

    async def _api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._http.post(f"{self.base_url}/{method}", json=payload)
        return resp.json()

    async def send_approval_card(self, draft: PendingDraft) -> None:
        assert self.config.admin_telegram_id is not None
        source_badge = "👤 پیوی" if draft.is_dm else f"👥 گروه ({html.escape(draft.chat_title)})"
        img_badge = " 🖼 [دارای اسکرین‌شات]" if draft.has_image else ""
        conf_pct = int(round(draft.confidence * 100))

        text = (
            f"📩 <b>سوال جدید</b> | {source_badge}\n"
            f"🙋‍♂️ <b>کاربر:</b> {html.escape(draft.student_name)}{img_badge}\n"
            f"❓ <b>سوال:</b>\n{html.escape(draft.question_text[:600])}\n\n"
            f"🏷 <b>دسته:</b> {html.escape(draft.category)} | 🎯 <b>اطمینان:</b> {conf_pct}%\n"
            f"💬 <b>پیشنهاد پاسخ:</b>\n<blockquote>{html.escape(draft.draft_reply)}</blockquote>"
        )
        keyboard_rows = [
            [
                {"text": "✅ تایید و ارسال", "callback_data": f"approve:{draft.draft_id}"},
                {"text": "❌ رد", "callback_data": f"reject:{draft.draft_id}"},
            ],
            [
                {"text": "✏️ ارسال متن خودم", "callback_data": f"edit:{draft.draft_id}"},
            ],
        ]
        if self.webapp_url:
            keyboard_rows.append(
                [
                    {
                        "text": "📱 باز کردن در پنل (عکس/ویدیو/فروارد)",
                        "web_app": {"url": f"{self.webapp_url}?chat={draft.chat_id}"},
                    }
                ]
            )
        reply_markup = {"inline_keyboard": keyboard_rows}
        await self._api(
            "sendMessage",
            {
                "chat_id": self.config.admin_telegram_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
            },
        )

    async def notify_auto_sent(self, draft: PendingDraft) -> None:
        assert self.config.admin_telegram_id is not None
        source_badge = "👤 پیوی" if draft.is_dm else f"👥 {html.escape(draft.chat_title)}"
        conf_pct = int(round(draft.confidence * 100))
        text = (
            f"🤖 <b>پاسخ خودکار ارسال شد</b> ({conf_pct}%)\n"
            f"{source_badge} | {html.escape(draft.student_name)}\n"
            f"❓ {html.escape(draft.question_text[:200])}\n"
            f"💬 {html.escape(draft.draft_reply[:300])}"
        )
        await self._api(
            "sendMessage",
            {"chat_id": self.config.admin_telegram_id, "text": text, "parse_mode": "HTML"},
        )

    async def _handle_command(self, chat_id: int, text: str) -> None:
        cmd = text.strip()
        if cmd in {"/start", "/panel", "/app"}:
            if self.webapp_url:
                await self._api(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": "📱 برای مدیریت پیوی‌ها، ارسال عکس و ویدیو و فروارد، پنل وب‌اپ را باز کنید:",
                        "reply_markup": {
                            "inline_keyboard": [
                                [{"text": "📱 باز کردن پنل پشتیبانی", "web_app": {"url": self.webapp_url}}]
                            ]
                        },
                    },
                )
            else:
                await self._api("sendMessage", {"chat_id": chat_id, "text": "⏳ پنل وب‌اپ هنوز در حال راه‌اندازی است، چند لحظه دیگر امتحان کنید."})
        elif cmd == "/mode approve":
            self.set_mode("approve")
            if self.on_db_mutated:
                self.on_db_mutated()
            await self._api("sendMessage", {"chat_id": chat_id, "text": "✅ حالت روی نیمه‌خودکار (تایید قبل از ارسال) تنظیم شد."})
        elif cmd == "/mode auto":
            self.set_mode("auto")
            if self.on_db_mutated:
                self.on_db_mutated()
            await self._api("sendMessage", {"chat_id": chat_id, "text": "✅ حالت روی تمام‌خودکار تنظیم شد (موارد نامطمئن همچنان برای تایید ارسال می‌شن)."})
        elif cmd == "/status":
            st = self.db.get_stats()
            await self._api(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": (
                        f"📊 وضعیت ایجنت پشتیبانی\n"
                        f"• حالت فعلی: {self.get_mode()}\n"
                        f"• تعداد موارد دیتابیس: {st['total_entries']}\n"
                        f"• پاسخ‌های ارسالی: {st['sent_replies_count']}"
                    ),
                },
            )
        elif cmd.startswith("/learn ") and "|" in cmd:
            body = cmd[len("/learn ") :].strip()
            q, a = [p.strip() for p in body.split("|", 1)]
            if q and a:
                self.brain.learn_new_entry(q, a)
                if self.on_db_mutated:
                    self.on_db_mutated()
                await self._api("sendMessage", {"chat_id": chat_id, "text": "✅ مورد جدید به دیتابیس اضافه شد."})
        elif cmd.startswith("/check"):
            target = cmd[len("/check") :].strip()
            if not target:
                await self._api("sendMessage", {"chat_id": chat_id, "text": "لطفاً آیدی یا یوزرنیم را بنویسید، مثلاً:\n/check @editorvafa"})
                return
            if not self.check_chat_callback:
                await self._api("sendMessage", {"chat_id": chat_id, "text": "⚠️ قابلیت بررسی دستی در این حالت فعال نیست."})
                return
            await self._api("sendMessage", {"chat_id": chat_id, "text": f"🔍 در حال بررسی پیام‌های {target} ..."})
            try:
                res = await self.check_chat_callback(target)
                if not res.get("recent_messages"):
                    await self._api("sendMessage", {"chat_id": chat_id, "text": f"پیامی در چت با {target} پیدا نشد."})
                    return
                await self.send_approval_card(res["draft"])
            except Exception as exc:
                await self._api("sendMessage", {"chat_id": chat_id, "text": f"❌ خطا در بررسی {target}: {exc}"})
        elif cmd == "/unread":
            if not self.list_unread_callback:
                await self._api("sendMessage", {"chat_id": chat_id, "text": "⚠️ قابلیت لیست پیام‌های خوانده‌نشده فعال نیست."})
                return
            try:
                items = await self.list_unread_callback()
                if not items:
                    await self._api("sendMessage", {"chat_id": chat_id, "text": "✅ هیچ پیوی خوانده‌نشده‌ای وجود ندارد."})
                    return
                lines = ["📬 پیوی‌های خوانده‌نشده (حداکثر ۱۰ مورد):"]
                for item in items[:10]:
                    uname = f"@{item['username']}" if item.get("username") else str(item["chat_id"])
                    snippet = (item.get("last_text") or "").replace("\n", " ")[:60]
                    lines.append(f"• {item['name']} ({uname}) — {item['unread_count']} خوانده‌نشده\n  «{snippet}»")
                lines.append("\nبرای بررسی و پیشنهاد پاسخ بزنید:\n/check @username")
                await self._api("sendMessage", {"chat_id": chat_id, "text": "\n".join(lines)})
            except Exception as exc:
                await self._api("sendMessage", {"chat_id": chat_id, "text": f"❌ خطا در دریافت خوانده‌نشده‌ها: {exc}"})

    async def poll_forever(self) -> None:
        logger.info("Control Approval Bot polling started (mode=%s).", self.get_mode())
        while True:
            try:
                res = await self._api(
                    "getUpdates",
                    {"offset": self._offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                )
                for upd in res.get("result") or []:
                    self._offset = max(self._offset, int(upd["update_id"]) + 1)

                    if "callback_query" in upd:
                        cq = upd["callback_query"]
                        from_id = cq.get("from", {}).get("id")
                        if from_id not in self.config.allowed_admin_ids:
                            continue
                        data = str(cq.get("data") or "")
                        msg_id = cq.get("message", {}).get("message_id")
                        await self._handle_callback(cq["id"], msg_id, data)

                    elif "message" in upd:
                        msg = upd["message"]
                        from_id = msg.get("from", {}).get("id")
                        if from_id not in self.config.allowed_admin_ids:
                            continue
                        text = str(msg.get("text") or "").strip()
                        if not text:
                            continue

                        reply_to = msg.get("reply_to_message", {}).get("message_id")
                        if reply_to and reply_to in self._awaiting_edit:
                            draft_id = self._awaiting_edit.pop(reply_to)
                            draft = self.db.get_draft(draft_id)
                            if draft and draft.status == "pending":
                                await self.send_reply_callback(draft.chat_id, draft.reply_to_msg_id, text)
                                self.db.update_draft_status(draft_id, "edited_sent")
                                self.db.increment_sent_count()
                                self.brain.learn_new_entry(
                                    draft.question_text,
                                    text,
                                    category=draft.category,
                                )
                                if self.on_db_mutated:
                                    self.on_db_mutated()
                                await self._api(
                                    "sendMessage",
                                    {
                                        "chat_id": from_id,
                                        "text": "✅ پاسخ شما ارسال شد و برای یادگیری آینده در دیتابیس ذخیره شد.",
                                    },
                                )
                            continue

                        if text.startswith("/"):
                            await self._handle_command(from_id, text)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Control Bot poll error: %s", exc)
                await asyncio.sleep(3)

    async def _handle_callback(self, cq_id: str, msg_id: int | None, data: str) -> None:
        if ":" not in data:
            return
        action, draft_id = data.split(":", 1)
        draft = self.db.get_draft(draft_id)
        if not draft or draft.status != "pending":
            await self._api("answerCallbackQuery", {"callback_query_id": cq_id, "text": "این مورد قبلاً پردازش شده."})
            return

        if action == "approve":
            await self.send_reply_callback(draft.chat_id, draft.reply_to_msg_id, draft.draft_reply)
            self.db.update_draft_status(draft_id, "approved_sent")
            self.db.increment_sent_count()
            if self.on_db_mutated:
                self.on_db_mutated()
            await self._api("answerCallbackQuery", {"callback_query_id": cq_id, "text": "✅ ارسال شد!"})
            if msg_id:
                await self._api(
                    "editMessageReplyMarkup",
                    {"chat_id": self.config.admin_telegram_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}},
                )
        elif action == "reject":
            self.db.update_draft_status(draft_id, "rejected")
            if self.on_db_mutated:
                self.on_db_mutated()
            await self._api("answerCallbackQuery", {"callback_query_id": cq_id, "text": "❌ رد شد."})
            if msg_id:
                await self._api(
                    "editMessageReplyMarkup",
                    {"chat_id": self.config.admin_telegram_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}},
                )
        elif action == "edit":
            assert self.config.admin_telegram_id is not None
            prompt_res = await self._api(
                "sendMessage",
                {
                    "chat_id": self.config.admin_telegram_id,
                    "text": "✏️ لطفاً روی همین پیام Reply بزنید و متن اصلاح‌شده خودتان را بفرستید:",
                },
            )
            prompt_msg_id = prompt_res.get("result", {}).get("message_id")
            if prompt_msg_id:
                self._awaiting_edit[int(prompt_msg_id)] = draft_id
            await self._api("answerCallbackQuery", {"callback_query_id": cq_id})


async def run_live_agent(config: Config) -> None:
    """Start Telethon userbot, Control Approval Bot, and Mini App server + HTTPS relay/tunnel."""
    import uvicorn
    from telethon.sessions import StringSession

    from src.cloud_sync import CloudStateSync
    from src.tunnel import CloudflareQuickTunnel, CloudflareWorkerRelay
    from src.webapp import create_webapp

    assert config.telegram_api_id is not None

    cloud_sync = CloudStateSync(
        config.hf_token,
        config.hf_data_repo,
        config.db_path,
        config.style_profile_path,
    )
    if cloud_sync.enabled:
        cloud_sync.download_initial_state()

    with SupportDatabase(config.db_path) as db:
        brain = SupportBrain(config, db)
        session_arg: Any = (
            StringSession(config.telethon_session_string)
            if config.telethon_session_string
            else config.telethon_session
        )
        client = TelegramClient(session_arg, config.telegram_api_id, config.telegram_api_hash)

        def on_db_mutated() -> None:
            cloud_sync.schedule_backup(db)

        monitored_groups: set[int] = set(config.support_group_ids)
        saved_groups_json = db.get_meta("support_group_ids_json")
        if saved_groups_json:
            try:
                monitored_groups.update(int(x) for x in json.loads(saved_groups_json))
            except Exception:
                pass

        def get_monitored_groups() -> set[int]:
            return set(monitored_groups)

        def set_monitored_groups(new_groups: set[int]) -> None:
            monitored_groups.clear()
            monitored_groups.update(int(x) for x in new_groups)
            db.set_meta("support_group_ids_json", json.dumps(sorted(monitored_groups)))

        async def send_reply(chat_id: int, reply_to_msg_id: int, text: str) -> None:
            async with client.action(chat_id, "typing"):
                await asyncio.sleep(random.uniform(2.0, 4.2))
            await client.send_message(chat_id, text, reply_to=reply_to_msg_id or None)

        async def check_chat(target: str) -> dict[str, Any]:
            return await inspect_and_draft_chat(client, config, db, brain, target)

        async def list_unread() -> list[dict[str, Any]]:
            results: list[dict[str, Any]] = []
            async for dialog in client.iter_dialogs():
                if dialog.is_user and dialog.unread_count > 0:
                    entity = dialog.entity
                    if getattr(entity, "bot", False):
                        continue
                    last_msg = dialog.message
                    last_text = (getattr(last_msg, "raw_text", None) or "").strip() if last_msg else ""
                    if not last_text and last_msg:
                        last_text = _describe_message_media(last_msg) or "[پیام]"
                    results.append(
                        {
                            "chat_id": int(dialog.id),
                            "name": dialog.name or str(dialog.id),
                            "username": getattr(entity, "username", "") or "",
                            "unread_count": int(dialog.unread_count),
                            "last_text": last_text,
                        }
                    )
                    if len(results) >= 10:
                        break
            return results

        control_bot = ControlBot(
            config,
            db,
            brain,
            send_reply,
            check_chat_callback=check_chat,
            list_unread_callback=list_unread,
            on_db_mutated=on_db_mutated,
        )

        @client.on(events.NewMessage(incoming=True))
        async def on_new_message(event: events.NewMessage.Event) -> None:
            if event.out:
                return

            is_dm = event.is_private
            chat_id = int(event.chat_id)

            if is_dm and not config.monitor_dms:
                return
            if not is_dm and chat_id not in monitored_groups:
                return

            sender = await event.get_sender()
            if not isinstance(sender, User) or sender.bot:
                return
            if sender.id in config.ignored_user_ids:
                return
            if is_dm and config.ignore_contacts and sender.contact:
                return

            text = (event.raw_text or "").strip()
            has_photo = bool(event.photo)
            if not text and not has_photo:
                return

            if config.auto_like_thanks and not has_photo and is_pure_thank_you(text):
                await asyncio.sleep(random.uniform(1.5, 3.5))
                ok = await react_to_message(client, await event.get_input_chat(), int(event.id), "\u2764")
                try:
                    await client.send_read_acknowledge(chat_id, max_id=int(event.id))
                except Exception:
                    pass
                logger.info("Auto-reacted ❤️ to thank-you message in chat %s (ok=%s)", chat_id, ok)
                return

            img_bytes: bytes | None = None
            if has_photo:
                img_bytes = await event.download_media(file=bytes)

            q_text = text or "[کاربر فقط اسکرین‌شات ارسال کرده است]"
            chat_entity = await event.get_chat()
            chat_title = getattr(chat_entity, "title", None) or "DM"
            student_name = f"{sender.first_name or ''} {sender.last_name or ''}".strip() or str(sender.id)

            greeted_today = False
            try:
                recent_msgs = list(await client.get_messages(chat_id, limit=8))
                greeted_today = has_replied_today(recent_msgs)
            except Exception:
                greeted_today = False

            decision = await asyncio.to_thread(
                brain.answer_question,
                q_text,
                image_bytes=img_bytes,
                chat_context=f"{'DM' if is_dm else 'Group: ' + chat_title}",
                already_greeted_today=greeted_today,
            )

            if not decision.is_support_question:
                if config.auto_like_thanks and decision.is_thank_you:
                    await asyncio.sleep(random.uniform(1.5, 3.5))
                    ok = await react_to_message(client, await event.get_input_chat(), int(event.id), "\u2764")
                    try:
                        await client.send_read_acknowledge(chat_id, max_id=int(event.id))
                    except Exception:
                        pass
                    logger.info("AI-detected thank-you ❤️ reaction in chat %s (ok=%s)", chat_id, ok)
                return

            draft = PendingDraft(
                draft_id=uuid.uuid4().hex[:10],
                chat_id=chat_id,
                chat_title=chat_title,
                is_dm=is_dm,
                reply_to_msg_id=int(event.id),
                student_name=student_name,
                question_text=q_text,
                has_image=has_photo,
                draft_reply=decision.draft_reply,
                confidence=decision.confidence,
                category=decision.matched_category,
                reasoning=decision.reasoning,
            )

            mode = control_bot.get_mode()
            if (
                mode == "auto"
                and not decision.needs_human
                and decision.confidence >= config.auto_send_threshold
                and decision.draft_reply
            ):
                await send_reply(draft.chat_id, draft.reply_to_msg_id, draft.draft_reply)
                draft.status = "auto_sent"
                db.save_draft(draft)
                db.resolve_pending_drafts_for_chat(
                    draft.chat_id,
                    status="auto_sent",
                    exclude_draft_id=draft.draft_id,
                )
                db.increment_sent_count()
                if config.control_bot_send_cards:
                    await control_bot.notify_auto_sent(draft)
            else:
                db.save_draft(draft)
                if config.control_bot_send_cards:
                    await control_bot.send_approval_card(draft)
                else:
                    logger.info("Saved pending draft %s for chat %s (PV card suppressed)", draft.draft_id, chat_id)

        @client.on(events.NewMessage(outgoing=True))
        async def on_outgoing_message(event: events.NewMessage.Event) -> None:
            if not event.is_private:
                return
            cleared = db.resolve_pending_drafts_for_chat(
                int(event.chat_id),
                status="replied_externally",
            )
            if cleared > 0:
                logger.info("Auto-cleared %d pending draft(s) for chat %s after outgoing reply", cleared, int(event.chat_id))
                if on_db_mutated:
                    on_db_mutated()

        await client.start()
        logger.info("Telethon userbot connected. Monitoring DMs=%s, Groups=%s", config.monitor_dms, monitored_groups)

        webapp = create_webapp(
            config,
            db,
            brain,
            client,
            control_bot,
            get_monitored_groups=get_monitored_groups,
            set_monitored_groups=set_monitored_groups,
            on_db_mutated=on_db_mutated,
        )
        uv_config = uvicorn.Config(
            webapp,
            host=config.webapp_host,
            port=config.webapp_port,
            log_level="warning",
        )
        uv_server = uvicorn.Server(uv_config)
        uv_server.install_signal_handlers = lambda: None  # avoid Windows signal conflict inside Telethon loop

        web_task = asyncio.create_task(uv_server.serve())
        poll_task = asyncio.create_task(control_bot.poll_forever())
        sync_task: asyncio.Task[None] | None = (
            asyncio.create_task(cloud_sync.periodic_sync_loop(db)) if cloud_sync.enabled else None
        )
        closed_avatar_path = Path(__file__).resolve().parent.parent / "assets" / "support_avatar_closed.png"

        async def _night_avatar_loop() -> None:
            logger.info("Night avatar scheduler started (23:00-08:00 Tehran)")
            while True:
                try:
                    await sync_night_avatar(client, db, closed_avatar_path, on_db_mutated=on_db_mutated)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Night avatar sync error: %s", exc)
                await asyncio.sleep(60)

        avatar_task = asyncio.create_task(_night_avatar_loop())
        tunnel: CloudflareQuickTunnel | CloudflareWorkerRelay | None = None

        try:
            local_url = f"http://{config.webapp_host}:{config.webapp_port}"
            public_url = config.webapp_public_url

            if public_url and config.relay_secret and config.webapp_enable_tunnel:
                tunnel = CloudflareWorkerRelay(public_url, config.relay_secret, local_url)
                try:
                    await tunnel.start(timeout=20.0)
                except Exception as exc:
                    logger.warning("Cloudflare Worker Relay failed to connect: %s", exc)
            elif not public_url and config.webapp_enable_tunnel:
                tunnel = CloudflareQuickTunnel()
                try:
                    public_url = await tunnel.start(local_url)
                except Exception as exc:
                    logger.warning("Cloudflare Quick Tunnel failed to start: %s", exc)
                    public_url = ""

            if public_url:
                await control_bot.set_webapp_url(
                    public_url,
                    notify_admin=not isinstance(tunnel, CloudflareWorkerRelay),
                )
                logger.info("Mini App live at %s", public_url)

            await client.run_until_disconnected()
        finally:
            if tunnel is not None:
                await tunnel.stop()
            uv_server.should_exit = True
            poll_task.cancel()
            avatar_task.cancel()
            if sync_task is not None:
                sync_task.cancel()
            if cloud_sync.enabled:
                cloud_sync.backup_database_snapshot(db)
            try:
                await web_task
            except Exception:
                pass
            await control_bot.close()
