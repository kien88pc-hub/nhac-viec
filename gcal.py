"""Đồng bộ tự động công việc sang Google Calendar của từng thành viên (qua Google Apps Script)."""
import json
import logging
import threading
import urllib.request
from datetime import timedelta

import config
from db import db, get_setting
from timeutil import parse_dt, to_epoch_ms

log = logging.getLogger("gcal")

APPS_SCRIPT_TEMPLATE = """// === Cầu nối tự động Google Calendar cho web Nhắc việc ===
const SECRET = "__SECRET__";

// Chạy thử hàm này 1 lần trong trình soạn thảo (nút ▶ Chạy) để cấp quyền Lịch nếu được hỏi
function authorize() {
  Logger.log("Đã cấp quyền cho lịch: " + CalendarApp.getDefaultCalendar().getName());
}

function doPost(e) {
  try {
    const data = JSON.parse(e.postData.contents || "{}");
    if (data.secret !== SECRET) {
      return _json({ ok: false, error: "Sai mã bí mật (SECRET)." });
    }
    if (data.action === "ping") {
      const cal = CalendarApp.getDefaultCalendar();
      return _json({ ok: true, calendar: cal.getName(), id: cal.getId() });
    }
    if (data.action === "delete") {
      if (data.event_id) {
        const cal = (data.calendar_id && CalendarApp.getCalendarById(data.calendar_id)) || CalendarApp.getDefaultCalendar();
        const ev = cal ? cal.getEventById(data.event_id) : null;
        if (ev) ev.deleteEvent();
      }
      return _json({ ok: true });
    }
    if (data.action === "upsert") {
      return _json(_upsert(data));
    }
    return _json({ ok: false, error: "Hành động không hợp lệ: " + data.action });
  } catch (err) {
    return _json({ ok: false, error: String(err) });
  }
}

function _upsert(data) {
  const start = new Date(data.start_ms);
  const end = new Date(data.end_ms);
  const title = data.done ? ("✔ [Đã xong] " + data.title) : data.title;
  const desc = data.description || "";
  const remind = Number(data.remind_min || 10);

  // 1. Nếu đã có event_id -> cập nhật sự kiện cũ
  if (data.event_id) {
    const cal = (data.calendar_id && CalendarApp.getCalendarById(data.calendar_id)) || CalendarApp.getDefaultCalendar();
    const ev = cal ? cal.getEventById(data.event_id) : null;
    if (ev) {
      ev.setTitle(title);
      ev.setDescription(desc);
      ev.setTime(start, end);
      _applyState(ev, data.done, remind);
      return { ok: true, event_id: ev.getId(), calendar_id: cal.getId(), mode: data.mode || "invite" };
    }
  }

  // 2. Thử ghi thẳng vào lịch của người nhận (nếu họ đã chia sẻ lịch cho tài khoản này -> tự động 100%)
  const targetCal = CalendarApp.getCalendarById(data.email);
  if (targetCal) {
    try {
      const ev = targetCal.createEvent(title, start, end, { description: desc });
      _applyState(ev, data.done, remind);
      return { ok: true, event_id: ev.getId(), calendar_id: targetCal.getId(), mode: "direct" };
    } catch (_) {
      // Lịch chỉ có quyền xem, chuyển sang chế độ mời khách qua Google Calendar
    }
  }

  // 3. Tạo trên Google Calendar chính và mời trực tiếp email người nhận
  const defCal = CalendarApp.getDefaultCalendar();
  const ev = defCal.createEvent(title, start, end, {
    description: desc,
    guests: data.email,
    sendInvites: !!data.send_invites
  });
  _applyState(ev, data.done, remind);
  return { ok: true, event_id: ev.getId(), calendar_id: defCal.getId(), mode: "invite" };
}

function _applyState(ev, done, remind) {
  try {
    ev.removeAllReminders();
    if (done) {
      ev.setColor(CalendarApp.EventColor.GREEN);
    } else {
      const m = Math.max(5, Math.min(40320, remind || 10));
      ev.addPopupReminder(m);
    }
  } catch (_) {}
}

function _json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
"""


def webhook_url():
    return (get_setting("gcal_webhook_url") or "").strip()


def is_enabled():
    url = webhook_url()
    return url.startswith("https://script.google.com/macros/s/")


def apps_script_code():
    secret = get_setting("gcal_secret")
    return APPS_SCRIPT_TEMPLATE.replace("__SECRET__", secret)


def _call_bridge(payload, timeout=25):
    url = webhook_url()
    if not url:
        return {"ok": False, "error": "Chưa cấu hình URL Google Apps Script."}
    payload = dict(payload, secret=get_setting("gcal_secret"))
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": False, "error": "Phản hồi không phải JSON — kiểm tra quyền truy cập Web App là 'Bất kỳ ai (Anyone)'."}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def ping():
    return _call_bridge({"action": "ping"}, timeout=20)


def sync_assignment_by_id(aid):
    if not is_enabled():
        return None
    with db() as conn:
        row = conn.execute(
            "SELECT a.*, t.title, t.description, t.due_at, t.remind_before_min"
            " FROM assignments a JOIN tasks t ON t.id = a.task_id WHERE a.id = ?",
            (aid,),
        ).fetchone()
    if not row:
        return None
    a = dict(row)
    start_dt = parse_dt(a["due_at"])
    end_dt = start_dt + timedelta(minutes=30)
    link = f"{config.public_base_url()}/t/{a['token']}"
    desc_parts = [p for p in [a.get("description", "").strip(), f"✔ Xem chi tiết & bấm Hoàn thành: {link}"] if p]
    res = _call_bridge({
        "action": "upsert",
        "email": a["email"],
        "title": a["title"],
        "description": "\n\n".join(desc_parts),
        "start_ms": to_epoch_ms(start_dt),
        "end_ms": to_epoch_ms(end_dt),
        "remind_min": int(a.get("remind_before_min") or 0) or 10,
        "done": bool(a.get("done_at")),
        "send_invites": get_setting("gcal_send_invites", "1") == "1",
        "event_id": a.get("gcal_event_id") or "",
        "calendar_id": a.get("gcal_calendar_id") or "",
        "mode": a.get("gcal_mode") or "",
    })
    with db() as conn:
        if res.get("ok"):
            conn.execute(
                "UPDATE assignments SET gcal_event_id=?, gcal_calendar_id=?, gcal_mode=?, gcal_error='' WHERE id=?",
                (res.get("event_id", ""), res.get("calendar_id", ""), res.get("mode", "invite"), aid),
            )
        else:
            err = (res.get("error") or "Lỗi không xác định")[:500]
            log.error("Đồng bộ Calendar lỗi cho assignment #%s (%s): %s", aid, a["email"], err)
            conn.execute("UPDATE assignments SET gcal_mode='error', gcal_error=? WHERE id=?", (err, aid))
    return res


def sync_task_async(tid):
    if not is_enabled():
        return

    def runner():
        with db() as conn:
            aids = [r["id"] for r in conn.execute("SELECT id FROM assignments WHERE task_id = ?", (tid,))]
        for aid in aids:
            sync_assignment_by_id(aid)

    if config.IS_VERCEL:
        runner()
    else:
        threading.Thread(target=runner, daemon=True).start()


def sync_assignment_async(aid):
    if not is_enabled():
        return
    if config.IS_VERCEL:
        sync_assignment_by_id(aid)
    else:
        threading.Thread(target=sync_assignment_by_id, args=(aid,), daemon=True).start()


def delete_events_async(events):
    """events: list of (event_id, calendar_id) tuples."""
    items = [(eid, cid) for eid, cid in events if eid]
    if not items or not is_enabled():
        return

    def runner():
        for eid, cid in items:
            _call_bridge({"action": "delete", "event_id": eid, "calendar_id": cid})

    if config.IS_VERCEL:
        runner()
    else:
        threading.Thread(target=runner, daemon=True).start()
