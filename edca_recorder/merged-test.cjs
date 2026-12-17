const fs=require('node:fs'),p=require('node:path'),a=require('node:assert/strict')
const tmp=fs.mkdtempSync(p.join(require('os').tmpdir(),'edca-merge-'))
process.env.EDCA_RECORDER_DATA_DIR=tmp
process.env.USERPROFILE=tmp
const core=require('./core.cjs')
let pairs=Array.from({length:22},(_,i)=>({user:'u'+i,assistant:'a'+i}))
a.deepEqual(core.buildTurn({context:pairs,query:'q'}).context,pairs.slice(-16))
a.equal(core.buildTurn({query:'q',context:pairs.map(()=>({user:'a'.repeat(1000),assistant:'b'.repeat(1000)}))}).context.length,6)
const rows=[]
core.parseCodexLines(pairs.flatMap(pair=>Object.entries(pair).map(([role,text])=>JSON.stringify({timestamp:text,payload:{type:'message',role,phase:'final_answer',content:[{type:'text',text}]}}))),'demo',t=>rows.push(t))
a.deepEqual(rows.at(-1).context,pairs.slice(-17,-1))
let w=new core.CodexWatcher(),v=new core.CodexWatcher()
w.start();v.start();a(w.running&&!v.running);w.stop();v.start();a(v.running);v.stop()
for(let t of rows)core.ingestTurn(t)
core.saveLabel({id:rows[1].id,should_save:0})
core.exportTrain()
const out=core.readJsonl(core.TRAIN_FILE)
a.equal(out.length,1);a(!('assistant' in out[0]));a.equal(out[0].should_save,0)
console.log('16 TURN / LOCK / LABEL PASS')
