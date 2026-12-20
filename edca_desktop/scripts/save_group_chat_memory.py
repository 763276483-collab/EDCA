"""Write the EDCA Multi-Agent Group Chat project summary into EDCA long-term memory."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.db import DesktopDB  # noqa: E402
from core.mcp_server import LocalDaemonClient  # noqa: E402
from core.paths import resolve_paths  # noqa: E402


PAYLOAD = {
    "space_id": "personal",
    "kind": "fact",
    "category": "项目进展",
    "importance": 0.9,
    "pinned": True,
    "curation_status": "user_confirmed",
    "summary": (
        "EDCA Desktop v0.9 多 Agent 群聊协作功能已完成并验证通过：支持 Codex、Antigravity (agy)、"
        "DeepSeek Harness (dsh) 拉入本地已有会话、主/子 Agent 分工协作、读写工作区代码、自动扫描模型与静默无黑框执行。"
    ),
    "text": (
        "【项目】EDCA Desktop v0.9 多 Agent 群聊协作（GroupChat）\n"
        "【代码路径】D:\\EDCA_Desktop_Release\\edca_desktop（数据目录 D:\\EDCA_Desktop_Data，Python 环境 D:\\edca_v08_venv\\Scripts\\python.exe）\n"
        "【核心改动文件】\n"
        "- 后端：core/db.py（新增 agent_groups、group_members、group_messages、group_tasks 4 张表与线程锁）、"
        "core/group_chat.py（GroupChatService 编排引擎、主/子 Agent 并行/串行分工、本地会话与模型发现、EDCA 记忆检索与保存）、"
        "core/daemon.py（/api/groups/* 接口）、core/voice/agent_runner.py（Windows 隐藏窗口补丁）。\n"
        "- 前端：src/api/edcaClient.ts、src/pages/GroupChatPage.tsx（三栏群聊界面、成员卡片、已有会话与模型/推理强度下拉选择、分工任务看板）、"
        "src/App.tsx（顶部导航新增「群聊协作」）。\n"
        "- 单测：tests/test_group_chat.py（7 项测试全部通过）。\n"
        "【三款 Agent 关键适配与排坑记录】\n"
        "1. Codex：使用 codex exec --json -s workspace-write -C <cwd> --skip-git-repo-check [--model <m>] [-c model_reasoning_effort=<e>] [resume <sid>] -；"
        "从 ~/.codex/config.toml、models_cache.json 和最近会话自动扫描模型与推理强度（如 gpt-6.3-astra 支持 low/medium/high/xhigh/max，不支持 minimal，遇到 minimal 报错自动降级为 low 重试）。\n"
        "2. Antigravity (agy)：使用 agy --output-format stream-json [--sandbox] [--model <m>] [--conversation <sid>] [--add-dir <cwd>] -p <prompt>"
        "（-p 必须紧跟 prompt 放在参数末尾）；通过 agy models（兼容 ANSI 颜色与短横线列表）和本地配置/transcript 扫描模型。\n"
        "3. DeepSeek Harness (dsh)：dsh --profile headless 不支持 --model 参数且默认 profiles/headless/cordis.patch.yml 为空；"
        "已改为直读 ~/.dsh/profiles/desktop/cordis.patch.yml 自动扫描真实模型（deepseek-account/deepseek-flash、minimax-cn/*、home-qwen35b/*、deepseek/* 等）"
        "与 ~/.dsh/sessions/ 会话，调用时动态生成临时 --patch 覆盖文件继承桌面端 llm-pi-ai 供应商与所选模型，并绕过双层 dsh.cmd 直接通过 node.exe + @deepseek-ai/dsh/lib/bin.js 静默启动。\n"
        "4. 隐藏 Windows 命令行黑框：所有模型探测与任务子进程统一使用 CREATE_NO_WINDOW + STARTF_USESHOWWINDOW(SW_HIDE) + NO_COLOR=1/CI=1/TERM=dumb。"
    ),
    "keywords": [
        "EDCA",
        "群聊协作",
        "多Agent",
        "Codex",
        "Antigravity",
        "DeepSeek Harness",
        "group_chat.py",
    ],
    "entities": [
        "EDCA Desktop v0.9",
        "GroupChatService",
        "Codex",
        "Antigravity",
        "DeepSeek Harness",
    ],
}


def main() -> int:
    default_data_dir = Path(r"D:\EDCA_Desktop_Data")
    override = os.environ.get("EDCA_DATA_DIR") or (str(default_data_dir) if default_data_dir.is_dir() else None)
    paths = resolve_paths(override)
    client = LocalDaemonClient(override, timeout_sec=10.0)
    res = client.call("POST", "/api/memories", PAYLOAD)
    if isinstance(res, dict) and res.get("memory"):
        mem = res["memory"]
        print(json.dumps({"ok": True, "via": "daemon_api", "data_dir": str(paths.root_data_dir), "memory_id": mem.get("memory_id"), "summary": mem.get("summary")}, ensure_ascii=False, indent=2))
        return 0

    # Fallback: write directly to SQLite DB if daemon is not currently running
    db = DesktopDB(paths.main_db_path)
    try:
        mem = db.create_memory(
            PAYLOAD["space_id"],
            PAYLOAD["summary"],
            PAYLOAD["text"],
            "manual",
            "user",
            PAYLOAD["kind"],
            keywords=PAYLOAD["keywords"],
            pinned=PAYLOAD["pinned"],
            category=PAYLOAD["category"],
            importance=PAYLOAD["importance"],
            entities=PAYLOAD["entities"],
            curation_status=PAYLOAD["curation_status"],
        )
        print(json.dumps({"ok": True, "via": "sqlite_fallback", "data_dir": str(paths.root_data_dir), "memory_id": (mem or {}).get("memory_id"), "summary": (mem or {}).get("summary")}, ensure_ascii=False, indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
