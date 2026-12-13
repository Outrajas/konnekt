"""Manual-only single-email sender. Never wired into automated pipeline stages."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import aiosmtplib

from konnekt import telemetry
from konnekt.config import Settings
from konnekt.db import connect, init_schema
from konnekt.outreach import daily_cap, is_suppressed_or_contacted, sent_today


class ManualSendRefused(RuntimeError):
    """Raised when a safety gate blocks sending."""


def _read_pdf_bytes(path: Path) -> bytes:
    if not path.is_file():
        raise ManualSendRefused(f"Attachment not found: {path}")
    return path.read_bytes()


@dataclass(frozen=True)
class ManualSendResult:
    person_id: int
    to_email: str
    from_email: str
    subject: str
    sent: bool
    dry_run: bool = False


async def send_manual_draft(
    settings: Settings,
    *,
    person_id: int,
    to_email: str,
    confirm_send: bool = False,
    dry_run: bool = False,
    enforce_daily_cap: bool = True,
    attachment_path: Path | None = None,
    transport_fn=None,
) -> ManualSendResult:
    """Send one persisted draft ONLY when manually toggled (`confirm_send=True`)."""
    if not confirm_send:
        raise ManualSendRefused(
            "Manual send toggle is off. Pass --confirm-send to explicitly authorize sending."
        )
    if not dry_run and not getattr(settings, "smtp_send_enabled", False):
        raise ManualSendRefused(
            "Email sending is disabled by default (KONNEKT_SMTP_SEND_ENABLED=false). "
            "Pass --enable-send or set KONNEKT_SMTP_SEND_ENABLED=true."
        )

    from_addr = (settings.smtp_send_user or settings.operator_email or "").strip()
    if not from_addr:
        raise ManualSendRefused(
            "Sender email missing. Set KONNEKT_SMTP_SEND_USER / KONNEKT_OPERATOR_EMAIL."
        )
    password = (
        settings.smtp_send_password.get_secret_value()
        if getattr(settings, "smtp_send_password", None)
        else ""
    )
    if not dry_run and not password:
        raise ManualSendRefused(
            "Gmail App Password missing. Set KONNEKT_SMTP_SEND_PASSWORD in .env."
        )

    normalized_to = to_email.strip().casefold()
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        if is_suppressed_or_contacted(conn, normalized_to, person_id=person_id):
            raise ManualSendRefused(
                f"Recipient {normalized_to} (person_id={person_id}) is suppressed "
                "or already contacted."
            )
        if enforce_daily_cap:
            cap = daily_cap(conn)
            used = sent_today(conn)
            if used >= cap:
                raise ManualSendRefused(f"Daily outreach ramp cap reached ({used}/{cap}).")

        draft_row = conn.execute(
            "SELECT subject, body FROM draft WHERE person_id=? ORDER BY id DESC LIMIT 1",
            (person_id,),
        ).fetchone()
        if draft_row is None:
            raise ManualSendRefused(f"No draft found in DB for person_id={person_id}.")
        subject = str(draft_row["subject"] or "").strip()
        body = str(draft_row["body"] or "").strip()
        if not subject or not body:
            raise ManualSendRefused(f"Draft for person_id={person_id} is empty.")
    finally:
        conn.close()

    if dry_run:
        telemetry.emit(
            "DRAFT",
            f"[DRY-RUN] would send '{subject}' from {from_addr} -> {normalized_to}",
        )
        return ManualSendResult(
            person_id=person_id,
            to_email=normalized_to,
            from_email=from_addr,
            subject=subject,
            sent=False,
            dry_run=True,
        )

    msg = EmailMessage()
    sender_display = (
        f"{settings.operator_name.strip()} <{from_addr}>"
        if getattr(settings, "operator_name", "").strip()
        else from_addr
    )
    msg["From"] = sender_display
    msg["To"] = normalized_to
    msg["Subject"] = subject
    msg.set_content(body)
    if attachment_path is not None:
        pdf_path = Path(attachment_path)
        pdf_bytes = await asyncio.to_thread(_read_pdf_bytes, pdf_path)
        msg.add_attachment(
            pdf_bytes,
            maintype="application",
            subtype="pdf",
            filename=pdf_path.name,
        )

    telemetry.emit("SMTP", f"manual send from {from_addr} -> {normalized_to} ({subject})")
    if transport_fn is not None:
        await transport_fn(msg, settings)
    else:
        await aiosmtplib.send(
            msg,
            hostname=settings.smtp_send_host,
            port=settings.smtp_send_port,
            start_tls=True,
            username=from_addr,
            password=password,
            timeout=settings.smtp_timeout,
        )

    now = datetime.now(UTC)
    follow_up_due = (now + timedelta(days=5)).isoformat()
    wconn = connect(settings.db_path)
    try:
        wconn.execute(
            "INSERT INTO outreach(person_id,email,sent_at,channel,outcome,follow_up_due,notes) "
            "VALUES(?,?,?,?, 'none',?,?)",
            (
                person_id,
                normalized_to,
                now.isoformat(),
                "email",
                follow_up_due,
                f"manual_send_from={from_addr}",
            ),
        )
        wconn.commit()
    finally:
        wconn.close()

    return ManualSendResult(
        person_id=person_id,
        to_email=normalized_to,
        from_email=from_addr,
        subject=subject,
        sent=True,
        dry_run=False,
    )
