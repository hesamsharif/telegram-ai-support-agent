"""Cloud persistence sync (Hugging Face Private Dataset) and Telethon StringSession export."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from telethon.sessions import SQLiteSession, StringSession

logger = logging.getLogger(__name__)


def export_sqlite_session_to_string(session_path: str) -> str:
    """Read a local Telethon `.session` SQLite file offline and export it as a StringSession."""
    sess = SQLiteSession(session_path)
    try:
        if not getattr(sess, "auth_key", None):
            raise ValueError(f"Telethon session at '{session_path}' has no auth_key (not logged in).")
        return StringSession.save(sess)
    finally:
        sess.close()


class CloudStateSync:
    """Syncs SQLite Knowledge Base and Style Profile with a Private Hugging Face Dataset."""

    def __init__(
        self,
        hf_token: str,
        hf_data_repo: str,
        db_path: Path,
        style_profile_path: Path,
        api: Any | None = None,
    ) -> None:
        self.hf_token = (hf_token or "").strip()
        self.hf_data_repo = (hf_data_repo or "").strip()
        self.db_path = db_path
        self.style_profile_path = style_profile_path
        self._api = api
        self._pending_task: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.hf_token and self.hf_data_repo)

    def _get_api(self) -> Any:
        if self._api is None:
            from huggingface_hub import HfApi

            self._api = HfApi(token=self.hf_token)
        return self._api

    def download_initial_state(self) -> bool:
        """Download support_kb.db and style_profile.md from HF Private Dataset if present."""
        if not self.enabled:
            return False

        from huggingface_hub import hf_hub_download

        downloaded_any = False
        targets = [
            ("support_kb.db", self.db_path),
            ("style_profile.md", self.style_profile_path),
        ]
        for filename, dest in targets:
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                cached = hf_hub_download(
                    repo_id=self.hf_data_repo,
                    filename=filename,
                    repo_type="dataset",
                    token=self.hf_token,
                )
                shutil.copyfile(cached, dest)
                downloaded_any = True
                logger.info("Downloaded %s from HF dataset %s -> %s", filename, self.hf_data_repo, dest)
            except Exception as exc:
                logger.info("Skipping initial download of %s (%s)", filename, exc)
        return downloaded_any

    def backup_database_snapshot(self, db: Any) -> bool:
        """Create a consistent SQLite online backup and upload DB + style profile to HF Dataset."""
        if not self.enabled:
            return False

        api = self._get_api()
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=".db") as tmp:
                tmp_path = Path(tmp.name)

            dst = sqlite3.connect(str(tmp_path))
            try:
                db.conn.backup(dst)
            finally:
                dst.close()

            api.upload_file(
                path_or_fileobj=str(tmp_path),
                path_in_repo="support_kb.db",
                repo_id=self.hf_data_repo,
                repo_type="dataset",
                commit_message="Sync support_kb.db snapshot",
            )
            if self.style_profile_path.exists():
                api.upload_file(
                    path_or_fileobj=str(self.style_profile_path),
                    path_in_repo="style_profile.md",
                    repo_id=self.hf_data_repo,
                    repo_type="dataset",
                    commit_message="Sync style_profile.md",
                )
            logger.info("Synced database snapshot to HF dataset %s", self.hf_data_repo)
            return True
        except Exception as exc:
            logger.warning("HF dataset backup failed: %s", exc)
            return False
        finally:
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass

    def schedule_backup(self, db: Any, delay_seconds: float = 10.0) -> None:
        """Debounce rapid DB writes and upload snapshot in a background thread."""
        if not self.enabled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        if self._pending_task and not self._pending_task.done():
            self._pending_task.cancel()

        async def _delayed() -> None:
            await asyncio.sleep(delay_seconds)
            await asyncio.to_thread(self.backup_database_snapshot, db)

        self._pending_task = loop.create_task(_delayed())

    async def periodic_sync_loop(self, db: Any, interval_seconds: int = 1200) -> None:
        """Periodically sync the database snapshot every 20 minutes."""
        if not self.enabled:
            return
        while True:
            await asyncio.sleep(interval_seconds)
            await asyncio.to_thread(self.backup_database_snapshot, db)
