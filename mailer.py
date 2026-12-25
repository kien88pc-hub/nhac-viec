import logging
import smtplib
import ssl
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from email.message import EmailMessage
from email.utils import formataddr

from flask import render_template

import config
import gcal
from db import db
from timeutil import fmt_dt, parse_dt, to_utc_ics

log = logging.getLogger("mailer")

KINDS = {
    "assigned": {
        "subject": "[Nhắc việc] Bạn được giao: {title}",
        "heading": "Bạn có một công việc mới",
        "color": "#2563eb",
    },
    "before": {
        "subject": "[Nhắc việc] Sắp đến hạn: {title}",
        "heading": "Công việc sắp đến hạn",
        "color": "#d97706",
    },
    "due": {
        "subject": "[Nhắc việc] Đã đến hạn: {title}",
        "heading": "Công việc đã đến hạn",
        "color": "#dc2626",
    },
    "overdue": {
        "subject": "[Nhắc việc] QUÁ HẠN: {title}",
        "heading": "Công việc đã quá hạn và chưa hoàn thành",
        "color": "#991b1b",
    },
    "manual": {
        "subject": "[Nhắc việc] Nhắc lại: {title}",
        "heading": "Nhắc lại công việc",
        "color": "#2563eb",
    },
}


def _ics_dt(value):
    return to_utc_ics(value)


def _ics_escape(s):
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _event_window(a):
    start = parse_dt(a["due_at"])
    end = start + timedelta(minutes=30)
    return start.strftime("%Y-%m-%dT%H:%M"), end.strftime("%Y-%m-%dT%H:%M")


def build_ics(a, link):
    start, end = _event_window(a)
    organizer = config.SMTP_USER or config.ADMIN_EMAIL or "nhacviec@localhost"
    remind = max(0, int(a.get("remind_before_min") or 0))
    lines = [
        "BEGIN:VCALENDAR", "PRODID:-//Nhac viec//VN", "VERSION:2.0", "CALSCALE:GREGORIAN", "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:task-{a['task_id']}-{a['token'][:8]}@nhacviec",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART:{_ics_dt(start)}", f"DTEND:{_ics_dt(end)}",
        f"SUMMARY:{_ics_escape(a['title'])}",
        f"DESCRIPTION:{_ics_escape((a.get('description') or '') + chr(10) + chr(10) + 'Hoàn thành tại: ' + link)}",
        f"URL:{link}",
        f"ORGANIZER;CN={_ics_escape(config.MAIL_FROM_NAME)}:mailto:{organizer}",
        f"ATTENDEE;CN={_ics_escape(a.get('name') or a['email'])};ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{a['email']}",
        "STATUS:CONFIRMED", "SEQUENCE:0", "TRANSP:OPAQUE",
        "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_ics_escape(a['title'])}",
        f"TRIGGER:-PT{remind}M", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return "\r\n".join(lines) + "\r\n"


def gcal_link(a, link):
    start, end = _event_window(a)
    q = {
        "action": "TEMPLATE",
        "text": a["title"],
        "dates": f"{_ics_dt(start)}/{_ics_dt(end)}",
        "details": (a.get("description") or "") + "\n\nHoàn thành tại: " + link,
    }
    return "https://calendar.google.com/calendar/render?" + urlencode(q)


def send_email(to, subject, html, text, kind="", ics=None):
    status, error = "dev", None
    if config.SMTP_ENABLED:
        try:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = formataddr((config.MAIL_FROM_NAME, config.SMTP_USER))
            msg["To"] = to
            msg.set_content(text)
            msg.add_alternative(html, subtype="html")
            if ics:
                # Gmail nhận diện lời mời lịch và hiện nút thêm vào Google Calendar
                msg.add_alternative(ics, subtype="calendar", params={"method": "REQUEST"})
                msg.add_attachment(ics.encode("utf-8"), maintype="text", subtype="calendar",
                                   filename="nhac-viec.ics", params={"method": "REQUEST"})
            ctx = ssl.create_default_context()
            if config.SMTP_PORT == 465:
                with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, context=ctx, timeout=30) as s:
                    s.login(config.SMTP_USER, config.SMTP_PASSWORD)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as s:
                    s.starttls(context=ctx)
                    s.login(config.SMTP_USER, config.SMTP_PASSWORD)
                    s.send_message(msg)
            status = "sent"
        except Exception as exc:  # noqa: BLE001
            status, error = "error", str(exc)
            log.error("Gửi email tới %s thất bại: %s", to, exc)
    else:
        log.info("[DEV] Email tới %s: %s", to, subject)

    with db() as conn:
        conn.execute(
            "INSERT INTO email_log (to_email, subject, body_html, kind, status, error) VALUES (?,?,?,?,?,?)",
            (to, subject, html, kind, status, error),
        )
    return status


def send_task_email(kind, a):
    """a: dict gồm email, name, token, title, description, due_at."""
    info = KINDS[kind]
    link = f"{config.public_base_url()}/t/{a['token']}"
    subject = info["subject"].format(title=a["title"])
    auto_gcal = gcal.is_enabled()
    gcal_url = gcal_link(a, link)
    html = render_template("email/task.html", info=info, a=a, link=link, kind=kind,
                           gcal=gcal_url, auto_gcal=auto_gcal)
    text = (
        f"{info['heading']}\n\n{a['title']}\nHạn chót: {fmt_dt(a['due_at'])}\n\n"
        f"{a.get('description') or ''}\n\nXem chi tiết và bấm Hoàn thành: {link}\n"
    )
    ics = build_ics(a, link) if (not auto_gcal and kind in ("assigned", "manual")) else None
    return send_email(a["email"], subject, html, text, kind, ics=ics)


def send_completed_email(a):
    if not config.ADMIN_EMAIL:
        return None
    who = a["name"] or a["email"]
    link = f"{config.public_base_url()}/tasks/{a['task_id']}"
    subject = f"[Hoàn thành] {who} đã xong: {a['title']}"
    html = render_template("email/completed.html", a=a, who=who, link=link)
    text = f"{who} đã hoàn thành: {a['title']}\nGhi chú: {a.get('note') or '-'}\n{link}\n"
    return send_email(config.ADMIN_EMAIL, subject, html, text, "completed")


def run_async(app, fn, *args):
    if config.IS_VERCEL:
        try:
            with app.app_context():
                fn(*args)
        except Exception:  # noqa: BLE001
            log.exception("Lỗi khi gửi email")
        return

    def runner():
        with app.app_context():
            try:
                fn(*args)
            except Exception:  # noqa: BLE001
                log.exception("Lỗi khi gửi email nền")

    threading.Thread(target=runner, daemon=True).start()
