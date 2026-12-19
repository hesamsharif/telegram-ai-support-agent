"""FastAPI backend for the Telegram Mini App (Web App) support dashboard."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import hmac
import io
import json
import mimetypes
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.config import Config
from src.database import SupportDatabase
from src.kb_builder import is_ai_overloaded_error
from src.rag_engine import SupportBrain

_STATIC_DIR = Path(__file__).resolve().parent / "webapp_static"
_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
_MAX_MEDIA_PREVIEW_BYTES = 25 * 1024 * 1024
_MAX_UPLOAD_BYTES = 100 * 1024 * 1024

_SEARCH_CHAR_MAP = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ئ": "ی",
        "ك": "ک",
        "ة": "ه",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ٱ": "ا",
        "ؤ": "و",
        "۰": "0",
        "۱": "1",
        "۲": "2",
        "۳": "3",
        "۴": "4",
        "۵": "5",
        "۶": "6",
        "۷": "7",
        "۸": "8",
        "۹": "9",
        "٠": "0",
        "١": "1",
        "٢": "2",
        "٣": "3",
        "٤": "4",
        "٥": "5",
        "٦": "6",
        "٧": "7",
        "٨": "8",
        "٩": "9",
    }
)
_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_SEP_RE = re.compile(r"[\u200c-\u200f_\-.,/\\|()]+")
_WS_RE = re.compile(r"\s+")
_ASCII_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,}$")


def normalize_search_text(text: str) -> str:
    """Normalize Persian/Arabic variants, digits, ZWNJ, and punctuation for forgiving search."""
    if not text:
        return ""
    s = text.lower().translate(_SEARCH_CHAR_MAP)
    s = _DIACRITICS_RE.sub("", s)
    s = _SEP_RE.sub(" ", s)
    return _WS_RE.sub(" ", s).strip()


def _is_ordered_subsequence(needle: str, haystack: str) -> bool:
    it = iter(haystack)
    return all(ch in it for ch in needle)


def score_chat_match(
    query: str,
    *,
    name: str,
    username: str = "",
    chat_id: int | str = "",
    phone: str = "",
) -> int:
    """Score how well a chat matches a partial/fuzzy query (0 = no match)."""
    raw_tokens = [tok.lstrip("@") for tok in query.strip().split() if tok.lstrip("@")]
    q_norm = normalize_search_text(" ".join(raw_tokens))
    q_compact = q_norm.replace(" ", "")
    if not q_compact:
        return 0

    name_norm = normalize_search_text(name)
    name_compact = name_norm.replace(" ", "")
    user_norm = normalize_search_text(username.lstrip("@"))
    user_compact = user_norm.replace(" ", "")
    id_str = str(chat_id).strip()
    phone_digits = re.sub(r"\D+", "", phone or "")

    if q_compact == id_str or (user_compact and q_compact == user_compact) or (name_compact and q_compact == name_compact):
        return 100

    if any(
        field.startswith(prefix)
        for field in (name_norm, name_compact, user_norm, user_compact)
        if field
        for prefix in (q_norm, q_compact)
        if prefix
    ):
        return 85

    if (
        q_norm in name_norm
        or q_compact in name_compact
        or (user_norm and (q_norm in user_norm or q_compact in user_compact))
        or (id_str and q_compact in id_str)
        or (phone_digits and q_compact.isdigit() and q_compact in phone_digits)
    ):
        return 70

    combined_norm = f"{name_norm} {user_norm}".strip()
    combined_compact = f"{name_compact} {user_compact}".strip()
    q_tokens = q_norm.split()
    if len(q_tokens) > 1 and all(tok in combined_norm or tok in combined_compact for tok in q_tokens):
        return 60

    if len(q_compact) >= 3:
        if (name_compact and _is_ordered_subsequence(q_compact, name_compact)) or (
            user_compact and _is_ordered_subsequence(q_compact, user_compact)
        ):
            return 40

        candidates = [tok for tok in (name_norm.split() + user_norm.split()) if tok]
        for field in (name_compact, user_compact):
            if field:
                candidates.append(field)
        for cand in candidates:
            if difflib.SequenceMatcher(None, q_compact, cand).ratio() >= 0.72:
                return 35

    return 0


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    admin_telegram_id: int | set[int],
    max_age_seconds: int = 86400,
) -> dict[str, Any]:
    """Verify Telegram WebApp initData HMAC-SHA256 signature and admin user ID."""
    if not init_data or not bot_token:
        raise ValueError("Missing initData or bot token.")

    pairs = parse_qsl(init_data, keep_blank_values=True)
    data_map = dict(pairs)
    received_hash = data_map.pop("hash", "")
    if not received_hash:
        raise ValueError("Missing hash in initData.")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(data_map.items(), key=lambda x: x[0]))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash):
        raise ValueError("Invalid initData signature.")

    if max_age_seconds > 0:
        auth_date_raw = data_map.get("auth_date", "")
        if not auth_date_raw.isdigit():
            raise ValueError("Invalid auth_date.")
        if int(time.time()) - int(auth_date_raw) > max_age_seconds:
            raise ValueError("initData has expired.")

    user_raw = data_map.get("user", "")
    if not user_raw:
        raise ValueError("Missing user payload in initData.")
    try:
        user_obj = json.loads(user_raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Malformed user JSON in initData.") from exc

    uid = int(user_obj.get("id", 0))
    allowed = {int(admin_telegram_id)} if isinstance(admin_telegram_id, int) else {int(x) for x in admin_telegram_id}
    if uid not in allowed:
        raise ValueError("Unauthorized Telegram user.")

    return user_obj


def _session_secret(bot_token: str) -> bytes:
    return hmac.new(b"SessionToken", bot_token.encode("utf-8"), hashlib.sha256).digest()


def create_session_token(bot_token: str, user_id: int, ttl_seconds: int = 43200) -> str:
    """Create an HMAC-signed Bearer token for authenticated Mini App requests."""
    exp_ts = int(time.time()) + ttl_seconds
    payload = f"{int(user_id)}:{exp_ts}"
    sig = hmac.new(_session_secret(bot_token), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_session_token(token: str, bot_token: str, admin_telegram_id: int | set[int]) -> int:
    """Verify an HMAC-signed Bearer token and return the authorized user_id."""
    parts = token.strip().split(":")
    if len(parts) != 3:
        raise ValueError("Malformed session token.")
    uid_raw, exp_raw, sig = parts
    if not uid_raw.isdigit() or not exp_raw.isdigit():
        raise ValueError("Invalid token fields.")
    if int(time.time()) > int(exp_raw):
        raise ValueError("Session token expired.")
    payload = f"{uid_raw}:{exp_raw}"
    expected_sig = hmac.new(_session_secret(bot_token), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, sig):
        raise ValueError("Invalid token signature.")
    uid = int(uid_raw)
    allowed = {int(admin_telegram_id)} if isinstance(admin_telegram_id, int) else {int(x) for x in admin_telegram_id}
    if uid not in allowed:
        raise ValueError("Unauthorized user.")
    return uid


def _media_info(msg: Any) -> tuple[str, str]:
    """Return (media_type, file_name) for a Telethon message."""
    if getattr(msg, "photo", None):
        return ("photo", "photo.jpg")
    if getattr(msg, "voice", None):
        return ("voice", "voice.ogg")
    if getattr(msg, "video", None):
        fname = getattr(getattr(msg, "file", None), "name", None) or "video.mp4"
        return ("video", fname)
    if getattr(msg, "document", None):
        mime = getattr(getattr(msg, "file", None), "mime_type", "") or ""
        fname = getattr(getattr(msg, "file", None), "name", None) or "file"
        if mime.startswith("video/"):
            return ("video", fname)
        if mime.startswith("audio/"):
            return ("voice", fname)
        if mime.startswith("image/"):
            return ("photo", fname)
        return ("document", fname)
    return ("", "")


class AuthRequest(BaseModel):
    init_data: str


class ModeRequest(BaseModel):
    mode: str


class GroupsRequest(BaseModel):
    group_ids: list[int]


class SendTextRequest(BaseModel):
    text: str
    reply_to_msg_id: int | None = None
    draft_id: str | None = None
    learn: bool = False
    question_text: str = ""
    category: str = ""


class ForwardRequest(BaseModel):
    from_chat_id: int | str
    message_ids: list[int]
    drop_author: bool = False


class ReactRequest(BaseModel):
    msg_id: int
    emoticon: str = "\u2764"


class DraftActionRequest(BaseModel):
    action: str
    text: str = ""
    learn: bool = True


class BulkDraftActionRequest(BaseModel):
    action: str


class LearnKBRequest(BaseModel):
    question: str = ""
    answer: str
    category: str = "یادگیری دستی"
    app_name: str = ""
    problem_summary: str = ""
    sample_questions: str = ""
    keywords: str = ""
    recommended_forwards: list[dict[str, Any]] = []


def create_webapp(
    config: Config,
    db: SupportDatabase,
    brain: SupportBrain,
    client: Any,
    control_bot: Any,
    get_monitored_groups: Callable[[], set[int]] | None = None,
    set_monitored_groups: Callable[[set[int]], None] | None = None,
    on_db_mutated: Callable[[], None] | None = None,
) -> FastAPI:
    """Build the FastAPI application for the Telegram Mini App."""
    app = FastAPI(title="Telegram AI Support Mini App", docs_url=None, redoc_url=None)

    def _notify_mutation() -> None:
        if on_db_mutated is not None:
            on_db_mutated()

    avatar_cache: dict[int, tuple[float, bytes | None]] = {}
    dialog_cache: tuple[float, list[dict[str, Any]]] | None = None
    inbox_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
    me_cache: tuple[float, dict[str, Any]] | None = None

    def _invalidate_chat_caches() -> None:
        nonlocal dialog_cache
        dialog_cache = None
        inbox_cache.clear()

    def _entity_display_name(entity: Any, fallback_id: int) -> str:
        first_name = getattr(entity, "first_name", "") or ""
        last_name = getattr(entity, "last_name", "") or ""
        username = getattr(entity, "username", "") or ""
        title = getattr(entity, "title", "") or ""
        return title or f"{first_name} {last_name}".strip() or (f"@{username}" if username else str(fallback_id))

    async def _get_user_dialogs(force_refresh: bool = False) -> list[dict[str, Any]]:
        nonlocal dialog_cache
        now = time.monotonic()
        if not force_refresh and dialog_cache is not None and (now - dialog_cache[0]) < 30.0:
            return dialog_cache[1]

        me = await client.get_me()
        my_id = int(me.id) if me else 0
        items: list[dict[str, Any]] = []
        async for dialog in client.iter_dialogs(limit=600):
            if not dialog.is_user:
                continue
            entity = dialog.entity
            if getattr(entity, "bot", False) or int(dialog.id) == my_id:
                continue
            last_msg = dialog.message
            last_text = (getattr(last_msg, "raw_text", None) or "").strip() if last_msg else ""
            media_type, _ = _media_info(last_msg) if last_msg else ("", "")
            last_date = last_msg.date.isoformat() if (last_msg and getattr(last_msg, "date", None)) else ""
            items.append(
                {
                    "chat_id": int(dialog.id),
                    "name": dialog.name or str(dialog.id),
                    "username": getattr(entity, "username", "") or "",
                    "phone": getattr(entity, "phone", "") or "",
                    "unread_count": int(dialog.unread_count),
                    "last_message": last_text[:120],
                    "last_media": media_type,
                    "last_date": last_date,
                    "is_contact": bool(getattr(entity, "contact", False)),
                }
            )
        dialog_cache = (now, items)
        return items

    async def _search_telegram_contacts(q_text: str) -> list[dict[str, Any]]:
        needle = q_text.strip().lstrip("@")
        if len(needle) < 2:
            return []
        try:
            from telethon.tl.functions.contacts import SearchRequest

            res = await client(SearchRequest(q=needle, limit=20))
        except Exception:
            return []

        me = await client.get_me()
        my_id = int(me.id) if me else 0
        out: list[dict[str, Any]] = []
        for u in getattr(res, "users", []) or []:
            uid = int(getattr(u, "id", 0) or 0)
            if not uid or uid == my_id or getattr(u, "bot", False):
                continue
            out.append(
                {
                    "chat_id": uid,
                    "name": _entity_display_name(u, uid),
                    "username": getattr(u, "username", "") or "",
                    "phone": getattr(u, "phone", "") or "",
                    "unread_count": 0,
                    "last_message": "",
                    "last_media": "",
                    "last_date": "",
                    "is_contact": bool(getattr(u, "contact", False)),
                }
            )
        return out

    if _STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    async def require_admin(request: Request) -> int:
        allowed_ids = config.allowed_admin_ids
        assert allowed_ids
        auth_header = request.headers.get("Authorization", "")
        token_param = request.query_params.get("token", "")
        init_data_header = request.headers.get("X-Telegram-Init-Data", "")

        bearer = ""
        if auth_header.lower().startswith("bearer "):
            bearer = auth_header[7:].strip()
        elif token_param:
            bearer = token_param.strip()

        if bearer:
            try:
                return verify_session_token(bearer, config.control_bot_token, allowed_ids)
            except ValueError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc

        if init_data_header:
            try:
                user_obj = verify_telegram_init_data(
                    init_data_header, config.control_bot_token, allowed_ids
                )
                return int(user_obj["id"])
            except ValueError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc

        raise HTTPException(status_code=401, detail="Authentication required.")

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/")
    async def index() -> Response:
        idx = _STATIC_DIR / "index.html"
        if not idx.exists():
            return JSONResponse({"error": "UI not found"}, status_code=404)
        return FileResponse(
            str(idx),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.post("/api/auth")
    async def auth(body: AuthRequest) -> dict[str, Any]:
        allowed_ids = config.allowed_admin_ids
        assert allowed_ids
        try:
            user_obj = verify_telegram_init_data(
                body.init_data, config.control_bot_token, allowed_ids
            )
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

        token = create_session_token(config.control_bot_token, int(user_obj["id"]))
        return {"token": token, "user": user_obj}

    @app.get("/api/status")
    async def status(_uid: int = Depends(require_admin)) -> dict[str, Any]:
        nonlocal me_cache
        me_info: dict[str, Any] = {}
        now = time.monotonic()
        if me_cache is not None and (now - me_cache[0]) < 300.0:
            me_info = me_cache[1]
        else:
            try:
                if client is not None:
                    me = await client.get_me()
                    if me:
                        me_info = {
                            "id": int(me.id),
                            "first_name": getattr(me, "first_name", "") or "",
                            "username": getattr(me, "username", "") or "",
                        }
                        me_cache = (now, me_info)
            except Exception:
                me_info = {}

        groups = sorted(get_monitored_groups()) if get_monitored_groups else sorted(config.support_group_ids)
        return {
            "mode": control_bot.get_mode() if control_bot else config.default_mode,
            "stats": db.get_stats(),
            "pending_count": len(db.list_pending_drafts(status="pending", limit=100)),
            "account": me_info,
            "monitor_dms": config.monitor_dms,
            "ignore_contacts": config.ignore_contacts,
            "monitored_group_ids": groups,
        }

    @app.post("/api/settings/mode")
    async def update_mode(body: ModeRequest, _uid: int = Depends(require_admin)) -> dict[str, str]:
        mode = body.mode.strip().lower()
        if mode not in {"approve", "auto"}:
            raise HTTPException(status_code=400, detail="Invalid mode.")
        control_bot.set_mode(mode)
        _notify_mutation()
        return {"mode": mode}

    @app.get("/api/groups")
    async def list_groups(_uid: int = Depends(require_admin)) -> dict[str, Any]:
        monitored = get_monitored_groups() if get_monitored_groups else config.support_group_ids
        items: list[dict[str, Any]] = []
        async for dialog in client.iter_dialogs():
            if dialog.is_group:
                gid = int(dialog.id)
                items.append(
                    {
                        "chat_id": gid,
                        "name": dialog.name or str(gid),
                        "is_monitored": gid in monitored,
                        "unread_count": int(dialog.unread_count),
                    }
                )
        return {"groups": items}

    @app.post("/api/settings/groups")
    async def update_groups(body: GroupsRequest, _uid: int = Depends(require_admin)) -> dict[str, Any]:
        new_set = {int(g) for g in body.group_ids}
        if set_monitored_groups:
            set_monitored_groups(new_set)
        _notify_mutation()
        return {"monitored_group_ids": sorted(new_set)}

    @app.get("/api/chats")
    async def list_chats(
        filter: str = Query("all"),
        q: str = Query(""),
        limit: int = Query(35, ge=1, le=100),
        fresh: int = Query(0),
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        q_clean = q.strip()
        if not q_clean:
            cache_key = f"{filter}:{limit}"
            now = time.monotonic()
            cached_inbox = inbox_cache.get(cache_key)
            if not fresh and cached_inbox is not None and (now - cached_inbox[0]) < 12.0:
                return {"chats": cached_inbox[1]}

            me = await client.get_me()
            my_id = int(me.id) if me else 0
            chats: list[dict[str, Any]] = []
            async for dialog in client.iter_dialogs(limit=150):
                if not dialog.is_user:
                    continue
                entity = dialog.entity
                if getattr(entity, "bot", False) or int(dialog.id) == my_id:
                    continue
                if filter == "unread" and dialog.unread_count <= 0:
                    continue

                last_msg = dialog.message
                last_text = (getattr(last_msg, "raw_text", None) or "").strip() if last_msg else ""
                media_type, _ = _media_info(last_msg) if last_msg else ("", "")
                last_date = last_msg.date.isoformat() if (last_msg and getattr(last_msg, "date", None)) else ""
                chats.append(
                    {
                        "chat_id": int(dialog.id),
                        "name": dialog.name or str(dialog.id),
                        "username": getattr(entity, "username", "") or "",
                        "unread_count": int(dialog.unread_count),
                        "last_message": last_text[:120],
                        "last_media": media_type,
                        "last_date": last_date,
                        "is_contact": bool(getattr(entity, "contact", False)),
                    }
                )
                if len(chats) >= limit:
                    break
            inbox_cache[cache_key] = (now, chats)
            return {"chats": chats}

        dialogs = await _get_user_dialogs(force_refresh=bool(fresh))
        scored: list[tuple[int, int, dict[str, Any]]] = []
        seen_ids: set[int] = set()
        for item in dialogs:
            if filter == "unread" and item["unread_count"] <= 0:
                continue
            sc = score_chat_match(
                q_clean,
                name=item["name"],
                username=item["username"],
                chat_id=item["chat_id"],
                phone=item.get("phone", ""),
            )
            if sc > 0:
                seen_ids.add(item["chat_id"])
                scored.append((sc, item["unread_count"], item))

        if filter != "unread":
            for item in await _search_telegram_contacts(q_clean):
                if item["chat_id"] in seen_ids:
                    continue
                sc = max(
                    score_chat_match(
                        q_clean,
                        name=item["name"],
                        username=item["username"],
                        chat_id=item["chat_id"],
                        phone=item.get("phone", ""),
                    ),
                    25,
                )
                seen_ids.add(item["chat_id"])
                scored.append((sc, 0, item))

        scored.sort(key=lambda row: (-row[0], -row[1]))
        result_chats: list[dict[str, Any]] = []
        for _sc, _unr, item in scored[:limit]:
            result_chats.append(
                {
                    "chat_id": item["chat_id"],
                    "name": item["name"],
                    "username": item["username"],
                    "unread_count": item["unread_count"],
                    "last_message": item["last_message"],
                    "last_media": item["last_media"],
                    "last_date": item["last_date"],
                    "is_contact": item["is_contact"],
                }
            )
        return {"chats": result_chats}

    @app.get("/api/chats/resolve")
    async def resolve_chat(target: str = Query(...), _uid: int = Depends(require_admin)) -> dict[str, Any]:
        raw = target.strip()
        if not raw:
            raise HTTPException(status_code=400, detail="عبارت جستجو خالی است.")

        stripped = raw.lstrip("@")
        if raw.lstrip("-").isdigit() or _ASCII_USERNAME_RE.match(stripped):
            lookup: str | int = int(raw) if raw.lstrip("-").isdigit() else raw
            try:
                entity = await client.get_entity(lookup)
                return {
                    "chat_id": int(entity.id),
                    "name": _entity_display_name(entity, int(entity.id)),
                    "username": getattr(entity, "username", "") or "",
                }
            except Exception:
                pass

        best_score = 0
        best_item: dict[str, Any] | None = None
        for item in await _get_user_dialogs():
            sc = score_chat_match(
                raw,
                name=item["name"],
                username=item["username"],
                chat_id=item["chat_id"],
                phone=item.get("phone", ""),
            )
            if sc > best_score:
                best_score = sc
                best_item = item

        if best_item is None:
            for item in await _search_telegram_contacts(raw):
                sc = max(
                    score_chat_match(
                        raw,
                        name=item["name"],
                        username=item["username"],
                        chat_id=item["chat_id"],
                        phone=item.get("phone", ""),
                    ),
                    25,
                )
                if sc > best_score:
                    best_score = sc
                    best_item = item

        if best_item is None:
            raise HTTPException(status_code=404, detail="کاربر پیدا نشد.")

        return {
            "chat_id": best_item["chat_id"],
            "name": best_item["name"],
            "username": best_item["username"],
        }

    @app.get("/api/chats/{chat_id}/messages")
    async def get_chat_messages(
        chat_id: int,
        limit: int = Query(25, ge=1, le=80),
        q: str = Query(""),
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            entity = await client.get_entity(chat_id)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Chat not found: {exc}") from exc

        kwargs: dict[str, Any] = {"limit": limit}
        if q.strip():
            kwargs["search"] = q.strip()
        msgs = list(await client.get_messages(entity, **kwargs))
        msgs.reverse()

        items: list[dict[str, Any]] = []
        for m in msgs:
            media_type, file_name = _media_info(m)
            fwd = getattr(m, "fwd_from", None)
            fwd_title = ""
            if fwd is not None:
                fwd_title = str(getattr(fwd, "from_name", "") or "")
                if not fwd_title and getattr(fwd, "from_id", None) is not None:
                    fwd_title = "کانال/چت"
            reactions_list: list[dict[str, Any]] = []
            my_reacted = False
            m_rx = getattr(m, "reactions", None)
            if m_rx and getattr(m_rx, "results", None):
                for rc in m_rx.results:
                    emo = getattr(getattr(rc, "reaction", None), "emoticon", None)
                    if emo:
                        chosen = getattr(rc, "chosen_order", None) is not None
                        if chosen:
                            my_reacted = True
                        reactions_list.append(
                            {"emoji": emo, "count": int(getattr(rc, "count", 1)), "chosen": chosen}
                        )
            items.append(
                {
                    "id": int(m.id),
                    "is_out": bool(getattr(m, "out", False)),
                    "sender": "پشتیبان" if getattr(m, "out", False) else "کاربر",
                    "date": m.date.isoformat() if getattr(m, "date", None) else "",
                    "text": (getattr(m, "raw_text", None) or "").strip(),
                    "media_type": media_type,
                    "file_name": file_name,
                    "reply_to_msg_id": getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None),
                    "is_forwarded": fwd is not None,
                    "fwd_source_title": fwd_title,
                    "reactions": reactions_list,
                    "my_reacted": my_reacted,
                }
            )
        return {"chat_id": int(entity.id), "messages": items}

    @app.get("/api/media/{chat_id}/{msg_id}")
    async def get_media(
        chat_id: int,
        msg_id: int,
        thumb: int = Query(0),
        _uid: int = Depends(require_admin),
    ) -> Response:
        msg = await client.get_messages(chat_id, ids=msg_id)
        if not msg or not getattr(msg, "media", None):
            raise HTTPException(status_code=404, detail="Media not found.")

        file_obj = getattr(msg, "file", None)
        file_size = getattr(file_obj, "size", 0) or 0
        if not thumb and file_size > _MAX_MEDIA_PREVIEW_BYTES:
            raise HTTPException(status_code=413, detail="Media too large for inline preview.")

        buf = io.BytesIO()
        await client.download_media(msg, file=buf, thumb=-1 if thumb else None)
        data = buf.getvalue()
        if not data:
            raise HTTPException(status_code=404, detail="Empty media.")

        mime = "image/jpeg" if thumb else (getattr(file_obj, "mime_type", None) or "application/octet-stream")
        return StreamingResponse(io.BytesIO(data), media_type=mime)

    @app.get("/api/avatar/{chat_id}")
    async def get_avatar(chat_id: int, _uid: int = Depends(require_admin)) -> Response:
        now = time.time()
        cached = avatar_cache.get(chat_id)
        if cached and (now - cached[0]) < 3600:
            data = cached[1]
        else:
            data = None
            try:
                raw = await client.download_profile_photo(chat_id, file=bytes, download_big=False)
                if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
                    data = bytes(raw)
            except Exception:
                data = None
            if len(avatar_cache) > 250:
                oldest_key = next(iter(avatar_cache))
                avatar_cache.pop(oldest_key, None)
            avatar_cache[chat_id] = (now, data)

        if not data:
            raise HTTPException(status_code=404, detail="No avatar")
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    @app.post("/api/chats/{chat_id}/ai-draft")
    async def generate_ai_draft(chat_id: int, _uid: int = Depends(require_admin)) -> dict[str, Any]:
        from src.live_agent import inspect_and_draft_chat

        try:
            res = await inspect_and_draft_chat(client, config, db, brain, chat_id)
        except HTTPException:
            raise
        except Exception as exc:
            if is_ai_overloaded_error(exc):
                raise HTTPException(status_code=503, detail="سرور شلوغه، بعدا امتحان کنید") from exc
            raise HTTPException(status_code=500, detail=f"خطای هوش مصنوعی: {exc}") from exc
        draft = res["draft"]
        return {
            "draft_id": draft.draft_id,
            "already_replied": res["already_replied"],
            "question_text": draft.question_text,
            "decision": res["decision"],
        }

    @app.post("/api/chats/{chat_id}/analyze-chat")
    async def analyze_chat(chat_id: int, _uid: int = Depends(require_admin)) -> dict[str, Any]:
        try:
            entity = await client.get_entity(chat_id)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"Chat not found: {exc}") from exc

        msgs = list(await client.get_messages(entity, limit=20))
        msgs.reverse()
        if not msgs:
            raise HTTPException(status_code=404, detail="پیامی در این چت پیدا نشد.")

        transcript_lines: list[str] = []
        outgoing_attachments: list[dict[str, Any]] = []
        channel_title_cache: dict[int, str] = {}

        for m in msgs:
            is_out = bool(getattr(m, "out", False))
            sender_label = "پشتیبان" if is_out else "کاربر"
            text = (getattr(m, "raw_text", None) or "").strip()
            media_type, file_name = _media_info(m)
            fwd = getattr(m, "fwd_from", None)

            tag_parts: list[str] = []
            if fwd is not None:
                tag_parts.append("[فروارد شده]")
            if media_type:
                tag_parts.append(f"[{media_type}{': ' + file_name if file_name else ''}]")
            display = f"{' '.join(tag_parts)} {text}".strip() or "[پیام]"
            transcript_lines.append(f"{sender_label}: {display}")

            if is_out and (media_type or fwd is not None):
                from_chat_id: int | str = int(entity.id)
                msg_id = int(m.id)
                source_title = "چت فعلی"

                if fwd is not None:
                    fwd_from_id = getattr(fwd, "from_id", None)
                    ch_id = getattr(fwd_from_id, "channel_id", None) if fwd_from_id else None
                    ch_post = getattr(fwd, "channel_post", None)
                    if ch_id and ch_post:
                        full_ch_id = int(f"-100{ch_id}")
                        if full_ch_id not in channel_title_cache:
                            try:
                                ch_ent = await client.get_entity(full_ch_id)
                                channel_title_cache[full_ch_id] = str(getattr(ch_ent, "title", "") or f"کانال {ch_id}")
                            except Exception:
                                channel_title_cache[full_ch_id] = f"کانال {ch_id}"
                        from_chat_id = full_ch_id
                        msg_id = int(ch_post)
                        source_title = channel_title_cache[full_ch_id]
                    elif getattr(fwd, "from_name", None):
                        source_title = str(fwd.from_name)

                outgoing_attachments.append(
                    {
                        "from_chat_id": from_chat_id,
                        "message_id": msg_id,
                        "chat_message_id": int(m.id),
                        "source_title": source_title,
                        "media_type": media_type or "message",
                        "file_name": file_name,
                        "text": text,
                    }
                )

        transcript = "\n".join(transcript_lines)
        try:
            analysis = await asyncio.to_thread(brain.analyze_resolved_chat, transcript, outgoing_attachments)
        except HTTPException:
            raise
        except Exception as exc:
            if is_ai_overloaded_error(exc):
                raise HTTPException(status_code=503, detail="سرور شلوغه، بعدا امتحان کنید") from exc
            raise HTTPException(status_code=500, detail=f"خطای هوش مصنوعی: {exc}") from exc
        return {
            "ok": True,
            "analysis": analysis,
            "outgoing_attachments": outgoing_attachments,
        }

    @app.post("/api/chats/{chat_id}/send-text")
    async def send_text(chat_id: int, body: SendTextRequest, _uid: int = Depends(require_admin)) -> dict[str, Any]:
        text = body.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="متن پیام خالی است.")

        sent = await client.send_message(chat_id, text, reply_to=body.reply_to_msg_id or None)
        try:
            await client.send_read_acknowledge(chat_id)
        except Exception:
            pass

        if body.draft_id:
            db.update_draft_status(body.draft_id, "approved_sent")
        cleared = db.resolve_pending_drafts_for_chat(
            chat_id,
            status="replied_in_webapp",
            exclude_draft_id=body.draft_id or None,
        )
        db.increment_sent_count()

        if body.learn and body.question_text.strip():
            await asyncio.to_thread(
                brain.learn_new_entry,
                body.question_text.strip(),
                text,
                category=body.category.strip() or "یادگیری وب‌اپ",
            )

        if body.draft_id or cleared > 0 or (body.learn and body.question_text.strip()):
            _notify_mutation()

        _invalidate_chat_caches()
        return {"ok": True, "message_id": int(sent.id)}

    @app.post("/api/chats/{chat_id}/send-media")
    async def send_media(
        chat_id: int,
        file: UploadFile = File(...),
        caption: str = Form(""),
        reply_to_msg_id: int = Form(0),
        send_as_document: bool = Form(False),
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        filename = Path(file.filename or "upload.bin").name
        suffix = Path(filename).suffix.lower()
        is_video = suffix in _VIDEO_EXTS

        tmp_path: Path | None = None
        total_bytes = 0
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix or ".bin") as tmp:
                tmp_path = Path(tmp.name)
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > _MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="حداکثر حجم مجاز فایل ۱۰۰ مگابایت است.")
                    tmp.write(chunk)

            sent = await client.send_file(
                chat_id,
                str(tmp_path),
                caption=caption.strip() or None,
                reply_to=reply_to_msg_id or None,
                force_document=send_as_document,
                supports_streaming=(is_video and not send_as_document),
            )
            try:
                await client.send_read_acknowledge(chat_id)
            except Exception:
                pass
            db.increment_sent_count()
            if db.resolve_pending_drafts_for_chat(chat_id, status="replied_in_webapp") > 0:
                _notify_mutation()
            _invalidate_chat_caches()
            return {"ok": True, "message_id": int(sent.id), "file_name": filename}
        finally:
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass

    @app.get("/api/forward-sources")
    async def list_forward_sources(
        q: str = Query(""),
        limit: int = Query(40, ge=1, le=100),
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        needle = q.strip().lower()
        sources: list[dict[str, Any]] = []
        saved_name = "پیام‌های ذخیره‌شده (Saved Messages)"
        if not needle or "saved" in needle or "ذخیره" in needle or "خودم" in needle:
            sources.append({"id": "me", "name": saved_name, "type": "saved", "username": ""})

        async for dialog in client.iter_dialogs(limit=120):
            entity = dialog.entity
            name = dialog.name or str(dialog.id)
            username = getattr(entity, "username", "") or ""
            if needle and needle not in name.lower() and needle not in username.lower():
                continue

            if dialog.is_channel and not dialog.is_group:
                dtype = "channel"
            elif dialog.is_group:
                dtype = "group"
            elif dialog.is_user:
                dtype = "user"
            else:
                dtype = "chat"

            sources.append(
                {
                    "id": str(dialog.id),
                    "name": name,
                    "type": dtype,
                    "username": username,
                }
            )
            if len(sources) >= limit:
                break

        return {"sources": sources}

    @app.get("/api/forward-sources/{source_id}/messages")
    async def list_forward_source_messages(
        source_id: str,
        q: str = Query(""),
        limit: int = Query(25, ge=1, le=60),
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        peer: str | int = "me" if source_id == "me" else (int(source_id) if source_id.lstrip("-").isdigit() else source_id)
        try:
            entity = await client.get_entity(peer)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=f"منبع پیدا نشد: {exc}") from exc

        kwargs: dict[str, Any] = {"limit": limit}
        if q.strip():
            kwargs["search"] = q.strip()
        msgs = list(await client.get_messages(entity, **kwargs))

        items: list[dict[str, Any]] = []
        for m in msgs:
            media_type, file_name = _media_info(m)
            items.append(
                {
                    "id": int(m.id),
                    "date": m.date.isoformat() if getattr(m, "date", None) else "",
                    "text": (getattr(m, "raw_text", None) or "").strip(),
                    "media_type": media_type,
                    "file_name": file_name,
                }
            )
        return {"source_id": source_id, "messages": items}

    @app.post("/api/chats/{chat_id}/forward")
    async def forward_messages_api(
        chat_id: int,
        body: ForwardRequest,
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        if not body.message_ids:
            raise HTTPException(status_code=400, detail="هیچ پیامی برای فروارد انتخاب نشده.")

        from_peer: str | int = (
            "me"
            if str(body.from_chat_id) == "me"
            else (
                int(body.from_chat_id)
                if isinstance(body.from_chat_id, int) or str(body.from_chat_id).lstrip("-").isdigit()
                else str(body.from_chat_id)
            )
        )
        await client.forward_messages(
            chat_id,
            body.message_ids,
            from_peer=from_peer,
            drop_author=body.drop_author,
        )
        try:
            await client.send_read_acknowledge(chat_id)
        except Exception:
            pass
        db.increment_sent_count()
        if db.resolve_pending_drafts_for_chat(chat_id, status="replied_in_webapp") > 0:
            _notify_mutation()
        _invalidate_chat_caches()
        return {"ok": True, "count": len(body.message_ids)}

    @app.post("/api/chats/{chat_id}/react")
    async def react_message_api(
        chat_id: int,
        body: ReactRequest,
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        from src.live_agent import react_to_message

        target_emo = "\u2764" if body.emoticon is None else body.emoticon
        ok = await react_to_message(client, chat_id, body.msg_id, target_emo)
        if not ok:
            raise HTTPException(status_code=502, detail="ارسال ری‌اکشن ناموفق بود.")
        return {"ok": True}

    @app.get("/api/drafts")
    async def list_drafts(
        status: str = Query("pending"),
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        drafts = db.list_pending_drafts(status=status, limit=50)
        return {
            "drafts": [
                {
                    "draft_id": d.draft_id,
                    "chat_id": d.chat_id,
                    "chat_title": d.chat_title,
                    "is_dm": d.is_dm,
                    "reply_to_msg_id": d.reply_to_msg_id,
                    "student_name": d.student_name,
                    "question_text": d.question_text,
                    "has_image": d.has_image,
                    "draft_reply": d.draft_reply,
                    "confidence": d.confidence,
                    "category": d.category,
                    "reasoning": d.reasoning,
                    "status": d.status,
                }
                for d in drafts
            ]
        }

    @app.post("/api/drafts/{draft_id}/action")
    async def draft_action(
        draft_id: str,
        body: DraftActionRequest,
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        draft = db.get_draft(draft_id)
        if not draft or draft.status != "pending":
            raise HTTPException(status_code=404, detail="پیش‌نویس پیدا نشد یا قبلاً پردازش شده.")

        action = body.action.strip().lower()
        if action == "reject":
            db.update_draft_status(draft_id, "rejected")
            _notify_mutation()
            return {"ok": True, "status": "rejected"}

        if action == "approve":
            reply_text = draft.draft_reply
            new_status = "approved_sent"
        elif action == "edit":
            reply_text = body.text.strip()
            if not reply_text:
                raise HTTPException(status_code=400, detail="متن اصلاح‌شده خالی است.")
            new_status = "edited_sent"
        else:
            raise HTTPException(status_code=400, detail="عملیات نامعتبر است.")

        await client.send_message(draft.chat_id, reply_text, reply_to=draft.reply_to_msg_id or None)
        db.update_draft_status(draft_id, new_status)
        db.resolve_pending_drafts_for_chat(
            draft.chat_id,
            status="replied_in_webapp",
            exclude_draft_id=draft_id,
        )
        db.increment_sent_count()

        if action == "edit" and body.learn:
            await asyncio.to_thread(
                brain.learn_new_entry,
                draft.question_text,
                reply_text,
                category=draft.category,
            )

        _notify_mutation()
        _invalidate_chat_caches()
        return {"ok": True, "status": new_status}

    @app.post("/api/drafts/bulk-action")
    async def drafts_bulk_action(
        body: BulkDraftActionRequest,
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        action = body.action.strip().lower()
        if action not in {"approve_all", "reject_all"}:
            raise HTTPException(status_code=400, detail="عملیات نامعتبر است.")

        drafts = db.list_pending_drafts(status="pending", limit=200)
        if not drafts:
            return {"ok": True, "processed": 0, "failed": 0}

        if action == "reject_all":
            for d in drafts:
                db.update_draft_status(d.draft_id, "rejected")
            _notify_mutation()
            return {"ok": True, "processed": len(drafts), "failed": 0}

        ok_count = 0
        fail_count = 0
        replied_chats: set[int] = set()
        for idx, d in enumerate(drafts):
            if d.chat_id in replied_chats:
                continue
            text = (d.draft_reply or "").strip()
            if not text:
                fail_count += 1
                continue
            try:
                await client.send_message(d.chat_id, text, reply_to=d.reply_to_msg_id or None)
                db.update_draft_status(d.draft_id, "approved_sent")
                db.resolve_pending_drafts_for_chat(
                    d.chat_id,
                    status="approved_sent",
                    exclude_draft_id=d.draft_id,
                )
                replied_chats.add(d.chat_id)
                db.increment_sent_count()
                ok_count += 1
                if idx + 1 < len(drafts):
                    await asyncio.sleep(0.5)
            except Exception:
                fail_count += 1

        if ok_count > 0:
            _notify_mutation()
            _invalidate_chat_caches()
        return {"ok": True, "processed": ok_count, "failed": fail_count}

    @app.get("/api/kb")
    async def list_kb(
        q: str = Query(""),
        limit: int = Query(40, ge=1, le=100),
        _uid: int = Depends(require_admin),
    ) -> dict[str, Any]:
        entries = db.list_kb_entries(query=q, limit=limit)
        return {
            "entries": [
                {
                    "id": e.id,
                    "category": e.category,
                    "app_name": e.app_name,
                    "problem_summary": e.problem_summary,
                    "sample_questions": e.sample_questions,
                    "canonical_answer": e.canonical_answer,
                    "keywords": e.keywords,
                    "source_count": e.source_count,
                    "recommended_forwards": e.recommended_forwards,
                }
                for e in entries
            ]
        }

    @app.post("/api/kb/learn")
    async def learn_kb(body: LearnKBRequest, _uid: int = Depends(require_admin)) -> dict[str, Any]:
        q = (body.problem_summary or body.question or body.sample_questions).strip()
        a = body.answer.strip()
        if not q or not a:
            raise HTTPException(status_code=400, detail="سوال و پاسخ الزامی هستند.")
        entry_id = await asyncio.to_thread(
            brain.learn_new_entry,
            q,
            a,
            category=body.category.strip() or "یادگیری دستی",
            app_name=body.app_name.strip(),
            problem_summary=body.problem_summary.strip(),
            sample_questions=body.sample_questions.strip(),
            keywords=body.keywords.strip(),
            recommended_forwards=body.recommended_forwards,
        )
        _notify_mutation()
        return {"ok": True, "id": entry_id}

    @app.delete("/api/kb/{entry_id}")
    async def delete_kb(entry_id: int, _uid: int = Depends(require_admin)) -> dict[str, Any]:
        deleted = db.delete_kb_entry(entry_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="مورد یافت نشد.")
        _notify_mutation()
        return {"ok": True}

    return app
