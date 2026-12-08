"""Email approval notification sender (stdlib smtplib + local media/outbox preview)."""

from __future__ import annotations

from email.message import EmailMessage
import html
import os
from pathlib import Path
import smtplib
from typing import Any


class EmailNotifier:
    """Builds approval emails with one-time Approve/Reject links and writes local outbox previews."""

    def __init__(self, email_cfg: dict[str, Any], outbox_dir: Path | str) -> None:
        self.cfg = dict(email_cfg or {})
        self.outbox_dir = Path(outbox_dir)

    def _setting(self, key: str, env_key: str, default: str = "") -> str:
        val = os.environ.get(env_key)
        if val is not None and val.strip():
            return val.strip()
        cfg_val = self.cfg.get(key)
        return str(cfg_val).strip() if cfg_val is not None else default

    def is_smtp_configured(self) -> bool:
        return bool(
            self._setting("smtp_host", "SMTP_HOST")
            and self._setting("approval_email_to", "APPROVAL_EMAIL_TO")
        )

    def send_approval_email(
        self,
        *,
        upload_id: int,
        clip_id: int,
        title: str,
        description: str,
        scheduled_publish_at: str | None,
        approve_token: str,
        reject_token: str,
    ) -> dict[str, Any]:
        """Write local .html + .eml preview in media/outbox and send via SMTP if configured."""
        base_url = self._setting("public_base_url", "PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
        approve_url = f"{base_url}/api/approvals/action?token={approve_token}&action=approve"
        reject_url = f"{base_url}/api/approvals/action?token={reject_token}&action=reject"
        sched_text = scheduled_publish_at or "Immediate when approved"

        html_body = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>YouTubeAgency Approval: {html.escape(title)}</title></head>
<body style="font-family:Segoe UI,Arial,sans-serif;background:#0f1318;color:#e6edf3;padding:24px;">
  <div style="max-width:600px;margin:0 auto;background:#161c24;border:1px solid #2a3442;border-radius:10px;padding:20px;">
    <h2 style="margin-top:0;">YouTubeAgency · Short Ready for Approval</h2>
    <p><strong>Clip #{clip_id} (Upload #{upload_id})</strong></p>
    <p><strong>Title:</strong> {html.escape(title)}</p>
    <p><strong>Description:</strong> {html.escape(description)}</p>
    <p><strong>Scheduled Upload:</strong> {html.escape(sched_text)}</p>
    <div style="margin-top:20px;display:flex;gap:12px;">
      <a href="{html.escape(approve_url)}" style="background:#22c55e;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:600;">Approve &amp; Queue Upload</a>
      <a href="{html.escape(reject_url)}" style="background:#ef4444;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:600;">Reject</a>
    </div>
  </div>
</body>
</html>
"""

        msg = EmailMessage()
        smtp_user = self._setting("smtp_user", "SMTP_USER", "youtubeagency@localhost")
        recipient = self._setting("approval_email_to", "APPROVAL_EMAIL_TO", "owner@localhost")
        msg["Subject"] = f"[YouTubeAgency] Approve Short #{clip_id}: {title[:60]}"
        msg["From"] = smtp_user
        msg["To"] = recipient
        msg.set_content(
            f"Clip #{clip_id}: {title}\n"
            f"Scheduled: {sched_text}\n\n"
            f"Approve: {approve_url}\n"
            f"Reject:  {reject_url}\n"
        )
        msg.add_alternative(html_body, subtype="html")

        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        html_path = self.outbox_dir / f"approval_{upload_id}.html"
        eml_path = self.outbox_dir / f"approval_{upload_id}.eml"
        html_path.write_text(html_body, encoding="utf-8")
        eml_path.write_bytes(msg.as_bytes())

        smtp_sent = False
        smtp_error: str | None = None
        smtp_status = "outbox_only_missing_smtp_pass"
        smtp_host = self._setting("smtp_host", "SMTP_HOST")
        smtp_pass = self._setting("smtp_pass", "SMTP_PASS")
        if smtp_host and self._setting("approval_email_to", "APPROVAL_EMAIL_TO") and smtp_pass:
            smtp_port = int(self._setting("smtp_port", "SMTP_PORT", "587"))
            try:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                    server.starttls()
                    if smtp_user and smtp_pass:
                        server.login(smtp_user, smtp_pass)
                    server.send_message(msg)
                smtp_sent = True
                smtp_status = "sent"
            except Exception as exc:
                smtp_error = f"{type(exc).__name__}: {exc}"
                smtp_status = "smtp_error"

        return {
            "upload_id": upload_id,
            "clip_id": clip_id,
            "recipient": recipient,
            "approve_url": approve_url,
            "reject_url": reject_url,
            "outbox_html": str(html_path),
            "outbox_eml": str(eml_path),
            "smtp_sent": smtp_sent,
            "smtp_status": smtp_status,
            "smtp_error": smtp_error,
        }

    def send_test_email(self) -> dict[str, Any]:
        """Send a test approval email (or write a test outbox preview if SMTP_PASS is unset)."""
        return self.send_approval_email(
            upload_id=0,
            clip_id=0,
            title="YouTubeAgency Test Approval Notification",
            description="This is a test approval email verifying your Gmail SMTP & outbox configuration.",
            scheduled_publish_at="Immediate when approved",
            approve_token="test-approve-token",
            reject_token="test-reject-token",
        )
