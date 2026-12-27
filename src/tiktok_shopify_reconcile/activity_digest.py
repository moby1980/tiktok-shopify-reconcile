"""Riepilogo giornaliero attività (scadenze / reminder) via email SMTP."""

from __future__ import annotations

import html
import os
import smtplib
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.message import EmailMessage
from typing import Any, Callable

from tiktok_shopify_reconcile.activities import (
    PRIORITY_ALTA,
    PRIORITY_BASSA,
    PRIORITY_MEDIA,
    REMINDER_PENDING,
    STATUS_TERMINATO,
    is_overdue,
)
from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

DIGEST_LAST_SENT_KEY = "activities_digest_last_sent_date"

PRIORITY_LABELS = {
    PRIORITY_ALTA: "Alta",
    PRIORITY_MEDIA: "Media",
    PRIORITY_BASSA: "Bassa",
}

STATUS_LABELS = {
    "nuovo": "Nuovo",
    "in_corso": "In corso",
    "terminato": "Terminato",
}


@dataclass(frozen=True)
class DigestActivity:
    id: int
    title: str
    status: str
    priority: str
    due_date: str | None
    overdue: bool
    reminder_at: str | None = None
    reminder_message: str | None = None


@dataclass(frozen=True)
class ActivityDigest:
    as_of: str
    overdue: list[DigestActivity] = field(default_factory=list)
    reminders: list[DigestActivity] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.overdue and not self.reminders

    @property
    def total(self) -> int:
        return len(self.overdue) + len(self.reminders)


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str
    mail_to: str
    mail_from: str
    use_tls: bool
    use_ssl: bool
    base_url: str

    @property
    def configured(self) -> bool:
        return bool(self.host and self.mail_to)


@dataclass(frozen=True)
class DigestSendResult:
    sent: bool
    skipped_reason: str | None = None
    subject: str | None = None
    overdue_count: int = 0
    reminder_count: int = 0
    dry_run_body: str | None = None


def _today_iso() -> str:
    return date.today().isoformat()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def app_kv_get(conn: sqlite3.Connection, key: str) -> str | None:
    ensure_extended_schema(conn)
    row = conn.execute("SELECT value FROM app_kv WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row else None


def app_kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    ensure_extended_schema(conn)
    conn.execute(
        """
        INSERT INTO app_kv (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, _now_iso()),
    )


def smtp_config_from_env() -> SmtpConfig:
    host = (os.environ.get("SMTP_HOST") or "").strip()
    port_raw = (os.environ.get("SMTP_PORT") or "587").strip()
    try:
        port = int(port_raw)
    except ValueError:
        port = 587
    user = (os.environ.get("SMTP_USER") or "").strip()
    password = (os.environ.get("SMTP_PASSWORD") or "").strip()
    mail_to = (os.environ.get("ACTIVITIES_DIGEST_TO") or "").strip()
    mail_from = (os.environ.get("ACTIVITIES_DIGEST_FROM") or mail_to or user).strip()
    use_ssl = (os.environ.get("SMTP_SSL") or "").strip().lower() in {"1", "true", "yes"}
    tls_raw = (os.environ.get("SMTP_TLS") or "").strip().lower()
    if tls_raw in {"0", "false", "no"}:
        use_tls = False
    elif tls_raw in {"1", "true", "yes"}:
        use_tls = True
    else:
        use_tls = not use_ssl
    base = (os.environ.get("TSR_PUBLIC_BASE_URL") or "http://127.0.0.1:8765").strip().rstrip("/")
    return SmtpConfig(
        host=host,
        port=port,
        user=user,
        password=password,
        mail_to=mail_to,
        mail_from=mail_from,
        use_tls=use_tls,
        use_ssl=use_ssl,
        base_url=base,
    )


def collect_activity_digest(
    conn: sqlite3.Connection,
    *,
    as_of: str | None = None,
) -> ActivityDigest:
    ensure_extended_schema(conn)
    day = as_of or _today_iso()
    overdue_rows = conn.execute(
        """
        SELECT id, title, status, priority, due_date
        FROM activities
        WHERE status != ?
          AND due_date IS NOT NULL
          AND due_date < ?
        ORDER BY
          CASE priority WHEN 'alta' THEN 0 WHEN 'media' THEN 1 ELSE 2 END,
          due_date ASC,
          id ASC
        """,
        (STATUS_TERMINATO, day),
    ).fetchall()
    overdue: list[DigestActivity] = []
    for r in overdue_rows:
        overdue.append(
            DigestActivity(
                id=int(r[0]),
                title=str(r[1]),
                status=str(r[2]),
                priority=str(r[3]),
                due_date=str(r[4]) if r[4] else None,
                overdue=True,
            )
        )

    reminder_rows = conn.execute(
        """
        SELECT
          a.id, a.title, a.status, a.priority, a.due_date,
          r.remind_at, r.message
        FROM activity_reminders r
        JOIN activities a ON a.id = r.activity_id
        WHERE r.status = ?
          AND substr(r.remind_at, 1, 10) <= ?
          AND a.status != ?
        ORDER BY r.remind_at ASC, a.id ASC
        """,
        (REMINDER_PENDING, day, STATUS_TERMINATO),
    ).fetchall()
    reminders: list[DigestActivity] = []
    for r in reminder_rows:
        reminders.append(
            DigestActivity(
                id=int(r[0]),
                title=str(r[1]),
                status=str(r[2]),
                priority=str(r[3]),
                due_date=str(r[4]) if r[4] else None,
                overdue=is_overdue(str(r[4]) if r[4] else None, str(r[2])),
                reminder_at=str(r[5]) if r[5] else None,
                reminder_message=str(r[6]).strip() if r[6] else None,
            )
        )
    return ActivityDigest(as_of=day, overdue=overdue, reminders=reminders)


def _activity_url(base_url: str, activity_id: int) -> str:
    return f"{base_url.rstrip('/')}/attivita/{activity_id}"


def _line_label(item: DigestActivity) -> str:
    pri = PRIORITY_LABELS.get(item.priority, item.priority)
    st = STATUS_LABELS.get(item.status, item.status)
    return f"[{pri} · {st}] {item.title}"


def build_digest_messages(
    digest: ActivityDigest,
    *,
    base_url: str,
) -> tuple[str, str, str]:
    """Restituisce (subject, text, html)."""
    n_ov = len(digest.overdue)
    n_rm = len(digest.reminders)
    parts: list[str] = []
    if n_ov:
        parts.append(f"{n_ov} in ritardo")
    if n_rm:
        parts.append(f"{n_rm} reminder")
    subject = f"Attività: {', '.join(parts) or 'nulla'} — {digest.as_of}"

    board = f"{base_url.rstrip('/')}/attivita"
    text_lines = [
        f"Riepilogo attività al {digest.as_of}",
        "",
    ]
    html_parts = [
        f"<p>Riepilogo attività al <strong>{html.escape(digest.as_of)}</strong></p>",
    ]

    if digest.overdue:
        text_lines.append(f"In ritardo ({n_ov})")
        html_parts.append(f"<h2>In ritardo ({n_ov})</h2><ul>")
        for item in digest.overdue:
            url = _activity_url(base_url, item.id)
            due = item.due_date or "—"
            text_lines.append(f"- {_line_label(item)} — scadenza {due}")
            text_lines.append(f"  {url}")
            html_parts.append(
                "<li>"
                f"{html.escape(_line_label(item))} — scadenza {html.escape(due)}"
                f'<br/><a href="{html.escape(url)}">Apri scheda</a>'
                "</li>"
            )
        text_lines.append("")
        html_parts.append("</ul>")

    if digest.reminders:
        text_lines.append(f"Reminder in sospeso ({n_rm})")
        html_parts.append(f"<h2>Reminder in sospeso ({n_rm})</h2><ul>")
        for item in digest.reminders:
            url = _activity_url(base_url, item.id)
            when = (item.reminder_at or "")[:16] or "—"
            extra = f" — {item.reminder_message}" if item.reminder_message else ""
            text_lines.append(f"- {_line_label(item)} — {when}{extra}")
            text_lines.append(f"  {url}")
            msg_html = (
                f" — {html.escape(item.reminder_message)}" if item.reminder_message else ""
            )
            html_parts.append(
                "<li>"
                f"{html.escape(_line_label(item))} — {html.escape(when)}{msg_html}"
                f'<br/><a href="{html.escape(url)}">Apri scheda</a>'
                "</li>"
            )
        text_lines.append("")
        html_parts.append("</ul>")

    text_lines.extend(["Apri board:", board, ""])
    html_parts.append(f'<p><a href="{html.escape(board)}">Apri board attività</a></p>')

    return subject, "\n".join(text_lines), "\n".join(html_parts)


def send_smtp_email(
    cfg: SmtpConfig,
    *,
    subject: str,
    text_body: str,
    html_body: str,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.mail_from
    msg["To"] = cfg.mail_to
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    if cfg.use_ssl:
        with smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=30) as smtp:
            if cfg.user:
                smtp.login(cfg.user, cfg.password)
            smtp.send_message(msg)
        return

    with smtplib.SMTP(cfg.host, cfg.port, timeout=30) as smtp:
        smtp.ehlo()
        if cfg.use_tls:
            smtp.starttls()
            smtp.ehlo()
        if cfg.user:
            smtp.login(cfg.user, cfg.password)
        smtp.send_message(msg)


def send_activity_digest(
    conn: sqlite3.Connection,
    *,
    force: bool = False,
    dry_run: bool = False,
    cfg: SmtpConfig | None = None,
    send_fn: Callable[..., None] | None = None,
) -> DigestSendResult:
    """
    Invia il riepilogo se ci sono voci e non è già stato inviato oggi
    (salvo force). Con dry_run non invia e non aggiorna il marker.
    """
    config = cfg or smtp_config_from_env()
    digest = collect_activity_digest(conn)
    if digest.is_empty:
        return DigestSendResult(
            sent=False,
            skipped_reason="Nessuna attività in ritardo né reminder in sospeso.",
            overdue_count=0,
            reminder_count=0,
        )

    today = _today_iso()
    last = app_kv_get(conn, DIGEST_LAST_SENT_KEY)
    if not force and last == today:
        return DigestSendResult(
            sent=False,
            skipped_reason=f"Riepilogo già inviato oggi ({today}).",
            overdue_count=len(digest.overdue),
            reminder_count=len(digest.reminders),
        )

    subject, text_body, html_body = build_digest_messages(digest, base_url=config.base_url)

    if dry_run:
        return DigestSendResult(
            sent=False,
            skipped_reason="dry-run",
            subject=subject,
            overdue_count=len(digest.overdue),
            reminder_count=len(digest.reminders),
            dry_run_body=text_body,
        )

    if not config.configured:
        return DigestSendResult(
            sent=False,
            skipped_reason="SMTP non configurato (SMTP_HOST e ACTIVITIES_DIGEST_TO).",
            subject=subject,
            overdue_count=len(digest.overdue),
            reminder_count=len(digest.reminders),
            dry_run_body=text_body,
        )

    sender = send_fn or send_smtp_email
    sender(config, subject=subject, text_body=text_body, html_body=html_body)
    app_kv_set(conn, DIGEST_LAST_SENT_KEY, today)
    return DigestSendResult(
        sent=True,
        subject=subject,
        overdue_count=len(digest.overdue),
        reminder_count=len(digest.reminders),
    )


def digest_status_for_ui(conn: sqlite3.Connection) -> dict[str, Any]:
    cfg = smtp_config_from_env()
    digest = collect_activity_digest(conn)
    return {
        "configured": cfg.configured,
        "last_sent": app_kv_get(conn, DIGEST_LAST_SENT_KEY),
        "pending_total": digest.total,
        "overdue_count": len(digest.overdue),
        "reminder_count": len(digest.reminders),
    }
