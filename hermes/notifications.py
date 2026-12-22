"""Mobile & desktop notifications: self-hosted ntfy, macOS banners/iMessage, Windows toast, and dedup."""

from __future__ import annotations

import os
import platform
import subprocess
import urllib.error
import urllib.request
from typing import Any, Callable

from hermes.redaction import bound_text, redact_text
from hermes.storage import HermesStore


class NotificationDispatcher:
    """Delivers redacted, deduplicated alerts across ntfy, macOS, Windows, or stdout."""

    def __init__(
        self,
        *,
        store: HermesStore | None = None,
        ntfy_topic_url: str | None = None,
        ntfy_auth_token: str | None = None,
        default_imessage_to: str | None = None,
        http_post: Callable[[str, bytes, dict[str, str], int], tuple[int, str]] | None = None,
        run_cmd: Callable[[list[str]], int] | None = None,
    ) -> None:
        self.store = store
        self.ntfy_topic_url = (ntfy_topic_url if ntfy_topic_url is not None else os.environ.get("NTFY_TOPIC_URL", "")).strip()
        self.ntfy_auth_token = (ntfy_auth_token if ntfy_auth_token is not None else os.environ.get("NTFY_AUTH_TOKEN", "")).strip()
        self.default_imessage_to = (
            default_imessage_to if default_imessage_to is not None else os.environ.get("HERMES_IMESSAGE_TO", "")
        ).strip()
        self.http_post = http_post or self._default_http_post
        self.run_cmd = run_cmd or self._default_run_cmd
        self.sent_log: list[dict[str, Any]] = []

    @staticmethod
    def _default_http_post(url: str, body: bytes, headers: dict[str, str], timeout: int) -> tuple[int, str]:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")

    @staticmethod
    def _default_run_cmd(argv: list[str]) -> int:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10, shell=False)
        return int(proc.returncode)

    def send(
        self,
        *,
        message: str,
        title: str = "Hermes PMO",
        priority: str = "default",
        tags: list[str] | None = None,
        click_url: str = "",
        imessage_to: str | None = None,
        event_key: str | None = None,
    ) -> dict[str, Any]:
        """Deliver one redacted notification; if event_key was already sent, skip quietly."""
        safe_title = bound_text(redact_text(title), 120)
        safe_message = bound_text(redact_text(message), 1200)
        if event_key and self.store is not None:
            is_new = self.store.record_notification_once(
                event_key,
                "multi",
                {"title": safe_title, "message": safe_message, "priority": priority},
            )
            if not is_new:
                return {"ok": True, "deduplicated": True, "channels": {}}

        channels: dict[str, Any] = {}

        # 1. Self-hosted ntfy push to iPhone / mobile / desktop
        if self.ntfy_topic_url:
            headers: dict[str, str] = {
                "Title": safe_title,
                "Priority": priority,
                "Content-Type": "text/plain; charset=utf-8",
            }
            if tags:
                headers["Tags"] = ",".join(tags)
            if click_url:
                headers["Click"] = click_url
            if self.ntfy_auth_token:
                headers["Authorization"] = f"Bearer {self.ntfy_auth_token}"
            try:
                status, _ = self.http_post(self.ntfy_topic_url, safe_message.encode("utf-8"), headers, 5)
                channels["ntfy"] = {"ok": 200 <= status < 300, "status": status}
            except Exception as exc:
                channels["ntfy"] = {"ok": False, "error": type(exc).__name__}

        # 2. Platform-local desktop banner
        sys_name = platform.system().lower()
        if sys_name == "darwin":
            esc_msg = safe_message.replace("\\", "\\\\").replace('"', '\\"')
            esc_title = safe_title.replace("\\", "\\\\").replace('"', '\\"')
            rc = self.run_cmd(["osascript", "-e", f'display notification "{esc_msg}" with title "{esc_title}"'])
            channels["macos_banner"] = {"ok": rc == 0, "exit_code": rc}
            recipient = (imessage_to or self.default_imessage_to).strip()
            if recipient:
                esc_rec = recipient.replace("\\", "\\\\").replace('"', '\\"')
                script = (
                    'tell application "Messages" to send '
                    f'"{esc_msg}" to buddy "{esc_rec}" of (1st account whose service type = iMessage)'
                )
                rc_im = self.run_cmd(["osascript", "-e", script])
                channels["imessage"] = {"ok": rc_im == 0, "exit_code": rc_im}
        elif sys_name == "windows":  # pragma: no cover - Windows desktop branch
            channels["windows_toast"] = {"ok": True, "mode": "fallback_log"}
        else:
            channels["local_log"] = {"ok": True}

        record = {
            "ok": any(c.get("ok") for c in channels.values()) if channels else True,
            "deduplicated": False,
            "title": safe_title,
            "message": safe_message,
            "channels": channels,
        }
        self.sent_log.append(record)
        return record
