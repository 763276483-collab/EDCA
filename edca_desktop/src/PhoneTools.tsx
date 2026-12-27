import React,{useState,useEffect} from "react";
import {createRoot} from "react-dom/client";
import {Archive,BrainCircuit,GitMerge,Library,NotebookPen,ChevronRight} from "lucide-react";
import "./styles/tokens.css";
import {edcaApi,EdcaApiError,usePhoneTransport,type MemoryGraphPayload} from "./api/edcaClient";
import {SessionsPage} from "./pages/SessionsPage";
import {ExperiencePage} from "./pages/ExperiencePage";
import {ReCuratePage} from "./pages/ReCuratePage";
import {CuratorPage} from "./pages/CuratorPage";
import {FusionWorkbenchPage} from "./pages/FusionWorkbenchPage";
import {FusionModal} from "./components/FusionModal";
import "./styles/phone-tools.css";

const bridge=(window.parent as any).edcaPhoneTools;
if(!bridge || window.parent===window)throw Error("请从 EDCA 手机端打开");
document.documentElement.dataset.theme=bridge.theme;
usePhoneTransport(async(method,path,body,signal)=>{
  try{return await bridge.request(method,path,body,signal)}
  catch(e:any){throw new EdcaApiError(e.message,e.status||0,e.code||e.detail?.error,e.detail?.candidates)}
});
const pages=[
  {key:"sessions",name:"归档会话",Icon:Archive},
  {key:"fusion",name:"融合工坊",Icon:GitMerge},
  {key:"curate",name:"离线整理",Icon:NotebookPen},
  {key:"recurate",name:"批量重整",Icon:Library},
  {key:"experience",name:"经验总结",Icon:BrainCircuit}
];

function Fusion({space}:{space:string}){
  const [data,set]=useState<MemoryGraphPayload>();
  const [error,warn]=useState("");
  const [selected,pick]=useState<string[]>([]);
  const [preset,fill]=useState<{topic?:string;summary?:string}>();
  function load(){edcaApi.getMemoryGraph({space}).then(set).catch(e=>warn(e.message))}
  useEffect(load,[space]);
  if(!data)return <p>{error||"正在读取记忆…"}</p>;
  return <><FusionWorkbenchPage nodes={data.nodes} suggestions={data.suggestions} spaces={data.spaces}
    onOpenFusionModal={(ids,p)=>{pick(ids);fill(p)}} onJumpToStar={id=>alert(data.nodes.find(n=>n.memory_id===id)?.summary||"未找到记忆")}/>
    {selected.length>0&&<FusionModal spaces={data.spaces} sourceMemories={data.nodes.filter(n=>selected.includes(n.memory_id))}
      initialTopic={preset?.topic} initialSummary={preset?.summary} onClose={()=>pick([])}
      onConfirm={async payload=>{await edcaApi.fuseMemories(payload);pick([]);load();bridge.changed()}}/>}</>
}
function Tools(){
  const [page,go]=useState("");
  const [space,select]=useState("personal");
  const [spaces,loadSpaces]=useState<{name:string;space_id:string}[]>([]);
  const [settings,save]=useState<any>();
  const [links,collect]=useState<any[]>([]);
  const [initial,open]=useState<string>();
  const [error,warn]=useState("");
  const [busy,lock]=useState(false);
  const memory=bridge.scopes.includes("memory");
  const chat=bridge.scopes.includes("chat");
  const refresh=async()=>{
    warn("");
    try{
      const cfg=await edcaApi.getSettings();
      save(cfg.settings);
      collect((await edcaApi.catalog()).connections||[]);
      if(memory){const res=await edcaApi.listSpaces();loadSpaces(res.spaces);if(!res.spaces.some(s=>s.space_id===space))select(res.spaces[0]?.space_id||"personal")}
    }catch(e:any){warn(e.message)}
  };
  useEffect(()=>{void refresh()},[]);
  useEffect(()=>{
    (window as any).phoneBack=()=>{if(page){go("");open(undefined);void refresh();return true}return false};
    return ()=>{delete (window as any).phoneBack};
  },[page,space]);
  const change=async(patch:Record<string,unknown>,mode?:any)=>{
    if(busy)return;
    lock(true);warn("");
    try{
      const result=mode?await edcaApi.setPause(mode):await edcaApi.patchSettings(patch);
      save(result.settings);
      if(result.autostart?.ok===false)warn("系统未允许更改开机自启");
    }catch(e:any){warn(e.message)}finally{lock(false)}
  };
  const paused=!!(settings?.is_paused||settings?.private_mode);
  const entry=pages.find(p=>p.key===page);
  return <>
    {entry&&<div className="pt-row pt-nav"><button className="btn" onClick={()=>{go("");open(undefined);void refresh()}}>‹ 返回</button>
      <b>{entry.name}</b><select aria-label="记忆空间" value={space} onChange={e=>select(e.target.value)}>
        {spaces.map(s=><option value={s.space_id} key={s.space_id}>{s.name}</option>)}</select></div>}
    {error&&<div className="pt-error" role="alert">{error} <button className="btn" onClick={refresh}>重试</button></div>}
    {!page&&settings&&<main className="pt-home">
      <h3>记忆记录 <small>{settings.private_mode?"隐私模式":paused?"已暂停":"运行中"}</small></h3>
      <div className="pt-buttons">{[["15m","暂停 15 分钟"],["manual","持续暂停"],["private","隐私模式"],["resume","恢复记录"]].map(([k,l])=>
        <button disabled={busy} className="btn" key={k} onClick={()=>{if(confirm("确认在当前电脑"+l+"？"))void change({},k)}}>{l}</button>)}</div>
      <h3>电脑工具</h3>
      {memory?<>{pages.map(({key,name,Icon})=><button key={key} className="pt-entry" disabled={key==="experience"&&!chat} onClick={()=>go(key)}><Icon size={18}/>{name}<small>{key==="experience"&&!chat?"需要群聊权限":""}</small><ChevronRight size={15}/></button>)}
        <button className="pt-entry" onClick={async()=>{const name=prompt("新建记忆空间的名称")?.trim();if(name)try{await edcaApi.createSpace(name);await refresh();bridge.changed()}catch(e:any){warn(e.message)}}}>＋ 新建记忆空间</button>
        </>:<p>请在电脑上授予记忆库权限后打开工具。</p>}
      <h3>桌面偏好</h3>
      {[["autostart_enabled","开机启动"],["auto_connect_enabled","自动恢复已授权连接"],["close_to_tray","关闭窗口时保持后台运行"],["experimental_k3_enabled","实验性检索 K3"]].map(([key,name])=><label className="pt-row" key={key}>{name}<input type="checkbox" checked={!!settings[key]} disabled={busy} onChange={e=>void change({[key]:e.target.checked})}/></label>)}
      <label className="pt-row">桌面主题<select disabled={busy} value={settings.theme||"system"} onChange={e=>void change({theme:e.target.value})}><option value="dark">深色</option><option value="light">浅色</option><option value="system">跟随系统</option></select></label>
      <h3>Agent 连接 · {links.length}</h3>
      {links.map((r,i)=><div className="pt-row" key={i}>{r.display_name||r.agent_type}<small>{r.authorized?r.status==="connected"?"已连接":"未连接":"未授权"}</small></div>)}
      <p>授权、凭据、服务启停和本地模型路径请在电脑上管理。</p>
    </main>}
    {page&&<div key={page+space} className="pt-tool">
      {page==="sessions"&&<SessionsPage space={space} onCurate={(s,id)=>{open(id);select(s);go("curate")}}/>}
      {page==="curate"&&<CuratorPage spaces={spaces} activeSpace={space} initialSession={initial} paused={paused} onSaved={()=>bridge.changed()} onOpen={()=>go("")}/>}
      {page==="recurate"&&<ReCuratePage spaces={spaces} activeSpace={space} paused={paused} onApplied={()=>bridge.changed()}/>}
      {page==="experience"&&<ExperiencePage spaces={spaces} onMemoriesChanged={()=>bridge.changed()}/>}
      {page==="fusion"&&<Fusion space={space}/>}
    </div>}
  </>
}
createRoot(document.getElementById("root")!).render(<Tools/>);
