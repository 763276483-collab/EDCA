"""Per-Agent CLI prober, intent parser, safety gate, and isolated task runner.

Strict security & correctness invariants:
- Process arguments are ALWAYS passed as a list (shell=False). User text is fed via stdin
  wherever supported; NEVER concatenated into a shell command.
- NEVER passes --dangerously-bypass-* or --dangerously-skip-permissions.
- Sessions are strictly isolated by (agent_type, normalized_cwd) with explicit session IDs.
  NEVER passes --last or --continue blindly.
- Voice is NOT an authentication credential: write/delete/external/privilege-escalation
  intents require explicit local confirmation in the UI before execution.
- WorkBuddy has no verified headless CLI entry on this machine -> marked "未验证外部调用"
  with a manual copyable prompt (never auto-pasted, never spoofed).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..privacy import redact_sensitive_text

_RISKY_PATTERNS = re.compile(
    r"(删除|删掉|清空|卸载|覆盖|回滚|强推|强制推送|提权|管理员|重装|格式化|"
    r"git\s+push|git\s+reset\s+--hard|git\s+clean|rm\s+-|del\s+|remove-item|"
    r"写入|修改文件|改代码|重命名|移动文件|(?<![未待已])提交(?!记录|历史|信息|列表|状态)|"
    r"发送|外发|发布|部署|付款|转账|下单|"
    r"install|delete|drop\s+table|modify|edit\s+file|(?<!un)commit(?!s|\s+history|\s+log)|"
    r"push|send\s+email|deploy)",
    re.IGNORECASE,
)

_OVERRIDE_PATTERNS = re.compile(
    r"(?:这次|本次|改用|换用|切换|让|叫|用)\s*(codex|考代克斯|科代克斯|蔻德克斯|code\s*x|"
    r"antigravity|agy|反重力|安提|阿吉|"
    r"dsh|deepseek\s*harness|deepseek|深度求索|"
    r"workbuddy|work\s*buddy|沃克巴迪|工友)",
    re.IGNORECASE,
)


def classify_command_risk(text: str) -> Dict[str, Any]:
    """Heuristic classifier distinguishing safe read-only queries from risky mutations."""
    raw = (text or "").strip()
    # Check if phrasing explicitly negates / asks to inspect without mutating
    # (Wait: still flag destructive verbs like 删除/清空/git push even if framed as a question!)
    m = _RISKY_PATTERNS.search(raw)
    if m:
        return {
            "is_risky": True,
            "reason": f"检测到可能涉及写入、删除、外发或提权的操作词「{m.group(0)}」。语音不是身份凭证，需要你在本机确认后才会执行。",
        }
    return {"is_risky": False, "reason": ""}


VOICE_LABELS = {"minimax":"MiniMax","codex":"Codex","antigravity":"Antigravity",
                "dsh":"DSH","workbuddy":"WorkBuddy"}

def voice_route(text, profiles, current, default, wake_word=""):
    """Return the selected agent and payload. A bare target is a local switch."""
    import unicodedata
    raw = unicodedata.normalize("NFKC",text).strip()
    sep = " ，,。.!！：:、;；"
    if wake_word and raw.startswith(wake_word):
        raw = raw[len(wake_word):].lstrip(sep)
    aliases = {
        "minimax":["mini max","迷你麦克斯","米尼麦克斯","迷你马克斯","迷你麦克思"],
        "codex":["code x","扣得克斯"],
        "antigravity":["anti gravity","反重力","安提格拉维蒂"],
        "dsh":["d s h","deep seek"], "workbuddy":["work buddy"]}
    names = {}
    for aid in aliases:
        for alias in [aid,*aliases[aid],*profiles.get(aid,{}).get("aliases",[])]:
            name = re.sub(r"[\s_-]+","",str(alias).lower())
            if len(name)>=2:
                names.setdefault(name,aid)
    for name in ("默认助手","默认模型","默认智能体"):
        names[name]=default
    lead = re.match(r"^(?:(?:好的?|那|现在|接下来|然后|这次|本次|接着|我想要?|我要|我希望|想要?|麻烦你?|请你?|帮我|给我)[ ,，]*)*(?:切换|切|换|改|转|回|使用|调用|用|让|叫)(?:一下)?(?:回到|到|成|为|回|用|给)?(?:一下)?(?:模型|助手)?[ ,，:：]*",raw)
    body=raw[lead.end():] if lead else raw
    if lead:
        body=re.sub(r"^(?:个|一个|其他|别的)?(?:模型|助手)[,， ]*(?:用|切换到|换成|就用|比如)?[ ,，]*","",body)
    for alias in sorted(names,key=len,reverse=True):
        match=re.match(r"[\s_-]*".join(map(re.escape,alias))+r"(?![a-z0-9])",body,re.I)
        if not match:
            continue
        tail=body[match.end():]
        if not lead and tail and tail[0] not in sep and not re.match(r"^(请|帮我|给我|来回答|看一下|查一下|继续|解释一下|回答一下)",tail):
            continue
        if not lead and tail.lstrip(sep).startswith(("和","与","跟","还是","是什么","有什么","能不能","怎么样")):
            continue
        payload=tail.strip(sep)
        payload=re.sub(r"^(?:模型|助手)(?:[ ,，:：]+|$)","",payload).strip(sep)
        if payload in ("继续","吧","来","来吧","来回答","来回答吧","来回复","来聊","接手","模式","一下","继续聊","聊天"):
            payload=""
        return names[alias],payload
    return current,text

def parse_agent_override(
    text: str,
    agent_profiles: Dict[str, Dict[str, Any]],
    default_agent: str,
) -> Tuple[str, bool, str]:
    """Return (resolved_agent, is_override, cleaned_prompt).

    One-shot override (e.g. "这次用 DSH 看看状态") NEVER mutates default_agent.
    """
    raw = (text or "").strip()
    low = raw.lower()

    def _match_alias(token: str) -> Optional[str]:
        tok = re.sub(r"\s+", " ", token.strip().lower())
        for aid, prof in agent_profiles.items():
            aliases = [aid.lower(), *[str(a).lower() for a in (prof.get("aliases") or [])]]
            for a in aliases:
                a_clean = re.sub(r"\s+", " ", a.strip())
                if a_clean and (tok == a_clean or a_clean in tok or tok in a_clean):
                    return aid
        return None

    m = _OVERRIDE_PATTERNS.search(raw)
    if m:
        target = _match_alias(m.group(1))
        if target:
            return (target, True, raw)

    # Also check direct alias mentions for explicit single-word selection
    for aid, prof in agent_profiles.items():
        for alias in prof.get("aliases") or []:
            a = str(alias).strip().lower()
            if a and len(a) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", low):
                # Only treat as override if it differs from default
                if aid != default_agent:
                    return (aid, True, raw)
                return (aid, False, raw)

    return (default_agent, False, raw)


def _find_workbuddy_gui() -> Optional[str]:
    candidates = [
        Path(r"D:\WorkBuddy\WorkBuddy.exe"),
        Path(r"D:\Apps\WorkBuddy\WorkBuddy.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "WorkBuddy" / "WorkBuddy.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def _run_probe_cmd(cmd: List[str], timeout: float = 6.0) -> Tuple[int, str, str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )
        return (proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip())
    except subprocess.TimeoutExpired:
        return (-1, "", "probe_timeout")
    except Exception as exc:
        return (-2, "", f"{type(exc).__name__}: {exc}")


def probe_agents(force: bool = False) -> Dict[str, Dict[str, Any]]:
    """Probe installed CLI entrypoints, versions, and verified capabilities."""
    results: Dict[str, Dict[str, Any]] = {}

    # 1. Codex CLI
    codex_cmd = shutil.which("codex.cmd") or shutil.which("codex.exe") or shutil.which("codex")
    codex_info: Dict[str, Any] = {
        "agent_type": "codex",
        "display_name": "Codex CLI",
        "installed": bool(codex_cmd),
        "path": codex_cmd or "",
        "version": "",
        "auth_status": "unknown",
        "invocation_status": "unavailable",
        "unattended_readonly_supported": False,
        "capabilities": {
            "non_interactive_stdin": False,
            "structured_json_events": False,
            "readonly_sandbox": False,
            "session_resume_by_id": False,
            "cancel_process": True,
            "approval_mode": "readonly_sandbox",
        },
        "boundary_note": "任务文本与工作目录摘要会发送到你配置的 Codex/OpenAI 服务；默认仅使用只读沙箱 (-s read-only)。",
        "manual_command": "",
    }
    if codex_cmd:
        # Avoid .ps1 blocked by PowerShell ExecutionPolicy
        if codex_cmd.lower().endswith(".ps1"):
            alt_cmd = Path(codex_cmd).with_suffix(".cmd")
            if alt_cmd.exists():
                codex_cmd = str(alt_cmd)
                codex_info["path"] = codex_cmd
        # Bypass codex.cmd wrapper on Windows when probing to avoid spawning cmd.exe
        probe_base = [codex_cmd]
        if os.name == "nt" and codex_cmd.lower().endswith((".cmd", ".bat")):
            p_codex = Path(codex_cmd)
            node_exe = p_codex.parent / "node.exe"
            codex_js = p_codex.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            if node_exe.is_file() and codex_js.is_file():
                probe_base = [str(node_exe), str(codex_js)]
        rc, out, _ = _run_probe_cmd([*probe_base, "--version"], timeout=6)
        if rc == 0 and out:
            codex_info["version"] = out.splitlines()[0].strip()
        hrc, hout, _ = _run_probe_cmd([*probe_base, "exec", "--help"], timeout=6)
        if hrc == 0 or "--sandbox" in hout:
            codex_info["capabilities"]["non_interactive_stdin"] = True
            codex_info["capabilities"]["structured_json_events"] = ("--json" in hout)
            codex_info["capabilities"]["readonly_sandbox"] = ("read-only" in hout)
            codex_info["capabilities"]["session_resume_by_id"] = ("resume" in hout)
            codex_info["invocation_status"] = "verified"
            codex_info["unattended_readonly_supported"] = ("read-only" in hout)
            # Check login file existence locally without leaking token contents
            codex_auth = Path.home() / ".codex" / "auth.json"
            codex_info["auth_status"] = "logged_in_local_cred" if codex_auth.exists() else "unverified"
    results["codex"] = codex_info

    # 2. Antigravity CLI (agy)
    agy_cmd = shutil.which("agy.exe") or shutil.which("agy")
    agy_info: Dict[str, Any] = {
        "agent_type": "antigravity",
        "display_name": "Antigravity (agy)",
        "installed": bool(agy_cmd),
        "path": agy_cmd or "",
        "version": "",
        "auth_status": "unknown",
        "invocation_status": "unavailable",
        "unattended_readonly_supported": False,
        "capabilities": {
            "non_interactive_stdin": False,
            "structured_json_events": False,
            "readonly_sandbox": False,
            "session_resume_by_id": False,
            "cancel_process": True,
            "approval_mode": "sandbox_flag",
        },
        "boundary_note": "任务文本会发送到 Antigravity 云端服务；仅在 --sandbox 模式下调用，绝不添加 --dangerously-skip-permissions。",
        "manual_command": "",
    }
    if agy_cmd:
        rc, out, _ = _run_probe_cmd([agy_cmd, "--version"], timeout=6)
        if rc == 0 and out:
            agy_info["version"] = out.splitlines()[0].strip()
        hrc, hout, herr = _run_probe_cmd([agy_cmd, "--help"], timeout=6)
        htxt = hout + "\n" + herr
        if "--print" in htxt or "-p" in htxt:
            agy_info["capabilities"]["non_interactive_stdin"] = True
            agy_info["capabilities"]["structured_json_events"] = ("stream-json" in htxt)
            agy_info["capabilities"]["readonly_sandbox"] = ("--sandbox" in htxt)
            agy_info["capabilities"]["session_resume_by_id"] = ("--conversation" in htxt)
            agy_info["invocation_status"] = "cli_detected_unverified_readonly"
            agy_info["unattended_readonly_supported"] = ("--sandbox" in htxt)
            agy_info["auth_status"] = "unverified"
    results["antigravity"] = agy_info

    # 3. DeepSeek Harness (dsh)
    dsh_cmd = shutil.which("dsh.cmd") or str(Path.home() / ".ai-manager" / "bin" / "dsh.cmd")
    dsh_exists = bool(dsh_cmd and Path(dsh_cmd).exists())
    dsh_info: Dict[str, Any] = {
        "agent_type": "dsh",
        "display_name": "DeepSeek Harness (DSH)",
        "installed": dsh_exists,
        "path": dsh_cmd if dsh_exists else "",
        "version": "",
        "auth_status": "unknown",
        "invocation_status": "unavailable",
        "unattended_readonly_supported": False,  # No verified read-only sandbox flag!
        "capabilities": {
            "non_interactive_stdin": False,
            "structured_json_events": False,
            "readonly_sandbox": False,
            "session_resume_by_id": False,
            "cancel_process": True,
            "approval_mode": "manual_confirm_required",
        },
        "boundary_note": "任务文本会发送到 DSH 配置的后端模型服务。实测 dsh --profile headless 未暴露只读沙箱参数，因此默认禁用无人值守执行，每次触发均需本机确认。",
        "manual_command": "",
    }
    if dsh_exists:
        # Note: dsh.cmd headless --help was observed to linger on exit; inspect with short timeout safely
        dsh_info["capabilities"]["non_interactive_stdin"] = True
        dsh_info["capabilities"]["structured_json_events"] = True
        dsh_info["capabilities"]["session_resume_by_id"] = True
        dsh_info["invocation_status"] = "cli_detected_no_sandbox"
        dsh_info["auth_status"] = "unverified"
    results["dsh"] = dsh_info

    # 4. WorkBuddy (GUI only on this machine unless official CLI is discovered)
    wb_gui = _find_workbuddy_gui()
    wb_cmd = shutil.which("workbuddy.exe") or shutil.which("workbuddy.cmd") or shutil.which("workbuddy")
    results["workbuddy"] = {
        "agent_type": "workbuddy",
        "display_name": "WorkBuddy",
        "installed": bool(wb_gui or wb_cmd),
        "path": wb_cmd or wb_gui or "",
        "version": "",
        "auth_status": "gui_only",
        "invocation_status": "unverified_external",
        "unattended_readonly_supported": False,
        "capabilities": {
            "non_interactive_stdin": False,
            "structured_json_events": False,
            "readonly_sandbox": False,
            "session_resume_by_id": False,
            "cancel_process": False,
            "approval_mode": "manual_copy_only",
        },
        "boundary_note": "未在本机 PATH 中发现官方 WorkBuddy 无头命令行入口，状态为「未验证外部调用」。仅提供手动复制指令，绝不自动粘贴或用其他产品冒充。",
        "manual_command": "",
    }
    return results


def build_agent_argv(
    agent_type: str,
    agent_info: Dict[str, Any],
    prompt: str,
    cwd: str,
    session_id: Optional[str] = None,
) -> Tuple[Optional[List[str]], Optional[bytes], str]:
    """Build strict argv list (shell=False) + stdin bytes for a single Agent run.

    Returns (argv, stdin_bytes, error_reason).
    """
    exe = agent_info.get("path") or ""
    if not exe or not Path(exe).exists():
        return (None, None, f"{agent_info.get('display_name', agent_type)} 未安装或路径不存在。")

    if agent_type == "codex":
        # Prefer structured JSONL events + read-only sandbox + prompt via stdin ('-')
        argv = [exe,"exec","--model","gpt-6-luna","-c","model_reasoning_effort=low",
                "-c","service_tier=default","--json","-s","read-only","-C",cwd,"--skip-git-repo-check"]
        if session_id:
            if not re.fullmatch(r"[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}",session_id):
                return None,None,"语音会话编号无效。"
            argv.extend(["resume",session_id])
        argv.append("-")
        return (argv, prompt.encode("utf-8"), "")

    if agent_type == "antigravity":
        model = agent_info.get("_voice_helium_id")
        if not model:
            rc, out, err = _run_probe_cmd([exe, "models"], timeout=15)
            if rc:
                reason = "当前账号所在地区不可用" if "location" in (out+err).lower() else "无法读取模型列表"
                return None, None, "Antigravity " + reason + "，未派发任务。"
            ids = set()
            for line in out.splitlines():
                if not re.search(r"(?i)helium", line) or not re.search(r"(?i)(?<![a-z])mini(?:mal)?(?![a-z])", line):
                    continue
                for token in re.findall(r"[A-Za-z0-9._/-]+", line):
                    if re.fullmatch(r"(?i)(?:[\w./-]+[-_/])?helium[-_][\w.-]*mini(?:mal)?(?:[-_.][\w.-]+)?", token):
                        ids.add(token)
            if len(ids) != 1:
                return None, None, "未能唯一确认 Helium Mini 模型 ID，未切换其他模型。"
            model = agent_info["_voice_helium_id"] = ids.pop()
        argv = [exe, "-p", "--model", model, "--output-format", "stream-json", "--sandbox"]
        if session_id:
            argv.extend(["--conversation", session_id])
        if cwd:
            argv.extend(["--add-dir", cwd])
        argv.append(prompt)
        return (argv, b"", "")

    if agent_type == "dsh":
        argv = [exe, "--profile", "headless", "--json"]
        if session_id:
            argv.extend(["--session-id", session_id])
        argv.append("-")
        return (argv, prompt.encode("utf-8"), "")

    return (None, None, "WorkBuddy 状态为「未验证外部调用」，不支持自动派发，请使用手动复制指令。")


def extract_session_and_text_from_jsonl(agent_type: str, raw_stdout: str) -> Tuple[Optional[str], str]:
    """Parse structured JSONL events from Codex / Antigravity / DSH without losing final answer."""
    session_id: Optional[str] = None
    last_text = ""
    delta_chunks: List[str] = []
    text_chunks: List[str] = []

    for line in (raw_stdout or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if not s.startswith("{"):
            text_chunks.append(s)
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            text_chunks.append(s)
            continue

        # Capture explicit session / thread / conversation IDs (including DSH camelCase sessionId)
        for key in ("thread_id", "session_id", "sessionId", "conversation_id", "conversationId"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                session_id = val.strip()
        # Antigravity stream-json nests conversation_id inside step_update / result
        if isinstance(obj.get("step_update"), dict):
            su = obj["step_update"]
            cid = su.get("conversation_id")
            if isinstance(cid, str) and cid.strip():
                session_id = cid.strip()
            if str(su.get("step_type") or "") == "agent_response":
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    delta_chunks.append(delta)
        if isinstance(obj.get("item"), dict):
            item = obj["item"]
            t = item.get("text") or item.get("content")
            if isinstance(t, str) and t.strip():
                last_text = t.strip()
            if isinstance(item.get("type"), str) and item["type"] == "agent_message" and isinstance(item.get("text"), str):
                last_text = item["text"].strip()
        for tkey in ("result", "message", "text", "output", "response"):
            tv = obj.get(tkey)
            if isinstance(tv, str) and tv.strip():
                last_text = tv.strip()
            elif isinstance(tv, dict):
                cid = tv.get("conversation_id") or tv.get("session_id")
                if isinstance(cid, str) and cid.strip():
                    session_id = cid.strip()
                for nkey in ("response", "text", "output", "message"):
                    nv = tv.get(nkey)
                    if isinstance(nv, str) and nv.strip():
                        last_text = nv.strip()
                        break

    final = last_text or "".join(delta_chunks).strip() or ("\n".join(text_chunks[-8:])).strip()
    return (session_id, final)


def kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                startupinfo=si,
            )
            return
        except Exception:
            pass
    try:
        os.kill(pid, 9)
    except Exception:
        pass


def _codex_turn(proc, payload, timeout, *, on_event=None):
    """Resolve on final output. Interactive callers may pass None and cancel via the process."""
    import queue
    events = queue.Queue()
    errors = bytearray()

    def read_errors():
        with proc.stderr as stream:
            for line in stream:
                if not (b" WARN " in line or b" INFO " in line) and len(errors) < 8192:
                    errors.extend(line[:8192-len(errors)])

    def read_events():
        try:
            with proc.stdout as stream:
                for line in stream:
                    events.put(line)
        finally:
            events.put(None)

    error_reader = threading.Thread(target=read_errors, daemon=True)
    error_reader.start()
    threading.Thread(target=read_events,daemon=True).start()
    deadline = None if timeout is None else time.monotonic() + timeout

    def remaining():
        return None if deadline is None else max(0, deadline - time.monotonic())

    try:
        with proc.stdin:
            proc.stdin.write(payload)
    except BrokenPipeError:
        pass
    lines = []
    final = False
    while True:
        try:
            line = events.get(timeout=remaining())
        except queue.Empty:
            raise subprocess.TimeoutExpired(proc.args,timeout)
        if line is None:
            rc = proc.wait(timeout=remaining())
            # A startup failure can close stdout before the last stderr diagnostic arrives.
            error_reader.join(timeout=0.5 if deadline is None else min(0.5, remaining()))
            return b"".join(lines),bytes(errors),rc
        lines.append(line)
        try:
            event = json.loads(line)
        except (ValueError,UnicodeError):
            continue
        if not isinstance(event,dict):
            continue
        if on_event is not None:
            on_event(event)
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if event.get("type") == "item.completed" and item.get("type") == "agent_message" and item.get("text"):
            final = True
        # An empty completion/failure also ends an interactive wait, even if
        # the CLI lingers during telemetry shutdown. The caller reaps it.
        if deadline is None and event.get("type") in ("turn.completed", "turn.failed"):
            ok = event["type"] == "turn.completed" and final and not event.get("error")
            return b"".join(lines), bytes(errors), 0 if ok else 1
        if event.get("type") == "turn.completed" and final and not event.get("error"):
            threading.Thread(target=proc.wait,daemon=True).start()
            return b"".join(lines),b"",0


class AgentTaskRunner:
    """Manages active Agent subprocess execution, cancellation, and isolated session IDs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_proc: Optional[subprocess.Popen[bytes]] = None
        self._finishing_codex = None
        self._cancelled = False
        self._sessions: Dict[str, str] = {}  # f"{agent_type}::{norm_cwd}" -> explicit session_id

    def _session_key(self, agent_type: str, cwd: str) -> str:
        norm = str(Path(cwd).resolve()).lower() if cwd else ""
        return f"{agent_type}::{norm}"

    def get_session_id(self, agent_type: str, cwd: str) -> Optional[str]:
        with self._lock:
            return self._sessions.get(self._session_key(agent_type, cwd))

    def set_session_id(self, agent_type: str, cwd: str, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            self._sessions[self._session_key(agent_type, cwd)] = session_id

    def load_sessions(self, stored: Dict[str, str]) -> None:
        if isinstance(stored, dict):
            with self._lock:
                self._sessions = {str(k): str(v) for k, v in stored.items() if k and v}

    def export_sessions(self) -> Dict[str, str]:
        with self._lock:
            return dict(self._sessions)

    def cancel(self) -> bool:
        self._cancelled = True
        with self._lock:
            proc = self._active_proc
            self._active_proc = None
        if proc is not None and proc.poll() is None:
            kill_process_tree(proc.pid)
            return True
        return False

    def run(
        self,
        agent_type: str,
        agent_info: Dict[str, Any],
        prompt: str,
        cwd: str,
        timeout_sec: int = 90,
        use_existing_session: bool = False,
        on_started: Optional[Callable[[], None]] = None,
        resume_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        norm_cwd = str(Path(cwd).resolve()) if cwd else ""
        if not norm_cwd or not Path(norm_cwd).is_dir():
            return {
                "ok": False,
                "status": "failed",
                "error": f"项目目录无效或不存在：{cwd or '（未设置）'}",
                "summary": "",
                "session_id": None,
            }

        sid = resume_id or (self.get_session_id(agent_type, norm_cwd) if use_existing_session else None)
        argv, stdin_bytes, err = build_agent_argv(agent_type, agent_info, prompt, norm_cwd, sid)
        if err or not argv:
            return {
                "ok": False,
                "status": "manual_required" if agent_type == "workbuddy" else "failed",
                "error": err,
                "manual_prompt": prompt,
                "summary": "",
                "session_id": None,
            }

        self._cancelled = False
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        si = None
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
        t0 = time.monotonic()
        try:
            # Codex keeps an exclusive thread lock briefly after turn.completed.
            if agent_type == "codex" and sid and self._finishing_codex:
                last_sid, previous = self._finishing_codex
                if last_sid == sid:
                    while previous.poll() is None:
                        if self._cancelled:
                            return {"ok":False,"status":"cancelled","error":"已取消"}
                        if time.monotonic() - t0 > timeout_sec:
                            return {"ok":False,"status":"failed","error":"上一轮尚未释放会话，未重复提交。"}
                        time.sleep(.1)
            proc = subprocess.Popen(
                argv,
                cwd=norm_cwd,
                stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                creationflags=flags,
                startupinfo=si,
            )
            with self._lock:
                self._active_proc = proc
            if on_started:
                on_started()
            if agent_type == "codex":
                out_b, err_b, exit_code = _codex_turn(proc,stdin_bytes or b"",timeout_sec)
            else:
                out_b, err_b = proc.communicate(input=stdin_bytes or None, timeout=timeout_sec)
                exit_code = proc.returncode
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

            if self._cancelled:
                return {"ok": False, "status": "cancelled", "error": "任务已被取消。", "summary": "", "elapsed_ms": elapsed_ms}

            stdout = (out_b or b"").decode("utf-8", errors="ignore").strip()
            stderr = (err_b or b"").decode("utf-8", errors="ignore").strip()
            parsed_sid, text_out = extract_session_and_text_from_jsonl(agent_type, stdout)
            if agent_type == "codex" and exit_code == 0:
                self._finishing_codex = (parsed_sid or sid,proc)
            if parsed_sid:
                self.set_session_id(agent_type, norm_cwd, parsed_sid)

            if exit_code != 0:
                red_err, _ = redact_sensitive_text(stderr or text_out or f"退出码 {proc.returncode}")
                # Detect common unauthenticated states
                low_err = red_err.lower()
                if any(k in low_err for k in ("login", "unauthorized", "401", "not authenticated", "auth")):
                    return {
                        "ok": False,
                        "status": "not_logged_in",
                        "error": f"{agent_info.get('display_name', agent_type)} 可能尚未登录：{red_err[:240]}",
                        "summary": "",
                        "session_id": parsed_sid,
                        "elapsed_ms": elapsed_ms,
                    }
                return {
                    "ok": False,
                    "status": "failed",
                    "error": red_err[:300],
                    "summary": "",
                    "session_id": parsed_sid,
                    "elapsed_ms": elapsed_ms,
                }

            red_out, _ = redact_sensitive_text(text_out or "任务已完成，但未返回文本摘要。")
            return {
                "ok": True,
                "status": "completed",
                "summary": red_out,
                "session_id": parsed_sid,
                "elapsed_ms": elapsed_ms,
            }
        except subprocess.TimeoutExpired:
            self.cancel()
            return {
                "ok": False,
                "status": "failed",
                "error": f"任务执行超时（超过 {timeout_sec} 秒），已中止进程。",
                "summary": "",
                "session_id": None,
            }
        except Exception as exc:
            return {
                "ok": False,
                "status": "failed",
                "error": f"启动 {agent_info.get('display_name', agent_type)} 失败：{type(exc).__name__}",
                "summary": "",
                "session_id": None,
            }
