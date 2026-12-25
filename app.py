import logging
import re
import secrets
import time
from datetime import timedelta
from functools import wraps

from flask import (Flask, abort, flash, has_request_context, jsonify, redirect,
                   render_template, request, session, url_for)

import config
import gcal
import mailer
import scheduler
from db import db, get_setting, init_db, set_setting
from timeutil import fmt_dt, now_dt, now_str, parse_dt

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.jinja_env.filters["dt"] = fmt_dt

EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
REPEATS = {"none": "Không lặp", "daily": "Hằng ngày", "weekly": "Hằng tuần", "monthly": "Hằng tháng"}
REMIND_OPTIONS = [(0, "Không nhắc trước"), (15, "Trước 15 phút"), (60, "Trước 1 giờ"),
                  (180, "Trước 3 giờ"), (1440, "Trước 1 ngày"), (2880, "Trước 2 ngày"),
                  (10080, "Trước 1 tuần")]


@app.context_processor
def inject_globals():
    if not has_request_context():
        return {}
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf": session["csrf"], "REPEATS": REPEATS, "config": config,
            "is_admin": session.get("admin", False), "gcal_enabled": gcal.is_enabled()}


_initialized = False
_last_lazy_tick = 0.0


@app.before_request
def check_csrf():
    global _initialized, _last_lazy_tick
    if not _initialized:
        init_db()
        _initialized = True
    if config.IS_VERCEL and request.endpoint not in ("static", "cron_tick"):
        now_m = time.monotonic()
        if now_m - _last_lazy_tick > 30.0:
            _last_lazy_tick = now_m
            try:
                scheduler.tick()
            except Exception:  # noqa: BLE001
                logging.getLogger("app").exception("Lỗi lazy tick")
    if request.method == "POST" and request.endpoint not in ("login", "public_task", "cron_tick"):
        if request.form.get("csrf") != session.get("csrf"):
            abort(400, "CSRF token không hợp lệ, hãy tải lại trang.")


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("admin"):
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def task_status(task, assigns):
    total = len(assigns)
    done = sum(1 for a in assigns if a["done_at"])
    if total and done == total:
        return "done"
    if task["due_at"] <= now_str():
        return "overdue"
    return "open"


# ---------------------------------------------------------------- Auth
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if secrets.compare_digest(request.form.get("password", ""), config.ADMIN_PASSWORD):
            session.clear()
            session["admin"] = True
            session.permanent = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("index"))
        flash("Sai mật khẩu.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------- Dashboard
@app.route("/")
@admin_required
def index():
    flt = request.args.get("f", "active")
    q = request.args.get("q", "").strip()
    with db() as conn:
        tasks = conn.execute("SELECT * FROM tasks ORDER BY due_at ASC").fetchall()
        assigns = conn.execute("SELECT * FROM assignments").fetchall()
    by_task = {}
    for a in assigns:
        by_task.setdefault(a["task_id"], []).append(a)

    items, counts = [], {"open": 0, "overdue": 0, "done": 0}
    for t in tasks:
        al = by_task.get(t["id"], [])
        st = task_status(t, al)
        counts[st] += 1
        if q and q.lower() not in (t["title"] + " " + " ".join(a["email"] for a in al)).lower():
            continue
        if flt == "active" and st == "done":
            continue
        if flt in ("open", "overdue", "done") and st != flt:
            continue
        items.append({"t": t, "assigns": al, "status": st,
                      "done": sum(1 for a in al if a["done_at"])})
    if flt == "done":
        items.reverse()
    return render_template("index.html", items=items, counts=counts, flt=flt, q=q)


# ---------------------------------------------------------------- Task CRUD
def _parse_recipients(form):
    emails = {e.lower(): "" for e in form.getlist("people")}
    extra = re.split(r"[\s,;]+", form.get("extra_emails", ""))
    bad = []
    for e in extra:
        if not e:
            continue
        if EMAIL_RE.match(e):
            emails.setdefault(e.lower(), "")
        else:
            bad.append(e)
    return emails, bad


def _task_form_data(form):
    data = {
        "title": form.get("title", "").strip(),
        "description": form.get("description", "").strip(),
        "due_at": form.get("due_at", "").strip(),
        "remind_before_min": int(form.get("remind_before_min", 0) or 0),
        "repeat": form.get("repeat", "none"),
    }
    errors = []
    if not data["title"]:
        errors.append("Vui lòng nhập tên công việc.")
    try:
        data["due_at"] = parse_dt(data["due_at"]).strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        errors.append("Hạn chót không hợp lệ.")
    if data["repeat"] not in REPEATS:
        data["repeat"] = "none"
    return data, errors


def _people():
    with db() as conn:
        return conn.execute("SELECT * FROM people ORDER BY name COLLATE NOCASE, email").fetchall()


def _sync_people(conn, emails):
    for e in emails:
        conn.execute("INSERT OR IGNORE INTO people (email) VALUES (?)", (e,))
    rows = conn.execute(
        f"SELECT email, name FROM people WHERE email IN ({','.join('?' * len(emails))})", list(emails)
    ).fetchall() if emails else []
    return {r["email"].lower(): r["name"] for r in rows}


@app.route("/tasks/new", methods=["GET", "POST"])
@admin_required
def task_new():
    if request.method == "POST":
        data, errors = _task_form_data(request.form)
        emails, bad = _parse_recipients(request.form)
        if bad:
            errors.append("Email không hợp lệ: " + ", ".join(bad))
        if not emails:
            errors.append("Chọn ít nhất 1 người nhận.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("task_form.html", t=request.form, people=_people(),
                                   selected=set(emails), remind_options=REMIND_OPTIONS, edit=False)
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO tasks (title, description, due_at, remind_before_min, repeat) VALUES (?,?,?,?,?)",
                (data["title"], data["description"], data["due_at"], data["remind_before_min"], data["repeat"]),
            )
            tid = cur.lastrowid
            names = _sync_people(conn, emails)
            for e in emails:
                conn.execute("INSERT INTO assignments (task_id, email, name, token) VALUES (?,?,?,?)",
                             (tid, e, names.get(e, ""), secrets.token_urlsafe(24)))
        scheduler.wake()
        gcal.sync_task_async(tid)
        msg = f"Đã tạo việc và đang gửi email tới {len(emails)} người"
        msg += " (+ tự động đẩy lên Google Calendar)." if gcal.is_enabled() else "."
        flash(msg, "success")
        return redirect(url_for("task_detail", tid=tid))

    default_due = now_dt().replace(hour=17, minute=0, second=0, microsecond=0)
    if default_due <= now_dt():
        default_due += timedelta(days=1)
    selected = {config.ADMIN_EMAIL.lower()} if config.ADMIN_EMAIL else set()
    return render_template("task_form.html", t={"due_at": default_due.strftime("%Y-%m-%dT%H:%M"),
                                                "remind_before_min": 60},
                           people=_people(), selected=selected, remind_options=REMIND_OPTIONS, edit=False)


def _get_task(conn, tid):
    t = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    if not t:
        abort(404)
    return t


@app.route("/tasks/<int:tid>")
@admin_required
def task_detail(tid):
    with db() as conn:
        t = _get_task(conn, tid)
        assigns = conn.execute("SELECT * FROM assignments WHERE task_id = ? ORDER BY done_at IS NULL, email",
                               (tid,)).fetchall()
        logs = conn.execute(
            "SELECT * FROM email_log WHERE to_email IN (SELECT email FROM assignments WHERE task_id = ?)"
            " AND subject LIKE ? ORDER BY id DESC LIMIT 30", (tid, f"%{t['title']}%")).fetchall()
    return render_template("task_detail.html", t=t, assigns=assigns, logs=logs,
                           status=task_status(t, assigns), base_url=config.BASE_URL)


@app.route("/tasks/<int:tid>/edit", methods=["GET", "POST"])
@admin_required
def task_edit(tid):
    with db() as conn:
        t = _get_task(conn, tid)
        current = {a["email"].lower(): a for a in conn.execute("SELECT * FROM assignments WHERE task_id = ?", (tid,))}
    if request.method == "POST":
        data, errors = _task_form_data(request.form)
        emails, bad = _parse_recipients(request.form)
        if bad:
            errors.append("Email không hợp lệ: " + ", ".join(bad))
        if not emails:
            errors.append("Chọn ít nhất 1 người nhận.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("task_form.html", t=request.form, people=_people(), selected=set(emails),
                                   remind_options=REMIND_OPTIONS, edit=True, tid=tid)
        timing_changed = (data["due_at"] != t["due_at"] or data["remind_before_min"] != t["remind_before_min"])
        removed_events = [
            (current[e]["gcal_event_id"], current[e]["gcal_calendar_id"])
            for e in set(current) - set(emails)
        ]
        with db() as conn:
            conn.execute("UPDATE tasks SET title=?, description=?, due_at=?, remind_before_min=?, repeat=? WHERE id=?",
                         (data["title"], data["description"], data["due_at"], data["remind_before_min"],
                          data["repeat"], tid))
            if timing_changed:
                conn.execute("UPDATE assignments SET before_sent=0, due_sent=0, overdue_sent_at=NULL"
                             " WHERE task_id=? AND done_at IS NULL", (tid,))
            for e in set(current) - set(emails):
                conn.execute("DELETE FROM assignments WHERE task_id=? AND email=?", (tid, e))
            names = _sync_people(conn, emails)
            for e in set(emails) - set(current):
                conn.execute("INSERT INTO assignments (task_id, email, name, token) VALUES (?,?,?,?)",
                             (tid, e, names.get(e, ""), secrets.token_urlsafe(24)))
        scheduler.wake()
        gcal.delete_events_async(removed_events)
        gcal.sync_task_async(tid)
        flash("Đã cập nhật công việc.", "success")
        return redirect(url_for("task_detail", tid=tid))
    return render_template("task_form.html", t=t, people=_people(), selected=set(current),
                           remind_options=REMIND_OPTIONS, edit=True, tid=tid)


@app.route("/tasks/<int:tid>/delete", methods=["POST"])
@admin_required
def task_delete(tid):
    with db() as conn:
        events = [(r["gcal_event_id"], r["gcal_calendar_id"])
                  for r in conn.execute("SELECT gcal_event_id, gcal_calendar_id FROM assignments WHERE task_id = ?", (tid,))]
        conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    gcal.delete_events_async(events)
    flash("Đã xoá công việc.", "success")
    return redirect(url_for("index"))


@app.route("/tasks/<int:tid>/sync-calendar", methods=["POST"])
@admin_required
def task_sync_calendar(tid):
    if not gcal.is_enabled():
        flash("Hãy kết nối Google Calendar trước.", "error")
        return redirect(url_for("calendar_settings"))
    with db() as conn:
        aids = [r["id"] for r in conn.execute("SELECT id FROM assignments WHERE task_id = ?", (tid,))]
    ok = 0
    for aid in aids:
        res = gcal.sync_assignment_by_id(aid)
        if res and res.get("ok"):
            ok += 1
    flash(f"Đã đồng bộ Google Calendar cho {ok}/{len(aids)} người nhận.",
          "success" if ok == len(aids) else "error")
    return redirect(url_for("task_detail", tid=tid))


@app.route("/tasks/<int:tid>/remind", methods=["POST"])
@admin_required
def task_remind(tid):
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT a.*, t.title, t.description, t.due_at FROM assignments a JOIN tasks t ON t.id=a.task_id"
            " WHERE a.task_id=? AND a.done_at IS NULL", (tid,))]
    for a in rows:
        mailer.run_async(app, mailer.send_task_email, "manual", a)
    flash(f"Đang gửi nhắc lại tới {len(rows)} người chưa hoàn thành.", "success")
    return redirect(url_for("task_detail", tid=tid))


@app.route("/assignments/<int:aid>/toggle", methods=["POST"])
@admin_required
def assignment_toggle(aid):
    with db() as conn:
        a = conn.execute("SELECT * FROM assignments WHERE id = ?", (aid,)).fetchone()
        if not a:
            abort(404)
        conn.execute("UPDATE assignments SET done_at = ? WHERE id = ?",
                     (None if a["done_at"] else now_str(), aid))
    gcal.sync_assignment_async(aid)
    return redirect(url_for("task_detail", tid=a["task_id"]))


# ---------------------------------------------------------------- People
@app.route("/people", methods=["GET", "POST"])
@admin_required
def people():
    if request.method == "POST":
        action = request.form.get("action")
        with db() as conn:
            if action == "add":
                email = request.form.get("email", "").strip().lower()
                name = request.form.get("name", "").strip()
                if not EMAIL_RE.match(email):
                    flash("Email không hợp lệ.", "error")
                else:
                    conn.execute("INSERT INTO people (name, email) VALUES (?, ?)"
                                 " ON CONFLICT(email) DO UPDATE SET name = excluded.name", (name, email))
                    conn.execute("UPDATE assignments SET name = ? WHERE email = ?", (name, email))
                    flash("Đã lưu.", "success")
            elif action == "delete":
                conn.execute("DELETE FROM people WHERE id = ?", (request.form.get("id"),))
                flash("Đã xoá khỏi danh bạ.", "success")
        return redirect(url_for("people"))
    with db() as conn:
        rows = conn.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM assignments a WHERE a.email = p.email AND a.done_at IS NULL) AS open_count"
            " FROM people p ORDER BY p.name COLLATE NOCASE, p.email").fetchall()
    return render_template("people.html", people=rows)


# ---------------------------------------------------------------- Email log
@app.route("/emails")
@admin_required
def emails():
    with db() as conn:
        rows = conn.execute("SELECT id, to_email, subject, kind, status, error, created_at"
                            " FROM email_log ORDER BY id DESC LIMIT 200").fetchall()
    return render_template("emails.html", rows=rows)


@app.route("/emails/<int:eid>")
@admin_required
def email_view(eid):
    with db() as conn:
        e = conn.execute("SELECT * FROM email_log WHERE id = ?", (eid,)).fetchone()
    if not e:
        abort(404)
    return e["body_html"]


@app.route("/emails/test", methods=["POST"])
@admin_required
def email_test():
    to = request.form.get("to", "").strip() or config.ADMIN_EMAIL
    if not EMAIL_RE.match(to or ""):
        flash("Nhập email để gửi thử.", "error")
        return redirect(url_for("emails"))
    status = mailer.send_email(to, "[Nhắc việc] Email thử nghiệm",
                               "<p>Cấu hình gửi email hoạt động tốt ✅</p>", "Cấu hình gửi email hoạt động tốt.", "test")
    flash({"sent": f"Đã gửi email thử tới {to}.",
           "dev": "Chưa cấu hình SMTP — email chỉ được lưu trong Hộp thư đi (chế độ dev).",
           "error": "Gửi thất bại, xem lỗi trong bảng bên dưới."}[status],
          "error" if status == "error" else "success")
    return redirect(url_for("emails"))


# ---------------------------------------------------------------- Google Calendar auto-sync
@app.route("/calendar", methods=["GET", "POST"])
@admin_required
def calendar_settings():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "save":
            url = request.form.get("webhook_url", "").strip()
            send_inv = "1" if request.form.get("send_invites") else "0"
            set_setting("gcal_webhook_url", url)
            set_setting("gcal_send_invites", send_inv)
            if not url:
                flash("Đã tắt đồng bộ Google Calendar tự động.", "success")
            elif not gcal.is_enabled():
                flash("URL chưa đúng định dạng (phải bắt đầu bằng https://script.google.com/macros/s/...).", "error")
            else:
                res = gcal.ping()
                if res.get("ok"):
                    flash(f"Kết nối Google Calendar thành công! (Lịch nguồn: {res.get('calendar')} — {res.get('id')})", "success")
                else:
                    flash(f"Đã lưu URL nhưng kiểm tra kết nối báo lỗi: {res.get('error')}", "error")
        elif action == "sync_open":
            if not gcal.is_enabled():
                flash("Chưa kết nối URL Google Apps Script.", "error")
            else:
                with db() as conn:
                    aids = [r["id"] for r in conn.execute("SELECT id FROM assignments WHERE done_at IS NULL")]
                ok = sum(1 for aid in aids if (gcal.sync_assignment_by_id(aid) or {}).get("ok"))
                flash(f"Đã đồng bộ {ok}/{len(aids)} lượt giao việc chưa xong lên Google Calendar.",
                      "success" if ok == len(aids) else "error")
        return redirect(url_for("calendar_settings"))

    return render_template(
        "calendar.html",
        webhook_url=gcal.webhook_url(),
        send_invites=get_setting("gcal_send_invites", "1") == "1",
        script_code=gcal.apps_script_code(),
        sender_email=config.SMTP_USER or config.ADMIN_EMAIL or "email-nguoi-gui@gmail.com",
    )


# ---------------------------------------------------------------- Public task page (link trong email)
@app.route("/t/<token>", methods=["GET", "POST"])
def public_task(token):
    with db() as conn:
        a = conn.execute(
            "SELECT a.*, t.title, t.description, t.due_at, t.repeat, t.remind_before_min"
            " FROM assignments a JOIN tasks t ON t.id = a.task_id WHERE a.token = ?", (token,)).fetchone()
    if not a:
        abort(404)
    if request.method == "POST":
        action = request.form.get("action")
        with db() as conn:
            if action == "done" and not a["done_at"]:
                note = request.form.get("note", "").strip()[:2000]
                conn.execute("UPDATE assignments SET done_at = ?, note = ? WHERE id = ?", (now_str(), note, a["id"]))
                info = dict(a)
                info["note"] = note
                mailer.run_async(app, mailer.send_completed_email, info)
                gcal.sync_assignment_async(a["id"])
                flash("Tuyệt vời! Đã đánh dấu hoàn thành 🎉", "success")
            elif action == "undo" and a["done_at"]:
                conn.execute("UPDATE assignments SET done_at = NULL WHERE id = ?", (a["id"],))
                gcal.sync_assignment_async(a["id"])
                flash("Đã chuyển lại trạng thái chưa hoàn thành.", "success")
        return redirect(url_for("public_task", token=token))
    with db() as conn:
        others = conn.execute("SELECT name, email, done_at FROM assignments WHERE task_id = ? AND id != ?",
                              (a["task_id"], a["id"])).fetchall()
    overdue = not a["done_at"] and a["due_at"] <= now_str()
    return render_template("public_task.html", a=a, others=others, overdue=overdue)


@app.route("/api/cron", methods=["GET", "POST"])
def cron_tick():
    if config.CRON_SECRET:
        auth = request.headers.get("Authorization", "")
        if not secrets.compare_digest(auth, f"Bearer {config.CRON_SECRET}"):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
    sent = scheduler.tick()
    return jsonify({"ok": True, "sent": sent, "time": now_str()})


@app.errorhandler(404)
def not_found(_):
    return render_template("message.html", title="Không tìm thấy",
                           message="Liên kết không tồn tại hoặc công việc đã bị xoá."), 404


def main():
    init_db()
    scheduler.start(app)
    mode = "SMTP: " + config.SMTP_USER if config.SMTP_ENABLED else "DEV (chưa cấu hình SMTP, email chỉ lưu vào Hộp thư đi)"
    print(f"\n  Nhắc việc đang chạy tại {config.BASE_URL}  |  {mode}\n")
    try:
        from waitress import serve
        serve(app, host=config.HOST, port=config.PORT, threads=8)
    except ImportError:
        app.run(host=config.HOST, port=config.PORT, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
