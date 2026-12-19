"""Unit tests for the Telegram Course Technical Support AI Agent."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.config import Config
from src.database import KBEntry, SupportDatabase, cosine_similarity, sanitize_fts_query
from src.kb_builder import build_knowledge_base
from src.rag_engine import SupportBrain
from src.telegram_export_parser import flatten_tg_text, load_telegram_exports, scrub_pii

SAMPLE_EXPORT = {
    "chats": {
        "list": [
            {
                "name": "گروه پشتیبانی طراحی با موبایل",
                "type": "private_supergroup",
                "messages": [
                    {
                        "id": 10,
                        "type": "message",
                        "date": "2026-11-20T10:00:00",
                        "from": "علی هنرجو",
                        "from_id": "user111",
                        "text": ["سلام فونت فارسی توی ", {"type": "bold", "text": "پیکسلب"}, " برعکس میاد! شماره من 09123456789"],
                    },
                    {
                        "id": 11,
                        "type": "message",
                        "date": "2026-11-20T10:02:00",
                        "from": "حسام پشتیبانی",
                        "from_id": "user999",
                        "reply_to_message_id": 10,
                        "text": "سلام دوست عزیز، باید از فونت‌های استاندارد فارسی مثل وزیر یا ایران‌سنس استفاده کنی.",
                    },
                ],
            },
            {
                "name": "مریم",
                "type": "personal_chat",
                "messages": [
                    {
                        "id": 20,
                        "type": "message",
                        "date": "2026-11-21T12:00:00",
                        "from": "مریم",
                        "from_id": "user222",
                        "photo": "photos/err.jpg",
                        "text": "اینشات موقع خروجی گرفتن روی ۹۹ درصد گیر میکنه",
                    },
                    {
                        "id": 21,
                        "type": "message",
                        "date": "2026-11-21T12:03:00",
                        "from": "حسام پشتیبانی",
                        "from_id": "user999",
                        "text": "حافظه کش اینشات رو پاک کن و رزولوشن رو روی 1080p بذار حل میشه.",
                    },
                ],
            },
        ]
    }
}


class TestParserAndDatabase(unittest.TestCase):
    def test_flatten_and_scrub_pii(self) -> None:
        flat = flatten_tg_text(["سلام ", {"type": "bold", "text": "دوست من"}, " کد: 12345"])
        self.assertEqual(flat, "سلام دوست من کد: 12345")
        scrubbed = scrub_pii("شماره 09123456789 کارت 6037-9911-2222-3333 کد: 54321")
        self.assertNotIn("09123456789", scrubbed)
        self.assertNotIn("6037", scrubbed)
        self.assertNotIn("54321", scrubbed)

    def test_load_multi_chat_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "result.json"
            p.write_text(json.dumps(SAMPLE_EXPORT, ensure_ascii=False), encoding="utf-8")
            pairs = load_telegram_exports(p, my_name="حسام پشتیبانی")
            self.assertEqual(len(pairs), 2)
            self.assertEqual(pairs[0].chat_type, "group")
            self.assertNotIn("09123456789", pairs[0].question_text)
            self.assertEqual(pairs[1].chat_type, "dm")
            self.assertIn("اسکرین‌شات", pairs[1].question_text)

    def test_fts_sanitization_and_hybrid_search(self) -> None:
        self.assertNotIn("?", sanitize_fts_query("چرا فونت؟ (خطا)!"))
        with tempfile.TemporaryDirectory() as tmp:
            db = SupportDatabase(Path(tmp) / "kb.db")
            db.add_entry(
                KBEntry(
                    id=None,
                    category="فونت",
                    app_name="Pixellab",
                    problem_summary="برعکس شدن فونت فارسی در پیکسلب",
                    sample_questions="فونت فارسی برعکس میاد جدا جدا میشه",
                    canonical_answer="از فونت‌های فارسی سازگار با پیکسلب استفاده کن.",
                    keywords="فونت پیکسلب برعکس",
                    embedding=[1.0, 0.0, 0.0],
                )
            )
            db.add_entry(
                KBEntry(
                    id=None,
                    category="خروجی",
                    app_name="InShot",
                    problem_summary="گیر کردن خروجی ویدیو در اینشات",
                    sample_questions="اینشات ۹۹ درصد گیر میکنه",
                    canonical_answer="کش برنامه رو پاک کن.",
                    keywords="اینشات خروجی ارور",
                    embedding=[0.0, 1.0, 0.0],
                )
            )
            hits = db.hybrid_search("فونت پیکسلب؟!", query_embedding=[0.95, 0.05, 0.0], limit=2)
            self.assertEqual(hits[0].app_name, "Pixellab")
            self.assertGreater(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 0.99)

            inserted = db.bulk_insert_raw_qa(
                [("dm", "لایسنس برنامه مشکل داره", "به @fahime_moradi پیام بدید", 5, "2026-11-20")]
            )
            self.assertEqual(inserted, 1)
            raw_hits = db.search_raw_qa("مشکل لایسنس", limit=2)
            self.assertEqual(len(raw_hits), 1)
            self.assertIn("@fahime_moradi", raw_hits[0]["answer"])
            db.close()


class TestKBBuilderAndBrain(unittest.TestCase):
    def test_build_kb_and_multimodal_brain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            exp = tmp_path / "result.json"
            exp.write_text(json.dumps(SAMPLE_EXPORT, ensure_ascii=False), encoding="utf-8")

            cfg = Config(
                gemini_api_key="test",
                data_dir=tmp_path,
                db_path=tmp_path / "kb.db",
                style_profile_path=tmp_path / "style.md",
                kb_export_path=tmp_path / "kb_export.json",
            )

            mock_client = MagicMock()
            style_resp = SimpleNamespace(output_text="- لحن صمیمی با «دوست عزیز»")
            distill_resp = SimpleNamespace(
                output_text=json.dumps(
                    {
                        "entries": [
                            {
                                "category": "فونت",
                                "app_name": "Pixellab",
                                "problem_summary": "برعکس شدن فونت فارسی",
                                "sample_questions": "فونت برعکس میاد",
                                "canonical_answer": "سلام دوست عزیز، فونت استاندارد وزیر رو نصب کن.",
                                "keywords": "فونت پیکسلب",
                                "source_count": 2,
                            }
                        ]
                    }
                )
            )
            brain_resp = SimpleNamespace(
                output_text=json.dumps(
                    {
                        "is_support_question": True,
                        "confidence": 0.94,
                        "matched_category": "فونت",
                        "detected_app": "Pixellab",
                        "draft_reply": "سلام دوست عزیز، فونت استاندارد وزیر رو جایگزین کن حل میشه.",
                        "reasoning": "تطابق کامل با مشکل فونت پیکسلب",
                        "needs_human": False,
                    }
                )
            )
            mock_client.interactions.create.side_effect = [style_resp, distill_resp, brain_resp]
            mock_client.models.embed_content.return_value = SimpleNamespace(
                embeddings=[SimpleNamespace(values=[0.5, 0.5, 0.1])]
            )

            pairs = load_telegram_exports(exp, my_name="حسام پشتیبانی")
            with SupportDatabase(cfg.db_path) as db:
                summary = build_knowledge_base(pairs, cfg, db, client=mock_client)
                self.assertEqual(summary["kb_entries"], 1)
                self.assertTrue(cfg.style_profile_path.exists())
                self.assertTrue(cfg.kb_export_path.exists())

                brain = SupportBrain(cfg, db, client=mock_client)
                decision = brain.answer_question("فونت تو پیکسلب خراب شده", image_bytes=b"\xff\xd8\xff\xe0img")
                self.assertTrue(decision.is_support_question)
                self.assertGreater(decision.confidence, 0.9)
                self.assertFalse(decision.needs_human)
                self.assertIn("دوست عزیز", decision.draft_reply)


class TestWebAppAndAuth(unittest.TestCase):
    def _make_init_data(self, bot_token: str, user_id: int, auth_date: int | None = None) -> str:
        import hashlib
        import hmac
        import time
        from urllib.parse import urlencode

        ts = auth_date if auth_date is not None else int(time.time())
        fields = {
            "auth_date": str(ts),
            "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
            "user": json.dumps({"id": user_id, "first_name": "Admin"}, separators=(",", ":")),
        }
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        sig = hmac.new(secret, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        fields["hash"] = sig
        return urlencode(fields)

    def test_init_data_and_session_token(self) -> None:
        from src.webapp import create_session_token, verify_session_token, verify_telegram_init_data

        bot_token = "123456:TEST_TOKEN"
        admin_id = 123456789

        valid = self._make_init_data(bot_token, admin_id)
        user_obj = verify_telegram_init_data(valid, bot_token, admin_id)
        self.assertEqual(user_obj["id"], admin_id)

        # Wrong hash
        with self.assertRaises(ValueError):
            verify_telegram_init_data(valid + "0", bot_token, admin_id)

        # Non-admin user
        other = self._make_init_data(bot_token, 999999)
        with self.assertRaises(ValueError):
            verify_telegram_init_data(other, bot_token, admin_id)

        # Expired auth_date
        expired = self._make_init_data(bot_token, admin_id, auth_date=1000)
        with self.assertRaises(ValueError):
            verify_telegram_init_data(expired, bot_token, admin_id, max_age_seconds=60)

        tok = create_session_token(bot_token, admin_id)
        self.assertEqual(verify_session_token(tok, bot_token, admin_id), admin_id)

        # Multi-admin whitelist
        extra_id = 5207497241
        allowed = {admin_id, extra_id}
        valid_extra = self._make_init_data(bot_token, extra_id)
        self.assertEqual(verify_telegram_init_data(valid_extra, bot_token, allowed)["id"], extra_id)
        tok_extra = create_session_token(bot_token, extra_id)
        self.assertEqual(verify_session_token(tok_extra, bot_token, allowed), extra_id)
        with self.assertRaises(ValueError):
            verify_session_token(create_session_token(bot_token, 999999), bot_token, allowed)

    def test_db_drafts_and_delete_kb(self) -> None:
        from src.database import KBEntry, PendingDraft

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            with SupportDatabase(db_path) as db:
                eid = db.add_entry(
                    KBEntry(
                        id=None,
                        category="تست",
                        app_name="InShot",
                        problem_summary="مشکل خروجی",
                        sample_questions="خروجی نمیگیره",
                        canonical_answer="حافظه رو خالی کن",
                        keywords="خروجی",
                    )
                )
                self.assertEqual(len(db.list_kb_entries()), 1)
                self.assertTrue(db.delete_kb_entry(eid))
                self.assertEqual(len(db.list_kb_entries()), 0)

                db.save_draft(
                    PendingDraft(
                        draft_id="d1",
                        chat_id=111,
                        chat_title="DM",
                        is_dm=True,
                        reply_to_msg_id=5,
                        student_name="Ali",
                        question_text="سوال",
                        has_image=False,
                        draft_reply="پاسخ",
                        confidence=0.9,
                        category="فونت",
                        reasoning="ok",
                    )
                )
                pending = db.list_pending_drafts(status="pending")
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0].draft_id, "d1")

    def test_fastapi_routes(self) -> None:
        from fastapi.testclient import TestClient
        from src.webapp import create_webapp

        bot_token = "123456:TEST_TOKEN"
        admin_id = 123456789

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(
                gemini_api_key="test",
                data_dir=tmp_path,
                db_path=tmp_path / "kb.db",
                style_profile_path=tmp_path / "style.md",
                kb_export_path=tmp_path / "kb.json",
                control_bot_token=bot_token,
                admin_telegram_id=admin_id,
            )
            with SupportDatabase(cfg.db_path) as db:
                brain = SupportBrain(cfg, db, client=MagicMock())
                fake_control = SimpleNamespace(get_mode=lambda: "approve", set_mode=lambda _m: None)
                async def _dl_photo(chat_id, **_kw):
                    return b"\xff\xd8\xff\xe0jpg" if int(chat_id) == 123 else None

                async def _send_msg(chat_id, text, **_kw):
                    return SimpleNamespace(id=555)

                fake_tg = SimpleNamespace(download_profile_photo=_dl_photo, send_message=_send_msg)
                app = create_webapp(cfg, db, brain, fake_tg, fake_control)
                client = TestClient(app)

                r_root = client.get("/")
                self.assertEqual(r_root.status_code, 200)
                self.assertIn('dir="rtl"', r_root.text)

                r_health = client.get("/health")
                self.assertEqual(r_health.status_code, 200)
                self.assertEqual(r_health.json(), {"ok": True})

                r_unauth = client.get("/api/status")
                self.assertEqual(r_unauth.status_code, 401)

                init_data = self._make_init_data(bot_token, admin_id)
                r_auth = client.post("/api/auth", json={"init_data": init_data})
                self.assertEqual(r_auth.status_code, 200)
                token = r_auth.json()["token"]

                r_status = client.get("/api/status", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(r_status.status_code, 200)
                self.assertEqual(r_status.json()["mode"], "approve")

                self.assertIn("no-store", r_root.headers.get("cache-control", ""))
                self.assertIn("styles.css?v=16", r_root.text)
                self.assertIn("ai-question-preview", r_root.text)
                self.assertIn("btn-approve-all", r_root.text)
                self.assertIn("modal-analyze", r_root.text)

                r_font = client.get("/static/fonts/Peyda-Bold.ttf")
                self.assertEqual(r_font.status_code, 200)

                r_av_ok = client.get(f"/api/avatar/123?token={token}")
                self.assertEqual(r_av_ok.status_code, 200)
                self.assertEqual(r_av_ok.headers.get("content-type"), "image/jpeg")

                r_av_miss = client.get(f"/api/avatar/456?token={token}")
                self.assertEqual(r_av_miss.status_code, 404)

                brain._client.models.embed_content.return_value = SimpleNamespace(
                    embeddings=[SimpleNamespace(values=[0.3, 0.4])]
                )
                r_learn = client.post(
                    "/api/kb/learn",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "problem_summary": "مشکل نصب الایت موشن",
                        "sample_questions": "الایت نصب نمیشه",
                        "answer": "این نسخه رو نصب کن",
                        "category": "ابزارها و ادیتورها",
                        "app_name": "Alight Motion",
                        "keywords": "الایت نصب",
                        "recommended_forwards": [
                            {
                                "from_chat_id": -100123456,
                                "message_id": 77,
                                "source_title": "جعبه ابزار",
                                "media_type": "document",
                                "file_name": "alight.apk",
                                "label": "نسخه سالم الایت موشن",
                            }
                        ],
                    },
                )
                self.assertEqual(r_learn.status_code, 200)
                r_kb = client.get("/api/kb", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(r_kb.status_code, 200)
                entries = r_kb.json()["entries"]
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["recommended_forwards"][0]["message_id"], 77)

                from src.database import PendingDraft

                db.save_draft(
                    PendingDraft("b1", 101, "DM", True, 1, "A", "Q1", False, "R1", 0.9, "فونت", "ok")
                )
                db.save_draft(
                    PendingDraft("b2", 102, "DM", True, 2, "B", "Q2", False, "R2", 0.9, "فونت", "ok")
                )
                r_bulk_app = client.post(
                    "/api/drafts/bulk-action",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"action": "approve_all"},
                )
                self.assertEqual(r_bulk_app.status_code, 200)
                self.assertEqual(r_bulk_app.json()["processed"], 2)
                self.assertEqual(len(db.list_pending_drafts(status="pending")), 0)

                db.save_draft(
                    PendingDraft("b3", 103, "DM", True, 3, "C", "Q3", False, "R3", 0.9, "فونت", "ok")
                )
                r_bulk_rej = client.post(
                    "/api/drafts/bulk-action",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"action": "reject_all"},
                )
                self.assertEqual(r_bulk_rej.status_code, 200)
                self.assertEqual(r_bulk_rej.json()["processed"], 1)
                self.assertEqual(len(db.list_pending_drafts(status="pending")), 0)

    def test_analyze_resolved_chat_and_db_migration(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE kb_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL,
                    app_name TEXT NOT NULL DEFAULT '',
                    problem_summary TEXT NOT NULL,
                    sample_questions TEXT NOT NULL,
                    canonical_answer TEXT NOT NULL,
                    keywords TEXT NOT NULL DEFAULT '',
                    source_count INTEGER NOT NULL DEFAULT 1,
                    embedding_json TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
            conn.close()

            cfg = Config(
                gemini_api_key="test",
                data_dir=Path(tmp),
                db_path=db_path,
                style_profile_path=Path(tmp) / "style.md",
                kb_export_path=Path(tmp) / "kb.json",
            )
            mock_client = MagicMock()
            mock_client.interactions.create.return_value = SimpleNamespace(
                output_text=json.dumps(
                    {
                        "category": "ابزارها و ادیتورها",
                        "app_name": "Alight Motion",
                        "problem_summary": "خرابی خروجی در الایت موشن",
                        "sample_questions": "خروجی نمیده\nاکسپورت ارور میده",
                        "canonical_answer": "این ویدیو آموزشی رو ببین و فایل زیر رو نصب کن.",
                        "keywords": "الایت اکسپورت خروجی",
                        "recommended_forwards": [{"index": 0, "label": "ویدیو رفع ارور خروجی"}],
                        "analysis_summary": "ایجنت یاد گرفت برای ارور خروجی الایت موشن این ویدیو را بفرستد.",
                    }
                )
            )

            with SupportDatabase(db_path) as db:
                cols = {str(r["name"]) for r in db.conn.execute("PRAGMA table_info(kb_entries)").fetchall()}
                self.assertIn("recommended_forwards_json", cols)

                brain = SupportBrain(cfg, db, client=mock_client)
                result = brain.analyze_resolved_chat(
                    "کاربر: خروجی نمیده\nپشتیبان: [ویدیو] اینو ببین",
                    [
                        {
                            "from_chat_id": -100999,
                            "message_id": 42,
                            "source_title": "جعبه ابزار",
                            "media_type": "video",
                            "file_name": "fix.mp4",
                            "text": "",
                        }
                    ],
                )
                self.assertEqual(result["category"], "ابزارها و ادیتورها")
                self.assertEqual(len(result["recommended_forwards"]), 1)
                self.assertEqual(result["recommended_forwards"][0]["message_id"], 42)
                self.assertEqual(result["recommended_forwards"][0]["label"], "ویدیو رفع ارور خروجی")

    def test_cloud_config_sync_and_session_export(self) -> None:
        import os
        from unittest.mock import patch

        from src.cloud_sync import CloudStateSync, export_sqlite_session_to_string
        from src.config import load_config

        with patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "k",
                "SPACE_HOST": "demo-support-agent.hf.space",
                "WEBAPP_PUBLIC_URL": "",
                "WEBAPP_ENABLE_TUNNEL": "",
                "PORT": "7860",
            },
            clear=False,
        ):
            cfg = load_config(require_gemini=True, require_live=False)
            self.assertEqual(cfg.webapp_public_url, "https://demo-support-agent.hf.space")
            self.assertFalse(cfg.webapp_enable_tunnel)
            self.assertEqual(cfg.webapp_port, 7860)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "kb.db"
            style_path = tmp_path / "style.md"
            style_path.write_text("- لحن صمیمی", encoding="utf-8")

            mock_api = MagicMock()
            with SupportDatabase(db_path) as db:
                sync = CloudStateSync("hf_test", "user/ds", db_path, style_path, api=mock_api)
                ok = sync.backup_database_snapshot(db)
                self.assertTrue(ok)
                self.assertEqual(mock_api.upload_file.call_count, 2)

        real_session = Path("data/support_userbot.session")
        if real_session.exists():
            s = export_sqlite_session_to_string("data/support_userbot")
            self.assertTrue(len(s) > 20)

    def test_pure_thank_you_detector(self) -> None:
        from src.live_agent import is_pure_thank_you

        for msg in [
            "ممنونم ازتون 🙏",
            "مرسی خیلی لطف کردید ❤️",
            "دمتون گرم درست شد",
            "خیلی سپاسگزارم",
            "Thanks!",
            "🙏🙏❤️",
        ]:
            self.assertTrue(is_pure_thank_you(msg), f"Expected True for: {msg}")

        for msg in [
            "ممنون میشم راهنمایی کنید",
            "ممنون ولی هنوز ارور میده",
            "مرسی، چطور نصبش کنم؟",
            "سلام وقت بخیر الایت موشن نصب نمیشه ممنون میشم کمک کنید",
            "تشکر، فقط لینک دانلود رو هم میفرستید؟",
        ]:
            self.assertFalse(is_pure_thank_you(msg), f"Expected False for: {msg}")

    def test_same_day_greeting_suppression(self) -> None:
        from datetime import datetime, timedelta, timezone
        from src.live_agent import _TEHRAN_TZ, has_replied_today
        from src.rag_engine import strip_leading_greeting

        self.assertEqual(
            strip_leading_greeting("سلام دوست عزیز وقتتون بخیر 🌱\n\nفایل زیر رو نصب کنید"),
            "فایل زیر رو نصب کنید",
        )
        self.assertEqual(
            strip_leading_greeting("سلام وقت بخیر، این نسخه رو تست کنید"),
            "این نسخه رو تست کنید",
        )
        self.assertEqual(
            strip_leading_greeting("این نسخه رو تست کنید"),
            "این نسخه رو تست کنید",
        )

        now = datetime(2026, 12, 6, 14, 0, tzinfo=_TEHRAN_TZ)
        yesterday = now - timedelta(days=1)
        self.assertFalse(has_replied_today([SimpleNamespace(out=False, date=now)], now=now))
        self.assertFalse(has_replied_today([SimpleNamespace(out=True, date=yesterday)], now=now))
        self.assertTrue(has_replied_today([SimpleNamespace(out=True, date=now - timedelta(hours=2))], now=now))

    def test_concurrent_db_reads(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from src.database import KBEntry

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "concurrent.db"
            with SupportDatabase(db_path) as db:
                db.add_entry(
                    KBEntry(
                        id=None,
                        category="خروجی",
                        app_name="Alight Motion",
                        problem_summary="خطای خروجی گرفتن",
                        sample_questions="خروجی نمیگیره ارور میده",
                        canonical_answer="کیفیت رو روی 1080 و 30 فریم بگذارید.",
                        keywords="خروجی الایت",
                        embedding=[0.4, 0.5, 0.6],
                    )
                )

                def _worker(i: int) -> int:
                    res = db.hybrid_search(f"خروجی الایت {i}", query_embedding=[0.4, 0.5, 0.6], limit=3)
                    return len(res)

                with ThreadPoolExecutor(max_workers=6) as pool:
                    counts = list(pool.map(_worker, range(24)))
                self.assertTrue(all(c == 1 for c in counts))

    def test_night_avatar_schedule_and_sync(self) -> None:
        import asyncio
        from datetime import datetime
        from src.live_agent import _TEHRAN_TZ, is_off_hours_tehran, sync_night_avatar

        self.assertFalse(is_off_hours_tehran(datetime(2026, 12, 6, 22, 59, tzinfo=_TEHRAN_TZ)))
        self.assertTrue(is_off_hours_tehran(datetime(2026, 12, 6, 23, 0, tzinfo=_TEHRAN_TZ)))
        self.assertTrue(is_off_hours_tehran(datetime(2026, 12, 7, 3, 30, tzinfo=_TEHRAN_TZ)))
        self.assertTrue(is_off_hours_tehran(datetime(2026, 12, 7, 7, 59, tzinfo=_TEHRAN_TZ)))
        self.assertFalse(is_off_hours_tehran(datetime(2026, 12, 7, 8, 0, tzinfo=_TEHRAN_TZ)))
        self.assertFalse(is_off_hours_tehran(datetime(2026, 12, 7, 18, 0, tzinfo=_TEHRAN_TZ)))

        class _FakeClient:
            def __init__(self) -> None:
                self.calls: list[str] = []

            async def upload_file(self, path: str) -> str:
                self.calls.append(f"upload:{Path(path).name}")
                return "input_file"

            async def __call__(self, req: object) -> object:
                name = type(req).__name__
                self.calls.append(name)
                if name == "UploadProfilePhotoRequest":
                    return SimpleNamespace(photo=SimpleNamespace(id=987654321))
                return SimpleNamespace()

            async def get_profile_photos(self, _who: str, limit: int = 5) -> list[object]:
                return [
                    SimpleNamespace(id=987654321, access_hash=111, file_reference=b"ref1"),
                    SimpleNamespace(id=123456789, access_hash=222, file_reference=b"ref0"),
                ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            avatar_file = tmp_path / "closed.png"
            avatar_file.write_bytes(b"png")
            with SupportDatabase(tmp_path / "test.db") as db:
                fake = _FakeClient()

                # 23:05 -> upload temporary night avatar
                r1 = asyncio.run(
                    sync_night_avatar(
                        fake,  # type: ignore[arg-type]
                        db,
                        avatar_file,
                        now=datetime(2026, 12, 6, 23, 5, tzinfo=_TEHRAN_TZ),
                    )
                )
                self.assertEqual(r1, "activated")
                self.assertEqual(db.get_meta("night_avatar_active"), "1")
                self.assertEqual(db.get_meta("night_avatar_photo_id"), "987654321")

                # 23:30 -> idempotent noop
                r2 = asyncio.run(
                    sync_night_avatar(
                        fake,  # type: ignore[arg-type]
                        db,
                        avatar_file,
                        now=datetime(2026, 12, 6, 23, 30, tzinfo=_TEHRAN_TZ),
                    )
                )
                self.assertEqual(r2, "noop")

                # 08:00 -> delete only temporary night photo
                r3 = asyncio.run(
                    sync_night_avatar(
                        fake,  # type: ignore[arg-type]
                        db,
                        avatar_file,
                        now=datetime(2026, 12, 7, 8, 0, tzinfo=_TEHRAN_TZ),
                    )
                )
                self.assertEqual(r3, "restored")
                self.assertEqual(db.get_meta("night_avatar_active"), "0")
                self.assertEqual(db.get_meta("night_avatar_photo_id"), "")
                self.assertEqual(
                    fake.calls,
                    ["upload:closed.png", "UploadProfilePhotoRequest", "DeletePhotosRequest"],
                )


class FuzzySearchTests(unittest.TestCase):
    def test_search_normalization_and_fuzzy_matching(self) -> None:
        from src.webapp import normalize_search_text, score_chat_match

        self.assertEqual(normalize_search_text("علي‌رضا كرمی"), "علی رضا کرمی")
        self.assertEqual(normalize_search_text("۱۲۳"), "123")

        # Partial Persian name with Arabic/ZWNJ differences
        self.assertGreater(
            score_chat_match("علی رضا", name="علي‌رضا محمدی", username="alireza_dev", chat_id=111),
            0,
        )
        # Partial username with @
        self.assertGreater(
            score_chat_match("@hesam", name="حسام", username="HesamSharif1", chat_id=222),
            0,
        )
        # Out-of-order multi-word tokens
        self.assertGreater(
            score_chat_match("محمدی رضا", name="علی رضا محمدی", username="reza", chat_id=333),
            0,
        )
        # Light typo (fuzzy)
        self.assertGreater(
            score_chat_match("alirzea", name="Alireza", username="alirezadev", chat_id=444),
            0,
        )
        # Exact > prefix > substring > non-match
        s_exact = score_chat_match("reza", name="Reza", username="reza", chat_id=1)
        s_prefix = score_chat_match("rez", name="Reza Karimi", username="reza_k", chat_id=2)
        s_sub = score_chat_match("karim", name="Reza Karimi", username="rk", chat_id=3)
        s_miss = score_chat_match("zzzzz", name="Reza Karimi", username="rk", chat_id=4)
        self.assertGreater(s_exact, s_prefix)
        self.assertGreater(s_prefix, s_sub)
        self.assertEqual(s_miss, 0)


class TunnelWatchdogTests(unittest.TestCase):
    def test_health_watchdog_forces_reconnect_on_two_503s(self) -> None:
        import asyncio
        from unittest.mock import patch
        from src.tunnel import CloudflareWorkerRelay

        relay = CloudflareWorkerRelay(
            "https://example.workers.dev",
            "secret",
            "http://127.0.0.1:8787",
            health_check_interval=0.02,
            health_retry_delay=0.02,
        )

        aborted = []

        class _FakeTransport:
            def abort(self) -> None:
                aborted.append("aborted")

        class _FakeProbeClient:
            def __init__(self, **_kw: object) -> None:
                pass

            async def __aenter__(self) -> "_FakeProbeClient":
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

            async def get(self, _url: str) -> SimpleNamespace:
                return SimpleNamespace(status_code=503)

        async def _run() -> None:
            relay._current_ws = SimpleNamespace(transport=_FakeTransport())

            async def _hanging_conn() -> None:
                await asyncio.sleep(10)

            relay._conn_task = asyncio.create_task(_hanging_conn())
            wd_task = asyncio.create_task(relay._health_watchdog_loop())
            for _ in range(30):
                if relay._conn_task.cancelled() or aborted:
                    break
                await asyncio.sleep(0.02)
            relay._stop_event.set()
            wd_task.cancel()
            try:
                await wd_task
            except asyncio.CancelledError:
                pass
            try:
                await relay._conn_task
            except asyncio.CancelledError:
                pass
            self.assertEqual(aborted, ["aborted"])
            self.assertTrue(relay._conn_task.cancelled())

        with patch("src.tunnel.httpx.AsyncClient", _FakeProbeClient):
            asyncio.run(_run())


class BusyErrorHandlingTests(unittest.TestCase):
    def test_analyze_chat_returns_friendly_503_when_ai_busy(self) -> None:
        from fastapi.testclient import TestClient
        from src.kb_builder import is_ai_overloaded_error
        from src.webapp import create_webapp

        self.assertTrue(is_ai_overloaded_error(RuntimeError("Error code: 503 - service_unavailable")))
        self.assertTrue(is_ai_overloaded_error(RuntimeError("429 Too Many Requests")))
        self.assertTrue(is_ai_overloaded_error(TimeoutError("Request timed out")))
        self.assertFalse(is_ai_overloaded_error(ValueError("bad json")))

        bot_token = "123456:TEST_TOKEN"
        admin_id = 9990001
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(
                gemini_api_key="dummy",
                data_dir=tmp_path,
                db_path=tmp_path / "kb.db",
                style_profile_path=tmp_path / "style.md",
                kb_export_path=tmp_path / "kb.json",
                control_bot_token=bot_token,
                admin_telegram_id=admin_id,
            )
            with SupportDatabase(cfg.db_path) as db:
                brain = SupportBrain(cfg, db, client=MagicMock())
                brain.analyze_resolved_chat = MagicMock(
                    side_effect=RuntimeError("Request timed out (503 high demand)")
                )
                fake_control = SimpleNamespace(get_mode=lambda: "approve", set_mode=lambda _m: None)

                async def _get_entity(cid):
                    return SimpleNamespace(id=cid)

                async def _get_messages(entity, limit=20):
                    return [SimpleNamespace(id=1, out=False, raw_text="سلام نصب نمیشه", fwd_from=None)]

                fake_tg = SimpleNamespace(get_entity=_get_entity, get_messages=_get_messages)
                app = create_webapp(cfg, db, brain, fake_tg, fake_control)
                client = TestClient(app)

                from src.webapp import create_session_token

                token = create_session_token(bot_token, admin_id)

                resp = client.post(
                    "/api/chats/123/analyze-chat",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 503)
                self.assertEqual(resp.json()["detail"], "سرور شلوغه، بعدا امتحان کنید")


class AutoClearDraftsTests(unittest.TestCase):
    def test_reply_clears_pending_drafts_for_chat(self) -> None:
        from fastapi.testclient import TestClient
        from src.database import PendingDraft
        from src.webapp import create_session_token, create_webapp

        bot_token = "123456:TEST_TOKEN"
        admin_id = 9990001
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(
                gemini_api_key="dummy",
                data_dir=tmp_path,
                db_path=tmp_path / "kb.db",
                style_profile_path=tmp_path / "style.md",
                kb_export_path=tmp_path / "kb.json",
                control_bot_token=bot_token,
                admin_telegram_id=admin_id,
            )
            with SupportDatabase(cfg.db_path) as db:
                db.save_draft(PendingDraft("d1", 101, "DM", True, 1, "Ali", "Q1", False, "R1", 0.9, "فونت", "ok"))
                db.save_draft(PendingDraft("d2", 101, "DM", True, 2, "Ali", "Q2", False, "R2", 0.9, "فونت", "ok"))
                db.save_draft(PendingDraft("d3", 202, "DM", True, 3, "Reza", "Q3", False, "R3", 0.9, "نصب", "ok"))

                brain = SupportBrain(cfg, db, client=MagicMock())
                fake_control = SimpleNamespace(get_mode=lambda: "approve", set_mode=lambda _m: None)

                async def _send_msg(chat_id, text, **_kw):
                    return SimpleNamespace(id=777)

                async def _fwd_msgs(chat_id, msg_ids, **_kw):
                    return [SimpleNamespace(id=888)]

                async def _read_ack(_chat_id, **_kw):
                    return None

                fake_tg = SimpleNamespace(
                    send_message=_send_msg,
                    forward_messages=_fwd_msgs,
                    send_read_acknowledge=_read_ack,
                )
                app = create_webapp(cfg, db, brain, fake_tg, fake_control)
                client = TestClient(app)
                token = create_session_token(bot_token, admin_id)

                r1 = client.post(
                    "/api/chats/101/send-text",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"text": "سلام انجام شد"},
                )
                self.assertEqual(r1.status_code, 200)
                pending = db.list_pending_drafts(status="pending")
                self.assertEqual([d.draft_id for d in pending], ["d3"])

                r2 = client.post(
                    "/api/chats/202/forward",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"from_chat_id": "me", "message_ids": [55]},
                )
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(db.list_pending_drafts(status="pending"), [])


class ModelCooldownTests(unittest.TestCase):
    def test_overloaded_model_is_skipped_during_cooldown(self) -> None:
        from src.kb_builder import _MODEL_COOLDOWN_UNTIL, call_gemini_json

        calls: list[str] = []

        def _fake_create(*, model: str, **_kw: object) -> SimpleNamespace:
            calls.append(model)
            if model == "gemini-3.5-flash-lite":
                raise RuntimeError("Error code: 503 - service_unavailable (high demand)")
            return SimpleNamespace(output_text='{"ok": true}')

        fake_client = SimpleNamespace(interactions=SimpleNamespace(create=_fake_create))
        _MODEL_COOLDOWN_UNTIL.clear()
        try:
            r1 = call_gemini_json(fake_client, "gemini-3.5-flash-lite", "sys", "in", {"type": "object"})
            self.assertEqual(r1, {"ok": True})
            self.assertEqual(calls, ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])

            calls.clear()
            r2 = call_gemini_json(fake_client, "gemini-3.5-flash-lite", "sys", "in", {"type": "object"})
            self.assertEqual(r2, {"ok": True})
            self.assertEqual(calls, ["gemini-3.1-flash-lite"])
        finally:
            _MODEL_COOLDOWN_UNTIL.clear()


if __name__ == "__main__":
    unittest.main()
