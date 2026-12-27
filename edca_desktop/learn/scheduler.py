"""Daily UTC-Internal Scheduler & Daily/Weekly Report Generator for EDCA Experience Learning.

- Local schedule time configurable (default 09:00 UTC+8), converted and stored in UTC internally.
- Prevents duplicate scheduled runs via unique `trigger_slot` (`YYYY-MM-DDTHH:MM`).
- Never runs when `cfg.enabled` or `cfg.schedule_enabled` is False.
- Never posts to any external social media platform!
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .config import LearnConfig
from .evidence import build_weekly_commonality_summary
from .ledger import LearnLedger, utc_now_iso


def compute_next_daily_utc(
    daily_time_local: str = "09:00",
    tz_offset_hours: int = 8,
    now_utc: Optional[datetime] = None,
) -> datetime:
    local_tz = timezone(timedelta(hours=int(tz_offset_hours)))
    cur_utc = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cur_local = cur_utc.astimezone(local_tz)
    hh, mm = 9, 0
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(daily_time_local or "09:00"))
    if m:
        hh = max(0, min(23, int(m.group(1))))
        mm = max(0, min(59, int(m.group(2))))
    cand_local = cur_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand_local <= cur_local + timedelta(seconds=10):
        cand_local = cand_local + timedelta(days=1)
    return cand_local.astimezone(timezone.utc)


def format_trigger_slot(dt_utc: datetime, tz_offset_hours: int = 8) -> str:
    local_tz = timezone(timedelta(hours=int(tz_offset_hours)))
    return dt_utc.astimezone(local_tz).strftime("%Y-%m-%dT%H:%M")


def generate_daily_report_markdown(
    *,
    leaderboard: Dict[str, Any],
    deep_reads: List[Dict[str, Any]],
    ledger: LearnLedger,
    generated_at_utc: Optional[str] = None,
) -> str:
    ts = generated_at_utc or utc_now_iso()
    lines = [
        f"# EDCA 每日经验学习简报（{ts[:10]}）",
        "",
        f"> 生成时间（UTC）：`{ts}`｜{leaderboard.get('board_title', '观察池近 24 小时净增榜')}",
        f"> 覆盖说明：{leaderboard.get('coverage_disclaimer', 'GitHub REST 搜索不保证全站覆盖。')}",
        "",
        "## 一、观察池近 24 小时净增榜（Top 5）",
        "",
    ]
    top = leaderboard.get("top_leaderboard") or []
    if top:
        lines.append("| 排名 | Repo ID | 仓库 | 许可 | 昨日 Stars | 今日 Stars | 24h 净增 | 实际间隔(s) |")
        lines.append("|---:|---:|---|---|---:|---:|---:|---:|")
        for idx, item in enumerate(top, start=1):
            rename_note = f" *(改名自 `{item['prev_full_name']}`)*" if item.get("renamed") else ""
            delta = int(item["net_delta"])
            delta_str = f"+{delta}" if delta > 0 else str(delta)
            lines.append(
                f"| {idx} | `{item['repo_id']}` | `{item['full_name']}`{rename_note} | {item.get('license_spdx','')} "
                f"| {item['stars_prev']} | {item['stars_now']} | **{delta_str}** | {item['actual_interval_s']} |"
            )
    else:
        lines.append("_本轮暂无满足 24h ± 30 分钟历史窗口的净增条目。_")

    insuff = leaderboard.get("insufficient_history") or []
    if insuff:
        lines += ["", "## 二、历史不足条目（不参与净增排名）", ""]
        for it in insuff[:10]:
            lines.append(
                f"- `{it['full_name']}` (`repo_id={it['repo_id']}`): 当前 {it['stars_now']} stars — `insufficient_history`"
            )

    trial_reads = leaderboard.get("first_run_trial_reads") or []
    if trial_reads:
        lines += ["", "## 三、首次运行按主题试读（单列，不混入净增榜）", ""]
        for it in trial_reads:
            lines.append(f"- `{it['full_name']}` (`{it.get('query_tag','')}`, {it['stars_now']} stars)")

    lines += ["", "## 四、今日深读候选（每日上限 3 个，限新提交且目标相关）", ""]
    if deep_reads:
        for dr in deep_reads:
            lines.append(f"- `{dr['full_name']}` (`repo_id={dr['repo_id']}`, sha=`{dr.get('head_sha','')[:10]}`) — {dr.get('reason','')}")
    else:
        lines.append("_今日无符合新提交+目标相关条件的深读项目。_")

    ev_rows = ledger.list_evidence(limit=10)
    lines += ["", "## 五、最新源码事实与迁移假设（严格区分，含 Permalink）", ""]
    if ev_rows:
        for ev in ev_rows[:6]:
            lines.append(f"- **[{ev['kind']}]** `{ev['id']}` — {ev['claim']} ([源码定位]({ev['url']}), sha256=`{ev['hash'][:12]}`)")
    else:
        lines.append("_暂无新增源码取证记录。_")

    weekly = build_weekly_commonality_summary(ledger)
    lines += [
        "",
        "## 六、跨项目共性摘要（周度参考）",
        f"> {weekly['warning']}",
        "",
    ]
    if weekly["patterns"]:
        for p in weekly["patterns"][:5]:
            lines.append(
                f"- {p['mechanism']}（独立非 fork 仓库数：{p['independent_repo_count']}，家族数：{p['independent_family_count']}）"
            )
    else:
        lines.append("_暂无跨项目共性条目。_")

    return "\n".join(lines) + "\n"


class LearnScheduler:
    """Background daily scheduler for Experience Learning (idle by default until enabled)."""

    def __init__(
        self,
        get_config: Callable[[], LearnConfig],
        run_daily_callback: Callable[[str], Dict[str, Any]],
    ) -> None:
        self._get_config = get_config
        self._run_daily = run_daily_callback
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_slot_attempted: str = ""
        self.busy = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="edca-learn-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def check_and_trigger_once(self, now_utc: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        cfg = self._get_config()
        if not cfg.enabled or not cfg.schedule_enabled:
            return None
        cur_utc = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        local_tz = timezone(timedelta(hours=int(cfg.local_tz_offset_hours)))
        cur_local = cur_utc.astimezone(local_tz)
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(cfg.daily_time_local or "09:00"))
        hh = int(m.group(1)) if m else 9
        mm = int(m.group(2)) if m else 0
        scheduled = cur_local.replace(hour=hh,minute=mm,second=0,microsecond=0)
        if cur_local >= scheduled:
            slot = format_trigger_slot(scheduled, cfg.local_tz_offset_hours)
            if slot == self._last_slot_attempted:
                return None
            self._last_slot_attempted = slot
            self.busy = True
            try:
                return self._run_daily(slot)
            finally:
                self.busy = False
        return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_and_trigger_once()
            except Exception:
                pass
            self._stop.wait(timeout=20.0)
