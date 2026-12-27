"""Local daily brief derived from saved memories and public reading records."""
import re
from datetime import datetime, timedelta, timezone


def short(text, size=88):
    text = " ".join(str(text or "").split())
    return text if len(text) <= size else text[:size-1] + "…"


def daily_brief(app, now=None):
    cfg = app.learn.cfg
    tz = timezone(timedelta(hours=cfg.local_tz_offset_hours))
    current = (now or datetime.now(tz)).astimezone(tz)
    def day(ts):
        try:
            return datetime.fromisoformat(ts.replace("Z","+00:00")).astimezone(tz).date().isoformat()
        except (ValueError, AttributeError):
            return ""
    db = app.active_db
    own = app.experience.get_config()
    personal = own.get("schedule_enabled",False)
    external = cfg.enabled and cfg.schedule_enabled
    runs = db.list_experience_runs(limit=100)
    reads = app.learn.reader.history(limit=100)
    jobs = [j for j in app.learn.ledger.list_collector_runs(limit=100)
            if not j["run_id"].startswith("offline_fixture")]
    excluded = {s["space_id"] for s in db.list_spaces() if s.get("excluded")}
    days = []
    for offset in range(7):
        date = (current.date()-timedelta(days=offset)).isoformat()
        mine = [r for r in runs if day(r["created_at"]) == date and r.get("space_id") not in excluded]
        public = [r for r in reads if r["date"] == date]
        sampled = [j for j in jobs if day(j["started_at"]) == date]
        if offset and not (mine or public or sampled):
            continue
        saved = list(dict.fromkeys(mid for r in mine for mid in r.get("saved_memory_ids",[])))
        lessons = []
        for mid in saved:
            m = db.get_memory(mid,include_vectors=False)
            if not m or m.get("status") != "active" or m.get("space_id") in excluded:
                continue
            text = m.get("summary","")
            parts = re.split(r"解法/避坑：|解决方案：",text)
            lessons.append(short(parts[-1] or text))
        findings = []
        for r in public:
            if not r.get("done"):
                continue
            idea = r.get("idea") or (r["message"].split("待验证 · ")[-1] if "待验证 · " in r["message"] else "")
            if idea:
                findings.append(short(idea,76)+"（"+r["repo"]+"）")
        note = []
        if mine and mine[0]["status"]=="failed":
            note.append("个人复盘超时" if "超时" in (mine[0].get("error_text") or "") else "个人复盘未完成")
        if sampled and sampled[0]["status"] not in ("completed","running"):
            note.append("公开项目采集未完成")
        if any(not r.get("done") for r in public):
            note.append("部分项目未能完成总结")
        if any(r["status"]=="pending_review" for r in mine):
            note.append("有复盘草稿待确认")
        pending = not offset and (
            (personal and not mine and (own.get("next_run_at") or "")[:10] <= date)
            or (external and not sampled and current.strftime("%H:%M") < cfg.daily_time_local)
            or (mine and mine[0]["status"]=="running")
            or (sampled and sampled[0]["status"]=="running")
            or app.learn.reader.lock.locked() or app.learn.scheduler.busy)
        if not offset and external and not sampled and not pending:
            note.append("今天未采样公开项目")
        days.append(dict(date=date,saved=len(lessons),read=len(public),personal=lessons[:2 if findings else 3],
                         public=findings[:2 if len(lessons)<2 else 1],note="，".join(note),
                         pending=bool(pending),ready=bool(not pending and (personal or external) and (mine or public or sampled))))
    return dict(days=days,automatic=bool(personal or external),personal=personal,external=external)
