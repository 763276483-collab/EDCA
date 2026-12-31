import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ChevronLeft, ChevronRight, ImagePlus, X, ZoomIn, ZoomOut } from "lucide-react";
import { readMarkImage, uid, type MarkImageChange } from "./data";
import "./markImages.css";

const raster = /^image\/(png|jpe?g|webp|gif|bmp|avif)$/i;

function Picture({ book, id, index, preview }: {
  book: string; id: string; index: number; preview?: Blob;
}) {
  const [url, setUrl] = useState("");
  const [failed, fail] = useState(false);
  useEffect(() => {
    let stopped = false, src = "";
    const source = preview ? Promise.resolve(preview) : readMarkImage(book, id);
    source.then(blob => {
      if (stopped) return;
      if (!blob) return fail(true);
      src = URL.createObjectURL(blob);
      setUrl(src);
    }).catch(() => { if (!stopped) fail(true); });
    return () => {
      stopped = true;
      if (src) URL.revokeObjectURL(src);
    };
  }, [book, id, preview]);
  if (failed) return <span>图片无法读取</span>;
  return url ? <img src={url} alt={"批注图片 " + (index + 1)} onError={() => fail(true)} />
    : <span>读取中…</span>;
}

function Viewer({ book, ids, first, close, previews }: {
  book: string; ids: string[]; first: number; close: () => void; previews: Map<string, Blob>;
}) {
  const modal = useRef<HTMLDialogElement>(null);
  const [index, setIndex] = useState(first);
  const [large, zoom] = useState(false);
  useLayoutEffect(() => { modal.current?.showModal(); }, []);
  function step(delta: number) {
    setIndex(i => (i + delta + ids.length) % ids.length);
    zoom(false);
  }
  return (
    <dialog ref={modal} className="mark-viewer" aria-label="查看批注图片"
      onClose={close} onClick={e => {
        if (e.target === e.currentTarget) e.currentTarget.close();
      }}
      onKeyDown={e => {
        if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
          e.preventDefault();
          step(e.key === "ArrowLeft" ? -1 : 1);
        }
      }}>
      <header>
        <span>批注图片　{index + 1} / {ids.length}</span>
        {ids.length > 1 && <>
          <button aria-label="上一张" onClick={() => step(-1)}><ChevronLeft size={19}/></button>
          <button aria-label="下一张" onClick={() => step(1)}><ChevronRight size={19}/></button>
        </>}
        <button aria-label={large ? "适应窗口" : "放大图片"} onClick={() => zoom(!large)}>
          {large ? <ZoomOut size={19}/> : <ZoomIn size={19}/>}
        </button>
        <button className="mark-view-close" aria-label="关闭图片" onClick={() => modal.current?.close()}>
          <X size={19}/>
        </button>
      </header>
      <div className={"mark-view-body" + (large ? " large" : "")} key={ids[index]}
        onClick={() => zoom(!large)}>
        <Picture book={book} id={ids[index]} key={ids[index]} index={index} preview={previews.get(ids[index])}/>
      </div>
    </dialog>
  );
}

export function MarkImages({ book, ids, change }: {
  book: string; ids: string[]; change: (images: MarkImageChange) => void;
}) {
  const host = useRef<HTMLDivElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  // Consecutive pastes can occur before the preceding IndexedDB write finishes.
  const previews = useRef(new Map<string, Blob>());
  useEffect(() => {
    for (const id of previews.current.keys())
      if (!ids.includes(id)) previews.current.delete(id);
  }, [ids]);
  const [view, setView] = useState<number>();
  const [remove, ask] = useState("");
  const [error, fail] = useState("");
  function attach(files: File[]) {
    const add = files.filter(f => f.size && raster.test(f.type))
      .map(f => ({ id: uid(), blob: f.slice(0, f.size, f.type) }));
    fail(add.length === files.length ? "" : "有图片无法添加，请使用 PNG、JPG、WebP、GIF、BMP 或 AVIF。");
    if (add.length) {
      for (const { id, blob } of add) previews.current.set(id, blob);
      ask("");
      change({ add });
    }
  }
  useEffect(() => {
    function paste(e: ClipboardEvent) {
      const card = host.current?.closest(".studyMark.edit");
      if (view !== undefined || !card || !e.clipboardData || e.defaultPrevented) return;
      if (e.target !== document.body && !card.contains(e.target as Node)) return;
      const data = e.clipboardData;
      const files = Array.from(data.files).filter(f => f.type.startsWith("image/"));
      if (!files.length) {
        for (const item of Array.from(data.items)) {
          if (item.kind !== "file" || !item.type.startsWith("image/")) continue;
          const file = item.getAsFile();
          if (file) files.push(file);
        }
      }
      if (!files.length) return;
      e.preventDefault();
      attach(files);
    }
    document.addEventListener("paste", paste);
    return () => document.removeEventListener("paste", paste);
  });
  return (
    <div className="mark-images" ref={host}>
      <input ref={picker} type="file" hidden multiple
        accept="image/png,image/jpeg,image/webp,image/gif,image/bmp,image/avif"
        onChange={e => {
          attach(Array.from(e.currentTarget.files || []));
          e.currentTarget.value = "";
        }}/>
      {ids.length > 0 && <div className="mark-thumbs">
        {ids.map((id, index) => (
          <div key={id}>
            <button className="mark-thumb" aria-label={"查看图片 " + (index + 1)}
              onClick={() => { ask(""); setView(index); }}>
              <Picture book={book} id={id} index={index} preview={previews.current.get(id)}/>
            </button>
            <button className="mark-image-remove" aria-label={"移除图片 " + (index + 1)}
              onClick={() => ask(id)}><X size={14}/></button>
          </div>
        ))}
      </div>}
      <div className="mark-image-tools">
        {remove && ids.includes(remove) ? <>
          <span>移除第 {ids.indexOf(remove) + 1} 张图片？</span>
          <button onClick={() => ask("")}>取消</button>
          <button className="mark-image-confirm remove" onClick={() => {
            change({ remove: [remove] }); ask("");
          }}>移除</button>
        </> : <>
          <button onClick={() => picker.current?.click()}><ImagePlus size={15}/>添加图片</button>
          <span>{ids.length ? ids.length + " 张 · 点图放大" : "可直接粘贴图片"}</span>
        </>}
      </div>
      {error && <small role="alert">{error}</small>}
      {view !== undefined && ids[view] &&
        <Viewer book={book} ids={ids} first={view} previews={previews.current} close={() => setView(undefined)}/>}
    </div>
  );
}
