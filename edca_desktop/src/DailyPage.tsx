import {useEffect,useState} from "react";
import {DailyBrief,edcaApi} from "./api/edcaClient";
import "./styles/brief.css";

const key="edca.daily.seen";
export function BriefNotice({open,show}:{open:()=>void;show:boolean}){
  const [notice,setNotice]=useState<DailyBrief["days"][number]>();
  useEffect(()=>{
    let live=true,loading=false;
    const refresh=async()=>{
      if(document.hidden||loading)return;
      loading=true;
      try{
        const today=(await edcaApi.dailyBrief()).days[0];
        if(!live)return;
        if(!show&&today.ready)localStorage.setItem(key,today.date);
        if(show&&today.ready&&localStorage.getItem(key)!==today.date){
          localStorage.setItem(key,today.date);
          setNotice(today);
        }else setNotice(old=>show&&old?.date===today.date?old:undefined);
      }catch{/* A disconnected daemon will be retried without interrupting the user. */}
      finally{loading=false}
    };
    void refresh();
    const timer=window.setInterval(refresh,180000);
    document.addEventListener("visibilitychange",refresh);
    return ()=>{live=false;clearInterval(timer);document.removeEventListener("visibilitychange",refresh)};
  },[show]);
  if(!notice||!show)return null;
  return <aside className="brief-notice" role="status">
    <button onClick={()=>{setNotice(undefined);open()}}>今日学习小结 · {notice.saved?"记住了 "+notice.saved+" 条经验":notice.public.length?"有新的公开项目发现":"暂无新增经验"}　查看小结 →</button>
    <button aria-label="关闭今日提醒" onClick={()=>setNotice(undefined)}>×</button>
  </aside>
}

export function DailyPage({advanced}:{advanced:()=>void}){
  const [data,set]=useState<DailyBrief>();
  const [date,select]=useState("");
  const [error,E]=useState(false);
  useEffect(()=>{
    let live=true;
    const refresh=()=>{if(!document.hidden)edcaApi.dailyBrief().then(d=>{if(live){set(d);E(false)}}).catch(()=>live&&E(true))};
    refresh();
    const timer=window.setInterval(refresh,60000);
    document.addEventListener("visibilitychange",refresh);
    return ()=>{live=false;clearInterval(timer);document.removeEventListener("visibilitychange",refresh)};
  },[]);
  const day=data?.days.find(d=>d.date===date)??data?.days[0];
  return <div className="brief-scroll"><main className="brief-main">
    <div className="brief-bar"><strong>经验中心</strong><button onClick={advanced}>高级选项 →</button></div>
    {error&&<p>暂时无法更新小结，连接恢复后会自动重试。</p>}
    {!day||!data ? !error&&"正在整理今天的学习记录…":<>
      <article className="brief-sheet">
        <div className="brief-bar"><span>{day.date.split("-").join(" / ")}</span>
        <span>{data.personal&&data.external?"自动学习中":data.personal?"个人复盘已开启":data.external?"外部学习已开启":"自动学习已暂停"}</span></div>
        <h1>{day===data.days[0]?"今天":"这一天"}学到了什么？</h1>
        {day.personal.length>0&&<><h3>记住了 {day.saved} 条经验</h3>{day.personal.map((t,i)=><p key={i}>{t}</p>)}</>}
        {day.public.length>0&&<><h3>从公开项目中发现 · 待验证</h3>{day.public.map((t,i)=><p key={i}>{t}</p>)}</>}
        {!day.personal.length&&!day.public.length&&<p>{day.pending?"学习还在进行，完成后小结会自动更新。":day.read?"看过 "+day.read+" 个公开项目，暂时没有提炼出新的经验。":"暂无新增经验。"}</p>}
        {(day.note||day.pending||day===data.days[0]&&data.automatic)&&<footer>{day.note&&day.note+"。"}{day.pending?"稍后自动更新。":day===data.days[0]&&data.automatic?"下一次学习会自动进行。":""}</footer>}
      </article>
      {data.days.length>1&&<nav className="brief-dates" aria-label="最近七天的学习小结">{data.days.map((d,i)=><button key={d.date} aria-pressed={day===d} onClick={()=>select(i===0?"":d.date)}>{i===0?"今天":d.date.slice(5).replace("-"," / ")}</button>)}</nav>}
    </>}
  </main></div>
}
