"""Luồng nền: kiểm tra định kỳ và gửi email nhắc việc."""
import logging
import secrets
import threading
from datetime import timedelta

import config
import gcal
import mailer
from db import db
from timeutil import FMT, next_due, now_dt, parse_dt

log = logging.getLogger("scheduler")
_wake = threading.Event()

OPEN_ASSIGNMENTS_SQL = """
SELECT a.*, t.title, t.description, t.due_at, t.remind_before_min
FROM assignments a JOIN tasks t ON t.id = a.task_id
WHERE a.done_at IS NULL
"""


def wake():
    """Gọi khi vừa tạo/sửa việc để gửi email ngay, không chờ chu kỳ."""
    if config.IS_VERCEL:
        try:
            tick()
        except Exception:  # noqa: BLE001
            log.exception("Lỗi tick trực tiếp trên Vercel")
    else:
        _wake.set()


def spawn_repeats(now):
    """Việc lặp lại: khi tới hạn thì tạo lần kế tiếp."""
    now_s = now.strftime(FMT)
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE repeat != 'none' AND spawned_next = 0 AND due_at <= ?",
            (now_s,),
        ).fetchall()
        for t in rows:
            nd = parse_dt(t["due_at"])
            while nd <= now:
                nd = next_due(nd, t["repeat"])
            cur = conn.execute(
                "INSERT INTO tasks (title, description, due_at, remind_before_min, repeat, parent_id)"
                " VALUES (?,?,?,?,?,?)",
                (t["title"], t["description"], nd.strftime(FMT), t["remind_before_min"],
                 t["repeat"], t["parent_id"] or t["id"]),
            )
            new_id = cur.lastrowid
            for a in conn.execute("SELECT email, name FROM assignments WHERE task_id = ?", (t["id"],)):
                conn.execute(
                    "INSERT INTO assignments (task_id, email, name, token) VALUES (?,?,?,?)",
                    (new_id, a["email"], a["name"], secrets.token_urlsafe(24)),
                )
            conn.execute("UPDATE tasks SET spawned_next = 1 WHERE id = ?", (t["id"],))
            log.info("Tạo lần lặp mới cho việc #%s -> #%s (%s)", t["id"], new_id, nd)
            gcal.sync_task_async(new_id)


def decide(a, now):
    """Trả về (loại email, các cột cần cập nhật) hoặc (None, None)."""
    due = parse_dt(a["due_at"])
    before = timedelta(minutes=a["remind_before_min"] or 0)
    if not a["assigned_sent"]:
        upd = {"assigned_sent": 1}
        if before and now >= due - before:
            upd["before_sent"] = 1
        if now >= due:
            upd.update(due_sent=1, before_sent=1)
        return "assigned", upd
    if not a["due_sent"] and now >= due:
        return "due", {"due_sent": 1, "before_sent": 1}
    if not a["before_sent"] and before and now >= due - before:
        return "before", {"before_sent": 1}
    hours = config.OVERDUE_REPEAT_HOURS
    if a["due_sent"] and hours > 0 and now >= due + timedelta(hours=hours):
        last = parse_dt(a["overdue_sent_at"]) if a["overdue_sent_at"] else None
        if last is None or now - last >= timedelta(hours=hours):
            return "overdue", {"overdue_sent_at": now.strftime("%Y-%m-%dT%H:%M:%S")}
    return None, None


def tick():
    now = now_dt()
    spawn_repeats(now)
    with db() as conn:
        rows = [dict(r) for r in conn.execute(OPEN_ASSIGNMENTS_SQL)]
    sent = 0
    for a in rows:
        kind, upd = decide(a, now)
        if not kind:
            continue
        # Đánh dấu trước khi gửi để không bị gửi trùng nếu lỗi lặp lại.
        with db() as conn:
            sets = ", ".join(f"{k} = ?" for k in upd)
            conn.execute(f"UPDATE assignments SET {sets} WHERE id = ?", [*upd.values(), a["id"]])
        mailer.send_task_email(kind, a)
        sent += 1
    return sent


def start(app):
    def loop():
        log.info("Scheduler chạy, chu kỳ %ss", config.CHECK_INTERVAL_SECONDS)
        while True:
            try:
                with app.app_context():
                    tick()
            except Exception:  # noqa: BLE001
                log.exception("Lỗi scheduler")
            _wake.wait(config.CHECK_INTERVAL_SECONDS)
            _wake.clear()

    threading.Thread(target=loop, daemon=True, name="scheduler").start()
