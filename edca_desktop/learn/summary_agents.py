"""Single-turn summarizers. Use a fresh working directory and pass only the specified prompt."""
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

PROVIDERS = ("codex", "antigravity", "workbuddy")


def command(provider):
    from core.group_chat import _quick_resolve_agent_info, _resolve_codex_command
    if provider == "workbuddy":
        versions = Path("D:/WorkBuddy/versions")
        node = shutil.which("node.exe")
        if not node:
            node = next((str(p) for p in (Path.home()/".workbuddy/binaries/node/versions").glob("*/node.exe")),None)
        scripts = sorted(versions.glob("*/resources/app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs"),
                         key=lambda p: p.stat().st_mtime, reverse=True)
        if node and scripts:
            return [node, str(scripts[0])]
        return []
    if provider not in PROVIDERS:
        return []
    info = _quick_resolve_agent_info(provider)
    if provider == "codex":
        return _resolve_codex_command(info)
    return [info["path"]] if info.get("installed") else []


def invoke(provider, model, prompt, timeout=120):
    from core.group_collaboration import parse_member_model_and_effort
    argv = command(provider)
    if not argv:
        raise FileNotFoundError(provider)
    base, effort = parse_member_model_and_effort(provider, model)
    if base and not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./:+@ -]{0,159}", base):
        raise ValueError("model")
    stdin = prompt.encode("utf8")
    with tempfile.TemporaryDirectory(prefix="edca-summary-") as directory:
        output = Path(directory) / "result.txt"
        if provider == "codex":
            argv += ["exec", "--ephemeral", "--ignore-user-config",
                     "--skip-git-repo-check", "-s", "read-only", "-o", str(output)]
            if effort:
                argv += ["-c", 'model_reasoning_effort="' + effort + '"']
        elif provider == "antigravity":
            argv += ["--no-server", "--sandbox", "--mode", "plan", "--disable-slash-commands",
                     "--output-format", "text", "--print-timeout", str(timeout) + "s"]
            if effort:
                argv += ["--effort", effort]
        elif provider == "workbuddy":
            argv += ["--print", "--output-format", "text", "--tools", "", "--strict-mcp-config",
                     "--mcp-config", '{"mcpServers":{}}', "--no-session-persistence",
                     "--permission-mode", "dontAsk", "--max-turns", "1"]
        if base:
            argv += ["--model", base]
        if provider == "codex":
            argv.append("-")
        elif provider == "antigravity":
            argv += ["-p", prompt]
            stdin = b""
        env = {k:v for k,v in os.environ.items() if not k.upper().startswith(("EDCA_", "CODEX_THREAD_"))}
        proc = subprocess.run(argv, cwd=directory, input=stdin, capture_output=True, env=env,
                              timeout=timeout + 5, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        if proc.returncode:
            raise RuntimeError("CLI")
        raw = output.read_bytes() if provider == "codex" else proc.stdout
        if not raw.strip() or len(raw) > 500000:
            raise ValueError("missing response")
        return raw.decode("utf8").strip()


def explain(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return "模型响应超时，请检查登录状态与网络"
    if isinstance(exc, FileNotFoundError):
        return "没有找到可执行程序，请检查客户端安装路径"
    if isinstance(exc, (RuntimeError, ConnectionError, PermissionError)):
        return "调用失败，请检查客户端登录、模型权限和可用额度"
    if type(exc).__name__ == "InvalidDraft":
        return "本机模型不可用，请启动服务并检查端口与模型 ID"
    if type(exc) is LookupError:
        return "请先配置 MiniMax 对话密钥"
    return "未获得符合格式且引文可核对的总结，请更换模型或重试"
