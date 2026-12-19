"""Configuration loading for the Telegram Course Technical Support AI Agent."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int | None = None) -> int | None:
    if value is None or value.strip() == "":
        return default
    return int(value.strip())


def _parse_float(value: str | None, default: float) -> float:
    if value is None or value.strip() == "":
        return default
    return float(value.strip())


def _parse_int_set(value: str | None) -> set[int]:
    if not value:
        return set()
    out: set[int] = set()
    for part in value.split(","):
        p = part.strip()
        if p:
            out.add(int(p))
    return out


@dataclass(slots=True)
class Config:
    """Runtime configuration for Phase 1 (KB) and Phase 2 (Live Support Agent)."""

    gemini_api_key: str
    gemini_text_model: str = "gemini-3.5-flash-lite"
    gemini_embed_model: str = "gemini-embedding-001"
    data_dir: Path = Path("data")
    db_path: Path = Path("data/support_kb.db")
    style_profile_path: Path = Path("data/style_profile.md")
    kb_export_path: Path = Path("data/kb_export.json")

    # Phase 2 live agent settings
    telegram_api_id: int | None = None
    telegram_api_hash: str = ""
    telethon_session: str = "data/support_userbot"
    control_bot_token: str = ""
    admin_telegram_id: int | None = None
    extra_admin_ids: set[int] = field(default_factory=set)
    support_group_ids: set[int] = field(default_factory=set)
    monitor_dms: bool = True
    ignore_contacts: bool = True
    ignored_user_ids: set[int] = field(default_factory=set)
    default_mode: str = "approve"
    auto_send_threshold: float = 0.82
    auto_like_thanks: bool = True
    control_bot_send_cards: bool = False
    proxy_url: str | None = None
    webapp_host: str = "127.0.0.1"
    webapp_port: int = 8787
    webapp_public_url: str = ""
    webapp_enable_tunnel: bool = True
    relay_secret: str = ""
    telethon_session_string: str = ""
    hf_token: str = ""
    hf_data_repo: str = ""

    @property
    def allowed_admin_ids(self) -> set[int]:
        ids = set(self.extra_admin_ids)
        if self.admin_telegram_id is not None:
            ids.add(int(self.admin_telegram_id))
        return ids


def load_config(*, require_gemini: bool = True, require_live: bool = False) -> Config:
    """Load configuration from `.env` and environment variables."""
    load_dotenv()

    gemini_api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if require_gemini and not gemini_api_key:
        raise ValueError("GEMINI_API_KEY is required.")

    telegram_api_id = _parse_int(os.getenv("TELEGRAM_API_ID"), None)
    telegram_api_hash = (os.getenv("TELEGRAM_API_HASH") or "").strip()
    control_bot_token = (os.getenv("CONTROL_BOT_TOKEN") or "").strip()
    admin_telegram_id = _parse_int(os.getenv("ADMIN_TELEGRAM_ID"), None)

    if require_live:
        missing = []
        if not telegram_api_id:
            missing.append("TELEGRAM_API_ID")
        if not telegram_api_hash:
            missing.append("TELEGRAM_API_HASH")
        if not control_bot_token:
            missing.append("CONTROL_BOT_TOKEN")
        if not admin_telegram_id:
            missing.append("ADMIN_TELEGRAM_ID")
        if missing:
            raise ValueError(f"Missing live agent settings in .env: {', '.join(missing)}")

    default_mode = (os.getenv("DEFAULT_MODE") or "approve").strip().lower()
    if default_mode not in {"approve", "auto"}:
        default_mode = "approve"

    space_host = (os.getenv("SPACE_HOST") or "").strip()
    render_url = (os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    webapp_public_url = (os.getenv("WEBAPP_PUBLIC_URL") or "").strip().rstrip("/")
    if not webapp_public_url:
        if render_url:
            webapp_public_url = render_url
        elif space_host:
            webapp_public_url = f"https://{space_host}"
    is_cloud = bool(space_host or render_url)
    default_tunnel = False if is_cloud else True
    default_host = "0.0.0.0" if is_cloud else "127.0.0.1"
    webapp_port = _parse_int(os.getenv("WEBAPP_PORT"), None) or _parse_int(os.getenv("PORT"), 8787) or 8787

    return Config(
        gemini_api_key=gemini_api_key,
        gemini_text_model=(os.getenv("GEMINI_TEXT_MODEL") or "gemini-3.5-flash-lite").strip(),
        gemini_embed_model=(os.getenv("GEMINI_EMBED_MODEL") or "gemini-embedding-001").strip(),
        data_dir=Path((os.getenv("DATA_DIR") or "data").strip()),
        db_path=Path((os.getenv("DB_PATH") or "data/support_kb.db").strip()),
        style_profile_path=Path((os.getenv("STYLE_PROFILE_PATH") or "data/style_profile.md").strip()),
        kb_export_path=Path((os.getenv("KB_EXPORT_PATH") or "data/kb_export.json").strip()),
        telegram_api_id=telegram_api_id,
        telegram_api_hash=telegram_api_hash,
        telethon_session=(os.getenv("TELETHON_SESSION") or "data/support_userbot").strip(),
        control_bot_token=control_bot_token,
        admin_telegram_id=admin_telegram_id,
        extra_admin_ids=_parse_int_set(os.getenv("EXTRA_ADMIN_IDS")),
        support_group_ids=_parse_int_set(os.getenv("SUPPORT_GROUP_IDS")),
        monitor_dms=_parse_bool(os.getenv("MONITOR_DMS"), True),
        ignore_contacts=_parse_bool(os.getenv("IGNORE_CONTACTS"), True),
        ignored_user_ids=_parse_int_set(os.getenv("IGNORED_USER_IDS")),
        default_mode=default_mode,
        auto_send_threshold=min(1.0, max(0.0, _parse_float(os.getenv("AUTO_SEND_THRESHOLD"), 0.82))),
        auto_like_thanks=_parse_bool(os.getenv("AUTO_LIKE_THANKS"), True),
        control_bot_send_cards=_parse_bool(os.getenv("CONTROL_BOT_SEND_CARDS"), False),
        proxy_url=(os.getenv("PROXY_URL") or "").strip() or None,
        webapp_host=(os.getenv("WEBAPP_HOST") or default_host).strip(),
        webapp_port=webapp_port,
        webapp_public_url=webapp_public_url,
        webapp_enable_tunnel=_parse_bool(os.getenv("WEBAPP_ENABLE_TUNNEL"), default_tunnel),
        relay_secret=(os.getenv("RELAY_SECRET") or "").strip(),
        telethon_session_string=(os.getenv("TELETHON_SESSION_STRING") or "").strip(),
        hf_token=(os.getenv("HF_TOKEN") or "").strip(),
        hf_data_repo=(os.getenv("HF_DATA_REPO") or "").strip(),
    )
