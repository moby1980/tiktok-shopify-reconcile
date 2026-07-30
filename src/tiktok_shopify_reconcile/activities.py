"""Kanban attività: board, timeline eventi, allegati e reminder."""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema

STATUS_NUOVO = "nuovo"
STATUS_IN_CORSO = "in_corso"
STATUS_TERMINATO = "terminato"
STATUSES = (STATUS_NUOVO, STATUS_IN_CORSO, STATUS_TERMINATO)

PRIORITY_ALTA = "alta"
PRIORITY_MEDIA = "media"
PRIORITY_BASSA = "bassa"
PRIORITIES = (PRIORITY_ALTA, PRIORITY_MEDIA, PRIORITY_BASSA)

EVENT_NOTE = "note"
EVENT_STATUS = "status"
EVENT_LINK = "link"
EVENT_CHAT = "chat"
EVENT_EMAIL = "email"
EVENT_SYSTEM = "system"

REMINDER_PENDING = "pending"
REMINDER_DONE = "done"
REMINDER_SNOOZED = "snoozed"
REMINDER_CANCELLED = "cancelled"

SOURCE_MANUAL = "manual"
SOURCE_DUE_DATE = "due_date"
SOURCE_ENGINE_RULE = "engine_rule"

CONTENT_EVENT_TYPES = frozenset({EVENT_NOTE, EVENT_LINK, EVENT_CHAT, EVENT_EMAIL})
WORKFLOW_EVENT_TYPES = frozenset({EVENT_STATUS, EVENT_SYSTEM})

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_NOTE = 5
# Starlette di default accetta parti multipart solo fino a 1 MB.
MAX_MULTIPART_PART_SIZE = MAX_ATTACHMENT_BYTES + (512 * 1024)


@dataclass(frozen=True)
class AttachmentUpload:
    original_name: str
    mime_type: str | None
    content: bytes


async def parse_activity_note_form(request: Any) -> Any:
    """Parse multipart form con limite parti adeguato agli allegati."""
    return await request.form(
        max_files=MAX_ATTACHMENTS_PER_NOTE + 5,
        max_fields=20,
        max_part_size=MAX_MULTIPART_PART_SIZE,
    )


async def collect_attachment_uploads(form: Any) -> list[AttachmentUpload]:
    candidates: list[Any] = []
    if hasattr(form, "multi_items"):
        for key, value in form.multi_items():
            if key == "attachments":
                candidates.append(value)
    if hasattr(form, "getlist"):
        for value in form.getlist("attachments"):
            candidates.append(value)
    single = form.get("attachments") if hasattr(form, "get") else None
    if single is not None:
        candidates.append(single)

    uploads: list[AttachmentUpload] = []
    seen: set[int] = set()
    for item in candidates:
        if item is None or id(item) in seen:
            continue
        read_fn = getattr(item, "read", None)
        if read_fn is None:
            continue
        fname = str(getattr(item, "filename", None) or "").strip()
        if not fname:
            fname = "allegato.bin"
        data = await read_fn()
        if not data:
            if getattr(item, "filename", None):
                raise ValueError(
                    f"Il file «{fname}» non è stato letto (vuoto o oltre 10 MB). "
                    "Riduci la dimensione e riprova."
                )
            continue
        seen.add(id(item))
        content_type = getattr(item, "content_type", None)
        uploads.append(
            AttachmentUpload(
                original_name=fname,
                mime_type=str(content_type) if content_type else None,
                content=data,
            )
        )
    return uploads


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _today_iso() -> str:
    return date.today().isoformat()


def _normalize_priority(value: str | None) -> str:
    v = (value or "").strip().lower()
    return v if v in PRIORITIES else PRIORITY_MEDIA


def _normalize_status(value: str | None) -> str | None:
    v = (value or "").strip().lower()
    return v if v in STATUSES else None


def _parse_date(value: str | None) -> str | None:
    if not value or not str(value).strip():
        return None
    s = str(value).strip()[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    return None


def _parse_datetime_local(value: str | None) -> str | None:
    if not value or not str(value).strip():
        return None
    s = str(value).strip()
    if len(s) == 10:
        return f"{s} 09:00:00"
    s = s.replace("T", " ")
    if len(s) == 16:
        return f"{s}:00"
    if len(s) >= 19:
        return s[:19]
    return None


def is_overdue(due_date: str | None, status: str) -> bool:
    if status == STATUS_TERMINATO or not due_date:
        return False
    d = _parse_date(due_date)
    if not d:
        return False
    return d < _today_iso()


def _add_event(
    conn: sqlite3.Connection,
    activity_id: int,
    event_type: str,
    body: str,
    *,
    meta_json: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO activity_events (activity_id, event_type, body, meta_json, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (activity_id, event_type, body.strip(), meta_json, _now_iso()),
    )
    return int(cur.lastrowid)


def create_activity(
    conn: sqlite3.Connection,
    *,
    title: str,
    priority: str | None = None,
    due_date: str | None = None,
    description: str | None = None,
    source_type: str | None = None,
    source_ref: str | None = None,
) -> int:
    ensure_extended_schema(conn)
    title_clean = (title or "").strip()
    if not title_clean:
        raise ValueError("Titolo obbligatorio.")
    desc_clean = (description or "").strip() or None
    now = _now_iso()
    cur = conn.execute(
        """
        INSERT INTO activities (
          title, status, priority, due_date, description,
          created_at, updated_at, source_type, source_ref
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            title_clean,
            STATUS_NUOVO,
            _normalize_priority(priority),
            _parse_date(due_date),
            desc_clean,
            now,
            now,
            (source_type or "manual").strip() or "manual",
            (source_ref or "").strip() or None,
        ),
    )
    aid = int(cur.lastrowid)
    _add_event(conn, aid, EVENT_SYSTEM, "Attività creata.")
    return aid


def set_activity_status(conn: sqlite3.Connection, activity_id: int, new_status: str) -> bool:
    ensure_extended_schema(conn)
    st = _normalize_status(new_status)
    if not st:
        return False
    row = conn.execute(
        "SELECT status FROM activities WHERE id = ?", (activity_id,)
    ).fetchone()
    if not row:
        return False
    old = str(row[0] or "")
    if old == st:
        return True
    now = _now_iso()
    fields: list[str] = ["status = ?", "updated_at = ?"]
    params: list[Any] = [st, now]
    if st == STATUS_IN_CORSO and old == STATUS_NUOVO:
        fields.append("started_at = COALESCE(started_at, ?)")
        params.append(now)
    if st == STATUS_TERMINATO:
        fields.append("completed_at = ?")
        params.append(now)
    params.append(activity_id)
    conn.execute(
        f"UPDATE activities SET {', '.join(fields)} WHERE id = ?",
        params,
    )
    labels = {
        STATUS_NUOVO: "Nuovo",
        STATUS_IN_CORSO: "In corso",
        STATUS_TERMINATO: "Terminato",
    }
    _add_event(
        conn,
        activity_id,
        EVENT_STATUS,
        f"Stato: {labels.get(old, old)} → {labels.get(st, st)}",
    )
    return True


def update_activity_fields(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    title: str | None = None,
    priority: str | None = None,
    due_date: str | None = None,
    clear_due: bool = False,
    description: str | None = None,
) -> bool:
    ensure_extended_schema(conn)
    row = conn.execute("SELECT id FROM activities WHERE id = ?", (activity_id,)).fetchone()
    if not row:
        return False
    sets: list[str] = ["updated_at = ?"]
    params: list[Any] = [_now_iso()]
    if title is not None:
        t = title.strip()
        if not t:
            raise ValueError("Titolo obbligatorio.")
        sets.append("title = ?")
        params.append(t)
    if priority is not None:
        sets.append("priority = ?")
        params.append(_normalize_priority(priority))
    if clear_due:
        sets.append("due_date = NULL")
    elif due_date is not None:
        sets.append("due_date = ?")
        params.append(_parse_date(due_date))
    if description is not None:
        desc = description.strip()
        sets.append("description = ?")
        params.append(desc if desc else None)
    params.append(activity_id)
    conn.execute(f"UPDATE activities SET {', '.join(sets)} WHERE id = ?", params)
    return True


def add_note(
    conn: sqlite3.Connection,
    activity_id: int,
    body: str,
    *,
    remind_at: str | None = None,
    has_attachments: bool = False,
) -> tuple[int, int | None]:
    ensure_extended_schema(conn)
    text = (body or "").strip()
    if not text and not has_attachments:
        raise ValueError("Testo nota o allegato obbligatorio.")
    if not conn.execute("SELECT 1 FROM activities WHERE id = ?", (activity_id,)).fetchone():
        raise ValueError("Attività non trovata.")
    event_id = _add_event(conn, activity_id, EVENT_NOTE, text or "—")
    conn.execute(
        "UPDATE activities SET updated_at = ? WHERE id = ?",
        (_now_iso(), activity_id),
    )
    reminder_id: int | None = None
    dt = _parse_datetime_local(remind_at)
    if dt:
        reminder_id = add_reminder(
            conn,
            activity_id,
            remind_at=dt,
            message=text[:200],
            source=SOURCE_MANUAL,
            event_id=event_id,
        )
    return event_id, reminder_id


def get_event(conn: sqlite3.Connection, event_id: int) -> dict[str, Any] | None:
    ensure_extended_schema(conn)
    cur = conn.execute(
        """
        SELECT id, activity_id, event_type, body, meta_json, created_at
        FROM activity_events
        WHERE id = ?
        """,
        (event_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description] if cur.description else []
    return dict(zip(cols, row, strict=True))


def _event_has_attachments(conn: sqlite3.Connection, event_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM activity_attachments WHERE event_id = ? LIMIT 1",
        (event_id,),
    ).fetchone()
    return row is not None


def update_note(
    conn: sqlite3.Connection,
    activity_id: int,
    event_id: int,
    body: str,
    *,
    has_new_attachments: bool = False,
) -> bool:
    ensure_extended_schema(conn)
    event = get_event(conn, event_id)
    if not event:
        raise ValueError("Nota non trovata.")
    if int(event["activity_id"]) != activity_id:
        raise ValueError("Nota non appartiene a questa attività.")
    if str(event.get("event_type") or "") != EVENT_NOTE:
        raise ValueError("Solo le note sono modificabili.")
    text = (body or "").strip()
    if not text and not _event_has_attachments(conn, event_id) and not has_new_attachments:
        raise ValueError("Testo nota o allegato obbligatorio.")
    conn.execute(
        "UPDATE activity_events SET body = ? WHERE id = ?",
        (text or "—", event_id),
    )
    conn.execute(
        "UPDATE activities SET updated_at = ? WHERE id = ?",
        (_now_iso(), activity_id),
    )
    return True


def delete_note(
    conn: sqlite3.Connection,
    activity_id: int,
    event_id: int,
    storage_root: Path,
) -> bool:
    ensure_extended_schema(conn)
    event = get_event(conn, event_id)
    if not event:
        raise ValueError("Nota non trovata.")
    if int(event["activity_id"]) != activity_id:
        raise ValueError("Nota non appartiene a questa attività.")
    if str(event.get("event_type") or "") != EVENT_NOTE:
        raise ValueError("Solo le note sono eliminabili.")
    cur = conn.execute(
        """
        SELECT id, activity_id, stored_name
        FROM activity_attachments
        WHERE event_id = ?
        """,
        (event_id,),
    )
    cols = [d[0] for d in cur.description] if cur.description else []
    for row in cur.fetchall():
        path = attachment_file_path(storage_root, dict(zip(cols, row, strict=True)))
        if path.is_file():
            path.unlink()
    conn.execute("DELETE FROM activity_events WHERE id = ?", (event_id,))
    conn.execute(
        "UPDATE activities SET updated_at = ? WHERE id = ?",
        (_now_iso(), activity_id),
    )
    return True


def activity_attachments_dir(storage_root: Path, activity_id: int) -> Path:
    path = storage_root / "activity_attachments" / str(activity_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def add_attachments_to_event(
    conn: sqlite3.Connection,
    *,
    activity_id: int,
    event_id: int,
    storage_root: Path,
    uploads: list[AttachmentUpload],
) -> list[dict[str, Any]]:
    ensure_extended_schema(conn)
    if not uploads:
        return []
    if len(uploads) > MAX_ATTACHMENTS_PER_NOTE:
        raise ValueError(f"Massimo {MAX_ATTACHMENTS_PER_NOTE} allegati per nota.")
    dest_dir = activity_attachments_dir(storage_root, activity_id)
    now = _now_iso()
    saved: list[dict[str, Any]] = []
    for up in uploads:
        name = (up.original_name or "").strip()
        if not name:
            continue
        if len(up.content) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"File troppo grande: {name} (max 10 MB).")
        stored = f"{uuid.uuid4().hex}{Path(name).suffix.lower()}"
        (dest_dir / stored).write_bytes(up.content)
        cur = conn.execute(
            """
            INSERT INTO activity_attachments (
              activity_id, event_id, stored_name, original_name, mime_type, size_bytes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                activity_id,
                event_id,
                stored,
                name,
                (up.mime_type or "").strip() or None,
                len(up.content),
                now,
            ),
        )
        saved.append(
            {
                "id": int(cur.lastrowid),
                "event_id": event_id,
                "original_name": name,
                "mime_type": up.mime_type,
                "size_bytes": len(up.content),
                "created_at": now,
            }
        )
    return saved


def get_attachment(conn: sqlite3.Connection, attachment_id: int) -> dict[str, Any] | None:
    ensure_extended_schema(conn)
    cur = conn.execute("SELECT * FROM activity_attachments WHERE id = ?", (attachment_id,))
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description] if cur.description else []
    return dict(zip(cols, row, strict=True))


def attachment_file_path(storage_root: Path, row: dict[str, Any]) -> Path:
    return activity_attachments_dir(storage_root, int(row["activity_id"])) / str(row["stored_name"])


def list_attachments_by_activity(
    conn: sqlite3.Connection, activity_id: int
) -> dict[int, list[dict[str, Any]]]:
    ensure_extended_schema(conn)
    rows = list_activity_attachments(conn, activity_id)
    by_event: dict[int, list[dict[str, Any]]] = {}
    for rec in rows:
        by_event.setdefault(int(rec["event_id"]), []).append(rec)
    return by_event


def list_activity_attachments(
    conn: sqlite3.Connection, activity_id: int
) -> list[dict[str, Any]]:
    ensure_extended_schema(conn)
    cur = conn.execute(
        """
        SELECT id, event_id, original_name, mime_type, size_bytes, created_at
        FROM activity_attachments
        WHERE activity_id = ?
        ORDER BY created_at DESC, id DESC
        """,
        (activity_id,),
    )
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def add_standalone_attachments(
    conn: sqlite3.Connection,
    *,
    activity_id: int,
    storage_root: Path,
    uploads: list[AttachmentUpload],
) -> list[dict[str, Any]]:
    ensure_extended_schema(conn)
    if not uploads:
        raise ValueError("Seleziona almeno un file.")
    if not conn.execute("SELECT 1 FROM activities WHERE id = ?", (activity_id,)).fetchone():
        raise ValueError("Attività non trovata.")
    names = ", ".join(u.original_name for u in uploads[:3])
    if len(uploads) > 3:
        names += f" (+{len(uploads) - 3})"
    event_id = _add_event(conn, activity_id, EVENT_SYSTEM, f"Allegati: {names}")
    conn.execute(
        "UPDATE activities SET updated_at = ? WHERE id = ?",
        (_now_iso(), activity_id),
    )
    return add_attachments_to_event(
        conn,
        activity_id=activity_id,
        event_id=event_id,
        storage_root=storage_root,
        uploads=uploads,
    )


def delete_attachment(
    conn: sqlite3.Connection,
    attachment_id: int,
    storage_root: Path,
) -> int | None:
    ensure_extended_schema(conn)
    row = get_attachment(conn, attachment_id)
    if not row:
        return None
    activity_id = int(row["activity_id"])
    path = attachment_file_path(storage_root, row)
    conn.execute("DELETE FROM activity_attachments WHERE id = ?", (attachment_id,))
    conn.execute(
        "UPDATE activities SET updated_at = ? WHERE id = ?",
        (_now_iso(), activity_id),
    )
    if path.is_file():
        path.unlink()
    return activity_id


def delete_activity(
    conn: sqlite3.Connection,
    activity_id: int,
    storage_root: Path,
) -> bool:
    """Elimina un'attività con eventi, reminder, allegati e file su disco."""
    import shutil

    ensure_extended_schema(conn)
    row = conn.execute("SELECT id FROM activities WHERE id = ?", (activity_id,)).fetchone()
    if not row:
        return False
    att_dir = activity_attachments_dir(storage_root, activity_id)
    # SQLite: FK CASCADE non garantito (foreign_keys off) → delete espliciti.
    conn.execute("DELETE FROM activity_attachments WHERE activity_id = ?", (activity_id,))
    conn.execute("DELETE FROM activity_reminders WHERE activity_id = ?", (activity_id,))
    conn.execute("DELETE FROM activity_events WHERE activity_id = ?", (activity_id,))
    conn.execute("DELETE FROM activities WHERE id = ?", (activity_id,))
    if att_dir.exists():
        shutil.rmtree(att_dir, ignore_errors=True)
    return True


def add_reminder(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    remind_at: str,
    message: str | None = None,
    source: str = SOURCE_MANUAL,
    event_id: int | None = None,
) -> int:
    ensure_extended_schema(conn)
    dt = _parse_datetime_local(remind_at)
    if not dt:
        raise ValueError("Data/ora reminder non valida.")
    if not conn.execute("SELECT 1 FROM activities WHERE id = ?", (activity_id,)).fetchone():
        raise ValueError("Attività non trovata.")
    cur = conn.execute(
        """
        INSERT INTO activity_reminders (
          activity_id, event_id, remind_at, message, status, source, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            activity_id,
            event_id,
            dt,
            (message or "").strip() or None,
            REMINDER_PENDING,
            source,
            _now_iso(),
        ),
    )
    return int(cur.lastrowid)


def complete_reminder(conn: sqlite3.Connection, reminder_id: int) -> bool:
    ensure_extended_schema(conn)
    cur = conn.execute(
        """
        UPDATE activity_reminders
        SET status = ?, completed_at = ?
        WHERE id = ? AND status = ?
        """,
        (REMINDER_DONE, _now_iso(), reminder_id, REMINDER_PENDING),
    )
    return cur.rowcount > 0


def get_activity(conn: sqlite3.Connection, activity_id: int) -> dict[str, Any] | None:
    ensure_extended_schema(conn)
    cur = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,))
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description] if cur.description else []
    return dict(zip(cols, row, strict=True))


def list_events(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    descending: bool = False,
) -> list[dict[str, Any]]:
    ensure_extended_schema(conn)
    order = "DESC" if descending else "ASC"
    cur = conn.execute(
        f"""
        SELECT id, event_type, body, meta_json, created_at
        FROM activity_events
        WHERE activity_id = ?
        ORDER BY created_at {order}, id {order}
        """,
        (activity_id,),
    )
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def split_timeline(
    events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    content: list[dict[str, Any]] = []
    workflow: list[dict[str, Any]] = []
    for event in events:
        et = str(event.get("event_type") or "")
        if et in WORKFLOW_EVENT_TYPES:
            workflow.append(event)
        elif et in CONTENT_EVENT_TYPES:
            content.append(event)
        else:
            content.append(event)
    return content, workflow


def list_reminders(
    conn: sqlite3.Connection, activity_id: int, *, pending_only: bool = False
) -> list[dict[str, Any]]:
    ensure_extended_schema(conn)
    where = "WHERE activity_id = ?"
    params: list[Any] = [activity_id]
    if pending_only:
        where += " AND status = ?"
        params.append(REMINDER_PENDING)
    cur = conn.execute(
        f"""
        SELECT id, event_id, remind_at, message, status, source, created_at, completed_at
        FROM activity_reminders
        {where}
        ORDER BY remind_at ASC, id ASC
        """,
        params,
    )
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def list_board_activities(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    ensure_extended_schema(conn)
    where = ""
    params: list[Any] = []
    if status:
        st = _normalize_status(status)
        if st:
            where = "WHERE a.status = ?"
            params.append(st)
    params.append(limit)
    cur = conn.execute(
        f"""
        SELECT
          a.*,
          (SELECT COUNT(*) FROM activity_events e
           WHERE e.activity_id = a.id AND e.event_type = ?) AS note_count,
          (SELECT MIN(r.remind_at) FROM activity_reminders r
           WHERE r.activity_id = a.id AND r.status = ?) AS next_reminder_at
        FROM activities a
        {where}
        ORDER BY
          CASE a.priority WHEN 'alta' THEN 0 WHEN 'media' THEN 1 ELSE 2 END,
          (a.due_date IS NULL), a.due_date ASC,
          a.updated_at DESC
        LIMIT ?
        """,
        [EVENT_NOTE, REMINDER_PENDING, *params],
    )
    cols = [d[0] for d in cur.description] if cur.description else []
    rows: list[dict[str, Any]] = []
    for r in cur.fetchall():
        rec = dict(zip(cols, r, strict=True))
        rec["overdue"] = is_overdue(rec.get("due_date"), str(rec.get("status") or ""))
        rows.append(rec)
    return rows


def board_counts(conn: sqlite3.Connection) -> dict[str, int]:
    ensure_extended_schema(conn)
    out: dict[str, int] = {}
    for st in STATUSES:
        out[st] = conn.execute(
            "SELECT COUNT(*) FROM activities WHERE status = ?", (st,)
        ).fetchone()[0]
    today = _today_iso()
    out["reminders_today"] = conn.execute(
        """
        SELECT COUNT(*) FROM activity_reminders
        WHERE status = ? AND substr(remind_at, 1, 10) <= ?
        """,
        (REMINDER_PENDING, today),
    ).fetchone()[0]
    out["overdue"] = conn.execute(
        """
        SELECT COUNT(*) FROM activities
        WHERE status != ? AND due_date IS NOT NULL AND due_date < ?
        """,
        (STATUS_TERMINATO, today),
    ).fetchone()[0]
    return out


def event_type_label(event_type: str) -> str:
    labels = {
        EVENT_NOTE: "Nota",
        EVENT_STATUS: "Stato",
        EVENT_LINK: "Link",
        EVENT_CHAT: "Chat",
        EVENT_EMAIL: "Email",
        EVENT_SYSTEM: "Sistema",
    }
    return labels.get(event_type, event_type)
