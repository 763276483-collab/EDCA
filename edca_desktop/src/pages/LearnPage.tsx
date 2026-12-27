import React, { useCallback, useEffect, useState } from "react";
import "../styles/pages-learn.css";
import {
  CheckCircle2,
  ExternalLink,
  RefreshCw,
  RotateCcw,
  TrendingUp,
} from "lucide-react";
import { edcaApi, LearnOverview } from "../api/edcaClient";

type LearnTab = "settings" | "discover" | "lessons";

const LESSON_STATUS_META: Record<string, { label: string; cls: string }> = {
  candidate: { label: "候选", cls: "learn-pill-muted" },
  pending_verification: { label: "待验证（需确认）", cls: "learn-pill-warn" },
  verified_scoped: { label: "限定范围已验证", cls: "learn-pill-ok" },
  revoked: { label: "已撤回", cls: "learn-pill-err" },
  expired: { label: "已过期", cls: "learn-pill-muted" },
};

export const LearnPage: React.FC<{initialTab:LearnTab}> = ({initialTab}) => {
  const [data, setData] = useState<LearnOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [tab, setTab] = useState<LearnTab>(initialTab);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  const [provider, setProvider] = useState("static");
  const [model, setModel] = useState("");
  const [port, setPort] = useState("11434");
  const [consent, setConsent] = useState(false);
  const [models, setModels] = useState<string[]>([]);
  const [effort,setEffort]=useState("");
  const [backup,setBackup]=useState("static");
  const [limit,setLimit]=useState(3);
  const [receipt,setReceipt]=useState("");
  const [topicText,setTopics]=useState("");
  const [copyOK,setCopyOK]=useState(false);
  const [result,setResult]=useState("");
  const agent=["codex","antigravity","workbuddy"].includes(provider);
  const cloud=agent||provider==="minimax";
  const options:Record<string,string>={static:"静态提取 · 免费",codex:"Codex",antigravity:"Antigravity",workbuddy:"WorkBuddy",minimax:"MiniMax 云端",local:"本机模型服务"};
  const choice=model.trim()+(effort?"@"+effort:"");
  const draft={summary_provider:provider,summary_backup:backup,summary_port:provider==="local"?Number(port):11434,summary_model:choice,summary_cloud_consent:consent,max_deep_read_per_day:limit};
  const invalid=(cloud&&!consent)||(!agent&&provider!=="static"&&!model.trim())||(provider==="local"&&(!Number.isInteger(Number(port))||+port<1024||+port>65535));
  useEffect(()=>{
    let live=true;
    setModels([]);setResult("");setReceipt("");setCopyOK(false);
    if(provider==="codex"||provider==="antigravity"){
      edcaApi.groupListModels(provider).then(r=>{if(live)setModels(r.models.map(m=>m.id))}).catch(()=>{if(live)setModels([])});
    }else if(provider==="workbuddy")setModels(["auto","glm-5v-turbo","glm-5.1","glm-5.0-turbo","glm-5.0","glm-4.7","kimi-k2.5","minimax-m2.7","deepseek-v3-2-volc"]);
    else if(provider==="minimax")setModels(["MiniMax-M3.1-Flash"]);
    return ()=>{live=false};
  },[provider]);
  useEffect(()=>{setResult("");setReceipt("");setCopyOK(false)},[choice,port,backup]);
  const findModels = async () => {
    setBusyAction("models");
    try {
      const r=await edcaApi.localModels(Number(port));setModels(r.models);
      setResult(r.models.length?"已获取 "+r.models.length+" 个模型":"服务没有返回可用模型");
    } catch {setResult("无法连接 127.0.0.1:"+port+"。请启动 Ollama 或 LM Studio 并检查端口。使用 Codex、Antigravity 或 WorkBuddy 请直接选择对应引擎。");}
    finally { setBusyAction(null); }
  };
  const probe=async()=>{
    setBusyAction("probeModel");setResult("正在使用示例文本测试…");
    try {const r=await edcaApi.testSummary(draft);setResult(r.message)}
    catch {setResult("测试未完成，请检查后台服务和客户端登录状态。")}
    finally {setBusyAction(null)}
  };
  const sync=async()=>{
    setBusyAction("sync");
    try {await edcaApi.experienceUpdateConfig({agent_type:provider,model_override:choice});setReceipt("已为内部复盘设置 "+options[provider]);setCopyOK(false)}
    catch {setReceipt("内部复盘设置未保存")}
    finally {setBusyAction(null)}
  };
  // Settings draft
  const [dailyTime, setDailyTime] = useState("09:00");
  const [watchlistText, setWatchlistText] = useState("google-research/harness2");

  const flash = useCallback((kind: "ok" | "err", text: string) => {
    setNotice({ kind, text });
    window.setTimeout(() => {
      setNotice((prev) => (prev?.text === text ? null : prev));
    }, 5500);
  }, []);

  const reload = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const ov = await edcaApi.learnOverview();
      setData(ov);
      setProvider(ov.config.summary_provider || "static");
      const matched=["codex","antigravity"].includes(ov.config.summary_provider)&&ov.config.summary_model.match(/^(.*)@(low|medium|high|xhigh)$/);
      setModel(matched?matched[1]:ov.config.summary_model||"");
      setEffort(matched?matched[2]:"");
      setBackup(ov.config.summary_backup||"static");
      setLimit(Math.max(1,Math.min(3,ov.config.max_deep_read_per_day)));
      setTopics(ov.config.topics.join(", "));
      setPort(String(ov.config.summary_port || 11434));
      setConsent(!!ov.config.summary_cloud_consent);
      setDailyTime(ov.config.daily_time_local || "09:00");
      setWatchlistText((ov.config.watchlist || []).join(", "));
    } catch (e: any) {
      flash("err", `加载经验学习状态失败：${e?.message || e}`);
    } finally {
      if (!silent) setLoading(false);
    }
  }, [flash]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const patchConfig = async (patch: Record<string, any>, okMsg: string) => {
    setBusyAction("config");
    try {
      await edcaApi.learnUpdateConfig(patch);
      await reload(true);
      flash("ok", okMsg);
    } catch (e: any) {
      flash("err", `保存配置失败：${e?.message || e}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleCollect = async (offlineFixture: boolean) => {
    setBusyAction(offlineFixture ? "collect_offline" : "collect_live");
    try {
      const res = await edcaApi.learnCollect({ offline_fixture: offlineFixture });
      await reload(true);
      if (res.ok) {
        flash(
          "ok",
          offlineFixture
            ? "已完成离线两日快照夹具重放与静态取证（0 网络请求、0 费用）。"
            : `GitHub 采集完成（覆盖 ${res.coverage_count ?? 0} 个仓库）。`
        );
      } else {
        flash("err", `采集未完成（${res.status || "error"}）：${res.error || "请检查网络或限流状态"}`);
      }
    } catch (e: any) {
      flash("err", `采集失败：${e?.message || e}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleApprove = async (lessonId: string, trialId: string) => {
    setBusyAction(`approve:${lessonId}`);
    try {
      const res = await edcaApi.learnApproveLesson(lessonId, trialId);
      await reload(true);
      if (res.ok) {
        flash("ok", "经验已生效。");
      } else {
        flash("err", `升级失败：${res.error || "缺少客观判分结果"}`);
      }
    } catch (e: any) {
      flash("err", `升级失败：${e?.message || e}`);
    } finally {
      setBusyAction(null);
    }
  };

  const handleRevoke = async (lessonId: string) => {
    setBusyAction(`revoke:${lessonId}`);
    try {
      const res = await edcaApi.learnRevokeLesson(lessonId, "user_revoked_from_ui");
      await reload(true);
      if (res.ok) {
        flash("ok", "已撤销这条经验。");
      }
    } catch (e: any) {
      flash("err", `撤销失败：${e?.message || e}`);
    } finally {
      setBusyAction(null);
    }
  };

  if (loading && !data) {
    return <div className="edca-main learn-loading">正在加载 学习记录…</div>;
  }
  if (!data) {
    return <div className="edca-main learn-loading">无法读取经验学习状态，请确认本地守护进程已启动。</div>;
  }

  const cfg = data.config;
  const lb = data.leaderboard;
  const latestTrialByLesson = new Map<string, any>();
  for (const t of data.trials || []) {
    if (t.lesson_id && !latestTrialByLesson.has(t.lesson_id)) {
      latestTrialByLesson.set(t.lesson_id, t);
    }
  }

  return (
    <div className="edca-main learn-page">
      <div className="edca-topbar learn-header">
        <div>
          <h2 className="page-title">{initialTab==="settings"?"学习设置":"外部学习"}</h2>
          <p className="page-sub">
            公开项目单独保存，候选经验经验证和审批后生效。
          </p>
        </div>
        <div className="learn-header-actions">
          <label className="learn-toggle-pill">
            <input
              type="checkbox"
              checked={cfg.enabled}
              disabled={busyAction !== null}
              onChange={(e) =>
                void patchConfig(
                  { enabled: e.target.checked },
                  e.target.checked ? "已开启经验学习模块（默认不调用付费模型）" : "已关闭经验学习模块（原有 EDCA 行为不受影响）"
                )
              }
            />
            <span>{cfg.enabled ? "外部学习：已开启" : "外部学习：已关闭"}</span>
          </label>
          <button className="btn" onClick={() => void reload()} disabled={busyAction !== null}>
            <RefreshCw size={14} /> 刷新
          </button>
        </div>
      </div>

      {notice && (
        <div className={`learn-notice ${notice.kind === "err" ? "learn-notice-err" : "learn-notice-ok"}`}>
          {notice.text}
        </div>
      )}

      {initialTab==="settings"&&<div className="learn-status-strip">
        <div className="learn-stat-card">
          <div className="learn-stat-label">每天的学习时间</div>
          <div className="learn-inline-form">
            <input
              className="search-input mono"
              style={{ width: 114, height: 28 }}
              value={dailyTime}
              onChange={(e) => setDailyTime(e.target.value)}
              placeholder="09:00"
            />
            <label className="learn-mini-check">
              <input
                type="checkbox"
                checked={cfg.schedule_enabled}
                onChange={(e) =>
                  void patchConfig(
                    { schedule_enabled: e.target.checked, daily_time_local: dailyTime },
                    e.target.checked ? "已启用每日自动采集调度" : "已暂停每日自动采集调度"
                  )
                }
              />
              自动调度
            </label>
            <button
              className="btn"
              style={{ height: 28, fontSize: 12 }}
              onClick={() =>
                void patchConfig(
                  {
                    daily_time_local: dailyTime,

                  },
                  "已保存每日执行时间"
                )
              }
            >
              保存
            </button>
          </div>
        </div>
      </div>}

      {/* Tabs */}
      {initialTab!=="settings"&&<div className="learn-tabs">
        {initialTab==="discover"&&<button className={`learn-tab ${tab === "discover" ? "active" : ""}`} onClick={() => setTab("discover")}>
          <TrendingUp size={14} /> 每日发现与净增榜（{lb.ranked_total}）
        </button>}
        {initialTab==="discover"&&<button className={`learn-tab ${tab === "lessons" ? "active" : ""}`} onClick={() => setTab("lessons")}>
          <CheckCircle2 size={14} /> 证据、审批与撤销（{data.lessons.length}）
        </button>}
      </div>}

      <div className="timeline-scroll learn-body">
        {(tab === "discover"||tab==="settings") && (
          <div className="learn-section-stack">
            <div className="learn-card">
              <div className="learn-card-head"><h3>阅读与总结</h3><span className="learn-muted">已保存 · {options[cfg.summary_provider]} {cfg.summary_model} · 每日最多 {Math.min(3,cfg.max_deep_read_per_day)} 个项目</span></div>
              {tab==="settings"&&<fieldset disabled={!!busyAction} className="ec-options">
              <div className="learn-inline-form">
                <label>总结引擎<select className="search-input" value={provider} onChange={e=>{setProvider(e.target.value);setModel(e.target.value==="minimax"?"MiniMax-M3.1-Flash":"");setEffort("");setBackup("static");setConsent(false)}}>
                  {Object.entries(options).map(([id,t])=><option key={id} value={id}>{t}</option>)}</select></label>
                {provider==="local"&&<><label>本机端口<input className="search-input" value={port} onChange={e=>{setPort(e.target.value);setModels([]);setModel("")}}/></label><button className="btn" onClick={findModels}>获取模型</button></>}
                {provider!=="static"&&<label>模型<input className="search-input" list="ec-models" placeholder={agent?"留空使用客户端默认模型":"输入或选择模型 ID"} value={model} onChange={e=>{setModel(e.target.value);setConsent(false)}}/><datalist id="ec-models">{models.map(m=><option key={m} value={m}/>)}</datalist></label>}
                {["codex","antigravity"].includes(provider)&&<label>推理强度<select className="search-input" value={effort} onChange={e=>setEffort(e.target.value)}><option value="">默认</option>{["low","medium","high","xhigh"].map(m=><option key={m}>{m}</option>)}</select></label>}
                {cloud&&<label>失败时<select className="search-input" value={backup} onChange={e=>{setBackup(e.target.value);setConsent(false)}}>{["static","codex","antigravity","workbuddy"].filter(k=>k!==provider).map(k=><option key={k} value={k}>{k==="static"?"保留静态结果":options[k]+" 默认模型"}</option>)}</select></label>}
                <label>每日上限<select className="search-input" value={limit} onChange={e=>setLimit(+e.target.value)}>{[1,2,3].map(n=><option key={n} value={n}>{n} 次</option>)}</select></label>
              </div>
              {provider==="local"&&<p className="learn-muted">需先启动 OpenAI 兼容服务。Ollama 常用 11434，LM Studio 常用 1234。</p>}
              {provider==="workbuddy"&&<p className="learn-muted">通过 WorkBuddy 内置 CodeBuddy CLI 调用。可用模型取决于账号，请先测试。</p>}
              {cloud&&<label className="learn-mini-check"><input type="checkbox" checked={consent} onChange={e=>setConsent(e.target.checked)}/>允许所选主备服务处理公开仓库片段并消耗账号额度。备用调用计入每日上限，手动测试另用一次示例请求。</label>}
              <div className="learn-inline-form">
                <button className="btn btn-primary" disabled={invalid} onClick={()=>void patchConfig(draft,"已保存外部学习设置")}>保存总结设置</button>
                {provider!=="static"&&<button className="btn" disabled={invalid} onClick={probe}>测试连接</button>}
                <span role="status">{result}</span>
              </div>
              {agent&&initialTab==="settings"&&<div className="learn-inline-form"><label className="learn-mini-check"><input type="checkbox" checked={copyOK} onChange={e=>setCopyOK(e.target.checked)}/>另行允许 {options[provider]} 处理内部复盘选中的个人会话和经验摘要，含已开启的定时任务</label><button className="btn" disabled={!copyOK} onClick={sync}>仅复制主模型到内部复盘</button>{receipt}</div>}
              </fieldset>}
              <p className="learn-muted">实时采样与定时采样共用额度。同一版本和模型跳过重复总结。请在「学习设置」中选择总结模型。内部复盘的来源和时间单独管理。</p>
              {(data.readings || []).slice(0,5).map((r,i)=><div key={i} style={{marginTop:8,overflowWrap:"anywhere"}}>
                <strong>{r.repo}</strong> · {r.sha.slice(0,8)} · {r.date} · {r.model}
                <div className="learn-muted">{r.message}</div>
              </div>)}
            </div>
            {tab==="settings"?<div className="learn-card ec-options">
              <h3>GitHub 学习范围</h3>
              <label>轮换主题，用逗号分隔<input className="search-input" value={topicText} onChange={e=>setTopics(e.target.value)}/></label>
              <label>固定观察仓库，格式为 owner/repo<input className="search-input" value={watchlistText} onChange={e=>setWatchlistText(e.target.value)}/></label>
              <button className="btn" onClick={()=>{const topics=topicText.split(/[,，\s]+/).filter(Boolean), watchlist=watchlistText.split(/[,，\s]+/).filter(Boolean);if(!topics.length||topics.some(t=>!/^[a-z0-9-]+$/.test(t))||watchlist.some(t=>!/^[-.\w]+\/[-.\w]+$/.test(t)))return flash("err","请检查主题和仓库格式");void patchConfig({topics,watchlist},"学习范围已保存")}}>保存学习范围</button>
            </div>:<>
            <div className="learn-card">
              <div className="learn-card-head">
                <div>
                  <h3>{lb.board_title}</h3>
                  <p className="learn-muted">{lb.coverage_disclaimer}</p>
                </div>
                <div className="learn-btn-row">
                  <button
                    className="btn"
                    disabled={busyAction !== null}
                    onClick={() => void handleCollect(false)}
                  >
                    <RefreshCw size={13} /> {busyAction === "collect_live" ? "采集中…" : "实时 GitHub 采样"}
                  </button>
                </div>
              </div>

              {lb.top_leaderboard.length === 0 ? (
                <div className="learn-empty">
                  暂时没有可比较的项目，等下一次学习后再来看吧。
                </div>
              ) : (
                <table className="learn-table">
                  <thead>
                    <tr>
                      <th>排名</th>
                      <th>Repo ID</th>
                      <th>仓库</th>
                      <th>许可</th>
                      <th>昨日 Stars</th>
                      <th>今日 Stars</th>
                      <th>24h 净增</th>
                      <th>实际间隔</th>
                    </tr>
                  </thead>
                  <tbody>
                    {lb.top_leaderboard.map((row, i) => (
                      <tr key={row.repo_id}>
                        <td>#{i + 1}</td>
                        <td className="mono">{row.repo_id}</td>
                        <td>
                          <strong>{row.full_name}</strong>
                          {row.renamed && <span className="learn-pill learn-pill-muted">改名自 {row.prev_full_name}</span>}
                        </td>
                        <td>{row.license_spdx}</td>
                        <td className="mono">{row.stars_prev}</td>
                        <td className="mono">{row.stars_now}</td>
                        <td className={`mono ${row.net_delta >= 0 ? "learn-pos" : "learn-neg"}`}>
                          {row.net_delta > 0 ? `+${row.net_delta}` : row.net_delta}
                        </td>
                        <td className="mono">{row.actual_interval_s}s</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}

              {lb.insufficient_history.length > 0 && (
                <div className="learn-subbox">
                  <strong>历史不足（不参与净增排名，共 {lb.insufficient_history.length} 项）：</strong>
                  <div className="learn-chip-wrap">
                    {lb.insufficient_history.map((it) => (
                      <span key={it.repo_id} className="learn-pill learn-pill-muted">
                        {it.full_name} · 等待下次更新
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </div>

            </>}
          </div>
        )}

        {tab === "lessons" && (
          <div className="learn-section-stack">
            <div className="learn-card">
              <h3>外部经验</h3>
              {data.lessons.length === 0 ? (
                <div className="learn-empty">还没有从公开项目中提取到新经验。</div>
              ) : (
                data.lessons.map((les) => {
                  const st = LESSON_STATUS_META[les.status] || { label: les.status, cls: "learn-pill-muted" };
                  const linkedTrial = latestTrialByLesson.get(les.id);
                  const linkedEv = (data.evidence || []).filter((e) => (les.source_evidence_ids || []).includes(e.id));
                  return (
                    <div key={les.id} className="learn-lesson-item">
                      <div className="learn-card-head">
                        <div>
                          <span className={`learn-pill ${st.cls}`}>{st.label}</span>{" "}
                          {les.scope}
                          {les.needs_review && <span className="learn-pill learn-pill-warn">来源变更待复核</span>}
                        </div>
                        <div className="learn-btn-row">
                          {les.status === "pending_verification" && linkedTrial && (
                            <button
                              className="btn btn-primary"
                              style={{ height: 28, fontSize: 12 }}
                              disabled={busyAction !== null}
                              onClick={() => void handleApprove(les.id, linkedTrial.id)}
                            >
                              <CheckCircle2 size={12} /> 确认采用
                            </button>
                          )}
                          {les.status !== "revoked" && (
                            <button
                              className="btn"
                              style={{ height: 28, fontSize: 12 }}
                              disabled={busyAction !== null}
                              onClick={() => void handleRevoke(les.id)}
                            >
                              <RotateCcw size={12} /> 撤销经验
                            </button>
                          )}
                        </div>
                      </div>
                      <div className="learn-lesson-body">
                        <div><strong>机制：</strong>{les.mechanism}</div>
                        {les.suggestion && <div><strong>可迁移建议：</strong>{les.suggestion}</div>}
                        {les.counterexample && <div><strong>反例 / 适用边界：</strong>{les.counterexample}</div>}
                        {les.invalidation_reason && <div className="learn-neg">失效/撤回原因：{les.invalidation_reason}</div>}
                        {linkedEv.length > 0 && (
                          <div className="learn-ev-links">
                            {linkedEv.map((ev) => (
                              <a
                                key={ev.id}
                                href={ev.url}
                                target="_blank"
                                rel="noreferrer"
                                className="learn-ev-link"
                              >
                                <ExternalLink size={11} /> {ev.path}
                              </a>
                            ))}
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </div>
        )}

      </div>
    </div>
  );
};
