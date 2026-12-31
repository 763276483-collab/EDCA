# EDCA Desktop v0.9

> **EDCA (`Evidence-Driven Context Architecture`) — Your memory belongs to you, no matter which AI you choose.**

**EDCA Desktop** is a **local-first, privacy-preserving, cross-agent long-term memory system**.  
When you switch daily between **Antigravity, Codex, Claude Code, Gemini CLI, DeepSeek Harness, WorkBuddy, Cursor, VS Code Copilot, and ChatGPT**, EDCA keeps your decisions, preferences, project conventions, and personal context stored **strictly on your own machine**, delivering concise, verifiable, and space-isolated memory fragments on demand to any authorized AI.

## Key Features
- **100% Local-First & Private**: The core daemon binds strictly to `127.0.0.1` with per-user DPAPI/0600 IPC credentials and a local SQLite WAL database. API keys, Bearer tokens, and verification codes are automatically redacted before storage and delivery.
- **Dual Offline Small Models**:
  - **Semantic Retrieval**: Offline `BAAI/bge-small-zh-v1.5` fused with lexical search for fast hybrid retrieval (< 60 ms avg on 1,000 memories).
  - **Entity Extraction**: Offline `PaddleNLP uie-nano` runs **strictly at write time** (zero query-time overhead) to enrich entities (`Person / Location / Time / Amount`).
- **13 AI Client Integrations**:
  - **Local Clients**: Standard UTF-8 **stdio MCP** (`edca_search_memory`, `edca_read_fragment`, `edca_save_memory`, `edca_connection_self_test`) + **Native Hooks** with one-click unified authorization.
  - **ChatGPT Remote MCP**: Built-in **Streamable HTTP MCP + OAuth 2.1 (PKCE S256 + Dynamic Client Registration)** on an isolated port (OFF by default, never exposing local management APIs or the database). Works with **Cloudflare Tunnel** without needing a public IP, with instant one-click token revocation.
- **Past History Import & LLM Curation**: Read-only local scanner to idempotently import past chats/memory files from connected agents, plus an optional LLM-assisted review & curation workflow.
- **Full Provenance & Control**: Every memory links back to its verbatim quote, revision timeline, and retrieval clues, with pause/private modes and dual-mode cascade deletion.

## On the main branch

- **Workflows (工作流)**. Drag steps on the canvas, connect one output to several steps, or reorder steps in the list. Connections determine which steps run next. Choose an AI to draft a workflow from your description, then review and edit it before running. An AI step sends its input to the selected service.
- **Study bookmarks (工具库 → 学习工作台)**. Mark a reading position or select a passage in an uploaded document. Bookmarks above the reader return to the original page or passage. Select text in an AI answer to ask a follow-up about that passage.
- **Reference libraries**. Each conversation has its own local libraries. Import papers or data, choose the libraries to search and inspect retrieved passages alongside the answer. Relevant excerpts are included in requests to the selected AI.
- **Linked annotations**. Click a highlighted passage to jump to its latest answer or choose an earlier reply in the annotation. Paste an image with Ctrl+V or use **添加图片**. Personal notes and attached images stay on this device.
- **Answer summaries**. After a question about selected text, EDCA sends the question and answer text to the same model once more for a short annotation. Turn this off in **学习设置** to use local excerpts. The annotation omits diagram code, and the conversation retains the full answer.
- **Light theme**. The memory map, workflow editor, study window and other panels use a coordinated light palette.

## Quick Start

### Option A: All-in-One Offline Bundle (Recommended)
Download `EDCA_Desktop_v0.9_完整版_含模型.zip` from **[Releases](https://github.com/763276483-collab/EDCA/releases)** (pre-bundled with `bge-small-zh-v1.5` and `uie-nano`).

### Option B: Run from Source
```powershell
git clone https://github.com/763276483-collab/EDCA.git
cd EDCA\edca_desktop

# 1. Install Python dependencies (Python 3.9–3.11 recommended; pin paddlepaddle==2.6.2 & paddlenlp==2.6.1)
pip install -r requirements.txt

# 2. Download the two offline models (BAAI/bge-small-zh-v1.5 & PaddleNLP uie-nano)
python scripts\download_models.py

# 3. Run the 24-test end-to-end verification suite
python -m unittest discover -s tests -p "test_*.py" -v

# 4. Launch EDCA Desktop silently (Windows)
wscript.exe scripts\launch_edca_silent.vbs
```

### Multi-PC Host / Secondary PC Mode (Tailscale Device Link)
Every PC running EDCA Desktop from this repo can switch roles anytime inside **Device Link (`设备互联`)**:
- **Host PC (`主电脑模式`)**: Hosts the local SQLite memory DB + BGE/UIE models, starts embedded Tailscale (`edca-desktop:47841`), and grants per-device scopes (`memory` / `chat` / `mcp`).
- **Secondary PC (`副电脑模式`)**: Requires only standard Python 3.9+ (**no PyTorch, PaddlePaddle, or local models needed**). Run `启动EDCA桌面端.bat`, switch role to **副电脑**, connect via embedded Tailscale or existing system Tailscale, and once authorized on the Host PC, every AI client connected on the secondary PC transparently reads and writes the Host PC's EDCA memory library.

## Documentation
- Agent deployment & operations guide: [`edca_desktop/AGENT_USAGE_AND_DEPLOY.md`](edca_desktop/AGENT_USAGE_AND_DEPLOY.md)
- External Agent MCP/Hook connection guide: [`edca_desktop/docs/AGENT_CONNECT_GUIDE.md`](edca_desktop/docs/AGENT_CONNECT_GUIDE.md)
- Project handover & architecture notes: [`edca_desktop/HANDOVER.md`](edca_desktop/HANDOVER.md)

## License
MIT License — see [`LICENSE`](LICENSE).
