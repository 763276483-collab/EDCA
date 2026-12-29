"""Model provider registry, secure credential bridge, and inference client for EDCA Skydive.

Supports switching Skydive's reasoning / screen-reply / optional vision model across:
- ``local_rules``: Pure offline deterministic UIA router (default, zero external calls)
- ``codex``: Local Codex CLI (reuses EDCA's installed Codex login & read-only sandbox)
- ``antigravity``: Local Antigravity CLI (reuses ``agy -p --sandbox``)
- ``dsh``: Local DeepSeek Harness CLI (reuses ``dsh --profile headless``)
- ``minimax``: MiniMax OpenAI-compatible chat API (reuses CredMan key or dedicated Skydive key)
- ``openai_compatible``: Any OpenAI-compatible HTTP endpoint (DeepSeek / OpenAI / Ollama / LM Studio / etc.)

Privacy & security invariants:
- API keys NEVER enter SQLite, JSON config files, logs, or API responses; they are stored
  strictly in Windows Credential Manager via ``core.voice.secrets``.
- Prompts sent to external models contain ONLY the user's current utterance and sanitized
  foreground app/control names — NEVER EDCA memory or credentials.
- Reasoning blocks (``<think>...</think>``) are stripped before displaying on screen.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..privacy import redact_sensitive_text
from ..voice.secrets import delete_secret, get_secret, secret_status, set_secret

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

VALID_SKYDIVE_MODEL_PROVIDERS: Tuple[str, ...] = (
    "local_rules",
    "codex",
    "antigravity",
    "dsh",
    "minimax",
    "openai_compatible",
)

VALID_SKYDIVE_EFFORTS: Tuple[str, ...] = ("", "none", "minimal", "low", "medium", "high", "xhigh", "max")
VALID_SKYDIVE_SERVICE_TIERS: Tuple[str, ...] = ("", "default", "fast")

PROVIDER_META: Dict[str, Dict[str, Any]] = {
    "local_rules": {
        "id": "local_rules",
        "label": "仅本地规则（纯离线）",
        "short_label": "本地规则",
        "kind": "local",
        "needs_api_key": False,
        "needs_base_url": False,
        "supports_vision": False,
        "description": "纯本机正则与 UIA 控件匹配，不调用任何外部大模型，响应最快。",
    },
    "codex": {
        "id": "codex",
        "label": "Codex CLI（本机已登录）",
        "short_label": "Codex",
        "kind": "cli",
        "needs_api_key": False,
        "needs_base_url": False,
        "supports_vision": True,
        "supports_streaming": True,
        "supports_structured_output": True,
        "supports_service_tier": True,
        "description": "复用本机 Codex CLI 登录态，支持 app-server 真流式、结构化输出、授权区域视觉与独立速度档位（只读沙箱隔离）。",
    },
    "antigravity": {
        "id": "antigravity",
        "label": "Antigravity CLI（本机 agy）",
        "short_label": "Antigravity",
        "kind": "cli",
        "needs_api_key": False,
        "needs_base_url": False,
        "supports_vision": False,
        "description": "复用本机 Antigravity (agy) 登录态与模型列表，沙箱模式运行。",
    },
    "dsh": {
        "id": "dsh",
        "label": "DeepSeek Harness（本机 dsh）",
        "short_label": "DSH",
        "kind": "cli",
        "needs_api_key": False,
        "needs_base_url": False,
        "supports_vision": False,
        "description": "复用本机 DeepSeek Harness 配置的账号与模型（如 deepseek-flash / qwen 等）。",
    },
    "minimax": {
        "id": "minimax",
        "label": "MiniMax 对话 API",
        "short_label": "MiniMax",
        "kind": "http",
        "needs_api_key": True,
        "needs_base_url": True,
        "default_base_url": "https://api.minimax.cn/v1",
        "default_model": "MiniMax-M3.1-Flash",
        "supports_vision": False,
        "description": "低延迟中文对话模型，自动兼容已保存的语音助手 MiniMax 密钥或独立配置。",
    },
    "openai_compatible": {
        "id": "openai_compatible",
        "label": "自定义 OpenAI 兼容 API",
        "short_label": "自定义 API",
        "kind": "http",
        "needs_api_key": True,
        "needs_base_url": True,
        "default_base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "supports_vision": True,
        "description": "接入 DeepSeek / OpenAI / 豆包 / 通义 / 本机 Ollama / LM Studio 等任意 OpenAI 兼容接口。",
    },
}

MINIMAX_PRESET_MODELS: List[Dict[str, str]] = [
    {"id": "MiniMax-M3.1-Flash", "label": "MiniMax-M3.1-Flash（推荐 · 快速响应）"},
    {"id": "MiniMax-M2.5", "label": "MiniMax-M2.5"},
    {"id": "MiniMax-Text-01", "label": "MiniMax-Text-01"},
]

OPENAI_COMPATIBLE_PRESETS: List[Dict[str, str]] = [
    {
        "id": "deepseek",
        "label": "DeepSeek 官方",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "vision_model": "",
    },
    {
        "id": "openai",
        "label": "OpenAI 官方",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "vision_model": "gpt-4o-mini",
    },
    {
        "id": "ollama",
        "label": "本机 Ollama（免 Key）",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "vision_model": "qwen2.5vl:7b",
    },
    {
        "id": "lmstudio",
        "label": "本机 LM Studio（免 Key）",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "vision_model": "",
    },
    {
        "id": "dashscope",
        "label": "阿里通义 DashScope",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "vision_model": "qwen-vl-max",
    },
]

SKYDIVE_OPENAI_KEY_TARGET = "EDCA_Desktop/Skydive/OpenAI_API_Key"
SKYDIVE_MINIMAX_KEY_TARGET = "EDCA_Desktop/Skydive/MiniMax_API_Key"
VOICE_MINIMAX_CHAT_FALLBACK_TARGET = "EDCA_Desktop/Voice/MiniMaxChatCN"


def validate_base_url(raw: str) -> Tuple[bool, str]:
    val = (raw or "").strip()
    if not val:
        return (True, "")
    if any(ch.isspace() for ch in val) or len(val) > 300:
        return (False, "API Base URL 不能包含空白字符且长度不超过 300。")
    if not (val.startswith("https://") or val.startswith("http://")):
        return (False, "API Base URL 必须以 http:// 或 https:// 开头。")
    return (True, val.rstrip("/"))


def sanitize_model_id(raw: str) -> str:
    val = (raw or "").strip()
    val = re.sub(r"[\r\n\t\x00-\x1f]+", "", val)
    return val[:128]


def _is_loopback_url(url: str) -> bool:
    low = (url or "").lower()
    return (
        low.startswith("http://127.0.0.1")
        or low.startswith("http://localhost")
        or low.startswith("http://[::1]")
    )


def _strip_reasoning(text: str) -> str:
    cleaned = re.sub(r"<think>.*?(?:</think>|$)", "", text or "", flags=re.S | re.I).strip()
    redacted, _ = redact_sensitive_text(cleaned)
    return redacted.strip()


def capture_to_png_bytes(cap: Dict[str, Any], *, max_dim: int = 1080) -> Optional[bytes]:
    """Convert in-memory BMP/PNG capture payload from Rust executor into compact PNG bytes."""
    if not isinstance(cap, dict):
        return None
    raw_b64 = str(
        cap.get("image_png_base64")
        or cap.get("png_base64")
        or cap.get("image_base64")
        or cap.get("image_bmp_base64")
        or ""
    ).strip()
    if not raw_b64:
        return None
    try:
        raw = base64.b64decode(raw_b64)
    except Exception:
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            im_rgb = im.convert("RGB")
            if max_dim > 0 and max(im_rgb.size) > max_dim:
                im_rgb.thumbnail((max_dim, max_dim))
            out = io.BytesIO()
            im_rgb.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception:
        return None


class SkydiveCodexAppServerBridge:
    """Warm, strictly isolated Codex app-server (--stdio) bridge for Skydive.

    Capabilities verified empirically on codex-cli 0.177.3:
    - Reuses local Codex CLI login (zero extra API keys / paid accounts)
    - Disables all inherited MCP servers, plugins, hooks, shell_tool, web_search
    - Real incremental streaming via `item/agentMessage/delta`
    - Strict structured JSON output via `turn/start` `outputSchema`
    - Authorized local image vision via `localImage` (ephemeral temp PNG deleted immediately)
    - Separate model & speed tier (`default` vs `fast` -> `priority`) verified from server response
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._reader: Optional[threading.Thread] = None
        self._workspace: Optional[tempfile.TemporaryDirectory[str]] = None
        self._next_id = 1
        self._pending: Dict[int, Tuple[threading.Event, Dict[str, Any]]] = {}
        self._initialized = False
        self._active_thread_id: str = ""
        self._active_turn_id: str = ""
        self._active_on_delta: Optional[Callable[[str], None]] = None
        self._active_deltas: List[str] = []
        self._active_completed_text: str = ""
        self._active_turn_done = threading.Event()
        self._active_turn_status: str = ""
        self._active_turn_error: str = ""
        self._last_verified_caps: Optional[Dict[str, Any]] = None

    def _resolve_codex_cmd(self) -> List[str]:
        try:
            from ..group_chat import _quick_resolve_agent_info, _resolve_codex_command

            info = _quick_resolve_agent_info("codex")
            if info.get("installed"):
                cmd = _resolve_codex_command(info)
                if cmd:
                    return list(cmd)
        except Exception:
            pass
        return []

    def _build_argv(self) -> List[str]:
        base = self._resolve_codex_cmd()
        if not base:
            return []
        cmd = list(base) + ["app-server", "--stdio"]
        for feat in ("apps", "plugins", "shell_tool", "hooks", "multi_agent"):
            cmd += ["--disable", feat]
        cmd += ["-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0"]
        # Explicitly disable inherited MCP servers from user's config.toml for read-only isolation
        cfg_path = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "config.toml"
        if cfg_path.is_file():
            try:
                try:
                    import tomllib as toml
                except ImportError:
                    from pip._vendor import tomli as toml  # type: ignore
                names = toml.loads(cfg_path.read_text(encoding="utf-8-sig")).get("mcp_servers", {})
                for name in names:
                    if re.fullmatch(r"[A-Za-z0-9_-]+", str(name)):
                        cmd += ["-c", f"mcp_servers.{name}.enabled=false"]
            except Exception:
                pass
        return cmd

    def _ensure_started(self) -> Tuple[bool, str]:
        with self._lock:
            if self._initialized and self._proc is not None and self._proc.poll() is None:
                return (True, "ok")
            self.close()
            argv = self._build_argv()
            if not argv:
                return (False, "本机未检测到 Codex CLI。")
            try:
                self._workspace = tempfile.TemporaryDirectory(prefix="edca-sky-codex-")
                self._proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    cwd=self._workspace.name,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception as exc:
                return (False, f"启动 Codex app-server 失败：{type(exc).__name__}")
            self._reader = threading.Thread(target=self._read_loop, daemon=True, name="edca-sky-codex-rx")
            self._reader.start()

        init_r = self._request(
            "initialize",
            {
                "clientInfo": {"name": "edca-skydive", "version": "0.2.0"},
                "capabilities": {"experimentalApi": False},
            },
            timeout=15.0,
        )
        if "error" in init_r:
            self.close()
            return (False, f"Codex 初始化失败：{init_r['error']}")
        self._send_raw({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        with self._lock:
            self._initialized = True
        return (True, "ok")

    def probe_capabilities(self, *, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            if self._last_verified_caps is not None and not force:
                return dict(self._last_verified_caps)
        ok, err = self._ensure_started()
        if not ok:
            return {
                "ok": False,
                "available": False,
                "supports_vision": False,
                "supports_streaming": False,
                "supports_structured_output": False,
                "supports_service_tier": False,
                "models": [],
                "error": err,
            }
        resp = self._request("model/list", {"limit": 50}, timeout=12.0)
        models_raw = ((resp.get("result") or {}).get("data") or []) if isinstance(resp, dict) else []
        models: List[Dict[str, Any]] = []
        any_image = False
        any_fast = False
        for m in models_raw:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            mods = list(m.get("inputModalities") or m.get("modalities") or [])
            tiers = [str(t.get("id") or "") for t in (m.get("serviceTiers") or m.get("supportedServiceTiers") or []) if isinstance(t, dict)]
            effs = [str(e.get("reasoningEffort") or "") for e in (m.get("supportedReasoningEfforts") or []) if isinstance(e, dict) and e.get("reasoningEffort")]
            has_img = "image" in mods
            has_fast = "priority" in tiers or "fast" in tiers
            any_image = any_image or has_img
            any_fast = any_fast or has_fast
            models.append({
                "id": str(m["id"]),
                "label": str(m.get("displayName") or m["id"]),
                "input_modalities": mods,
                "supports_vision": has_img,
                "service_tiers": tiers,
                "supports_fast_tier": has_fast,
                "efforts": effs,
            })
        caps = {
            "ok": True,
            "available": True,
            "transport": "codex_app_server_stdio",
            "supports_vision": any_image,
            "supports_streaming": True,
            "supports_structured_output": True,
            "supports_service_tier": any_fast,
            "models": models,
        }
        with self._lock:
            self._last_verified_caps = caps
        return dict(caps)

    def run_turn(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        model: str = "",
        effort: str = "",
        service_tier: str = "",
        image_png_bytes: Optional[bytes] = None,
        output_schema: Optional[Dict[str, Any]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        timeout_sec: float = 35.0,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        ok, err = self._ensure_started()
        if not ok:
            return {"ok": False, "error": err}

        # Explicitly map speed tier: NEVER assume choosing Terra enables Fast!
        req_tier = "priority" if str(service_tier or "").strip().lower() in ("fast", "priority") else "default"
        th_params: Dict[str, Any] = {
            "sandbox": "read-only",
            "approvalPolicy": "never",
            "ephemeral": True,
            "serviceTier": req_tier,
        }
        if model:
            th_params["model"] = model
        if system_prompt:
            th_params["developerInstructions"] = system_prompt

        th_r = self._request("thread/start", th_params, timeout=12.0)
        if "error" in th_r:
            return {"ok": False, "error": f"Codex 会话启动失败：{th_r['error']}"}
        th_res = th_r.get("result") or {}
        th_obj = th_res.get("thread") or {}
        tid = str(th_obj.get("id") or th_res.get("threadId") or "")
        if not tid:
            return {"ok": False, "error": "Codex 未返回有效 threadId"}
        verified_model = str(th_res.get("model") or th_obj.get("model") or model or "default")
        verified_tier = str(th_res.get("serviceTier") or th_obj.get("serviceTier") or "")

        tmp_img_dir: Optional[tempfile.TemporaryDirectory[str]] = None
        try:
            user_input: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
            used_vision = False
            if image_png_bytes:
                tmp_img_dir = tempfile.TemporaryDirectory(prefix="edca-sky-img-")
                img_path = Path(tmp_img_dir.name) / "region.png"
                img_path.write_bytes(image_png_bytes)
                user_input.append({"type": "localImage", "path": str(img_path)})
                used_vision = True

            with self._lock:
                self._active_thread_id = tid
                self._active_turn_id = ""
                self._active_on_delta = on_delta
                self._active_deltas = []
                self._active_completed_text = ""
                self._active_turn_status = ""
                self._active_turn_error = ""
                self._active_turn_done.clear()

            turn_params: Dict[str, Any] = {
                "threadId": tid,
                "input": user_input,
                "serviceTierForTurn": req_tier,
            }
            if model:
                turn_params["model"] = model
            eff = str(effort or "").strip().lower()
            turn_params["effort"] = eff if eff in ("low", "medium", "high", "xhigh", "max") else "low"
            if output_schema is not None:
                turn_params["outputSchema"] = output_schema

            turn_r = self._request("turn/start", turn_params, timeout=15.0)
            if "error" in turn_r:
                return {
                    "ok": False,
                    "model": verified_model,
                    "service_tier": verified_tier,
                    "used_vision": used_vision,
                    "error": f"Codex 调用失败：{turn_r['error']}",
                }
            turn_res = turn_r.get("result") or {}
            turn_obj = turn_res.get("turn") or {}
            with self._lock:
                if not self._active_turn_id:
                    self._active_turn_id = str(turn_obj.get("id") or turn_res.get("turnId") or "")

            finished = self._active_turn_done.wait(timeout=max(3.0, float(timeout_sec)))
            if not finished:
                self.interrupt()
                return {
                    "ok": False,
                    "model": verified_model,
                    "service_tier": verified_tier,
                    "used_vision": used_vision,
                    "error": f"Codex 响应超时（>{int(timeout_sec)}s）。",
                }

            with self._lock:
                final_text = self._active_completed_text or "".join(self._active_deltas)
                status = self._active_turn_status
                t_err = self._active_turn_error
                delta_count = len(self._active_deltas)
                self._active_on_delta = None

            clean = _strip_reasoning(final_text)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if status == "interrupted":
                return {
                    "ok": False,
                    "interrupted": True,
                    "model": verified_model,
                    "service_tier": verified_tier,
                    "used_vision": used_vision,
                    "streaming_deltas": delta_count,
                    "latency_ms": elapsed_ms,
                    "error": "aborted",
                }
            if t_err or (status == "failed" and not clean):
                return {
                    "ok": False,
                    "model": verified_model,
                    "service_tier": verified_tier,
                    "used_vision": used_vision,
                    "streaming_deltas": delta_count,
                    "latency_ms": elapsed_ms,
                    "error": _friendly_model_error("codex", t_err or "codex_turn_failed"),
                }
            if not clean:
                return {
                    "ok": False,
                    "model": verified_model,
                    "service_tier": verified_tier,
                    "used_vision": used_vision,
                    "latency_ms": elapsed_ms,
                    "error": "Codex 未返回文本结果。",
                }
            return {
                "ok": True,
                "model": verified_model,
                "service_tier": verified_tier,
                "used_vision": used_vision,
                "streaming_deltas": delta_count,
                "latency_ms": elapsed_ms,
                "text": clean,
            }
        finally:
            if tmp_img_dir is not None:
                try:
                    tmp_img_dir.cleanup()
                except Exception:
                    pass

    def interrupt(self) -> None:
        with self._lock:
            tid = self._active_thread_id
            turn_id = self._active_turn_id
            self._active_on_delta = None
            if tid and turn_id:
                rid = self._next_id
                self._next_id += 1
            else:
                rid = 0
        if rid:
            self._send_raw({
                "jsonrpc": "2.0",
                "id": rid,
                "method": "turn/interrupt",
                "params": {"threadId": tid, "turnId": turn_id},
            })
        self._active_turn_status = "interrupted"
        self._active_turn_done.set()

    def _send_raw(self, obj: Dict[str, Any]) -> bool:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return False
        try:
            data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            with self._lock:
                proc.stdin.write(data)
                proc.stdin.flush()
            return True
        except Exception:
            return False

    def _request(self, method: str, params: Dict[str, Any], timeout: float = 12.0) -> Dict[str, Any]:
        with self._lock:
            rid = self._next_id
            self._next_id += 1
            ev = threading.Event()
            holder: Dict[str, Any] = {}
            self._pending[rid] = (ev, holder)
        if not self._send_raw({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}):
            with self._lock:
                self._pending.pop(rid, None)
            return {"error": "pipe_closed"}
        if not ev.wait(timeout):
            with self._lock:
                self._pending.pop(rid, None)
            return {"error": "timeout"}
        return holder.get("msg") or {"error": "empty_response"}

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                if not raw.strip():
                    continue
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    rid = msg["id"]
                    if "result" in msg and isinstance(msg.get("result"), dict):
                        turn_obj = msg["result"].get("turn")
                        if isinstance(turn_obj, dict) and turn_obj.get("id"):
                            with self._lock:
                                self._active_turn_id = str(turn_obj["id"])
                    with self._lock:
                        pair = self._pending.pop(rid, None)
                    if pair is not None:
                        ev, holder = pair
                        holder["msg"] = msg
                        ev.set()
                    continue

                method = str(msg.get("method") or "")
                params = msg.get("params") or {}
                if method == "item/agentMessage/delta":
                    tid = str(params.get("threadId") or "")
                    delta = str(params.get("delta") or "")
                    cb = None
                    with self._lock:
                        if tid == self._active_thread_id and delta:
                            self._active_deltas.append(delta)
                            cb = self._active_on_delta
                    if cb is not None:
                        try:
                            cb(delta)
                        except Exception:
                            pass
                elif method == "item/completed":
                    tid = str(params.get("threadId") or "")
                    item = params.get("item") or {}
                    if item.get("type") in ("agentMessage", "agent_message", "message"):
                        txt = item.get("text")
                        if not isinstance(txt, str) and isinstance(item.get("content"), list):
                            txt = "".join(
                                str(p.get("text") or "")
                                for p in item["content"]
                                if isinstance(p, dict) and isinstance(p.get("text"), str)
                            )
                        if isinstance(txt, str) and txt:
                            with self._lock:
                                if tid == self._active_thread_id:
                                    self._active_completed_text = txt
                elif method == "turn/completed":
                    tid = str(params.get("threadId") or "")
                    turn = params.get("turn") or {}
                    with self._lock:
                        if tid == self._active_thread_id:
                            self._active_turn_status = str(turn.get("status") or "completed")
                            err_obj = turn.get("error")
                            if err_obj:
                                self._active_turn_error = str(err_obj)
                            self._active_turn_done.set()
        finally:
            proc.stdout.close()
            with self._lock:
                if self._proc is not proc and self._proc is not None:
                    return
                self._initialized = False
                for ev, holder in self._pending.values():
                    holder["msg"] = {"error": "disconnected"}
                    ev.set()
                self._pending.clear()
            self._active_turn_done.set()

    def close(self) -> None:
        with self._lock:
            self._initialized = False
            proc = self._proc
            self._proc = None
            ws = self._workspace
            self._workspace = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        if ws is not None:
            try:
                ws.cleanup()
            except Exception:
                pass


def _friendly_model_error(provider: str, raw_error: str) -> str:
    """Turn verbose CLI/HTTP errors into concise, actionable Chinese diagnostics."""
    safe = redact_sensitive_text((raw_error or "").strip())[0]
    low = safe.lower()
    if provider == "codex" and "model" in low and "not supported" in low:
        return "当前 Codex 账号不支持所选模型，请刷新模型列表并重新选择。"
    if provider == "antigravity" and ("not currently available in your location" in low or "eligibility check failed" in low):
        return "Antigravity CLI（agy）返回地区资格限制（当前账号/CLI网络出口不可用）；请检查 CLI 代理节点，或改用 Codex / DSH / 自定义 API。"
    if "token plan" in low or "2056" in low or "rate_limit_error" in low:
        return "MiniMax API 套餐额度已达上限（HTTP 429），请补充额度或改用其他模型。"
    if "http 401" in low or "unauthorized" in low or "invalid api key" in low:
        return "API Key 鉴权失败（HTTP 401），请检查密钥是否正确。"
    return safe[:220] if safe else "模型调用失败"


class SkydiveSecretStore:
    """Thin injectable wrapper over Windows Credential Manager for Skydive API keys."""

    def __init__(
        self,
        *,
        getter: Callable[[str], Optional[str]] = get_secret,
        setter: Callable[[str, str, str], Dict[str, Any]] = set_secret,
        deleter: Callable[[str], Dict[str, Any]] = delete_secret,
        status_fn: Callable[[str], Dict[str, Any]] = secret_status,
    ) -> None:
        self._get = getter
        self._set = setter
        self._delete = deleter
        self._status = status_fn

    def target_for(self, provider: str) -> Optional[str]:
        if provider == "openai_compatible":
            return SKYDIVE_OPENAI_KEY_TARGET
        if provider == "minimax":
            return SKYDIVE_MINIMAX_KEY_TARGET
        return None

    def get_key(self, provider: str) -> Tuple[Optional[str], str]:
        target = self.target_for(provider)
        if not target:
            return (None, "none")
        val = self._get(target)
        if val:
            return (val, "skydive_credman")
        if provider == "minimax":
            fb = self._get(VOICE_MINIMAX_CHAT_FALLBACK_TARGET)
            if fb:
                return (fb, "voice_minimax_shared")
        return (None, "none")

    def get_status(self, provider: str) -> Dict[str, Any]:
        target = self.target_for(provider)
        if not target:
            return {"configured": False, "hint": "", "source": "none"}
        st = dict(self._status(target) or {})
        if st.get("configured"):
            st["source"] = "skydive_credman"
            return st
        if provider == "minimax":
            fb = dict(self._status(VOICE_MINIMAX_CHAT_FALLBACK_TARGET) or {})
            if fb.get("configured"):
                fb["source"] = "voice_minimax_shared"
                return fb
        return {"configured": False, "hint": "", "source": "none"}

    def save_key(self, provider: str, api_key: str) -> Dict[str, Any]:
        target = self.target_for(provider)
        if not target:
            return {"ok": False, "error": "该提供方无需 API Key。"}
        val = (api_key or "").strip()
        if not val or any(c.isspace() for c in val):
            return {"ok": False, "error": "API Key 格式无效（不能为空或含空白字符）。"}
        return self._set(target, val, "edca_skydive")

    def clear_key(self, provider: str) -> Dict[str, Any]:
        target = self.target_for(provider)
        if not target:
            return {"ok": True}
        return self._delete(target)


@dataclass(frozen=True)
class SkydiveModelConfig:
    provider: str = "local_rules"
    model: str = ""
    effort: str = ""
    service_tier: str = ""  # "" | default | fast
    base_url: str = ""
    vision_model: str = ""

    @classmethod
    def from_raw(
        cls,
        *,
        provider: str = "local_rules",
        model: str = "",
        effort: str = "",
        service_tier: str = "",
        base_url: str = "",
        vision_model: str = "",
    ) -> "SkydiveModelConfig":
        prov = str(provider or "local_rules").strip().lower()
        if prov not in VALID_SKYDIVE_MODEL_PROVIDERS:
            prov = "local_rules"
        clean_model = sanitize_model_id(model)
        clean_effort = str(effort or "").strip().lower()
        if clean_effort not in VALID_SKYDIVE_EFFORTS:
            clean_effort = ""
        clean_tier = str(service_tier or "").strip().lower()
        if clean_tier == "priority":
            clean_tier = "fast"
        if clean_tier not in VALID_SKYDIVE_SERVICE_TIERS:
            clean_tier = ""
        ok_url, clean_url = validate_base_url(base_url)
        if not ok_url:
            clean_url = ""
        clean_vision = sanitize_model_id(vision_model)
        return cls(
            provider=prov,
            model=clean_model,
            effort=clean_effort,
            service_tier=clean_tier,
            base_url=clean_url,
            vision_model=clean_vision,
        )

    def effective_base_url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")
        return str(PROVIDER_META.get(self.provider, {}).get("default_base_url") or "")

    def effective_model(self) -> str:
        if self.model:
            return self.model
        return str(PROVIDER_META.get(self.provider, {}).get("default_model") or "")

    def effective_service_tier(self) -> str:
        if self.provider != "codex":
            return ""
        return "fast" if self.service_tier == "fast" else "default"

    def display_label(self) -> str:
        meta = PROVIDER_META.get(self.provider, PROVIDER_META["local_rules"])
        if self.provider == "local_rules":
            return "本地规则（离线）"
        eff = self.effective_model()
        tier_tag = " · Fast" if (self.provider == "codex" and self.service_tier == "fast") else ""
        if eff:
            short = eff.split("/")[-1]
            if self.effort and not short.lower().endswith(f"-{self.effort}"):
                return f"{meta['short_label']} · {short} ({self.effort}){tier_tag}"
            return f"{meta['short_label']} · {short}{tier_tag}"
        if self.effort:
            return f"{meta['short_label']}（默认 · {self.effort}）{tier_tag}"
        return f"{meta['short_label']}（默认模型）{tier_tag}"

    def to_public_dict(self, secret_store: Optional[SkydiveSecretStore] = None) -> Dict[str, Any]:
        meta = PROVIDER_META.get(self.provider, PROVIDER_META["local_rules"])
        key_st = secret_store.get_status(self.provider) if secret_store else {"configured": False, "hint": "", "source": "none"}
        return {
            "provider": self.provider,
            "provider_label": meta["label"],
            "short_label": meta["short_label"],
            "kind": meta["kind"],
            "model": self.model,
            "effort": self.effort,
            "service_tier": self.service_tier,
            "effective_service_tier": self.effective_service_tier(),
            "effective_model": self.effective_model(),
            "base_url": self.base_url,
            "effective_base_url": self.effective_base_url(),
            "vision_model": self.vision_model,
            "display_label": self.display_label(),
            "needs_api_key": bool(meta.get("needs_api_key", False)),
            "needs_base_url": bool(meta.get("needs_base_url", False)),
            "supports_vision": bool(meta.get("supports_vision", False)),
            "supports_streaming": bool(meta.get("supports_streaming", self.provider in ("openai_compatible", "minimax"))),
            "supports_service_tier": bool(meta.get("supports_service_tier", False)),
            "api_key_configured": bool(key_st.get("configured", False)),
            "api_key_hint": str(key_st.get("hint") or ""),
            "api_key_source": str(key_st.get("source") or "none"),
        }


class SkydiveModelClient:
    """Executes Skydive natural-language replies, connectivity checks, and optional vision lookups."""

    def __init__(
        self,
        config: Optional[SkydiveModelConfig] = None,
        *,
        secret_store: Optional[SkydiveSecretStore] = None,
        catalog_provider: Any = None,
        http_requester: Optional[Callable[[str, Dict[str, Any], Dict[str, str], float], Dict[str, Any]]] = None,
    ) -> None:
        self._config = config or SkydiveModelConfig()
        self._secrets = secret_store or SkydiveSecretStore()
        self._catalog_provider = catalog_provider
        self._http_requester = http_requester
        self._codex_bridge = SkydiveCodexAppServerBridge()
        self._last_verified_tier: str = ""
        self._last_verified_model: str = ""

    @property
    def config(self) -> SkydiveModelConfig:
        return self._config

    @property
    def secret_store(self) -> SkydiveSecretStore:
        return self._secrets

    def set_config(self, config: SkydiveModelConfig) -> None:
        self._config = config

    def close(self) -> None:
        self._codex_bridge.close()

    def interrupt_active_turn(self) -> None:
        self._codex_bridge.interrupt()

    def public_summary(self) -> Dict[str, Any]:
        out = self._config.to_public_dict(self._secrets)
        out["supports_vision"] = self.supports_vision()
        out["vision_note"] = self.vision_capability_note()
        if self._last_verified_model:
            out["verified_model"] = self._last_verified_model
        if self._last_verified_tier:
            out["verified_service_tier"] = self._last_verified_tier
        return out

    def supports_active_llm(self) -> bool:
        return self._config.provider != "local_rules"

    def supports_vision(self) -> bool:
        if self._config.provider == "openai_compatible":
            return bool(self._config.effective_base_url())
        if self._config.provider == "codex":
            return bool(self._codex_bridge._resolve_codex_cmd())
        return False

    def vision_capability_note(self) -> str:
        if self._config.provider == "codex":
            if self._codex_bridge._resolve_codex_cmd():
                return "可通过 Codex CLI 传入授权区域，实际视觉能力取决于当前模型。"
            return "本机未检测到 Codex CLI，无法传图，仅保留本地 UIA 控制。"
        if self._config.provider == "openai_compatible":
            if self._config.effective_base_url():
                return "OpenAI 兼容接口支持授权区域 PNG 传图（需目标模型具备视觉能力）。"
            return "未配置 Base URL，当前不支持视觉传图。"
        return f"当前提供方（{self._config.provider}）暂不支持视觉传图，已保留本地 UIA 操控。"

    def probe_codex_capabilities(self, *, force: bool = False) -> Dict[str, Any]:
        return self._codex_bridge.probe_capabilities(force=force)

    # ------------------------------------------------------------------
    # Provider & Model Catalog Discovery
    # ------------------------------------------------------------------

    def describe_catalog(
        self,
        *,
        refresh: bool = False,
        asr_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        agents_map: Dict[str, Dict[str, Any]] = {}
        if self._catalog_provider is not None and hasattr(self._catalog_provider, "probe_agents"):
            try:
                probed = self._catalog_provider.probe_agents(refresh=refresh) or {}
                for row in probed.get("agents") or []:
                    atype = str(row.get("agent_type") or "").strip().lower()
                    if atype:
                        agents_map[atype] = dict(row)
            except Exception:
                pass

        providers: List[Dict[str, Any]] = []
        for pid in VALID_SKYDIVE_MODEL_PROVIDERS:
            meta = dict(PROVIDER_META[pid])
            entry: Dict[str, Any] = {
                **meta,
                "available": True,
                "status_note": "",
                "default_model": str(meta.get("default_model") or ""),
                "models": [],
            }
            if pid in ("codex", "antigravity", "dsh"):
                ag = agents_map.get(pid) or {}
                entry["available"] = bool(ag.get("installed", False))
                entry["version"] = str(ag.get("version") or "")
                if not entry["available"]:
                    entry["status_note"] = "未在本机检测到该 CLI"
                elif self._catalog_provider is not None and hasattr(self._catalog_provider, "list_agent_models"):
                    try:
                        mres = self._catalog_provider.list_agent_models(pid, refresh=refresh) or {}
                        raw_models = mres.get("models") or []
                        entry["models"] = [
                            {
                                "id": str(m.get("id") or ""),
                                "label": str(m.get("label") or m.get("id") or ""),
                                "source": str(m.get("source") or ""),
                                "efforts": list(m.get("efforts") or []),
                            }
                            for m in raw_models
                            if str(m.get("id") or "").strip()
                        ]
                        entry["supports_reasoning_effort"] = bool(mres.get("supports_reasoning_effort", False))
                        entry["effort_options"] = list(mres.get("effort_options") or [])
                        if mres.get("default_model"):
                            entry["default_model"] = str(mres["default_model"])
                        elif entry["models"]:
                            entry["default_model"] = entry["models"][0]["id"]
                    except Exception:
                        entry["status_note"] = "读取本机模型列表失败，可直接手动填写模型 ID"
            elif pid == "minimax":
                entry["models"] = list(MINIMAX_PRESET_MODELS)
                kst = self._secrets.get_status("minimax")
                entry["api_key_configured"] = bool(kst.get("configured", False))
                entry["api_key_hint"] = str(kst.get("hint") or "")
                entry["api_key_source"] = str(kst.get("source") or "none")
            elif pid == "openai_compatible":
                kst = self._secrets.get_status("openai_compatible")
                entry["api_key_configured"] = bool(kst.get("configured", False))
                entry["api_key_hint"] = str(kst.get("hint") or "")
                entry["api_key_source"] = str(kst.get("source") or "none")
                entry["models"] = [
                    {"id": p["model"], "label": f"{p['model']}（{p['label']}）", "base_url": p["base_url"]}
                    for p in OPENAI_COMPATIBLE_PRESETS
                ]
            if pid == "codex" and (refresh or self._config.provider == "codex"):
                # The shared chat catalog can include stale or third-party model IDs.
                caps = self.probe_codex_capabilities(force=refresh)
                if caps.get("models"):
                    entry["models"] = caps["models"]
                    ids = [item["id"] for item in entry["models"]]
                    if entry["default_model"] not in ids:
                        entry["default_model"] = ids[0]
                    entry["available"] = True
                    entry["status_note"] = ""
            providers.append(entry)

        asr_summary = dict(asr_info or {})
        mdir = str(asr_summary.get("model_dir") or "")
        asr_summary["model_name"] = Path(mdir).name if mdir else "未检测到本机 ASR 模型"

        current = self.public_summary()
        current["asr"] = asr_summary
        return {
            "ok": True,
            "current": current,
            "providers": providers,
            "presets": list(OPENAI_COMPATIBLE_PRESETS),
        }

    # ------------------------------------------------------------------
    # Text Completion & Connectivity Test
    # ------------------------------------------------------------------

    def complete_prompt(
        self,
        prompt: str,
        *,
        system_prompt: str = "",
        timeout_sec: float = 25.0,
        override_cfg: Optional[SkydiveModelConfig] = None,
        override_api_key: Optional[str] = None,
        image_png_bytes: Optional[bytes] = None,
        output_schema: Optional[Dict[str, Any]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        max_tokens: int = 1200,
    ) -> Dict[str, Any]:
        cfg = override_cfg or self._config
        t0 = time.perf_counter()
        if cfg.provider == "local_rules":
            return {
                "ok": False,
                "provider": "local_rules",
                "model": "",
                "error": "local_rules_mode",
                "latency_ms": 0.0,
            }
        safe_prompt, _ = redact_sensitive_text((prompt or "").strip())
        if not safe_prompt:
            return {"ok": False, "provider": cfg.provider, "model": cfg.effective_model(), "error": "empty_prompt"}

        if cfg.provider in ("openai_compatible", "minimax"):
            res = self._call_openai_http(
                cfg,
                prompt=safe_prompt,
                system_prompt=system_prompt,
                timeout_sec=timeout_sec,
                override_api_key=override_api_key,
                image_png_bytes=image_png_bytes if cfg.provider == "openai_compatible" else None,
                on_delta=on_delta,
                max_tokens=max_tokens,
            )
        elif cfg.provider == "codex":
            res = self._codex_bridge.run_turn(
                safe_prompt,
                system_prompt=system_prompt,
                model=cfg.model,
                effort=cfg.effort,
                service_tier=cfg.service_tier,
                image_png_bytes=image_png_bytes,
                output_schema=output_schema,
                on_delta=on_delta,
                timeout_sec=timeout_sec,
            )
            if res.get("ok"):
                self._last_verified_model = str(res.get("model") or "")
                self._last_verified_tier = str(res.get("service_tier") or "")
            elif (not res.get("interrupted") and image_png_bytes is None and output_schema is None
                  and "当前 Codex 账号不支持" not in str(res.get("error") or "")):
                # Graceful fallback to single-shot CLI if app-server failed transiently
                res = self._call_local_cli(
                    cfg,
                    prompt=safe_prompt,
                    system_prompt=system_prompt,
                    timeout_sec=timeout_sec,
                )
        elif cfg.provider in ("antigravity", "dsh"):
            res = self._call_local_cli(
                cfg,
                prompt=safe_prompt,
                system_prompt=system_prompt,
                timeout_sec=timeout_sec,
            )
        else:
            res = {"ok": False, "error": f"unsupported_provider:{cfg.provider}"}

        res["provider"] = cfg.provider
        res.setdefault("model", cfg.effective_model())
        res["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return res

    def test_connection(
        self,
        *,
        override_cfg: Optional[SkydiveModelConfig] = None,
        override_api_key: Optional[str] = None,
        asr_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cfg = override_cfg or self._config
        t0 = time.perf_counter()
        if cfg.provider == "local_rules":
            asr_ok = bool((asr_info or {}).get("available", True))
            return {
                "ok": True,
                "provider": "local_rules",
                "model": "本地规则引擎 + Paraformer ASR",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "reply_preview": "纯离线规则引擎就绪" + ("（本地语音模型正常）" if asr_ok else "（未检测到本地语音模型，支持文字命令）"),
            }
        cli_timeout = 45.0 if cfg.provider in ("codex", "antigravity", "dsh") else 20.0
        res = self.complete_prompt(
            "这是一次连通性检查，请仅简短回复 OK。",
            system_prompt="你是 EDCA Skydive 屏幕助手，请用不超过 10 个字直接回复。",
            timeout_sec=cli_timeout,
            override_cfg=cfg,
            override_api_key=override_api_key,
        )
        if res.get("ok"):
            return {
                "ok": True,
                "provider": cfg.provider,
                "model": res.get("model") or cfg.effective_model(),
                "service_tier": res.get("service_tier") or cfg.effective_service_tier(),
                "supports_vision": self.supports_vision(),
                "streaming_deltas": res.get("streaming_deltas", 0),
                "latency_ms": res.get("latency_ms", 0.0),
                "reply_preview": str(res.get("text") or "OK")[:60],
            }
        return {
            "ok": False,
            "provider": cfg.provider,
            "model": res.get("model") or cfg.effective_model(),
            "latency_ms": res.get("latency_ms", 0.0),
            "error": str(res.get("error") or "model_test_failed"),
        }

    # ------------------------------------------------------------------
    # Optional On-Demand External Vision Locator (OpenAI-Compatible VLM)
    # ------------------------------------------------------------------

    def locate_vision_target(
        self,
        v_req: Dict[str, Any],
        *,
        timeout_sec: float = 20.0,
    ) -> List[Dict[str, Any]]:
        """Locate UI target candidates from a sanitized region capture via Codex app-server or OpenAI-compatible VLM."""
        cfg = self._config
        if not self.supports_vision():
            return []
        cap = v_req.get("capture") or {}
        png_bytes = capture_to_png_bytes(cap, max_dim=1080)
        target_hint = str(v_req.get("target_hint") or "").strip()
        role_hint = str(v_req.get("role_hint") or "").strip()
        if not png_bytes or not target_hint:
            return []

        if cfg.provider == "codex":
            schema = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "candidates": {
                        "type": "array",
                        "maxItems": 3,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "label": {"type": "string"},
                                "role": {"type": "string"},
                                "rect": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "properties": {
                                        "left": {"type": "integer"},
                                        "top": {"type": "integer"},
                                        "right": {"type": "integer"},
                                        "bottom": {"type": "integer"},
                                    },
                                    "required": ["left", "top", "right", "bottom"],
                                },
                            },
                            "required": ["label", "role", "rect"],
                        },
                    }
                },
                "required": ["candidates"],
            }
            rect_info = cap.get("rect") or {}
            res = self._codex_bridge.run_turn(
                f"Locate UI target '{target_hint}' (role hint: {role_hint or 'any'}) in this screenshot cropped at screen rect {rect_info}. Return absolute screen pixel rects.",
                system_prompt="Return ONLY JSON matching schema. Never output commands or scripts.",
                model=cfg.model,
                effort=cfg.effort or "low",
                service_tier=cfg.service_tier,
                image_png_bytes=png_bytes,
                output_schema=schema,
                timeout_sec=timeout_sec,
            )
            if not res.get("ok"):
                return []
            try:
                obj = json.loads(str(res.get("text") or "{}"))
                cands = obj.get("candidates")
                return cands if isinstance(cands, list) else []
            except Exception:
                return []

        base_url = cfg.effective_base_url()
        model_id = cfg.vision_model or cfg.effective_model()
        if not base_url or not model_id:
            return []
        api_key, _ = self._secrets.get_key(cfg.provider)
        if not api_key and not _is_loopback_url(base_url):
            return []
        img_b64 = base64.b64encode(png_bytes).decode("ascii")
        sys_prompt = (
            "Locate the requested UI control in the screenshot. Return ONLY a JSON array of up to 3 objects: "
            '[{"label": "...", "role": "button|edit|search|link", "rect": {"left": int, "top": int, "right": int, "bottom": int}}].'
        )
        user_content: List[Dict[str, Any]] = [
            {"type": "text", "text": f"Target: {target_hint} (role hint: {role_hint or 'any'})"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
        ]
        payload = {
            "model": model_id,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_content},
            ],
            "max_tokens": 300,
            "temperature": 0.0,
        }
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        data = self._post_json(f"{base_url}/chat/completions", payload, headers, timeout_sec)
        content = self._extract_openai_text(data)
        m = re.search(r"\[.*\]", content, flags=re.S)
        if not m:
            return []
        try:
            parsed = json.loads(m.group(0))
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []

    # ------------------------------------------------------------------
    # Internal Transport Helpers
    # ------------------------------------------------------------------

    def _post_json(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Dict[str, str],
        timeout_sec: float,
    ) -> Dict[str, Any]:
        if self._http_requester is not None:
            return self._http_requester(url, payload, headers, timeout_sec)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=raw, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    @staticmethod
    def _extract_openai_text(data: Dict[str, Any]) -> str:
        if not isinstance(data, dict):
            return ""
        if data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ValueError(msg or "api_error")
        base_resp = data.get("base_resp")
        if isinstance(base_resp, dict) and base_resp.get("status_code"):
            raise ValueError(str(base_resp.get("status_msg") or f"status_{base_resp.get('status_code')}"))
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return ""
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            parts = [str(p.get("text") or "") for p in content if isinstance(p, dict)]
            content = "".join(parts)
        return _strip_reasoning(str(content or ""))

    def _call_openai_http(
        self,
        cfg: SkydiveModelConfig,
        *,
        prompt: str,
        system_prompt: str,
        timeout_sec: float,
        override_api_key: Optional[str] = None,
        image_png_bytes: Optional[bytes] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        max_tokens: int = 1200,
    ) -> Dict[str, Any]:
        base_url = cfg.effective_base_url()
        model_id = (cfg.vision_model if (image_png_bytes and cfg.vision_model) else cfg.effective_model())
        if not base_url:
            return {"ok": False, "error": "请先配置 API Base URL。"}
        if not model_id:
            return {"ok": False, "error": "请先选择或填写模型名称。"}
        api_key = (override_api_key or "").strip()
        if not api_key:
            api_key, _ = self._secrets.get_key(cfg.provider)
            api_key = api_key or ""
        if not api_key and not _is_loopback_url(base_url):
            return {"ok": False, "error": "未配置 API Key（请填写并保存，密钥仅存入本机 Windows 凭据管理器）。"}

        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        messages: List[Dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if image_png_bytes:
            img_b64 = base64.b64encode(image_png_bytes).decode("ascii")
            messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                ],
            })
        else:
            messages.append({"role": "user", "content": prompt})

        use_stream = on_delta is not None and self._http_requester is None
        payload = {
            "model": model_id,
            "messages": messages,
            "max_tokens": max(256, min(4096, int(max_tokens))),
            "temperature": 0.3,
            "stream": use_stream,
        }
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        try:
            if use_stream:
                raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(endpoint, data=raw_body, method="POST", headers=headers)
                chunks: List[str] = []
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    for raw_line in resp:
                        line = raw_line.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            break
                        try:
                            ev = json.loads(data_str)
                        except ValueError:
                            continue
                        choices = ev.get("choices") or []
                        if choices and isinstance(choices[0], dict):
                            delta = (choices[0].get("delta") or {}).get("content")
                            if isinstance(delta, str) and delta:
                                chunks.append(delta)
                                if on_delta is not None:
                                    try:
                                        on_delta(delta)
                                    except Exception:
                                        pass
                text = _strip_reasoning("".join(chunks))
                if not text:
                    return {"ok": False, "model": model_id, "error": "模型流式返回内容为空。"}
                return {"ok": True, "model": model_id, "text": text, "streaming_deltas": len(chunks), "used_vision": bool(image_png_bytes)}

            data = self._post_json(endpoint, payload, headers, timeout_sec)
            text = self._extract_openai_text(data)
            if not text:
                return {"ok": False, "model": model_id, "error": "模型返回内容为空。"}
            return {"ok": True, "model": model_id, "text": text, "used_vision": bool(image_png_bytes)}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err_body = exc.read().decode("utf-8", "replace")[:200]
                detail = f"HTTP {exc.code}: {err_body}"
            except Exception:
                detail = f"HTTP {exc.code}"
            return {"ok": False, "model": model_id, "error": _friendly_model_error(cfg.provider, detail)}
        except Exception as exc:
            return {"ok": False, "model": model_id, "error": f"接口调用失败：{type(exc).__name__}: {exc}"}

    def _call_local_cli(
        self,
        cfg: SkydiveModelConfig,
        *,
        prompt: str,
        system_prompt: str,
        timeout_sec: float,
    ) -> Dict[str, Any]:
        from ..group_chat import (
            _create_dsh_headless_patch,
            _headless_env,
            _hidden_win_kwargs,
            _quick_resolve_agent_info,
            _resolve_dsh_command,
            build_group_agent_argv,
        )
        from ..voice.agent_runner import (
            _codex_turn,
            extract_session_and_text_from_jsonl,
            kill_process_tree,
        )

        agent_info = _quick_resolve_agent_info(cfg.provider)
        if not agent_info.get("installed"):
            return {"ok": False, "error": f"本机未检测到 {PROVIDER_META[cfg.provider]['short_label']} CLI。"}

        full_prompt = f"{system_prompt}\n\n用户请求：{prompt}" if system_prompt else prompt
        dsh_patch: Optional[str] = None
        dsh_extra_env: Optional[Dict[str, str]] = None
        proc: Optional[subprocess.Popen[bytes]] = None
        try:
            if cfg.provider == "dsh":
                _, dsh_extra_env = _resolve_dsh_command(agent_info)
                dsh_patch = _create_dsh_headless_patch(cfg.model)
            cli_model = cfg.model
            cli_effort: Optional[str] = None
            if cfg.provider == "codex":
                cli_effort = cfg.effort if cfg.effort else "low"
            elif cfg.provider == "antigravity":
                if cfg.effort and cli_model:
                    m_emb = re.match(r"^(.+)-(none|minimal|low|medium|high|xhigh|max)$", cli_model, re.I)
                    if m_emb:
                        cli_model = f"{m_emb.group(1)}-{cfg.effort}"
                        cli_effort = None
                    else:
                        cli_effort = cfg.effort
                elif cfg.effort:
                    cli_effort = cfg.effort
            argv, stdin_bytes, err = build_group_agent_argv(
                cfg.provider,
                agent_info,
                full_prompt,
                cwd=str(Path.home()),
                access_mode="read_only",
                session_id=None,
                model_override=cli_model,
                dsh_patch_path=dsh_patch,
                effort_override=cli_effort,
            )
            if not argv or err:
                return {"ok": False, "error": err or "cli_argv_build_failed"}

            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_headless_env(dsh_extra_env),
                **_hidden_win_kwargs(),
            )
            if cfg.provider == "codex":
                out_b, err_b, rc = _codex_turn(proc, stdin_bytes or b"", timeout_sec)
            else:
                out_b, err_b = proc.communicate(input=stdin_bytes or b"", timeout=timeout_sec)
                rc = int(proc.returncode or 0)

            stdout_str = (out_b or b"").decode("utf-8", "replace")
            stderr_str = (err_b or b"").decode("utf-8", "replace")
            _, text = extract_session_and_text_from_jsonl(cfg.provider, stdout_str)
            clean = _strip_reasoning(text)
            if rc != 0 and not clean:
                json_err = ""
                for line in stdout_str.splitlines():
                    if '"error"' in line:
                        try:
                            ev = json.loads(line)
                            res_obj = ev.get("result") if isinstance(ev, dict) else None
                            if isinstance(res_obj, dict) and res_obj.get("error"):
                                json_err = str(res_obj["error"])
                            elif isinstance(ev, dict) and isinstance(ev.get("error"), str):
                                json_err = ev["error"]
                        except Exception:
                            pass
                raw_err = (json_err or stderr_str.strip() or stdout_str.strip() or f"exit_code_{rc}")[:240]
                return {"ok": False, "model": cli_model or cfg.model, "error": _friendly_model_error(cfg.provider, raw_err)}
            if not clean:
                return {"ok": False, "model": cli_model or cfg.model, "error": "CLI 未返回文本结果。"}
            return {"ok": True, "model": cli_model or cfg.model or "default", "text": clean}
        except subprocess.TimeoutExpired:
            if proc is not None:
                kill_process_tree(proc.pid)
            return {"ok": False, "model": cfg.model, "error": f"{PROVIDER_META[cfg.provider]['short_label']} 响应超时（>{int(timeout_sec)}s）。"}
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                kill_process_tree(proc.pid)
            return {"ok": False, "model": cfg.model, "error": f"CLI 调用异常：{type(exc).__name__}"}
        finally:
            if dsh_patch:
                try:
                    os.remove(dsh_patch)
                except OSError:
                    pass
