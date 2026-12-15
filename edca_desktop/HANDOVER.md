# EDCA Desktop v0.9 项目交接文档（HANDOVER）

## 历史记忆整理增补（2026-12-15）

侧栏新增「整理」，会话页提供快捷入口。先预览脱敏批次，用本机兼容 Chat Completions 的生成模型或手动复制给 AI，校验候选与原句之后逐条勾选保存。「连接」新增只归档会话选项。原 BGE/UIE 权重继续用于检索与实体抽取，生成模型需另行提供。

详见 [整理指南](docs/MEMORY_CURATOR.md)。核心代码位于 `core/curation.py`、`core/curation_contract.py`、`core/EDCA-Memory-Curator.md` 与 `src/pages/CuratorPage.tsx`。旧版 SQLite 自动增补可空字段和证据关联表。执行 `python -m unittest discover -s tests -v` 可运行原有 6 项和新增 14 项测试。生成服务使用模拟接口进行协议和界面验收。

下文测试数字和压缩包校验值为原版基线。增补版保留软件版本号和原快捷方式，归档文件名增加 curator 标识。


> **EDCA — 记忆属于你，无论你选择哪一个 AI**
>
> 更新日期：2026-12-15｜部署环境：Windows 10/11 x64（全量数据与依赖均位于 `D:` 盘）

---

## 一、项目定位与核心能力

**EDCA Desktop v0.9** 是一款**纯本地运行、跨 Agent 共享的个人长期记忆系统**：
- **本地回环与隐私安全**：守护进程严格绑定 `127.0.0.1:47821`，所有 `/api/*` 接口强制校验本地密钥 `X-EDCA-Token`；入库与外发前自动脱敏 API Key、Bearer Token 与 6 位验证码。
- **双本地小模型协同（离线运行）**：
  - **语义检索**：`BAAI/bge-small-zh-v1.5`（512 维，本地 `local_files_only=True`），与词法通道融合实现 M1.3 K2 混合检索。
  - **实体抽取**：`PaddleNLP uie-nano`（Schema：`["人物", "地点", "时间", "金额"]`），**严格仅在写入期运行**，查询期调用次数恒为 `0`（不拖慢热检索延迟）。
- **多 Agent 接入与历史记忆导入**：
  - 内置 **13 类主流客户端**注册与专属提示词向导（含 `Google Antigravity`、`DeepSeek Harness`、`WorkBuddy`、`Gemini CLI`、`Codex CLI / Desktop`、`Claude Code / Desktop`、`Cursor`、`VS Code Copilot`、`OpenClaw`、`ChatGPT Web / Work`）。
  - 支持**只读扫描并幂等导入已连接 Agent 的本机以往历史与记忆文件**（JSONL / JSON / Markdown / ChatGPT 导出），以及一键生成「让 Agent 自助同步以往记忆」提示词。
- **桌面体验**：React 18 + TypeScript 前端，支持浅/深色切换、自定义 `EDCA.ico` 图标、**无黑框静默启动**、关闭窗口后后台常驻、设置页可选 Windows 开机自启与自动重连。

---

## 二、本机部署路径与目录清单

> **硬性约定**：本机 `C:` 盘剩余空间紧张，所有代码、虚拟环境、模型权重、数据库、临时文件与构建产物**必须保留在 `D:` 盘**。

| 用途 | 绝对路径 | 说明 |
| :--- | :--- | :--- |
| **工程根目录** | `D:\EDCA_Desktop_Release\edca_desktop` | 实际部署运行的代码与前端构建目录（同级保留未改动的 `edca_v08` / `edca_v08_m1_2` / `edca_v08_m1_3` 核心库） |
| **运行数据目录** | `D:\EDCA_Desktop_Data` | SQLite WAL 主库、示例沙盒库、`runtime_endpoint.json`、`config\ipc_secret.bin`、运行日志 |
| **Python 虚拟环境** | `D:\edca_v08_venv` | Python 3.9.13（含 `torch 2.8.0`、`sentence-transformers 5.1.2`、`paddlepaddle 2.6.2`、`paddlenlp 2.6.1`、`protobuf 3.20.2`） |
| **本地 BGE 模型** | `D:\EDCA_Desktop_Release\edca_desktop\models\bge-small-zh-v1.5` | 离线语义向量模型（自动发现加载） |
| **本地 UIE 模型** | `D:\EDCA_Desktop_Release\edca_desktop\models\uie-nano` | 写入期信息抽取模型（自动发现加载） |
| **Node.js 运行时** | `C:\Users\76327\.ai-manager\runtimes\node\24.22.0` | 用于前端 `npm.cmd run build` 编译（注意使用 `npm.cmd`，避免 PowerShell 执行策略拦截 `npm.ps1`） |
| **桌面快捷方式** | `C:\Users\76327\Desktop\EDCA Desktop v0.9.lnk` | 指向 `wscript.exe` + `scripts\launch_edca_silent.vbs`，无黑框启动并打开应用窗口 |

---

## 三、核心代码结构说明

```text
D:\EDCA_Desktop_Release\edca_desktop\
├── core/
│   ├── daemon.py                 # 127.0.0.1 HTTP+JSON 守护进程、静态 UI 托管、Windows 开机自启与自动重连
│   ├── db.py                     # SQLite WAL 持久化（spaces / connections / sessions / messages / memories / deliveries）
│   ├── retrieval_service.py      # M1.3 K2 混合检索、自动提炼过滤、BGE 全局缓存、UIE 单线程队列 Worker
│   ├── history_importer.py       # 13 类 Agent 本机历史/记忆文件只读扫描、脱敏、幂等导入与自助同步提示词
│   ├── mcp_server.py             # 标准 stdio JSON-RPC 2.0 本地 MCP 服务（edca_retrieve / edca_save / edca_revise / edca_status）
│   ├── hook_bridge.py            # 各客户端 Native Hook 桥接器（按轮次去重、退出后静默放行绝不复活后台）
│   ├── auth.py / privacy.py      # 本地 IPC 密钥、10 分钟一次性配对码、敏感信息脱敏
│   └── adapters/
│       ├── registry.py           # 13 客户端能力矩阵、最小 MCP/Hook 配置片段与专属连接提示词生成
│       └── config_patcher.py     # 最小差异预览、自动备份与保留用户后续修改的精准回滚
├── src/
│   ├── App.tsx                   # 主壳、记忆时间线主页（含顶部标语）、出处详情与“为什么想起它”
│   ├── api/edcaClient.ts         # 统一 API 客户端（兼容 Tauri IPC 与本机 127.0.0.1 Web 模式）
│   ├── pages/
│   │   ├── ConnectionsPage.tsx   # 连接向导弹窗（复制提示词/授权）+ 单 Agent/批量「读取以往记忆」弹窗
│   │   ├── SessionsPage.tsx      # 会话记录查看、排除与级联删除
│   │   ├── SettingsPage.tsx      # 主题、开机自启、自动连接、BGE/UIE 实时状态、彻底退出后台服务
│   │   └── WelcomeView.tsx       # 中文首次欢迎页与隔离示例库入口
│   └── styles/tokens.css         # 浅/深色设计系统、实心模态弹窗与响应式布局
├── scripts/
│   ├── launch_edca_silent.vbs    # Windows 无黑框静默启动器（SW_HIDE=0）
│   ├── start_edca_desktop.ps1    # 优先使用 pythonw.exe 拉起后台守护进程并打开 Edge --app 模式窗口
│   ├── download_models.py        # 离线模型下载脚本（供 GitHub 源码用户一键拉取 BGE + UIE-nano）
│   └── build_windows.ps1         # Tauri 2 + PyInstaller 原生 NSIS 安装包构建脚本（需 Rust + MSVC 环境）
├── docs/
│   ├── AGENT_CONNECT_GUIDE.md    # 给外部 Agent 阅读的标准化本地接入说明书
│   ├── USER_QUICKSTART.md        # 普通用户快速上手指南
│   └── COMPATIBILITY_MATRIX.md   # 客户端能力兼容矩阵
├── tests/
│   └── test_desktop_core.py      # 6 组真实守护进程 + 真实 SQLite 端到端测试
├── AGENT_USAGE_AND_DEPLOY.md     # 给 Agent 阅读的完整部署、测试与运维手册
└── 启动EDCA桌面端.bat             # 双击入口（内部调用 wscript.exe 静默拉起并立即退出）
```

---

## 四、关键技术坑点与避坑备忘（接手必看）

1. **PaddlePaddle 与 PaddleNLP 版本锁定**：
   - 必须保持 `paddlepaddle==2.6.2` + `paddlenlp==2.6.1` + `protobuf==3.20.2`。升级到 Paddle 3.x 会因 PIR 静态图不兼容导致 `uie-nano` 报 `Cannot open file .../static/inference.pdmodel`。
2. **Windows DLL 加载顺序（`torch` 必须在 `paddle` 之前）**：
   - 在 Windows 上若先 `import paddle` 再 `import torch`，会触发 `OSError: [WinError 127] Error loading torch\lib\shm.dll`。`core/retrieval_service.py` 已在加载 `paddlenlp` 前强制先 `import torch`，切勿移除。
3. **Paddle 2.6 跨线程推理崩溃**：
   - Paddle 2.6 在 HTTP 多线程请求下直接跨线程调用 `Taskflow` 会抛 `Tensor object has no attribute 'numpy'`。项目已通过 `_UIESingleThreadWorker`（单一专用后台线程 + `queue.Queue`）彻底规避，所有 UIE 推理均应经由该队列执行。
4. **Python 3.9 兼容性补丁**：
   - `D:\edca_v08_venv\Lib\site-packages\sitecustomize.py` 已全局补丁 `Path.write_text(..., newline=...)` 参数（Python 3.10+ 特性）。如未来重建虚拟环境且仍使用 Python 3.9，需保留该文件或改用 Python 3.10+。
5. **前端包依赖说明**：
   - `@tauri-apps/plugin-single-instance` 是纯 Rust crate（配置在 `src-tauri/Cargo.toml`），npm 上无对应包，切勿重新写回 `package.json`。
6. **网络下载（Windows 证书链）**：
   - 本机环境下 `curl.exe` / `git` 可能出现 `SEC_E_UNTRUSTED_ROOT` 错误，下载外网资源请优先使用 PowerShell `Invoke-WebRequest` 或 Python。

---

## 五、日常运维、构建与验证命令

### 1. 启动与验证后台服务
- **用户日常启动**：直接双击桌面图标 `EDCA Desktop v0.9`（无黑框，打开 `http://127.0.0.1:47821/`）。
- **命令行检查运行状态**：
  ```powershell
  & "D:\edca_v08_venv\Scripts\python.exe" -c "import sys; sys.path.insert(0, r'D:\EDCA_Desktop_Release\edca_desktop'); from core.mcp_server import LocalDaemonClient; print(LocalDaemonClient(r'D:\EDCA_Desktop_Data').call('GET', '/api/health'))"
  ```

### 2. 前端修改后重新编译
```powershell
$env:PATH = "C:\Users\76327\.ai-manager\runtimes\node\24.22.0;" + $env:PATH
Set-Location "D:\EDCA_Desktop_Release\edca_desktop"
& "C:\Users\76327\.ai-manager\runtimes\node\24.22.0\npm.cmd" run build
```
> 编译产物写入 `dist/`；守护进程动态读取 `dist/` 并返回 `Cache-Control: no-store`，编译后在界面按 `Ctrl + F5` 即可立即生效。

### 3. 运行全量端到端测试（6/6）
```powershell
$env:TEMP = "D:\EDCA_Desktop_Data\tmp"
$env:TMP = "D:\EDCA_Desktop_Data\tmp"
$env:PPNLP_HOME = "D:\EDCA_Desktop_Data\paddlenlp_cache"
Set-Location "D:\EDCA_Desktop_Release\edca_desktop"
& "D:\edca_v08_venv\Scripts\python.exe" tests\test_desktop_core.py
```
**当前基线结果（2026-12-15 实测）**：
- `test_01` ~ `test_06`：**6/6 全部通过**（耗时 13.88 s）
- 1,000 条真实 SQLite 热检索性能：均值 **49.09 ms**、P50 **48.62 ms**、P95 **112.23 ms**（远低于 800 ms 预算）
- 本地模型核验：`bge: ready`（`hybrid_bge_lexical`）、`uie: ready`（`write_calls >= 1`、`query_calls == 0`）
- 本机 Antigravity 真实历史扫描：5 文件 21 轮对话耗时 **266.34 ms**

---

## 六、已打包交付物与 GitHub 上传说明

| 压缩包文件 | 大小 | 文件数 | SHA-256 | 适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| `D:\edca_desktop_v0.9_github_repo.zip` | 2.57 MB | 227 | `f9ded687dc14ccea920b26538b2c8a8844de012eab96ff67f881dffc708c7775` | **上传 GitHub 源码仓库**（已排除 >50MB 模型权重与本地数据库，单文件最大 0.42 MB；克隆后运行 `python scripts/download_models.py` 即可拉取模型） |
| `D:\edca_desktop_v0.9_github_release_with_models.zip` | 235.65 MB | 232 | `d4cf72759cc5cdc68939e4c219ddbffacff240175de46c6eb038298ec647f5cd` | **上传 GitHub Release 附件**（内含完整 `bge-small-zh-v1.5` 与 `uie-nano` 离线权重，解压即用） |

---

## 七、后续演进与待办事项

1. **原生 Windows 安装程序（可选）**：当前机器未安装 Rust/Cargo 与 Visual Studio C++ Build Tools，因此桌面端以 `wscript + Edge --app` 模式运行。若后续需要产出独立 NSIS `.exe` 安装包，在装好 Rust 与 MSVC Build Tools 的 Windows 机器上执行 `.\scripts\build_windows.ps1` 即可。
2. **各客户端实机 Hook 联调**：在「连接」页复制提示词完成对应客户端（Antigravity / DeepSeek Harness / WorkBuddy / Codex / Claude Code 等）接入后，执行一次握手与对话写入，界面能力标签将自动从「待测试」升级为「已验证」。
3. **跨机迁移备份**：如需迁移个人记忆库到新电脑，只需拷贝 `D:\EDCA_Desktop_Data` 目录（注意其中 `config\ipc_secret.bin` 为本机密钥，请勿上传公网）。
