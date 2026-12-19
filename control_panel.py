"""Simple Windows desktop GUI control panel for Telegram AI Support Agent."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import tkinter as tk
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
HEALTH_URL = "http://127.0.0.1:8787/health"
LOG_PATH = PROJECT_DIR / "data" / "agent_startup.log"
VBS_SOURCE = PROJECT_DIR / "start_agent_silent.vbs"

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _startup_vbs_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "TelegramSupportAgent.vbs"


def is_local_agent_running() -> bool:
    """Return True if the Windows supervisor or src.main run process is active."""
    ps_cmd = (
        "if (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { "
        "($_.Name -match '^powershell.*\\.exe$' -and $_.CommandLine -match 'start_agent_supervisor\\.ps1') -or "
        "($_.Name -match '^python.*\\.exe$' -and $_.CommandLine -match 'src\\.main\\s+run') "
        "}) { 'RUNNING' } else { 'STOPPED' }"
    )
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        creationflags=_NO_WINDOW,
        timeout=8,
    )
    return "RUNNING" in (res.stdout or "")


def check_cloud_health(url: str = HEALTH_URL) -> bool:
    """Return True if the Cloudflare Worker relay reports the agent online."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "SupportAgentControlPanel/1.0"})
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:
        return False


def start_local_agent(project_dir: Path = PROJECT_DIR) -> None:
    """Launch the detached single-instance supervisor silently."""
    vbs = project_dir / "start_agent_silent.vbs"
    subprocess.Popen(
        ["wscript.exe", str(vbs)],
        cwd=str(project_dir),
        creationflags=_NO_WINDOW,
    )


def stop_local_agent() -> None:
    """Stop all local supervisor and src.main run processes."""
    ps_cmd = (
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { "
        "($_.Name -match '^powershell.*\\.exe$' -and $_.CommandLine -match 'start_agent_supervisor\\.ps1') -or "
        "($_.Name -match '^python.*\\.exe$' -and $_.CommandLine -match 'src\\.main') "
        "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
        capture_output=True,
        creationflags=_NO_WINDOW,
        timeout=10,
    )


def is_startup_enabled() -> bool:
    """Return True if TelegramSupportAgent.vbs is present in Windows Startup."""
    return _startup_vbs_path().exists()


def set_startup_enabled(project_dir: Path, enabled: bool) -> None:
    """Enable or disable automatic launch on Windows sign-in."""
    dst = _startup_vbs_path()
    src = project_dir / "start_agent_silent.vbs"
    if enabled:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    else:
        if dst.exists():
            dst.unlink()


class ControlPanelApp:
    """Dark Obsidian Tkinter window for one-click agent control."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("کنترل ربات پشتیبانی هوشمند")
        self.root.configure(bg="#0b1120")
        self.root.resizable(False, False)

        w, h = 370, 425
        sx = (self.root.winfo_screenwidth() - w) // 2
        sy = (self.root.winfo_screenheight() - h) // 2
        self.root.geometry(f"{w}x{h}+{sx}+{sy}")

        self._busy = False
        self._build_ui()
        self._schedule_refresh(immediate=True)

    def _build_ui(self) -> None:
        tk.Label(
            self.root,
            text="کنترل ربات پشتیبانی هوشمند",
            font=("Segoe UI", 14, "bold"),
            fg="#f8fafc",
            bg="#0b1120",
        ).pack(pady=(18, 12))

        card = tk.Frame(self.root, bg="#131c31", highlightbackground="#233252", highlightthickness=1)
        card.pack(fill="x", padx=20, pady=(0, 14))

        self.lbl_local = tk.Label(
            card,
            text="⏳ در حال بررسی وضعیت ویندوز...",
            font=("Segoe UI", 10, "bold"),
            fg="#cbd5e1",
            bg="#131c31",
            anchor="e",
        )
        self.lbl_local.pack(fill="x", padx=14, pady=(12, 4))

        self.lbl_cloud = tk.Label(
            card,
            text="⏳ در حال بررسی وب‌اپ کلودفلر...",
            font=("Segoe UI", 10),
            fg="#94a3b8",
            bg="#131c31",
            anchor="e",
        )
        self.lbl_cloud.pack(fill="x", padx=14, pady=(2, 12))

        btn_cfg = {
            "font": ("Segoe UI", 10, "bold"),
            "fg": "#ffffff",
            "activeforeground": "#ffffff",
            "bd": 0,
            "relief": "flat",
            "cursor": "hand2",
            "height": 2,
        }

        self.btn_start = tk.Button(
            self.root,
            text="▶  روشن کردن ربات",
            bg="#10b981",
            activebackground="#059669",
            command=self._on_start,
            **btn_cfg,
        )
        self.btn_start.pack(fill="x", padx=20, pady=4)

        self.btn_stop = tk.Button(
            self.root,
            text="⏹  خاموش کردن ربات",
            bg="#ef4444",
            activebackground="#dc2626",
            command=self._on_stop,
            **btn_cfg,
        )
        self.btn_stop.pack(fill="x", padx=20, pady=4)

        row = tk.Frame(self.root, bg="#0b1120")
        row.pack(fill="x", padx=20, pady=4)

        self.btn_restart = tk.Button(
            row,
            text="🔄  ری‌استارت",
            bg="#3b82f6",
            activebackground="#2563eb",
            command=self._on_restart,
            **btn_cfg,
        )
        self.btn_restart.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.btn_logs = tk.Button(
            row,
            text="📄  مشاهده لاگ",
            bg="#334155",
            activebackground="#475569",
            command=self._on_logs,
            **btn_cfg,
        )
        self.btn_logs.pack(side="right", fill="x", expand=True, padx=(4, 0))

        self.startup_var = tk.BooleanVar(value=is_startup_enabled())
        chk = tk.Checkbutton(
            self.root,
            text="اجرای خودکار با روشن شدن ویندوز (Startup)",
            variable=self.startup_var,
            command=self._on_toggle_startup,
            font=("Segoe UI", 9),
            fg="#cbd5e1",
            bg="#0b1120",
            selectcolor="#131c31",
            activebackground="#0b1120",
            activeforeground="#ffffff",
            cursor="hand2",
        )
        chk.pack(pady=(10, 4))

        self.lbl_feedback = tk.Label(
            self.root,
            text="",
            font=("Segoe UI", 9),
            fg="#38bdf8",
            bg="#0b1120",
        )
        self.lbl_feedback.pack(pady=(4, 10))

    def _set_feedback(self, msg: str) -> None:
        self.root.after(0, lambda: self.lbl_feedback.config(text=msg))

    def _run_action(self, label: str, fn) -> None:
        if self._busy:
            return
        self._busy = True
        self._set_feedback(label)

        def _worker() -> None:
            try:
                fn()
            except Exception as exc:
                self._set_feedback(f"خطا: {str(exc)[:60]}")
            finally:
                self._busy = False
                self._refresh_once()

        threading.Thread(target=_worker, daemon=True).start()

    def _on_start(self) -> None:
        def _do() -> None:
            if not is_local_agent_running():
                start_local_agent(PROJECT_DIR)
                time.sleep(3)
            self._set_feedback("ربات روشن شد ✅")

        self._run_action("در حال روشن کردن ربات...", _do)

    def _on_stop(self) -> None:
        def _do() -> None:
            stop_local_agent()
            time.sleep(1.5)
            self._set_feedback("ربات روی ویندوز خاموش شد ⏹")

        self._run_action("در حال خاموش کردن ربات...", _do)

    def _on_restart(self) -> None:
        def _do() -> None:
            stop_local_agent()
            time.sleep(2)
            start_local_agent(PROJECT_DIR)
            time.sleep(3)
            self._set_feedback("ربات ری‌استارت شد 🔄")

        self._run_action("در حال ری‌استارت ربات...", _do)

    def _on_logs(self) -> None:
        if LOG_PATH.exists():
            subprocess.Popen(["notepad.exe", str(LOG_PATH)])
        else:
            self._set_feedback("فایل لاگ هنوز ساخته نشده است.")

    def _on_toggle_startup(self) -> None:
        enabled = bool(self.startup_var.get())
        set_startup_enabled(PROJECT_DIR, enabled)
        self._set_feedback("اجرای خودکار ویندوز فعال شد ✅" if enabled else "اجرای خودکار ویندوز غیرفعال شد")

    def _refresh_once(self) -> None:
        def _poll() -> None:
            local_up = is_local_agent_running()
            cloud_up = check_cloud_health()
            local_txt = "🟢 وضعیت ویندوز: روشن" if local_up else "🔴 وضعیت ویندوز: خاموش"
            local_col = "#34d399" if local_up else "#f87171"
            cloud_txt = "🟢 وب‌اپ کلودفلر: آنلاین" if cloud_up else "🔴 وب‌اپ کلودفلر: آفلاین"
            cloud_col = "#38bdf8" if cloud_up else "#fbbf24"
            self.root.after(
                0,
                lambda: (
                    self.lbl_local.config(text=local_txt, fg=local_col),
                    self.lbl_cloud.config(text=cloud_txt, fg=cloud_col),
                ),
            )

        threading.Thread(target=_poll, daemon=True).start()

    def _schedule_refresh(self, *, immediate: bool = False) -> None:
        if immediate:
            self._refresh_once()
        self.root.after(3000, lambda: self._schedule_refresh(immediate=True))


def main() -> None:
    root = tk.Tk()
    ControlPanelApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
