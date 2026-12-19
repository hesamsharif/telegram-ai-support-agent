"""Unified CLI for building the KB, testing answers, inspecting stats, and running live."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from src.config import load_config
from src.database import SupportDatabase
from src.kb_builder import build_knowledge_base
from src.live_agent import ControlBot, inspect_and_draft_chat, run_live_agent
from src.rag_engine import SupportBrain
from src.telegram_export_parser import load_telegram_exports


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="Telegram Course Technical Support AI Agent.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build-kb", help="Build Knowledge Base and Style Profile from Telegram Desktop JSON export.")
    p_build.add_argument("--input", default="exports", help="Path to result.json or directory of exports.")
    p_build.add_argument("--my-name", default="", help="Your Telegram display name in the exported chat.")
    p_build.add_argument("--my-id", default="", help="Your Telegram user ID (e.g. user123456) in the exported chat.")
    p_build.add_argument("--append", action="store_true", help="Append to existing KB instead of replacing it.")

    p_ask = sub.add_parser("ask", help="Test a student question (and optional screenshot) against the KB.")
    p_ask.add_argument("question", help="Student question text.")
    p_ask.add_argument("--image", default="", help="Optional path to a screenshot image.")

    sub.add_parser("stats", help="Show Knowledge Base statistics.")
    sub.add_parser("list-groups", help="List your Telegram groups and their numeric IDs.")

    p_check = sub.add_parser("check-dm", help="Inspect recent DM messages with a user and draft a reply.")
    p_check.add_argument("target", help="Telegram username (e.g. @editorvafa) or numeric user ID.")
    p_check.add_argument("--limit", type=int, default=12, help="Number of recent messages to inspect.")
    p_check.add_argument("--send-card", action="store_true", help="Also send approval card to Control Bot.")

    sub.add_parser("run", help="Run live Telethon Userbot + Control Approval Bot.")

    args = parser.parse_args(argv)

    if args.command == "stats":
        cfg = load_config(require_gemini=False)
        with SupportDatabase(cfg.db_path) as db:
            print(json.dumps(db.get_stats(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "build-kb":
        cfg = load_config(require_gemini=True)
        pairs = load_telegram_exports(Path(args.input), my_name=args.my_name, my_id=args.my_id)
        print(f"Extracted {len(pairs)} raw Q&A pairs from {args.input}.")
        with SupportDatabase(cfg.db_path) as db:
            summary = build_knowledge_base(pairs, cfg, db, reset=not args.append)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ask":
        cfg = load_config(require_gemini=True)
        img_bytes: bytes | None = None
        img_mime = "image/jpeg"
        if args.image:
            p = Path(args.image)
            img_bytes = p.read_bytes()
            if p.suffix.lower() == ".png":
                img_mime = "image/png"
            elif p.suffix.lower() == ".webp":
                img_mime = "image/webp"

        with SupportDatabase(cfg.db_path) as db:
            brain = SupportBrain(cfg, db)
            decision = brain.answer_question(args.question, image_bytes=img_bytes, image_mime=img_mime)

        print(
            json.dumps(
                {
                    "is_support_question": decision.is_support_question,
                    "confidence": decision.confidence,
                    "matched_category": decision.matched_category,
                    "detected_app": decision.detected_app,
                    "needs_human": decision.needs_human,
                    "reasoning": decision.reasoning,
                    "draft_reply": decision.draft_reply,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "list-groups":
        from telethon import TelegramClient

        cfg = load_config(require_gemini=False, require_live=True)
        assert cfg.telegram_api_id is not None

        async def _list() -> None:
            client = TelegramClient(cfg.telethon_session, cfg.telegram_api_id, cfg.telegram_api_hash)
            await client.start()
            async for dialog in client.iter_dialogs():
                if dialog.is_group:
                    print(f"{dialog.id} | {dialog.name}")
            await client.disconnect()

        asyncio.run(_list())
        return 0

    if args.command == "check-dm":
        from telethon import TelegramClient

        cfg = load_config(require_gemini=True, require_live=True)
        assert cfg.telegram_api_id is not None

        async def _check_dm() -> None:
            with SupportDatabase(cfg.db_path) as db:
                brain = SupportBrain(cfg, db)
                client = TelegramClient(cfg.telethon_session, cfg.telegram_api_id, cfg.telegram_api_hash)
                await client.start()
                try:
                    result = await inspect_and_draft_chat(
                        client,
                        cfg,
                        db,
                        brain,
                        args.target,
                        history_limit=args.limit,
                    )
                    draft = result["draft"]
                    if args.send_card and result.get("recent_messages"):
                        bot = ControlBot(cfg, db, brain, lambda *_a, **_kw: None)
                        try:
                            await bot.send_approval_card(draft)
                        finally:
                            await bot.close()

                    out = {
                        "draft_id": draft.draft_id,
                        "chat_id": result["chat_id"],
                        "student_name": result["student_name"],
                        "username": result["username"],
                        "already_replied": result["already_replied"],
                        "recent_messages": result["recent_messages"],
                        "decision": result["decision"],
                    }
                    print(json.dumps(out, ensure_ascii=False, indent=2))
                finally:
                    await client.disconnect()

        asyncio.run(_check_dm())
        return 0

    if args.command == "run":
        cfg = load_config(require_gemini=True, require_live=True)
        asyncio.run(run_live_agent(cfg))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
