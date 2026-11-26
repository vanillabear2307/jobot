"""Chrome launcher and extension-heartbeat health monitor (3 missed beats -> restart + alert)."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from app import bot
from app.config import BASE_DIR

logger = logging.getLogger("job_automator.chrome")

_WINDOWS_CHROME_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)


def find_chrome_executable(configured_path: str = "") -> str | None:
    """Locate Chrome executable from CHROME_PATH or standard OS locations."""
    if configured_path.strip() and Path(configured_path.strip()).exists():
        return configured_path.strip()
    for candidate in _WINDOWS_CHROME_PATHS:
        if Path(candidate).exists():
            return candidate
    for name in ("google-chrome", "chromium", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


class ChromeManager:
    """Manages dedicated JobBot Chrome process and heartbeat health checks."""

    def __init__(
        self,
        *,
        chrome_path: str = "",
        profile_dir: Path | None = None,
        extension_dir: Path | None = None,
        heartbeat_seconds: int = 60,
        spawner: Callable[[list[str]], subprocess.Popen[bytes]] | None = None,
    ) -> None:
        self.chrome_path = chrome_path
        self.profile_dir = profile_dir or (BASE_DIR / "data" / "chrome_profile")
        self.extension_dir = extension_dir or (BASE_DIR.parent / "extension")
        self.heartbeat_seconds = max(10, heartbeat_seconds)
        self._spawner = spawner or (lambda cmd: subprocess.Popen(cmd))
        self.process: subprocess.Popen[bytes] | None = None
        self.last_heartbeat_ts: float = time.time()
        self.missed_beats: int = 0
        self.restart_count: int = 0

    def build_launch_args(self, start_url: str = "http://127.0.0.1:8000/dashboard/progress") -> list[str]:
        exe = find_chrome_executable(self.chrome_path)
        if not exe:
            raise FileNotFoundError("Chrome executable not found; set CHROME_PATH in .env.")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            exe,
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if self.extension_dir.exists():
            args.append(f"--load-extension={self.extension_dir}")
        args.append(start_url)
        return args

    def launch(self, start_url: str = "http://127.0.0.1:8000/dashboard/progress") -> None:
        args = self.build_launch_args(start_url)
        self.process = self._spawner(args)
        self.last_heartbeat_ts = time.time()
        self.missed_beats = 0
        logger.info("Launched JobBot Chrome (pid=%s).", getattr(self.process, "pid", "?"))

    def record_heartbeat(self, now_ts: float | None = None) -> None:
        self.last_heartbeat_ts = now_ts if now_ts is not None else time.time()
        self.missed_beats = 0

    def terminate(self) -> None:
        if self.process is not None:
            try:
                self.process.terminate()
            except OSError:
                pass
            self.process = None

    async def check_health(
        self,
        *,
        now_ts: float | None = None,
        bot_token: str = "",
        owner_id: str = "",
    ) -> bool:
        """Check heartbeat; after 3 missed beats restart Chrome and send Telegram alert.

        Returns True if healthy, False if a restart was triggered.
        """
        now = now_ts if now_ts is not None else time.time()
        elapsed = now - self.last_heartbeat_ts
        if elapsed <= self.heartbeat_seconds * 1.5:
            self.missed_beats = 0
            return True

        self.missed_beats += 1
        logger.warning("Extension heartbeat missed (%d/3).", self.missed_beats)
        if self.missed_beats < 3:
            return True

        self.terminate()
        self.launch()
        self.restart_count += 1
        token = bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        owner = owner_id or os.environ.get("TELEGRAM_OWNER_ID", "")
        await bot.send_notification(
            token,
            owner,
            f"JobBot Chrome restarted after {self.missed_beats or 3} missed extension heartbeats.",
        )
        return False
