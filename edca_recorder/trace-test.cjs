'use strict'
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
const dir=process.env.EDCA_RECORDER_DATA_DIR=fs.mkdtempSync(path.join(require('node:os').tmpdir(),'recorder-v2-'))
const c=require('./core.cjs'),tr=require('./trace.cjs')
const text='中文"词声"\n'+'长文本'.repeat(1200)
const result={text:'提示 <edca_memory_candidates>\n<edca_memory_candidates>\n[r1|用户|12-17] '+text+'\n[r2|用户|12-17] 测试\n</edca_memory_candidates>',meta:{sent_count:2,references:[{short_id:'r1',memory_id:'m1'},{short_id:'r2',memory_id:'m2'}]}}
const raw=[],msg=(role,value)=>({type:'message',role,phase:'final_answer',content:[{type:'text',text:value}]})
function call(op,call_id,args){return {type:'function_call',name:'edca_'+op,call_id,arguments:JSON.stringify(args)}}
function ret(call_id,output){return {type:'function_call_output',call_id,output}}
const actions=[msg('user','问题 验证码：123456'),call('search_memory','a',{query:'检索',space_id:'personal'}),call('read_fragment','b',{memory_id:'m1'}),
ret('b',{memory:{memory_id:'m1',summary:'原文',verbatim_quote:'原文详情'}}),
ret('a',[{type:'input_text',text:'Script completed\n'},{type:'input_text',text:JSON.stringify({content:[{type:'text',text:JSON.stringify(result)}]})}]),
call('save_memory','c',{text:'未来答案 password=secret123'}),ret('c',{accepted:true,memory_updated:'m1'}),msg('assistant','最终回复')]
const state={}
for(const [i,x] of actions.entries()){
 const line=JSON.stringify({timestamp:new Date(1000*i),payload:x})
 if(c.keep(state,x,line))raw.push(line)
}
let t
c.parseCodexLines(raw,'demo',v=>t=v)
assert.equal(t.events[0].items.length,2)
assert.equal(t.events[0].items[0].text,text)
assert.equal(t.events[1].items[0].verbatim_quote,'原文详情')
assert.equal(t.events[2].result.memory_updated,'m1')
assert(!/123456|secret123/.test(JSON.stringify(t)))
c.appendJsonl(c.EVENTS_FILE,t)
const lab={id:t.id,should_search:1,should_save:1,decision:'update',target_ids:['m1'],annotations:{'0.0':{relevance:'relevant',relation:'conflict'},'0.1':{relevance:'irrelevant'}},feedback:'人工纠正'}
c.saveLabel(lab)
assert.equal(c.listTurns()[0].label.decision,'update')
c.saveLabel({...lab,decision:'merge'})
assert.equal(c.listTurns()[0].label.decision,'merge')
for(const [output,status] of [[{meta:{sent_count:0}},'empty'],[{error:'fail'},'error'],['invalid','parse_failed'],[undefined,'missing_output'],['<edca_memory_candidates>abc','truncated']]){
 const row=c.ingestTurn({query:'测试',id:status,events:[{op:'search_memory',output}]}).turn
 assert.equal(row.events[0].status,status)
 c.saveLabel({id:status,decision:'ignore',should_save:0})
}
const batch=['read_fragment','search_memory'].map(op=>tr.event({op}))
tr.complete(batch,[{op:'search_memory',output:result},{op:'read_fragment',output:{memory:{summary:'原文'}}}])
assert.equal(batch[0].items[0].text,'原文')
assert.equal(batch[1].items.length,2)
const same=[0,1].map(()=>tr.event({op:'search_memory'}))
tr.complete(same,[result,result])
assert(same.every(e=>e.status==='ambiguous'))
const late=structuredClone(t);late.events[0].end_order=99
assert.equal(tr.datasets([late],new Map([[t.id,lab]])).out.memory_decision.length,0)
c.appendJsonl(c.EVENTS_FILE,{id:'old',query:'旧记录',events:[{op:'search_memory',candidate_output_seen:true}]})
const before=fs.readFileSync(c.EVENTS_FILE)
c.exportTrain()
const read=name=>c.readJsonl(path.join(dir,name+'.jsonl'))
assert.equal(read('memory_decision').length,2)
assert.equal(read('memory_relevance').length,2)
assert.equal(read('memory_feedback').length,6)
assert.equal(read('full_trace').length,7)
assert.equal(read('search_decision').length,1)
assert.equal(read('memory_decision')[0].input.memories[0].text,text)
assert(!JSON.stringify(read('search_decision')).includes('词声'))
for(const name of ['train','search_decision','memory_decision','memory_relevance'])assert(!/最终回复|未来答案|人工纠正|secret123/.test(JSON.stringify(read(name))))
assert.deepEqual(before,fs.readFileSync(c.EVENTS_FILE))
console.log('TRACE PASS')
