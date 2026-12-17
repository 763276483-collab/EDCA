'use strict'
const ops=['search_memory','read_fragment','save_memory']
const str=x=>typeof x==='string'?redact(x).trim()||null:null
function redact(s){
 return s.replace(/(?:sk-|ghp_|github_pat_)[\w-]{8,}|[\w.+-]+@[\w.-]+\.\w+|1[3-9]\d{9}|(?:authorization["']?\s*[:=]\s*["']?)?bearer\s+[\w.+/=-]+|(?:password|passwd|密码|验证码|口令|otp|verification[_ -]?code|token|api[_ -]?key|密钥|secret|cookie)["']?\s*(?:[:=：]|是|为|\s)\s*(?:"[^"\n]*"|'[^'\n]*'|[^\s,，。}]+)/gi,'[隐藏]')
}
function safe(v,d=0){
 if(d>14)return null
 if(typeof v==='string')return redact(v)
 if(Array.isArray(v))return v.map(x=>safe(x,d+1))
 if(v&&typeof v==='object')return Object.fromEntries(Object.entries(v).filter(([k])=>!/(password|token|secret|api.?key|cookie|authorization|验证码|密码|thinking|reasoning)/i.test(k)).map(([k,x])=>[redact(k),safe(x,d+1)]))
 return v
}
function decode(v){
 for(let i=0;i<6;i++){
  if(typeof v==='string'){try{v=JSON.parse(v.trim());continue}catch{break}}
  if(!v||v.error||v.isError)break
  if(v.result!=null&&typeof v.result==='object'){v=v.result;continue}
  if(v.content?.length===1&&v.content[0]?.text){v=v.content[0].text;continue}
  if(typeof v.text==='string'&&!v.meta&&/^\s*[{[]/.test(v.text)){try{v=JSON.parse(v.text);continue}catch{}}
  break
 }
 return v
}
function candidate(raw,index,space){
 const m=typeof raw==='string'?{text:raw}:raw||{}
 return {memory_id:str(m.memory_id),space_id:str(m.space_id)||space,text:str(m.text)||str(m.summary)||str(m.verbatim_quote),
  rank:Number.isFinite(m.rank)?m.rank:index+1,score:Number.isFinite(m.score)?m.score:null,
  category:str(m.category||m.kind),keywords:Array.isArray(m.keywords)?m.keywords.map(str).filter(Boolean):null,
  created_at:str(m.created_at||m.recorded_at),updated_at:str(m.updated_at),verbatim_quote:str(m.verbatim_quote)}
}
function event(x){
 const op=String(x?.op||'').replace(/^edca_/,'')
 if(!ops.includes(op))return null
 const a=decode(x.arguments)||{}
 const e={op,source:x.source==='code_hint'?'code_hint':'direct',call_id:str(x.call_id),time:str(x.time),returned_at:str(x.returned_at),
 space_id:str(x.space_id??a.space_id),query:str(x.query??a.query),memory_id:str(x.memory_id??a.memory_id),
 text:op==='save_memory'?str(x.text??a.text):null,candidate_output_seen:!!x.candidate_output_seen,
 status:x.candidate_output_seen?'missing_body':'missing_output',items:[],retrieval_mode:str(x.retrieval_mode),truncated:!!x.truncated}
 if(x.error)receive(e,{error:x.error})
 else if(x.output!=null||x.result!=null)receive(e,x.output??x.result)
 else if(x.candidates!=null||x.items!=null)receive(e,{candidates:x.candidates??x.items,meta:x.meta})
 else if(x.fragment)receive(e,{memory:x.fragment})
 else if(x.status==='empty'&&op==='search_memory')receive(e,{candidates:[]})
 return e
}
function receive(e,raw,time){
 e.candidate_output_seen=true
 e.returned_at=str(time)||e.returned_at
 let v=decode(raw)??{}
 if(typeof v==='string'&&/^\s*\{\s*"text"\s*:/.test(v)){
  e.truncated=true
  const field=v.match(/^\s*\{\s*"text"\s*:\s*("(?:\\.|[^"\\])*")/)
  if(field)v=JSON.parse(field[1])
 }
 const meta=v.meta||{}
 e.status='parse_failed'
 if(v.isError||v.error||v.ok===false||v.accepted===false||/^(error|failed|blocked_private_mode|unauthorized_or_paused)$/.test(meta.status||v.status)){
  e.status='error';e.error=str(v.error?.message||v.error)||'tool_error';return
 }
 e.truncated ||= !!(v.truncated||meta.truncated)
 if(e.op==='save_memory'){
  if(v.accepted===true||v.ok===true||v.duplicate||v.memory_created||v.memory_updated){
   e.result=Object.fromEntries(['accepted','ok','duplicate','message_id','memory_created','memory_updated','existing_memory_id','merged_from_hook','skipped_duplicate_hook','curation_status'].filter(k=>['boolean','string'].includes(typeof v[k])).map(k=>[k,safe(v[k])]))
   e.status=e.truncated?'truncated':'ok'
  }
  return
 }
 if(e.op==='read_fragment'){
  const m=v.memory??v.fragment??v
  if(typeof m==='string'&&!v.fragment)return
  if(m?.memory_id&&e.memory_id&&m.memory_id!==e.memory_id){e.status='ambiguous';return}
  const item=candidate(m,0,e.space_id)
  if(item.text){item.memory_id??=e.memory_id;e.items=[item];e.status=e.truncated?'truncated':'ok'
   const context=m.session_context??v.session_context
   if(Array.isArray(context))e.session_context=context.map(c=>({role:str(c?.role),text:str(c?.text)}))}
  return
 }
 e.retrieval_mode=str(meta.retrieval_mode||v.retrieval_mode)||e.retrieval_mode
 let rows=v.candidates??v.items??(Array.isArray(v)?v:null)
 const body=typeof v==='string'?v:v.text||''
 const blocks=[...String(body).matchAll(/<edca_memory_candidates>([\s\S]*?)<\/edca_memory_candidates>/g)]
 if(blocks.length>1){e.status='ambiguous';return}
 if(blocks.length)rows=blocks[0][1].split('<edca_memory_candidates>').at(-1).trim()
 if(typeof rows==='string'){
  if(!rows.trim()&&!blocks.length&&meta.sent_count!==0){e.status='missing_body';return}
  e.candidates=str(rows)
  rows=rows.trim()?rows.trim().split(/\r?\n(?=\[r\d+[|\]])/).map(t=>{
   const tag=t.match(/^\[(r\d+)(?:\|[^\]]*)?\]\s*/)
   const ref=tag&&Array.isArray(meta.references)&&meta.references.find(r=>r?.short_id===tag?.[1])
   return {text:t.slice(tag?.[0].length||0),memory_id:ref?.memory_id}
  }):[]
 }
 if(!Array.isArray(rows)){
  if(meta.sent_count===0||/^未检索到可用记忆/.test(body))e.status=e.truncated?'truncated':'empty'
  else if(String(body).includes('<edca_memory_candidates>')){e.truncated=true;e.status='truncated'}
  return
 }
 e.items=rows.map((m,i)=>candidate(m,i,e.space_id)).filter(m=>m.text)
 if(e.items.length!==rows.length||Number.isInteger(meta.sent_count)&&meta.sent_count!==rows.length)e.truncated=true
 e.status=e.truncated?'truncated':rows.length?'ok':'empty'
}
// Never evaluate JavaScript from session files. Only accept literal arguments.
function calls(x,time){
 if(x.type==='function_call')return [event({op:x.name?.split('__').pop(),arguments:x.arguments,call_id:x.call_id,time})].filter(e=>e&&/(?:^|__)edca_/.test(x.name))
 return [...String(x.input).matchAll(/\btools\.(?:mcp__\w+__)?edca_(search_memory|save_memory|read_fragment)\s*\(\s*([^)]*)/g)].map(m=>{
  const args={}
  for(const p of m[2].matchAll(/(?:^|[,{])\s*["']?(query|text|space_id|memory_id)["']?\s*:\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')\s*(?=[,}]|$)/g)){
   try{args[p[1]]=p[2][0]==='"'?JSON.parse(p[2]):p[2].slice(1,-1).replace(/\\'/g,"'")}catch{}
  }
  return event({...args,op:m[1],time,call_id:x.call_id,source:'code_hint'})
 })
}
function complete(list,raw,time){
 if(Array.isArray(raw)&&raw.some(v=>v?.type==='input_text'||v?.type==='text')){
  const pieces=raw.filter(v=>['input_text','text'].includes(v?.type)&&!/^Script (completed|running)\b/.test(v.text)).map(v=>decode(v.text))
  const typed=pieces.map(v=>{
   if(v?.op)return v
   const op=v?.memory||v?.fragment?'read_fragment':v?.accepted!=null?'save_memory':
    v?.meta?.sent_count!=null||v?.candidates||String(v?.text??v).includes('<edca_memory_candidates>')?'search_memory':null
   return {op,output:v}
  })
  if(list.length===1&&pieces.length===1)raw=pieces[0]
  else raw=typed
 }
 if(list.length===1&&!Array.isArray(raw))return receive(list[0],raw,time)
 const values=decode(raw)
 for(const e of list){
  const key={search_memory:'query',read_fragment:'memory_id',save_memory:'text'}[e.op]
  const same=list.filter(t=>t.op===e.op)
  const matched=Array.isArray(values)?values.filter(v=>v?.op===e.op&&(
    same.length===1||e[key]&&str(v[key])===e[key]&&same.filter(t=>t[key]===e[key]).length===1
  )):[]
  if(matched.length===1)receive(e,matched[0].output??matched[0],time)
  else Object.assign(e,{status:'ambiguous',candidate_output_seen:true,returned_at:str(time)})
 }
}
function keep(s,x,line){
 s.ids??=new Set()
 if(['task_started','task_complete','turn_aborted'].includes(x.type)||x.type==='message'&&['user','assistant'].includes(x.role)){
  if(x.type!=='message'||x.role==='user')s.ids.clear()
  return true
 }
 if(['function_call','custom_tool_call'].includes(x.type)&&line.includes('edca_')&&calls(x).length){
  if(x.call_id)s.ids.add(x.call_id)
  return true
 }
 return ['function_call_output','custom_tool_call_output'].includes(x.type)&&s.ids.has(x.call_id)
}

const decisions=['add','update','merge','ignore','uncertain']
const relations=['duplicate','supplement','conflict','outdated','uncertain']
const relevance=['relevant','irrelevant','uncertain']
function pick(v,allowed){return allowed.includes(v)?v:null}
function normalize(t){
 return {...t,events:(t.events||[]).map(e=>t.schema_version===2?e:event(e)).filter(Boolean)}
}
function label(t,x){
 const annotations={},ids=new Set()
 normalize(t).events.forEach((e,i)=>e.items.forEach((m,j)=>{
  if(m.memory_id)ids.add(m.memory_id)
  const k=i+'.'+j,a=x.annotations?.[k]
  if(a&&(a.relevance||a.relation))annotations[k]={relevance:pick(a.relevance,relevance),relation:pick(a.relation,relations)}
 }))
 return {annotations,decision:pick(x.decision,decisions),target_ids:[...ids].filter(id=>Array.isArray(x.target_ids)&&x.target_ids.includes(id)),feedback:str(x.feedback)}
}
function labeled(l){return !!l&&!l.skip&&(l.should_search!=null||l.should_save!=null||l.decision||Object.keys(l.annotations||{}).length>0)}
function datasets(turns,labels){
 const out={search_decision:[],memory_relevance:[],memory_decision:[],memory_feedback:[],full_trace:[]}
 let searches=0,captured=0,empty=0
 for(const raw of turns){
  const t=normalize(raw),l=labels.get(t.id)
  const input={query:t.query,context:t.context||[]}
  const row={id:t.id,input}
  out.full_trace.push({schema_version:2,original_schema:raw.schema_version||1,turn:t,label:l||null})
  for(const e of t.events)if(e.op==='search_memory'){
   searches++;if(e.status==='ok')captured++;if(e.status==='empty')empty++
  }
  if(!l||l.skip)continue
  if(labeled(l)||l.feedback)out.memory_feedback.push({id:t.id,prediction:t.prediction??null,actual:t.events.map(e=>({op:e.op,status:e.status,source:e.source,result:e.result??null})),human:l,feedback:l.feedback??null})
  if(!t.query)continue
  if([0,1].includes(l.should_search))out.search_decision.push({...row,should_search:l.should_search})
  const memories=[]
  let valid=true
  const writes=t.events.filter(e=>e.op==='save_memory')
  const first=writes[0]
  for(const [i,e] of t.events.entries()){
   if(e===first)break
   // A result that arrived after a write must never become a feature.
   if((!raw.schema_version&&e.candidates?.length>=1800)||!['empty','ok'].includes(e.status)||e.truncated||first&&(
    (first.call_id&&first.call_id===e.call_id)||
    (e.end_order!=null&&first.start_order!=null?!(e.end_order<first.start_order):
    !(Date.parse(e.returned_at)<Date.parse(first.time))))){
    valid=false;continue
   }
   for(const [j,m] of e.items.entries()){
    const a=l.annotations?.[i+'.'+j]
    const candidate={...m,source:e.op,retrieval_mode:e.retrieval_mode}
    memories.push(candidate)
    if(a&&(a.relevance||a.relation))out.memory_relevance.push({id:t.id,input:{...input,search_query:e.query,candidate},...a})
   }
  }
  const ids=l.target_ids||[]
  if(valid&&writes.length<=1&&[0,1].includes(l.should_save)&&decisions.includes(l.decision)&&
   (l.decision==='uncertain'||(l.decision==='ignore')===(l.should_save===0))&&
   (!['update','merge'].includes(l.decision)||ids.length)&&ids.every(id=>memories.some(m=>m.memory_id===id))){
   out.memory_decision.push({id:t.id,input:{...input,memories,retrieval:memories.length?'found':t.events[0]?.op==='search_memory'?'empty':'not_observed'},should_save:l.should_save,decision:l.decision,target_ids:ids})
  }
 }
 return {out,stats:{searches,captured,empty,counts:Object.fromEntries(Object.entries(out).map(([k,v])=>[k,v.length]))}}
}
module.exports={redact,safe,event,calls,complete,keep,label,labeled,datasets,normalize,decisions}


