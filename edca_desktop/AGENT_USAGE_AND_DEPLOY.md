# EDCA Desktop v0.9 — Agent 部署与使用说明书

本说明书面向 **AI Agent（如 Antigravity / Claude Code / Gemini CLI / Codex / Cursor）** 或自动化部署脚本，指导如何从本压缩包完成 **EDCA Desktop v0.9**（内置冻结 `BAAI/bge-small-zh-v1.5` 语义检索模型 + `PaddleNLP UIE-nano` 写入期实体抽取模型 + 已编译 React 18 前端界面 + 本地 MCP 与 Native Hook 桥接器）的离线部署、验证与日常调用。

---

## 1. 压缩包目录结构

解压后包含完整可运行桌面端及历史基线参照：

- `edca_desktop/`（主交付工程）
  - `models/bge-small-zh-v1.5/`：已校验的中文向量模型（512 维，纯离线 `local_files_only=True`）
  - `models/uie-nano/`：已校验的 PaddleNLP UIE-nano 模型（仅写入期抽取 `人物/地点/时间/金额`，查询期 0 调用）
  - `dist/`：已编译的 React 18 + TypeScript 生产级前端（`daemon.py` 自动在 `http://127.0.0.1:<port>/` 提供界面）
  - `core/`：本地 `127.0.0.1` 单实例守护进程（`daemon.py`）、SQLite WAL 数据库（`db.py`）、K2 混合检索与双模型托管（`retrieval_service.py`）、JSON-RPC 2.0 MCP 服务（`mcp_server.py`）、Native Hook 桥接器（`hook_bridge.py`）、11 客户端安全配置修补器（`adapters/`）
  - `src/` & `src-tauri/`：React 源码与 Tauri 2 Rust 桌面壳源码（若目标机已装 Rust/MSVC，可运行 `scripts/build_windows.ps1` 生成 NSIS `.exe` 安装包）
  - `scripts/start_edca_desktop.ps1` & `启动EDCA桌面端.bat`：Windows 一键启动脚本（无需 Rust，直接拉起后台守护进程并以独立 App 窗口打开桌面界面）
  - `requirements.txt`：经 Windows x64 实测兼容的 Python 依赖清单
  - `tests/test_desktop_core.py`：5 组全量端到端测试（含真实 BGE + UIE-nano 双模型联调测试）
- `edca_v08/`、`edca_v08_m1_2/`、`edca_v08_m1_3/`：`core/retrieval_service.py` 复用的核心词元/双时间/打包基线库（请保持与 `edca_desktop/` 同级）

---

## 2. 部署前检查（Agent 必检）

1. **磁盘空间**：Python 虚拟环境（含 `torch`、`paddlepaddle==2.6.2`、`paddlenlp==2.6.1`、`sentence-transformers`）约需 **3.0 GB**。若系统盘（如 Windows `C:`）空间紧张，务必将虚拟环境、数据目录（`EDCA_DATA_DIR`）与临时目录（`TEMP`/`TMP`）放在空间充足的数据盘（如 `D:`）。
2. **Python 版本**：推荐 **Python 3.9 或 3.10（64 位）**。
3. **关键版本锁定（严禁随意升级）**：
   - 必须保持 `paddlepaddle==2.6.2` 与 `paddlenlp==2.6.1`（`paddlepaddle 3.x` 的 PIR 静态图格式与 `paddlenlp 2.6.1` 不兼容）。
   - Windows 下先导入 `torch` 再导入 `paddle`（`SharedUIEHolder` 已内置保护，避免 `shm.dll` 冲突）。

---

## 3. 一键部署步骤（Windows PowerShell）

```powershell
# 1. 解压到目标盘（示例：D:\EDCA_Desktop_Release）
cd D:\EDCA_Desktop_Release\edca_desktop

# 2. 创建独立虚拟环境并安装依赖（如已有 D:\edca_v08_venv 可直接复用）
python -m venv D:\edca_v08_venv
$vpy = "D:\edca_v08_venv\Scripts\python.exe"
& $vpy -m pip install --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple
& $vpy -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 3. 运行全部 5 组端到端自检（含页声闭环、安全脱敏、1000条热检索、真实 BGE+UIE 联调）
& $vpy tests\test_desktop_core.py

# 4. 启动本地桌面端（数据默认落在 D:\EDCA_Desktop_Data，自动加载内置 BGE 与 UIE-nano）
powershell -ExecutionPolicy Bypass -File .\scripts\start_edca_desktop.ps1
```

> **无 Rust 环境 vs 有 Rust 环境**：
> - **无 Rust 环境**（默认）：直接运行 `启动EDCA桌面端.bat` 或 `start_edca_desktop.ps1`，即以 Edge 独立窗口打开已编译好的 `dist/` React 商业界面。
> - **有 Rust + MSVC 环境**：可运行 `.\scripts\build_windows.ps1` 构建 Tauri 2 原生 `.exe` 安装包。

---

## 4. Agent 接入与调用方式

### 方式 A：通过本地 MCP Server 接入（JSON-RPC 2.0 over stdio）
在支持 MCP 的客户端（Claude Desktop / Antigravity / Cursor / VS Code Copilot / Codex / Gemini CLI）中注册：
```json
{
  "mcpServers": {
    "edca-memory": {
      "command": "D:\\edca_v08_venv\\Scripts\\python.exe",
      "args": [
        "-m", "core.mcp_server",
        "--connection-id", "conn_agent",
        "--agent-type", "antigravity",
        "--data-dir", "D:\\EDCA_Desktop_Data"
      ],
      "cwd": "D:\\EDCA_Desktop_Release\\edca_desktop"
    }
  }
}
```
提供的 4 个标准 MCP 工具：
1. `edca_retrieve`：按空间权限与双时间边界检索 M1.3 K2 小证据包（`hybrid_bge_lexical`，≤256 字符）
2. `edca_save`：写入一条新记忆（自动脱敏 + BGE 向量化 + 写入期 UIE-nano 实体抽取）
3. `edca_revise`：修订已有记忆（保留历史版本链，支持追溯旧计划）
4. `edca_status`：查询本地守护进程状态、当前空间权限、BGE/UIE 模型状态与隐私/暂停模式

### 方式 B：通过 Native Hook 桥接器接入（自动无感同步）
支持 `BeforeAgent` / `UserPromptSubmit` / `Stop` 等原生 Hook 的客户端，调用：
```bash
D:\edca_v08_venv\Scripts\python.exe -m core.hook_bridge --agent-type gemini_cli --connection-id conn_gemini_cli --event BeforeAgent --data-dir D:\EDCA_Desktop_Data
```
- Hook 从 `stdin` 读取事件 JSON，向 `127.0.0.1` 守护进程自动写入或取回 K2 证据包；
- 若用户点击了「彻底退出」「暂停」或「私密模式」，Hook 静默返回 `{}` 且**绝不复活后台进程**。

### 方式 C：本地 HTTP IPC API（仅限 `127.0.0.1`，强制 `X-EDCA-Token` 鉴权）
- 端点文件：`<EDCA_DATA_DIR>\runtime_endpoint.json`（含 `host`、`port`、`pid`）
- 密钥文件：`<EDCA_DATA_DIR>\config\ipc_secret.bin`
- 健康检查：`GET http://127.0.0.1:<port>/api/health`（携带 `X-EDCA-Token`）
  - 返回 `bge.status == "ready"`（`retrieval_mode: "hybrid_bge_lexical"`）与 `uie.status == "ready"`（`write_only: true`, `query_calls: 0`）即表示双模型已全部就绪。

---

## 5. 隐私与安全边界（Agent 必须遵守）
- 所有数据、模型权重与 SQLite WAL 数据库均严格留在本地，**不向任何外部云端上传记忆库**。
- `core/privacy.py` 在入库与外发前自动遮盖 API Key、Bearer Token 与验证码为 `[已脱敏:...]`。
- 严格遵守 `allowed_spaces` 空间隔离；严禁越权读取未授权空间。
- 仅在写入阶段调用 UIE-nano，查询热路径禁止调用 UIE，确保热检索 P95 < 150 ms。
