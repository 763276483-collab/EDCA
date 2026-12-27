import {DailyPage} from "../DailyPage";
import React, {useEffect, useState} from "react";
import {edcaApi, ExperienceOverview, LearnOverview} from "../api/edcaClient";
import {ExperiencePage} from "./ExperiencePage";
import {LearnPage} from "./LearnPage";
import "../styles/center.css";

const pages = {overview:"概览",internal:"内部复盘",discover:"外部学习",library:"经验库",settings:"学习设置"};
type Page = keyof typeof pages;

export function ExperienceCenter(props:React.ComponentProps<typeof ExperiencePage>){
  const [advanced,show]=useState(false);
  const [page,go]=useState<Page>("overview");
  const [xp,X]=useState<ExperienceOverview>();
  const [ext,L]=useState<LearnOverview>();
  const [error,E]=useState("");
  const [query,Q]=useState("");
  const [version,V]=useState(0);
  useEffect(()=>{
    if(!advanced)return;
    if(page!=="overview" && page!=="library") return;
    let live=true;
    E(""); X(undefined); L(undefined);
    edcaApi.experienceOverview().then(v=>live&&X(v)).catch(()=>live&&E("内部复盘暂时不可用"));
    edcaApi.learnOverview().then(v=>live&&L(v)).catch(()=>live&&E("外部学习暂时不可用"));
    return ()=>{live=false};
  },[page,version,advanced]);
  if(!advanced)return <DailyPage advanced={()=>show(true)}/>;
  const matches=(s:string)=>s.toLowerCase().includes(query.trim().toLowerCase());
  const internal=xp?.experiences.filter(x=>matches(x.summary)) || [];
  const external=ext?.lessons.filter(x=>matches(x.mechanism+" "+x.scope)) || [];
  return <section className="ec">
    <div className="ec-nav"><button onClick={()=>show(false)}>← 每日小结</button>
      {Object.entries(pages).map(([id,label])=><button key={id} aria-pressed={page===id} onClick={()=>go(id as Page)}>{label}</button>)}
    </div>
    {page==="internal"?<ExperiencePage {...props}/>:page==="overview"||page==="library"?
      <div className="ec-scroll">
        <div className="ec-row"><h2>{page==="overview"?"学习概览":"经验库"}</h2>
          {page==="library"&&<input className="search-input" placeholder="搜索当前列表" value={query} onChange={e=>Q(e.target.value)}/>}
          <button className="btn" onClick={()=>V(v=>v+1)}>刷新</button>
        </div>
        {error&&<p role="alert">{error}</p>}
        {page==="overview"&&<div className="ec-grid">
          <button onClick={()=>go("internal")}><span>个人经验</span><b>{xp?.experience_count??"…"}</b>{xp?.running?"复盘中":xp?.config.agent_type} · {xp?.config.schedule_enabled?"已启用定时复盘":"手动复盘"}</button>
          <button onClick={()=>go("library")}><span>近期外部候选</span><b>{ext?.lessons.filter(l=>l.status==="candidate").length??"…"}</b>最近 60 条中待验证的经验</button>
          <button onClick={()=>go("library")}><span>已生效的外部经验</span><b>{ext?.state_pointers.production.active_lesson_ids.length??"…"}</b>前往经验库</button>
          <button onClick={()=>go("settings")}><span>外部学习计划</span><b>{!ext?"…":ext.config.enabled&&ext.config.schedule_enabled?ext.config.daily_time_local:"未开启"}</b>{ext?.config.summary_provider==="static"?"静态提取":ext?.config.summary_provider} · 调整模型与额度</button>
        </div>}
        <div className="ec-columns">
          <article><div className="ec-row"><h3>{page==="overview"?"最近复盘":"个人经验"}</h3><button className="btn" onClick={()=>go("internal")}>进入复盘</button></div>
          {!xp?"正在读取复盘记录…":page==="overview"?xp.runs.length?xp.runs.slice(0,5).map(r=><p key={r.run_id}>{r.agent_type} · {({completed:"已完成",running:"运行中",failed:"失败",pending_review:"待确认",discarded:"已丢弃",skipped_no_changes:"无新增"} as Record<string,string>)[r.status]||r.status}<small>扫描 {r.scanned_sessions} 个会话 · 保存 {r.saved_memory_ids?.length||0} 条</small></p>):"还没有复盘记录。可从历史会话中提炼经验。":internal.length?internal.map(r=><p key={r.memory_id}>{r.summary}<small>{r.space_id} · {r.recorded_at}</small></p>):"没有匹配的个人经验"}</article>
          <article><div className="ec-row"><h3>{page==="overview"?"最近阅读":"外部经验"}</h3><button className="btn" onClick={()=>go("discover")}>进入外部学习</button></div>
          {!ext?"正在读取外部记录…":page==="overview"?ext.readings.length?ext.readings.slice(0,5).map((r,i)=><p key={i}>{r.repo} · {r.date}<small>{r.message}</small></p>):"还没有阅读记录。可运行实时 GitHub 采样或等待调度。":external.length?external.map(r=><p key={r.id}>{r.mechanism}<small>{r.scope} · {r.status==="candidate"?"待验证":r.status}</small></p>):"没有匹配的外部经验"}</article>
        </div>
        {page==="library"&&<p>显示最近 100 条个人经验与 60 条外部经验。个人经验在内部复盘中管理，外部经验在外部学习中审批和撤销。</p>}
      </div>:<LearnPage key={page} initialTab={page}/>}
  </section>
}
