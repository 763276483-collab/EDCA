"""Direct study turns. No group membership, group persistence or shared CLI sessions."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .group_chat import (
    GroupChatService, SUPPORTED_GROUP_AGENTS, _codex_turn, _create_dsh_headless_patch,
    _headless_env, _hidden_win_kwargs, _resolve_dsh_command, build_group_agent_argv,
    extract_session_and_text_from_jsonl, kill_process_tree,
)
from .privacy import redact_sensitive_text
from .study_dictation import StudyDictation, mic_focus


def _study_answer(raw):
    """Only a public, completed message is a study answer, even after reconnection."""
    answer = ""
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind in ("error", "turn.failed", "turn.started") or event.get("error"):
            answer = ""
        elif kind == "item.completed":
            item = event.get("item")
            if (isinstance(item, dict) and item.get("type") == "agent_message"
                    and isinstance(item.get("text"), str)):
                answer = item["text"].strip()
    return answer


@dataclass
class Turn:
    state: str = "running"
    text: str = ""
    error: str = ""
    ended: float = 0
    proc: object = None
    interactive: bool = True
    started: float = field(default_factory=time.monotonic)
    last_event: float = 0
    phase: str = "starting"
    preview: str = ""

    def response(self):
        result = {"state": self.state, "text": self.text, "error": self.error}
        if self.interactive and self.state == "running":
            now = time.monotonic()
            result["progress"] = {
                "phase": self.phase,
                "elapsedSeconds": max(0, int(now - self.started)),
                "idleSeconds": max(0, int(now - (self.last_event or self.started))),
            }
            if self.preview:
                result["progress"]["preview"] = self.preview
        return result


def _cleanup(cwd, proc):
    # Codex can hold its cwd open while flushing telemetry after turn.completed.
    if proc is not None:
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc.pid)
    for delay in (0, .25, 1, 3):
        time.sleep(delay)
        try:
            shutil.rmtree(cwd)
            return
        except OSError:
            pass


class StudyChat:
    """Short-lived result cache lets the UI reconnect after navigation."""

    def __init__(self, agents):
        self.agents = agents
        self.lock = threading.RLock()
        self.turns = {}
        self.dictation = StudyDictation()

    def handle(self, method, path, body, query, peer=None):
        if path in ("/api/study/transcribe", "/api/study/dictation"):
            if peer is not None or query:
                return 403, {"error": "语音输入仅限本机学习工作台。"}
            if method != "POST":
                return 405, {"error": "请求方式不支持。"}
            return mic_focus.handle(body) if path == "/api/study/dictation" else self.dictation.transcribe(body)
        if path == "/api/study/agents" and method == "GET":
            return 200, {"agents": [
                {"agent_type": key, "display_name": meta["display_name"]}
                for key, meta in SUPPORTED_GROUP_AGENTS.items()
                if self.agents._resolve_agent_info_fast(key).get("installed")
            ]}
        if path == "/api/study/models" and method == "GET":
            agent = query.get("agent_type", [""])[0]
            if agent not in SUPPORTED_GROUP_AGENTS:
                return 400, {"error": "未知 Agent"}
            return 200, self.agents.list_agent_models(agent)
        m = re.fullmatch(r"/api/study/turns/([a-f0-9-]{36})", path)
        if not m or method not in ("GET", "POST", "DELETE"):
            return 404, {"error": "未知学习请求"}
        key = (peer, m.group(1))
        if peer is not None and method == "POST" and (
                not isinstance(body, dict) or body.get("agent") != "codex" or body.get("model")):
            return 400, {"error": "手机学习仅支持默认 Codex"}
        with self.lock:
            now = time.monotonic()
            self.turns = {k: t for k, t in self.turns.items()
                          if not t.ended or now - t.ended < 1800}
            t = self.turns.get(key)
            if not t:
                if method != "POST":
                    return 404, {"error": "请求已过期，可重新提问"}
                if not isinstance(body, dict):
                    return 400, {"error": "请求格式错误"}
                agent, model, prompt = (body.get(k, "") for k in ("agent", "model", "prompt"))
                if (not all(isinstance(x, str) for x in (agent, model, prompt))
                        or agent not in SUPPORTED_GROUP_AGENTS
                        or not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_./:+@ -]{0,159})?", model)
                        or not prompt.strip() or len(prompt) > 14000 or "\0" in prompt):
                    return 400, {"error": "请检查 Agent、模型和提问长度"}
                if sum(x.state == "running" for x in self.turns.values()) >= 4:
                    return 429, {"error": "已有四个学习请求正在运行，请稍后再试"}
                if len(self.turns) >= 100:
                    del self.turns[next(k for k, x in self.turns.items() if x.ended)]
                # Older desktop tabs omit purpose. Mobile, workflows and automatic
                # summaries have independent polling budgets and keep their limits.
                interactive = peer is None and body.get("purpose", "study") == "study"
                t = self.turns[key] = Turn(interactive=interactive)
                threading.Thread(target=self._run, args=(t, agent, model, prompt),
                                 daemon=True, name="study-turn").start()
            if method == "DELETE":
                self._cancel(t)
            return 200, t.response()

    def _cancel(self, t):
        if t.state == "running":
            t.state, t.error, t.ended = "cancelled", "已停止回答", time.monotonic()
            t.preview = ""
            if t.proc is not None and t.proc.poll() is None:
                kill_process_tree(t.proc.pid)

    def shutdown(self):
        with self.lock:
            for t in self.turns.values():
                self._cancel(t)

    def _run(self, t, agent, model, prompt):
        text, error = "", ""
        cwd = None
        try:
            cwd = tempfile.mkdtemp(prefix="edca-study-")
            text, error = self._invoke(t, agent, model, redact_sensitive_text(prompt)[0], cwd)
        except subprocess.TimeoutExpired:
            error = "等待 Agent 超时，请稍后重试"
        except Exception as exc:
            error = f"调用失败（{type(exc).__name__}），请检查本机 Agent 登录状态"
        finally:
            with self.lock:
                proc, t.proc = t.proc, None
                t.preview = ""
                if t.state == "running":
                    t.state = "failed" if error else "complete"
                    t.text, t.error, t.ended = text, error, time.monotonic()

            if cwd:
                _cleanup(cwd, proc)

    def _progress(self, t, event):
        # Polls never advance this clock. Only display public answer text,
        # never reasoning, command output, stderr or raw diagnostic messages.
        kind = event.get("type")
        item = event.get("item")
        if not isinstance(item, dict):
            item = {}
        with self.lock:
            if t.state != "running":
                return
            if kind == "error" and "reconnect" in str(event.get("message", "")).lower():
                t.phase = "retrying"
            elif kind in ("thread.started", "turn.started"):
                t.phase = "waiting"
            elif kind in ("item.started", "item.updated", "item.completed"):
                if item.get("type") == "agent_message":
                    t.phase = "finishing" if kind == "item.completed" else "responding"
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        t.preview = text if len(text) <= 4000 else "…" + text[-3999:]
                else:
                    t.phase = "waiting"
            else:
                return
            t.last_event = time.monotonic()

    def _invoke(self, t, agent, model, prompt, cwd):
        info = self.agents._resolve_agent_info_fast(agent)
        patch = extra = None
        if agent == "dsh":
            _, extra = _resolve_dsh_command(info)
            patch = _create_dsh_headless_patch(model)
        try:
            argv, data, err = build_group_agent_argv(
                agent, info, prompt, cwd, access_mode="read_only",
                model_override=model, dsh_patch_path=patch,
            )
            if not argv:
                return "", err or "未找到 Agent"
            if agent == "codex":
                argv[argv.index("exec")+1:argv.index("exec")+1] = ["--ephemeral", "--ignore-user-config"]
                if not any(arg.startswith("model_reasoning_effort=") for arg in argv):
                    argv[-1:-1] = ["-c", "model_reasoning_effort=low"]
            elif agent == "antigravity":
                # The collaboration setting authorizes MCP. Study turns have no such grant.
                if "--settings" in argv:
                    i = argv.index("--settings")
                    del argv[i:i+2]
                argv[1:1] = ["--no-server", "--mode", "plan", "--disable-slash-commands"]
            env = {k: v for k, v in _headless_env(extra).items()
                   if not k.upper().startswith(("EDCA_", "CODEX_THREAD_"))}
            with self.lock:
                if t.state != "running":
                    return "", "已停止回答"
                proc = t.proc = subprocess.Popen(
                    argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, **_hidden_win_kwargs())
                t.phase, t.last_event = "waiting", time.monotonic()
            try:
                if agent == "codex":
                    if t.interactive:
                        out, diagnostic, rc = _codex_turn(
                            proc, data or b"", None, on_event=lambda event: self._progress(t, event))
                    else:
                        out, diagnostic, rc = _codex_turn(proc, data or b"", 120)
                else:
                    out, _ = proc.communicate(input=data or b"", timeout=None if t.interactive else 300)
                    rc = proc.returncode
            except Exception:
                if proc.poll() is None:
                    kill_process_tree(proc.pid)
                raise
            raw = out.decode("utf-8", errors="replace")
            if agent == "codex" and t.interactive:
                answer = _study_answer(raw)
                failed = not answer
            else:
                _, answer = extract_session_and_text_from_jsonl(agent, raw)
                failed = GroupChatService._extract_json_error(raw, answer) or not answer.strip()
            if rc or failed:
                if agent == "codex":
                    cause = (raw + diagnostic.decode("utf-8", "replace")).lower()
                    if any(s in cause for s in ("401", "unauthorized", "login required")):
                        return "", "请在电脑端重新登录 Codex"
                    if any(s in cause for s in ("429", "usage limit", "rate limit")):
                        return "", "Codex 额度或频率受限，请稍后重试"
                    if any(s in cause for s in ("connection", "timed out", "stream disconnected")):
                        return "", "Codex 网络连接中断，请检查电脑网络后重试"
                return "", "Agent 未能回答，请检查登录、模型和可用额度后重试"
            return answer, ""
        finally:
            if patch:
                Path(patch).unlink(missing_ok=True)
