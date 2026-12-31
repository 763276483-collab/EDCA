import React, { useCallback, useEffect, useMemo, useState } from "react";
import { BarChart3, Loader2, RefreshCw, RotateCcw } from "lucide-react";
import "../styles/pages-usage.css";
import {
  edcaApi,
  UsageDailyPoint,
  UsageReport,
  UsageSourceKey,
} from "../api/edcaClient";

type ActivityMode = "daily" | "weekly" | "cumulative";

const SOURCE_TABS: Array<{ key: UsageSourceKey; label: string }> = [
  { key: "all", label: "全部" },
  { key: "codex", label: "Codex" },
  { key: "antigravity", label: "Antigravity" },
  { key: "dsh", label: "DeepSeek Harness" },
];

const SOURCE_BADGE: Record<string, { label: string; color: string; bg: string }> = {
  codex: { label: "Codex", color: "var(--accent-3)", bg: "var(--usage-badge-bg, rgba(167, 139, 250, 0.16))" },
  antigravity: { label: "AG", color: "var(--accent-2)", bg: "var(--usage-badge-bg, rgba(56, 189, 248, 0.15))" },
  dsh: { label: "DSH", color: "var(--accent)", bg: "var(--usage-badge-bg, rgba(94, 234, 212, 0.15))" },
};

const HEAT_COLORS = [
  "var(--usage-heat-empty, rgba(148, 163, 184, 0.10))",
  "var(--usage-heat-low, rgba(94, 234, 212, 0.28))",
  "var(--usage-heat-mid, rgba(94, 234, 212, 0.50))",
  "var(--usage-heat-high, rgba(56, 189, 248, 0.74))",
  "var(--accent)",
];

function fmtZhTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return "0";
  if (n >= 1e8) {
    const v = n / 1e8;
    return `${v.toFixed(v >= 100 ? 1 : 2).replace(/\.?0+$/, "")}亿`;
  }
  if (n >= 1e4) {
    const v = n / 1e4;
    return `${v.toFixed(v >= 1000 ? 1 : 2).replace(/\.?0+$/, "")}万`;
  }
  return Math.round(n).toLocaleString("zh-CN");
}

function fmtExact(n: number): string {
  return Math.round(n || 0).toLocaleString("en-US");
}

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

function dateKey(d: Date): string {
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

function buildYearCalendar(year: number, dailyMap: Map<string, UsageDailyPoint>) {
  // Align weeks Mon..Sun (or Sun..Sat like GitHub)
  const start = new Date(year, 0, 1);
  const end = new Date(year, 11, 31);
  const startDayOfWeek = start.getDay(); // 0=Sun..6=Sat
  const weeks: Array<Array<{ key: string; inYear: boolean; date: Date; data?: UsageDailyPoint }>> = [];
  const monthLabels: Array<{ month: number; weekIdx: number }> = [];
  const seenMonths = new Set<number>();

  const cursor = new Date(start);
  cursor.setDate(cursor.getDate() - startDayOfWeek);

  let weekIdx = 0;
  while (cursor <= end || cursor.getDay() !== 0) {
    const col: Array<{ key: string; inYear: boolean; date: Date; data?: UsageDailyPoint }> = [];
    for (let r = 0; r < 7; r++) {
      const d = new Date(cursor);
      const inYear = d.getFullYear() === year;
      const k = dateKey(d);
      if (inYear && d.getDate() === 1 && !seenMonths.has(d.getMonth())) {
        seenMonths.add(d.getMonth());
        monthLabels.push({ month: d.getMonth() + 1, weekIdx });
      }
      col.push({ key: k, inYear, date: d, data: inYear ? dailyMap.get(k) : undefined });
      cursor.setDate(cursor.getDate() + 1);
    }
    weeks.push(col);
    weekIdx++;
    if (weekIdx > 55) break;
  }

  let maxTokens = 0;
  for (const pt of dailyMap.values()) {
    if (pt.tokens > maxTokens) maxTokens = pt.tokens;
  }
  return { weeks, monthLabels, maxTokens };
}

function heatLevel(tokens: number, maxTokens: number): number {
  if (tokens <= 0 || maxTokens <= 0) return 0;
  const ratio = tokens / maxTokens;
  if (ratio >= 0.72) return 4;
  if (ratio >= 0.42) return 3;
  if (ratio >= 0.16) return 2;
  return 1;
}

export const UsagePage: React.FC = () => {
  const [report, setReport] = useState<UsageReport | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [source, setSource] = useState<UsageSourceKey>("all");
  const [year, setYear] = useState<number | undefined>(undefined);
  const [mode, setMode] = useState<ActivityMode>("daily");

  const [hoverInfo, setHoverInfo] = useState<{
    title: string;
    lines: string[];
    x: number;
    y: number;
  } | null>(null);

  const loadReport = useCallback(
    async (opts?: { year?: number; source?: UsageSourceKey; refresh?: boolean; rebuild?: boolean }) => {
      const targetYear = opts?.year !== undefined ? opts.year : year;
      const targetSrc = opts?.source ?? source;
      if (!report && !opts?.refresh && !opts?.rebuild) {
        setLoading(true);
      } else {
        setRefreshing(true);
      }
      setError(null);
      try {
        const res = opts?.rebuild
          ? await edcaApi.usageRefresh({ year: targetYear, source: targetSrc, rebuild: true })
          : opts?.refresh
          ? await edcaApi.usageRefresh({ year: targetYear, source: targetSrc })
          : await edcaApi.usageReport({ year: targetYear, source: targetSrc });
        setReport(res);
        if (targetYear === undefined && res.year) {
          setYear(res.year);
        }
      } catch (e: any) {
        setError(String(e?.message || e || "读取用量统计失败"));
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [year, source, report]
  );

  useEffect(() => {
    void loadReport({ year, source });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [year, source]);

  const dailyMap = useMemo(() => {
    const m = new Map<string, UsageDailyPoint>();
    for (const d of report?.daily || []) m.set(d.day, d);
    return m;
  }, [report?.daily]);

  const effYear = report?.year || year || new Date().getFullYear();

  const calendar = useMemo(() => buildYearCalendar(effYear, dailyMap), [effYear, dailyMap]);

  const weeklySeries = useMemo(() => {
    return calendar.weeks.map((col, idx) => {
      let tokens = 0;
      let events = 0;
      let costUsd = 0;
      let costCny = 0;
      const inYearDays = col.filter((c) => c.inYear);
      for (const c of inYearDays) {
        if (c.data) {
          tokens += c.data.tokens;
          events += c.data.events;
          costUsd += c.data.cost_usd;
          costCny += c.data.cost_cny;
        }
      }
      const startLabel = inYearDays[0]?.key || col[0]?.key || "";
      const endLabel = inYearDays[inYearDays.length - 1]?.key || col[6]?.key || "";
      return { idx, startLabel, endLabel, tokens, events, costUsd, costCny };
    });
  }, [calendar.weeks]);

  const cumulativeSeries = useMemo(() => {
    const pts: Array<{ day: string; cumTokens: number; dayTokens: number; cumUsd: number; cumCny: number }> = [];
    let running = 0;
    let rUsd = 0;
    let rCny = 0;
    const sorted = [...(report?.daily || [])].sort((a, b) => a.day.localeCompare(b.day));
    for (const d of sorted) {
      running += d.tokens;
      rUsd += d.cost_usd;
      rCny += d.cost_cny;
      pts.push({ day: d.day, cumTokens: running, dayTokens: d.tokens, cumUsd: rUsd, cumCny: rCny });
    }
    return pts;
  }, [report?.daily]);

  const maxModelTokens = useMemo(() => {
    return Math.max(1, ...(report?.models || []).map((m) => m.tokens));
  }, [report?.models]);

  const totalAllSources = useMemo(() => {
    return (report?.sources || []).reduce((acc, s) => acc + s.tokens, 0);
  }, [report?.sources]);

  const handleMove = (e: React.MouseEvent, title: string, lines: string[]) => {
    setHoverInfo({ title, lines, x: e.clientX, y: e.clientY });
  };

  if (loading && !report) {
    return (
      <div style={{ flex: 1, display: "flex", alignItems: "center", justifyContent: "center", color: "var(--ink-muted)", gap: 10 }}>
        <Loader2 size={18} className="spin" />
        <span>正在扫描本机 Codex / Antigravity / DeepSeek Harness 用量账本...</span>
      </div>
    );
  }

  const t = report?.totals;
  const pricingPct = t ? Math.round((t.priced_tokens_ratio || 0) * 100) : 0;
  const dshAcc = report?.dsh_account;
  const dshSplit = report?.dsh_split;

  const costMain = (() => {
    if (!t) return "—";
    if (source === "codex") return `${t.cost_usd.toFixed(2)} 美元`;
    if (source === "dsh") return `¥${t.cost_cny.toFixed(2)}`;
    if (source === "antigravity") return "暂无公开价";
    if (t.cost_usd > 0 && t.cost_cny > 0) return `$${t.cost_usd.toFixed(2)} + ¥${t.cost_cny.toFixed(2)}`;
    if (t.cost_usd > 0) return `${t.cost_usd.toFixed(2)} 美元`;
    if (t.cost_cny > 0) return `¥${t.cost_cny.toFixed(2)}`;
    return "0.00";
  })();

  const costSub = (() => {
    if (!t) return "";
    if (source === "dsh" && dshAcc?.available && dshAcc.balance_cny != null) {
      return `账户余额 ¥${dshAcc.balance_cny.toFixed(2)} · 今日 ¥${(dshAcc.today_usage_cny ?? 0).toFixed(2)}`;
    }
    if (source === "codex") {
      return `定价覆盖 ${pricingPct}%（官方 API 等价）`;
    }
    if (source === "antigravity") {
      return "内部模型暂未公布公开单价";
    }
    const parts: string[] = [`定价覆盖 ${pricingPct}%`];
    if (dshAcc?.available && dshAcc.balance_cny != null) {
      parts.push(`DSH 余额 ¥${dshAcc.balance_cny.toFixed(2)}`);
    }
    return parts.join(" · ");
  })();

  const inputSub = (() => {
    if (!t) return "";
    if (source === "dsh") {
      if (dshSplit?.available && dshSplit.cache_hit_ratio !== undefined) {
        return `会话缓存命中 ${(dshSplit.cache_hit_ratio * 100).toFixed(1)}%（共 ${dshSplit.sessions} 会话）`;
      }
      return "DSH 事件账本仅记录总量与实付费用";
    }
    const parts = [`输出 ${fmtZhTokens(t.output_tokens)}`, `缓存 ${fmtZhTokens(t.cached_input_tokens)}`];
    if (t.unsplit_tokens > 0) {
      parts.push(`另含 DSH 未分项 ${fmtZhTokens(t.unsplit_tokens)}`);
    }
    return parts.join(" · ");
  })();

  const inputHeadline =
    source === "dsh"
      ? dshSplit?.available
        ? fmtZhTokens(dshSplit.input_tokens || 0)
        : "未分项"
      : fmtZhTokens(t?.input_tokens || 0);

  return (
    <div className="usage-scroll">
      <div className="usage-page">
        {/* Header Bar */}
        <div className="page-head">
          <div>
            <h2 className="page-title">
              <BarChart3 size={20} />
              用量统计
              {report?.scan_stats?.files_total !== undefined && (
                <span className="chip">
                  已索引 {report.scan_stats.files_total} 个本机日志 · {report.scan_stats.scan_ms ?? 0}ms
                </span>
              )}
            </h2>
            <p className="page-sub">
              本机只读汇总 Codex / Antigravity / DeepSeek Harness 用量，不读取对话正文或账户凭据
            </p>
          </div>

          <div className="page-actions">
            <div className="segmented" role="tablist" aria-label="用量来源">
              {SOURCE_TABS.map((tab) => {
                const active = source === tab.key;
                return (
                  <button
                    key={tab.key}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    className={`segmented-btn ${active ? "active" : ""}`}
                    onClick={() => setSource(tab.key)}
                  >
                    {tab.label}
                  </button>
                );
              })}
            </div>

            <button
              className="btn btn-sm"
              disabled={refreshing}
              onClick={() => void loadReport({ refresh: true })}
              title="增量刷新本机日志"
            >
              <RefreshCw size={13} className={refreshing ? "spin" : ""} />
              刷新
            </button>
            <button
              className="btn btn-ghost btn-sm"
              disabled={refreshing}
              onClick={() => void loadReport({ rebuild: true })}
              title="清空并重新扫描全部本机用量日志"
            >
              <RotateCcw size={13} />
              重建
            </button>
          </div>
        </div>

        {error && <div className="usage-error">{error}</div>}

        {/* Top 4 KPI Cards (matching GPT龙娘 layout) */}
        <div className="usage-kpi-grid">
          <div className="stat" style={{ ["--stat-accent" as string]: "var(--accent-2)" }}>
            <div className="stat-label">本机 Tokens</div>
            <div className="stat-value">{fmtZhTokens(t?.total_tokens || 0)}</div>
            <div className="stat-sub">
              {fmtExact(t?.event_count || 0)} 条请求 / 增量记录 · {t?.active_days || 0} 个活跃日
            </div>
          </div>

          <div className="stat" style={{ ["--stat-accent" as string]: "var(--accent)" }}>
            <div className="stat-label">
              {source === "dsh" ? "会话累计输入（参考）" : "输入 Tokens"}
            </div>
            <div className="stat-value">{inputHeadline}</div>
            <div className="stat-sub">{inputSub}</div>
          </div>

          <div className="stat" style={{ ["--stat-accent" as string]: "var(--accent-3)" }}>
            <div className="stat-label">推理 Tokens</div>
            <div className="stat-value">{fmtZhTokens(t?.reasoning_output_tokens || 0)}</div>
            <div className="stat-sub">
              {source === "codex"
                ? "包含在输出中，不重复累加"
                : source === "all"
                ? "Codex 上报项，包含在输出中"
                : "该来源日志未单独拆分推理量"}
            </div>
          </div>

          <div className="stat" style={{ ["--stat-accent" as string]: "var(--usage-cost, #F5B041)" }}>
            <div className="stat-label">
              {source === "dsh" ? "实付费用" : source === "codex" ? "参考费用" : "费用汇总"}
            </div>
            <div className="stat-value" style={costMain.length > 14 ? { fontSize: 22 } : undefined}>{costMain}</div>
            <div className="stat-sub">{costSub}</div>
          </div>
        </div>

        {/* Source Breakdown Strip (visible on 'all' view) */}
        {source === "all" && report?.sources && (
          <div className="usage-source-grid">
            {report.sources.map((s) => {
              const pct = totalAllSources > 0 ? (s.tokens / totalAllSources) * 100 : 0;
              const badge = SOURCE_BADGE[s.source];
              return (
                <button
                  key={s.source}
                  type="button"
                  className="card card-interactive usage-source-card"
                  onClick={() => setSource(s.source)}
                >
                  <div className="usage-source-head">
                    <span className="usage-source-name">
                      <span className="usage-source-dot" style={{ background: badge.color, color: badge.color }} />
                      {s.label}
                    </span>
                    <span className="usage-source-value">
                      {fmtZhTokens(s.tokens)}
                      <span className="usage-source-pct">{pct.toFixed(1)}%</span>
                    </span>
                  </div>
                  <div className="usage-bar">
                    <i style={{ width: `${Math.max(pct > 0 ? 2 : 0, Math.min(100, pct))}%`, background: badge.color }} />
                  </div>
                  <div className="usage-source-foot">
                    <span>{fmtExact(s.events)} 条 · {s.active_days} 活跃日</span>
                    <span>
                      {s.source === "codex" && s.cost_usd > 0
                        ? `约 $${s.cost_usd.toFixed(2)}`
                        : s.source === "dsh" && s.cost_cny > 0
                        ? `实付 ¥${s.cost_cny.toFixed(2)}${dshAcc?.balance_cny != null ? ` · 余 ¥${dshAcc.balance_cny.toFixed(2)}` : ""}`
                        : s.source === "antigravity"
                        ? `缓存 ${fmtZhTokens(s.cached_tokens)}`
                        : "—"}
                    </span>
                  </div>
                </button>
              );
            })}
          </div>
        )}

        {/* Token Activity Heatmap / Weekly / Cumulative Card */}
        <section className="card usage-section">
          <div className="section-head">
            <h3 className="section-title">Token 活动</h3>
            <div className="row">
              <select
                className="space-select"
                style={{ height: 32, fontSize: 12.5, minWidth: 96 }}
                value={String(effYear)}
                onChange={(e) => setYear(Number(e.target.value))}
                aria-label="选择年份"
              >
                {(report?.available_years || [effYear]).map((y) => (
                  <option key={y} value={y}>
                    {y} 年
                  </option>
                ))}
              </select>

              <div className="segmented" role="tablist" aria-label="活动展示方式">
                {(
                  [
                    ["daily", "每天"],
                    ["weekly", "每周"],
                    ["cumulative", "累计总量"],
                  ] as const
                ).map(([k, label]) => {
                  const active = mode === k;
                  return (
                    <button
                      key={k}
                      type="button"
                      role="tab"
                      aria-selected={active}
                      className={`segmented-btn ${active ? "active" : ""}`}
                      onClick={() => setMode(k)}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            </div>
          </div>

          {mode === "daily" && (
            <div className="usage-heat-scroll">
              <div className="usage-heat">
                <div className="usage-heat-weeks">
                  {calendar.weeks.map((col, wIdx) => (
                    <div key={wIdx} className="usage-heat-week">
                      {col.map((cell) => {
                        if (!cell.inYear) {
                          return <div key={cell.key} className="usage-heat-cell" />;
                        }
                        const tok = cell.data?.tokens || 0;
                        const lvl = heatLevel(tok, calendar.maxTokens);
                        return (
                          <div
                            key={cell.key}
                            onMouseMove={(e) => {
                              const d = cell.data;
                              const lines = d
                                ? [
                                    `总计：${fmtZhTokens(d.tokens)}（${fmtExact(d.tokens)}）`,
                                    `请求：${d.events} 条`,
                                    ...(d.input_tokens > 0
                                      ? [`输入：${fmtZhTokens(d.input_tokens)} · 输出：${fmtZhTokens(d.output_tokens)}`]
                                      : []),
                                    ...(d.cached_tokens > 0 ? [`缓存：${fmtZhTokens(d.cached_tokens)}`] : []),
                                    ...(d.cost_usd > 0 ? [`Codex 等价：$${d.cost_usd.toFixed(2)}`] : []),
                                    ...(d.cost_cny > 0 ? [`DSH 实付：¥${d.cost_cny.toFixed(2)}`] : []),
                                  ]
                                : ["无活动记录"];
                              handleMove(e, cell.key, lines);
                            }}
                            onMouseLeave={() => setHoverInfo(null)}
                            className={`usage-heat-cell ${tok > 0 ? "has-data" : ""}`}
                            style={{ background: HEAT_COLORS[lvl] }}
                          />
                        );
                      })}
                    </div>
                  ))}
                </div>

                {/* Month labels */}
                <div className="usage-heat-months">
                  {calendar.monthLabels.map((ml) => (
                    <span
                      key={ml.month}
                      style={{ left: ml.weekIdx * 19 }}
                    >
                      {ml.month}月
                    </span>
                  ))}
                </div>
              </div>
            </div>
          )}

          {mode === "weekly" && (
            <div className="usage-chart">
              {(() => {
                const maxW = Math.max(1, ...weeklySeries.map((w) => w.tokens));
                const n = Math.max(1, weeklySeries.length);
                const vw = 1000;
                const vh = 160;
                const barW = Math.max(4, vw / n - 4);
                return (
                  <svg viewBox={`0 0 ${vw} ${vh + 22}`} style={{ width: "100%", height: "100%", overflow: "visible" }}>
                    {[0.25, 0.5, 0.75, 1].map((g) => (
                      <line
                        key={g}
                        x1={0}
                        x2={vw}
                        y1={vh - g * (vh - 14)}
                        y2={vh - g * (vh - 14)}
                        stroke="var(--usage-grid, rgba(148,163,184,0.12))"
                        strokeDasharray="4 4"
                      />
                    ))}
                    {weeklySeries.map((w, i) => {
                      const h = w.tokens > 0 ? Math.max(4, (w.tokens / maxW) * (vh - 16)) : 2;
                      const x = (i / n) * vw + 2;
                      const y = vh - h;
                      return (
                        <rect
                          key={w.idx}
                          x={x}
                          y={y}
                          width={barW}
                          height={h}
                          rx={3}
                          fill={w.tokens > 0 ? "var(--accent)" : "var(--usage-grid, rgba(148,163,184,0.12))"}
                          style={{ cursor: w.tokens > 0 ? "pointer" : "default" }}
                          onMouseMove={(e) =>
                            handleMove(e, `${w.startLabel} ~ ${w.endLabel}`, [
                              `周总计：${fmtZhTokens(w.tokens)}（${fmtExact(w.tokens)}）`,
                              `请求：${w.events} 条`,
                              ...(w.costUsd > 0 ? [`Codex 等价：$${w.costUsd.toFixed(2)}`] : []),
                              ...(w.costCny > 0 ? [`DSH 实付：¥${w.costCny.toFixed(2)}`] : []),
                            ])
                          }
                          onMouseLeave={() => setHoverInfo(null)}
                        />
                      );
                    })}
                    {[1, 3, 5, 7, 9, 11].map((m) => (
                      <text
                        key={m}
                        x={((m - 0.5) / 12) * vw}
                        y={vh + 16}
                        fill="var(--ink-muted)"
                        fontSize={11}
                        textAnchor="middle"
                      >
                        {m}月
                      </text>
                    ))}
                  </svg>
                );
              })()}
            </div>
          )}

          {mode === "cumulative" && (
            <div className="usage-chart">
              {cumulativeSeries.length === 0 ? (
                <div className="empty">
                  <div className="empty-title">当年暂无用量记录</div>
                </div>
              ) : (
                (() => {
                  const vw = 1000;
                  const vh = 158;
                  const maxC = Math.max(1, cumulativeSeries[cumulativeSeries.length - 1].cumTokens);
                  const pts = cumulativeSeries.map((p, i) => {
                    const x = cumulativeSeries.length === 1 ? vw / 2 : (i / (cumulativeSeries.length - 1)) * vw;
                    const y = vh - (p.cumTokens / maxC) * (vh - 18) - 2;
                    return { ...p, x, y };
                  });
                  const linePath = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
                  const areaPath = `${linePath} L${pts[pts.length - 1].x.toFixed(1)},${vh} L${pts[0].x.toFixed(1)},${vh} Z`;
                  return (
                    <svg viewBox={`0 0 ${vw} ${vh + 22}`} style={{ width: "100%", height: "100%", overflow: "visible" }}>
                      <defs>
                        <linearGradient id="usageCumGrad" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="0%" stopColor="var(--accent)" stopOpacity="0.42" />
                          <stop offset="100%" stopColor="var(--accent)" stopOpacity="0.02" />
                        </linearGradient>
                      </defs>
                      {[0.25, 0.5, 0.75, 1].map((g) => (
                        <line
                          key={g}
                          x1={0}
                          x2={vw}
                          y1={vh - g * (vh - 18)}
                          y2={vh - g * (vh - 18)}
                          stroke="var(--usage-grid, rgba(148,163,184,0.12))"
                          strokeDasharray="4 4"
                        />
                      ))}
                      <path d={areaPath} fill="url(#usageCumGrad)" />
                      <path d={linePath} fill="none" stroke="var(--accent)" strokeWidth={2.4} strokeLinejoin="round" />
                      {pts.map((p) => (
                        <circle
                          key={p.day}
                          cx={p.x}
                          cy={p.y}
                          r={4}
                          fill="var(--accent)"
                          fillOpacity={0.01}
                          style={{ cursor: "pointer" }}
                          onMouseMove={(e) =>
                            handleMove(e, p.day, [
                              `累计：${fmtZhTokens(p.cumTokens)}（${fmtExact(p.cumTokens)}）`,
                              `当日新增：${fmtZhTokens(p.dayTokens)}`,
                              ...(p.cumUsd > 0 ? [`累计 Codex 等价：$${p.cumUsd.toFixed(2)}`] : []),
                              ...(p.cumCny > 0 ? [`累计 DSH 实付：¥${p.cumCny.toFixed(2)}`] : []),
                            ])
                          }
                          onMouseLeave={() => setHoverInfo(null)}
                        />
                      ))}
                      <text x={0} y={vh + 16} fill="var(--ink-muted)" fontSize={11}>
                        {pts[0].day}
                      </text>
                      <text x={vw} y={vh + 16} fill="var(--ink-muted)" fontSize={11} textAnchor="end">
                        {pts[pts.length - 1].day}（{fmtZhTokens(maxC)}）
                      </text>
                    </svg>
                  );
                })()
              )}
            </div>
          )}

          {/* Footer line matching GPT龙娘 */}
          <div className="usage-foot">
            <span>
              {effYear} 年 · {fmtExact(t?.total_tokens || 0)} Tokens · {t?.active_days || 0} 个活跃日
            </span>
            {mode === "daily" && (
              <div className="usage-legend">
                <span>少</span>
                {HEAT_COLORS.map((c, idx) => (
                  <i key={idx} style={{ background: c }} />
                ))}
                <span>多</span>
              </div>
            )}
          </div>
        </section>

        {/* Model Distribution Card */}
        <section className="card usage-section">
          <div className="section-head">
            <h3 className="section-title">模型分布</h3>
            <span className="chip">共 {report?.models?.length || 0} 个模型</span>
          </div>

          {!report?.models?.length ? (
            <div className="empty">
              <div className="empty-title">暂无模型用量记录</div>
              <div className="empty-hint">当前筛选条件下没有模型用量记录。</div>
            </div>
          ) : (
            <div className="usage-models">
              {report.models.map((m) => {
                const widthPct = Math.max(0.8, Math.min(100, (m.tokens / maxModelTokens) * 100));
                const badge = SOURCE_BADGE[m.source] || { label: m.source_label, color: "var(--accent-3)", bg: "var(--usage-badge-bg, rgba(139,92,246,0.16))" };
                return (
                  <div
                    key={`${m.source}:${m.model}`}
                    onMouseMove={(e) =>
                      handleMove(e, `${m.model} (${m.source_label})`, [
                        `总计：${fmtZhTokens(m.tokens)}（${fmtExact(m.tokens)}）`,
                        `请求：${fmtExact(m.events)} 条`,
                        ...(m.input_tokens > 0
                          ? [`输入：${fmtZhTokens(m.input_tokens)} · 输出：${fmtZhTokens(m.output_tokens)}`]
                          : []),
                        ...(m.cached_tokens > 0 ? [`缓存：${fmtZhTokens(m.cached_tokens)}`] : []),
                        ...(m.reasoning_tokens > 0 ? [`推理：${fmtZhTokens(m.reasoning_tokens)}`] : []),
                        ...(m.cost_usd > 0 ? [`参考费用：$${m.cost_usd.toFixed(2)}`] : []),
                        ...(m.cost_cny > 0 ? [`实付费用：¥${m.cost_cny.toFixed(2)}`] : []),
                        ...(m.variants && m.variants.length > 1
                          ? [
                              `已合并 ${m.variants.length} 项：`,
                              ...m.variants.map(
                                (v) => `  · ${v.effort || v.raw_model}：${fmtZhTokens(v.tokens)}（${fmtExact(v.events)} 条）`
                              ),
                            ]
                          : m.variants && m.variants.length === 1 && m.variants[0].effort
                          ? [`思考强度：${m.variants[0].effort}`]
                          : []),
                      ])
                    }
                    onMouseLeave={() => setHoverInfo(null)}
                    className="usage-model"
                  >
                    <div className="usage-model-head">
                      <span className="usage-model-name">
                        <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {m.model}
                        </span>
                        {source === "all" && (
                          <span className="badge" style={{ background: badge.bg, color: badge.color }}>
                            {badge.label}
                          </span>
                        )}
                      </span>
                      <span className="usage-model-value">{fmtZhTokens(m.tokens)}</span>
                    </div>
                    <div className="progress">
                      <div
                        className="progress-bar"
                        style={{
                          width: `${widthPct}%`,
                          background: `linear-gradient(90deg, color-mix(in srgb, ${badge.color} 40%, transparent), ${badge.color})`,
                        }}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>

        {report?.pricing_info?.note && (
          <div className="usage-note">
            口径说明（{report.pricing_info.date}）：{report.pricing_info.note}
          </div>
        )}
      </div>

      {/* Floating Tooltip */}
      {hoverInfo && (
        <div
          className="usage-tooltip"
          style={{
            left: Math.min(window.innerWidth - 260, hoverInfo.x + 14),
            top: Math.max(12, hoverInfo.y - 10),
          }}
        >
          <div className="usage-tooltip-title">{hoverInfo.title}</div>
          {hoverInfo.lines.map((ln, idx) => (
            <div key={idx}>{ln}</div>
          ))}
        </div>
      )}
    </div>
  );
};


