/// <reference types="vite/client" />
import processor from "./pcm-processor.js?worker&url";
import { edcaApi, EdcaApiError } from "../api/edcaClient";

const rate = 16000;
const blockSize = rate * 16;
function encode(audio: Int16Array) {
  const bytes = new Uint8Array(audio.buffer, audio.byteOffset, audio.byteLength);
  let raw = "";
  for (let i = 0; i < bytes.length; i += 8192)
    raw += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(raw);
}

function message(e: unknown) {
  if (e instanceof EdcaApiError)
    return e.status === 404 ? "后台尚未更新，请重新启动 EDCA。" : e.message;
  if (e instanceof DOMException) {
    if (e.name === "NotAllowedError" || e.name === "SecurityError")
      return "未获得麦克风权限。请允许 EDCA 使用麦克风，再点语音输入。";
    if (e.name === "NotFoundError") return "没有找到麦克风，请检查输入设备。";
    if (e.name === "NotReadableError") return "麦克风不可用，请检查设备是否被占用。";
  }
  return "语音输入中断，请检查麦克风和 EDCA 本机服务。";
}

// A fresh instance belongs to exactly one press of the microphone. It never
// sends a question, invokes Skydive or records audio in the study database.
export class Dictation {
  private context?: AudioContext;
  private stream?: MediaStream;
  private node?: AudioWorkletNode;
  private abort = new AbortController();
  private flushTimer?: number;
  private focusId = crypto.randomUUID();
  private renew?: number;
  private pcm = new Int16Array(blockSize);
  private length = 0;
  private quiet = 0;
  private voiced = 0;
  private previewAt = 0;
  private queue = Promise.resolve();
  private pending = 0;
  private committed = "";
  private preview = "";
  private finishing = false;
  private closed = false;
  level = 0;

  constructor(private events: {
    ready: () => void;
    preview: (text: string) => void;
    finishing: () => void;
    done: (text: string, error: string) => void;
  }) {}

  async start() {
    if (!navigator.mediaDevices?.getUserMedia || !window.AudioWorkletNode)
      return this.end("当前窗口不支持语音输入，请在 EDCA 桌面端打开。");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, noiseSuppression: true, echoCancellation: true },
      });
      if (this.closed) {
        stream.getTracks().forEach(t => t.stop());
        return;
      }
      this.stream = stream;
      const mic = stream.getAudioTracks()[0];
      mic.onended = () => this.finish();
      const ctx = this.context = new AudioContext({ sampleRate: rate });
      await Promise.all([ctx.audioWorklet.addModule(processor), ctx.resume()]);
      if (this.closed || this.finishing) return;
      await edcaApi.studyMic(this.focusId, "start");
      if (this.closed || this.finishing) {
        void edcaApi.studyMic(this.focusId, "end").catch(() => {});
        return;
      }
      this.renew = window.setInterval(() => {
        void edcaApi.studyMic(this.focusId, "renew").catch(e => {
          if (!this.finishing) this.end(message(e));
        });
      }, 4000);
      const node = this.node = new AudioWorkletNode(ctx, "study-microphone", {
        channelCount: 1, channelCountMode: "explicit",
      });
      node.port.onmessage = e => {
        if (e.data === null) this.flush();
        else if (!this.closed) this.add(e.data);
      };
      node.onprocessorerror = () => this.end("麦克风处理出错，请重试。");
      ctx.createMediaStreamSource(stream).connect(node).connect(ctx.destination);
      this.events.ready();
    } catch (e) { this.end(message(e)); }
  }

  private add(samples: Float32Array) {
    if (this.length + samples.length > this.pcm.length) this.decode(true);
    let sum = 0;
    for (const v of samples) {
      sum += v * v;
      this.pcm[this.length++] = Math.round(Math.max(-1, Math.min(1, v)) * 32767);
    }
    const rms = Math.sqrt(sum / samples.length);
    this.level = Math.min(1, Math.max(this.level * .75, Math.sqrt(rms) * 2.4));
    if (rms < .003) this.quiet += samples.length;
    else { this.quiet = 0; this.voiced += samples.length; }
    // Seal phrases at a pause. A long uninterrupted utterance spans multiple
    // requests, never a recording deadline or a growing in-memory audio file.
    if (this.quiet >= rate * .62 || this.length >= blockSize)
      this.decode(true);
    else if (!this.finishing && !this.pending && this.length - this.previewAt >= rate * 1.6)
      this.decode(false);
  }

  private decode(seal: boolean) {
    const chunk = this.voiced >= rate * .1 ? this.pcm.slice(0, this.length) : undefined;
    this.previewAt = this.length;
    if (seal) this.length = this.quiet = this.voiced = this.previewAt = 0;
    if (!chunk) return;
    this.pending++;
    this.queue = this.queue.then(async () => {
      if (this.closed) return;
      const timeout = window.setTimeout(() => this.end("本机语音识别没有响应，请重试。"), 30000);
      try {
        const { text } = await edcaApi.studyTranscribe(encode(chunk), this.abort.signal);
        if (this.closed) return;
        const sep = this.committed && text && !/[。？！；，,.!?]$/.test(this.committed) ? "，" : "";
        this.preview = this.committed + sep + text;
        if (seal) this.committed = this.preview;
        this.events.preview(this.preview);
      } catch (e) {
        this.end(message(e));
      } finally {
        clearTimeout(timeout);
        this.pending--;
      }
    });
    if (this.pending >= 5 && !this.finishing) this.finish();
  }

  finish() {
    if (this.finishing || this.closed) return;
    this.finishing = true;
    this.events.finishing();
    this.stream?.getTracks().forEach(t => t.stop());
    if (!this.node) return this.flush();
    this.node.port.postMessage("flush");
    this.flushTimer = window.setTimeout(() => this.flush(), 180);
  }

  private flush() {
    this.release();
    this.decode(true);
    void this.queue.then(() => this.end(this.committed ? "" : "没有听清，请靠近麦克风再说一次。"));
  }

  private release() {
    clearTimeout(this.flushTimer);
    if (this.renew !== undefined) {
      clearInterval(this.renew);
      this.renew = undefined;
      void edcaApi.studyMic(this.focusId, "end").catch(() => {});
    }
    this.stream?.getTracks().forEach(t => { t.onended = null; t.stop(); });
    if (this.node) {
      this.node.port.onmessage = null;
      this.node.port.close();
      this.node.disconnect();
    }
    void this.context?.close().catch(() => {});
    this.stream = this.context = this.node = undefined;
  }

  private end(error: string) {
    if (this.closed) return;
    this.cancel();
    this.events.done(this.preview, error);
  }

  cancel() {
    this.closed = true;
    this.abort.abort();
    this.release();
  }
}
