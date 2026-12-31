import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { BookOpen, Check, FileText, FolderOpen, Library, PencilLine, Plus, Trash2, X } from "lucide-react";
import { uid } from "./data";
import { extractReference, type ReferenceDocument, type ReferenceFile, type ReferenceHit, type ReferenceLibrary } from "./references";
import "./referenceShelf.css";

export type ReferenceChange = { libraries: ReferenceLibrary[]; add: ReferenceDocument[]; remove: string[] };
type Load = (id: string) => Promise<ReferenceDocument | undefined>;
type Preview = { id: string; title: string; page: number; excerpt?: string };

function PreviewPage({ item, load, close }: { item: Preview; load: Load; close: () => void }) {
  const [doc, setDoc] = useState<ReferenceDocument>();
  const [error, fail] = useState("");
  const [page, turn] = useState(item.page);
  const target = useRef<HTMLElement>(null);
  const scroll = useRef<HTMLDivElement>(null);
  useEffect(() => {
    let active = true;
    void load(item.id).then(file => {
      if (!active) return;
      if (file) setDoc(file);
      else fail("原资料已移除，问答中仍保留当时引用的摘录。");
    }).catch(() => { if (active) fail("无法读取这份本机资料。"); });
    return () => { active = false; };
  }, [item.id]);
  useLayoutEffect(() => {
    if (scroll.current) scroll.current.scrollTop = 0;
    target.current?.scrollIntoView({ block: "center" });
  }, [doc, page]);
  const text = doc?.pages[page - 1] || "";
  // Retrieved table rows include the column headings even when they are far
  // from the header in the original file. Highlight the actual row.
  let match = item.page === page ? item.excerpt || "" : "";
  if (/\.(csv|tsv)$/i.test(item.title) && match.includes("\n") && !text.includes(match)) {
    match = match.slice(match.indexOf("\n") + 1);
  }
  const at = match ? text.indexOf(match) : -1;
  return <>
    <div className="ref-head">
      <BookOpen size={18}/><strong>{item.title}</strong>
      <button type="button" onClick={close} aria-label="关闭原文"><X size={17}/></button>
    </div>
    <div ref={scroll} className="ref-text" tabIndex={0}>
      {error || (!doc ? "正在读取…" : at < 0 ? text || "该页没有可提取的文字。" :
        <>{text.slice(0, at)}<mark ref={target}>{match}</mark>{text.slice(at + match.length)}</>)}
    </div>
    {doc && <div className="ref-paging">
      <button type="button" disabled={page <= 1} onClick={() => turn(page-1)}>上一页</button>
      <span>第 {page} / {doc.pages.length} 页</span>
      <button type="button" disabled={page >= doc.pages.length} onClick={() => turn(page+1)}>下一页</button>
    </div>}
  </>;
}

export function ReferenceSources({hits, load}: {hits?: ReferenceHit[]; load: Load}) {
  const [preview, view] = useState<Preview>();
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => { if (preview) dialog.current?.showModal(); }, [preview]);
  if (!hits) return null;
  if (!hits.length) return <small className="ref-none">本次未从勾选的资料库中找到相关段落</small>;
  return <>
    <details className="ref-sources">
      <summary>本次参考资料 · {hits.length} 段</summary>
      {hits.map((hit,i) => <div key={i}>
        <strong>[{i+1}] {hit.name} · 第 {hit.page} 页</strong>
        <small>{hit.library}</small>
        <blockquote>{hit.text}</blockquote>
        <button type="button" onClick={() => view({ id:hit.fileId, title:hit.name, page:hit.page, excerpt:hit.text })}>查看原文</button>
      </div>)}
    </details>
    {preview && createPortal(<dialog ref={dialog} className="ref-dialog" aria-label="参考资料原文"
      onClose={() => view(undefined)}>
      <PreviewPage item={preview} load={load} close={() => dialog.current?.close()}/>
    </dialog>, document.body)}
  </>;
}

type Props = {
  libraries?: ReferenceLibrary[];
  save: (change:ReferenceChange) => Promise<void> | undefined;
  load: Load;
  disabled?: boolean;
};
export function ReferenceShelf({libraries=[], save, load, disabled}:Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const upload = useRef<HTMLInputElement>(null);
  const task = useRef<AbortController>();
  const [opened, show] = useState(false);
  const [chosen, choose] = useState("");
  const [name, rename] = useState("");
  const [editing, edit] = useState(false);
  const [error, fail] = useState("");
  const [pending, wait] = useState("");
  const [confirm, remove] = useState("");
  const [preview, view] = useState<Preview>();
  const current = libraries.find(x => x.id === chosen) || libraries[0];
  const enabled = libraries.filter(x => x.enabled && x.files.length);
  useLayoutEffect(() => { if (opened) dialog.current?.showModal(); }, [opened]);
  useEffect(() => () => task.current?.abort(), []);
  function reset(id:string) {
    choose(id);
    edit(false);
    rename("");
    remove("");
    fail("");
    view(undefined);
  }
  async function commit(next:ReferenceLibrary[], add:ReferenceDocument[]=[], deleted:string[]=[]){
    wait("正在保存…");
    fail("");
    try {
      const request = save({ libraries:next, add, remove:deleted });
      if (!request) throw Error("当前对话已关闭。");
      await request;
      remove("");
      return true;
    } catch (e) {
      fail("保存失败，请检查本机存储空间。" + String(e));
      return false;
    } finally { wait(""); }
  }
  const replace = (item: ReferenceLibrary) => libraries.map(l => l.id === item.id ? item : l);
  async function create() {
    if (pending || !name.trim()) return;
    if (libraries.some(l => l.name === name.trim() && !(editing && l.id === current?.id))) {
      fail("这条对话已有同名资料库。"); return;
    }
    const item = editing && current ? { ...current, name:name.trim() }
      : { id:uid(), name:name.trim(), enabled:true, files:[] };
    if (await commit(editing ? replace(item) : [...libraries, item])) reset(item.id);
  }
  async function importFiles(files:File[]) {
    if (!current || pending || !files.length) return;
    const controller = new AbortController();
    task.current = controller;
    const added:ReferenceDocument[] = [], meta:ReferenceFile[] = [], errors:string[] = [];
    fail("");
    remove("");
    try {
      for (const [index,file] of files.entries()) {
        wait("正在提取 " + (index+1) + "/" + files.length + " · " + file.name);
        try {
          const pages = await extractReference(file,controller.signal);
          if (controller.signal.aborted) return;
          const id = uid();
          added.push({ id, pages });
          meta.push({ id, name:file.name, pages:pages.length });
        } catch(e) {
          if (controller.signal.aborted) return;
          errors.push(file.name + " · " + String(e));
        }
      }
      if (controller.signal.aborted) return;
      task.current = undefined;
      if (added.length && !await commit(replace({ ...current, files:[...current.files, ...meta] }),added)) return;
      fail(errors.join("\n"));
    } finally { task.current = undefined; wait(""); }
  }
  function deleteTarget() {
    if (!confirm || !current) return;
    if (confirm === current.id) {
      void commit(libraries.filter(l => l.id !== current.id), [], current.files.map(f=>f.id))
        .then(ok => { if (ok) reset(""); });
    } else {
      void commit(replace({ ...current, files:current.files.filter(f=>f.id !== confirm) }), [], [confirm]);
    }
  }
  const target = confirm === current?.id ? current?.name : current?.files.find(f => f.id === confirm)?.name;
  return <>
    <button type="button" className="ref-open" disabled={disabled}
      onClick={() => show(true)} aria-label="管理本对话资料库" title="管理本对话资料库">
      <Library size={16}/>资料库{libraries.length>0 && <span>{enabled.length}/{libraries.length}</span>}
    </button>
    {opened && createPortal(<dialog className="ref-dialog" aria-label="本对话资料库" ref={dialog}
      onClose={() => {task.current?.abort(); reset(chosen); show(false);}}
      onCancel={e=>{if (preview) {e.preventDefault(); view(undefined);}}}>
      {preview ? <PreviewPage item={preview} load={load} close={()=>view(undefined)}/> : <>
        <div className="ref-head">
          <Library size={19}/><strong>本对话资料库</strong>
          <button type="button" className="ref-close" aria-label="关闭资料库" onClick={()=>dialog.current?.close()}><X size={18}/></button>
        </div>
        <div className="ref-notice">资料只保存在本机的这条对话里。提问时，AI 会收到当前问题、上下文和勾选库中匹配的摘录。</div>
        <form className="ref-new" onSubmit={e=>{e.preventDefault();void create();}}>
          <input className="ref-name" value={name} disabled={!!pending} maxLength={60} aria-label="资料库名称"
            onChange={e=>rename(e.target.value)} placeholder={editing?"修改名称":"资料库名称，如相关论文或实验数据"}/>
          <button className="ref-create ref-primary" disabled={!name.trim()||!!pending} type="submit">
            {editing ? <Check size={15}/> : <Plus size={15}/>}{editing ? "保存" : "新建库"}
          </button>
          {editing && <button type="button" onClick={()=>reset(current.id)}>取消</button>}
        </form>
        {!current ? <div className="ref-empty"><FolderOpen size={32}/>
          <strong>新建一个资料库，导入论文或数据</strong>
          <span>可以一次选多个文件，也可以按研究主题分成几个库。</span>
        </div> : <div className="ref-layout">
          <div className="ref-list" aria-label="选择要参考的资料库">
            {libraries.map(l => <div key={l.id} className="ref-library" data-selected={current.id === l.id}>
              <input type="checkbox" className="ref-toggle" checked={l.enabled} disabled={!!pending}
                aria-label={"参考 " + l.name} onChange={()=>void commit(replace({...l,enabled:!l.enabled}))}/>
              <button type="button" className="ref-select" title={l.name} disabled={!!pending} onClick={()=>reset(l.id)}>
                <span>{l.name}</span><small>{l.files.length}</small>
              </button>
            </div>)}
          </div>
          <div className="ref-content">
            <div className="ref-title">
              <strong>{current.name}</strong>
              <button type="button" aria-label="重命名资料库" title="重命名资料库" disabled={!!pending}
                onClick={()=>{edit(true);rename(current.name);remove("");dialog.current?.querySelector<HTMLInputElement>(".ref-name")?.focus();}}><PencilLine size={16}/></button>
              <button type="button" className="ref-delete" disabled={!!pending} aria-label="删除资料库" title="删除资料库"
                onClick={()=>remove(current.id)}><Trash2 size={16}/></button>
            </div>
            <input className="ref-import" type="file" hidden multiple ref={upload}
              accept=".pdf,.docx,.txt,.md,.csv,.tsv,.json" onChange={e=>{
                const files=Array.from(e.target.files||[]);e.target.value="";void importFiles(files);
              }}/>
            <button type="button" className="ref-upload" disabled={!!pending} onClick={()=>upload.current?.click()}>
              <Plus size={16}/>导入论文或数据
            </button>
            <small>PDF、DOCX、TXT、MD、CSV、TSV、JSON · 仅提取文字</small>
            {!current.enabled && <small>这个库暂不参与问答，勾选后即可使用。</small>}
            <div className="ref-files">
              {current.files.map(file=><div className="ref-file" key={file.id}>
                <button type="button" title={file.name} disabled={!!pending} onClick={()=>view({id:file.id,title:file.name,page:1})}>
                  <FileText size={16}/><span>{file.name}</span>{file.pages>1 && <small>{file.pages} 页</small>}
                </button>
                <button type="button" className="ref-remove" aria-label={"移除 "+file.name} title="移除文件"
                  disabled={!!pending} onClick={()=>remove(file.id)}><X size={16}/></button>
              </div>)}
            </div>
          </div>
        </div>}
        {target && <div className="ref-warning">
          <span>移除「{target}」？已有回答中的摘录会保留。</span>
          <button type="button" onClick={()=>remove("")}>取消</button>
          <button type="button" className="ref-confirm" disabled={!!pending} onClick={deleteTarget}>确认移除</button>
        </div>}
        {error && <div role="alert">{error}</div>}
        <div className="ref-foot" role="status">
          <span>{pending || (enabled.length ? "提问时参考 " + enabled.length + " 个库 · " +
            enabled.reduce((n,l)=>n+l.files.length,0) + " 份资料" : "未选择包含资料的库")}</span>
          <button type="button" disabled={!!pending && !task.current} className="ref-primary"
            onClick={()=>task.current ? task.current.abort() : dialog.current?.close()}>{task.current?"取消导入":"完成"}</button>
        </div>
      </>}
    </dialog>,document.body)}
  </>;
}
