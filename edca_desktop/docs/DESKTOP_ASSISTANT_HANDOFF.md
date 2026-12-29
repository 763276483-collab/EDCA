# 2026-12-29 主机部署记录

本机已于 11:03 更新 EDCA.exe、dist 和后台，沿用原主库。下方原始交接中的未部署、待构建等状态仅作历史记录。正式程序的 SHA-256 为 `13FB6AF30EF0DF4ECDB4EBAD008E9C27EE93882781A38B632C11AEE4C3BB803B`。备份位于 D:\EDCA_Desktop_Release\backups\desktop_longlong_20261229_1047，包括替换前程序、前端、源码和 edca_main_before_restart.sqlite3。恢复数据库前需另行保留重启后的新增数据。源码备份含昨晚尚未部署的工作区改动。

- 入口在「设置 → 桌面龙龙」，托盘也有入口。主开关与远程访问均已恢复为关闭。打开主开关即可显示悬浮窗。关闭小窗后可点「打开悬浮窗」。
- Codex 使用本机登录的临时会话，用户输入会发给 Codex，不自动附带 EDCA 记忆。勾选「本地演示」可离线体验。
- 试用时可选择「只指示 → 新建测试便笺 → 选择空白便笺 → 指示位置」。切到「允许操作」后，在小窗输入文字点「预览填写」，检查目标及全文后才能点「允许本次操作」。普通聊天回复无法直接批准输入。红色「停止」和 Ctrl+Alt+Esc 可撤销待确认操作。
- 正式窗口已实测通过开关、显示、复用同一个悬浮窗、关闭释放。两种本地模型均已就绪。110 项联合测试中 109 项通过，1 项因同批测试关闭模型自动加载而跳过，隔离重跑通过。真实 Codex 状态调用、受限工具清单、模拟便笺提案及取消均通过。Windows 150% 缩放实测通过热键注册、点击穿透指示与焦点检查、确认卡和停止撤销。真实用户键鼠写入与抢占、多屏跨 DPI、远程 ChatGPT 端未实测。
- 本次包含昨晚工作区已有的群聊模型档位兼容修复，未改自动思考强度设置，未发起真实群聊。没有发布到 GitHub 或其他设备。
- 构建 Tauri 请保留 tauri.conf.json 的相对 frontendDist 路径 ../dist。Windows 绝对路径作为配置覆盖时会被解释成 URL，导致打开目录索引。实际部署应在桌面程序里核验设置页。

---

# EDCA 桌面助手（「桌面龙龙」）首版开发与沙箱测试交接文档

**日期**：2026-12-29  
**执行者**：编写代码helium（子 Agent）  
**审查/后续部署**：codex验收（主 Agent） / Codex 桌面端  
**参考方案**：`EDCA_Desktop_Codex_Plan.md`（Windows 笔记本首版）  
**本轮红线执行情况**：未部署、未重启正式 `EDCA.exe` / `edca-link.exe` / `pythonw.exe`、未覆盖 `dist/` 与 `EDCA.exe`、未修改 `D:\EDCA_Desktop_Data`、未安装任何新的全局工具。所有原有未提交改动均已保留。

---

## 1. 方案要求摘要

1. 在现有 EDCA Desktop 仓库内增量实现「桌面龙龙」受控桌面助手首版，独立开关**默认关闭**。
2. 复用原有记忆、空间隔离、隐私脱敏、Remote MCP 与 Tauri 托盘，不引入付费 API、WSL、Docker、CUDA 或第二套常驻桌面壳。
3. 提供受限工具集（`desktop_status`、`overlay_message`、`desktop_observe`、`desktop_point`、`desktop_propose`、`desktop_result`、`desktop_stop`），两条独立通道：模型文本输出永不直接触发输入，所有操作须本机单次确认、绑定窗口/进程/启动时间/控件/文本/TTL、重核验后才执行，并独立读回。
4. 通过 `codex app-server --stdio` 接入本机已登录 Codex 流式对话（33–50 ms 批量刷新、按 `(thread, turn, item)` 分流校准、过滤内部推理与密钥、取消时先停本地再中断远端），并通过受限命名管道 stdio MCP 代理隔离工具。
5. 远程 ChatGPT 路径保持默认关闭，仅可按开关暴露安全子集，绝不返回屏幕/窗口/输入结果原文。

---

## 2. 本机环境与运行基线（只读采集）

> 按方案要求，未采集序列号、用户名、令牌或凭据。

- **OS**：Microsoft Windows 11 Home China (`10.0.26300`, 64-bit)
- **CPU**：13th Gen Intel(R) Core(TM) i5-13500H（16 逻辑核心）
- **GPU**：Intel(R) Iris(R) Xe Graphics（2240×1400，核显）+ 虚拟显示适配器（GameViewer / RayLink / Honor）
- **内存**：总物理内存 **15.75 GB**；采样时刻可用内存仅 **1.20–1.28 GB**
- **电源**：AC 已连接（`BatteryStatus=2`, 电量 99%）
- **Python 虚拟环境**：`D:\edca_v08_venv\Scripts\python.exe`（Python 3.9.13；内置 `tkinter`、`ctypes`、`sqlite3`、`psutil`、`PIL` 可用；未安装 `uiautomation` / `pywinauto` / `pywin32` / `pyautogui` / `pynput`）
- **Codex CLI**：`codex-cli 0.177.3`（已用 `codex app-server generate-json-schema` 校验真实 v2 协议；支持 `initialize`、`initialized`、`thread/start`、`turn/start`、`turn/interrupt`、`item/agentMessage/delta`、`item/completed`、`turn/completed`）
- **DeskDive**：未安装（按方案回退到自有纯 `ctypes` 受限 Win32 后端）
- **正式运行中 EDCA 进程树快照（单次只读，未干预）**：

| PID | 父 PID | 进程名 | Private MB | WS MB | 路径 |
|---:|---:|---|---:|---:|---|
| 31016 | 16880 | `EDCA.exe` | 6.0 | 28.6 | `D:\EDCA_Desktop_Release\edca_desktop\EDCA.exe` |
| 44576 | 10532 | `pythonw.exe` | 1.1 | 5.7 | `D:\edca_v08_venv\Scripts\pythonw.exe` |
| 42632 | 44576 | `pythonw.exe` | 1601.2 | 492.5 | `C:\Users\76327\AppData\Local\Programs\Python\Python39\pythonw.exe` |
| 43396 | 42632 | `edca-link.exe` | 67.6 | 49.6 | `D:\EDCA_Desktop_Release\edca_desktop\net_engine\windows\dist\edca-link.exe` |

> **推荐运行档位**：因可用内存仅 ~1.2 GB 且主守护进程含双模型已占 ~1.6 GB 私有内存，必须坚持**按需启动执行器、无空闲截图/轮询、闲置 60s 自动释放**（已在代码实现）。

---

## 3. 方案逐项完成情况与验证口径

| 方案项 | 状态 | 说明 |
|---|---|---|
| 独立开关、默认关闭、零额外常驻壳 | **模拟通过** | `desktop_assistant_enabled=false` 为默认；`EDCACoreApp` 懒加载，关闭状态下 `desktop_status` 返回 `enabled: false`，非状态工具拒绝 |
| 悬浮小窗（`桌面龙龙`）与点击穿透紫色指针 | **代码完成 / 未测实机 GUI** | `core/desktop_assistant/overlay.py`：初始 ~360×220 逻辑像素、浅紫色主题、拖动/收起/隐藏/位置记忆、`WS_EX_LAYERED \| WS_EX_TRANSPARENT \| WS_EX_TOPMOST \| WS_EX_NOACTIVATE` 点击穿透指针、常驻停止按钮、确认卡片、不抢焦点 |
| 独立空白测试便笺（只读回验接口） | **代码完成 / 未测实机 GUI** | `core/desktop_assistant/test_notepad.py`：原生 Win32 `EDIT` 控件 + 只读 `GET /state` 回环端点（无任何写入接口） |
| 离线操作闭环（连续 10 轮中英文标点） | **模拟通过** | `test_02` 10 轮新窗口全过，逐轮确认、读回一致、无重复、已消费提案禁止重放 |
| 文本回复不触发输入 | **模拟通过** | `test_13` 验证 `send_chat` / `overlay_message` 含操作指令原文时 `injected_events_count=0` 且便笺保持空白 |
| 仅指示模式不动鼠标/焦点/原文 | **模拟通过** | `test_03` 验证 `point_only` 下光标、前台 HWND、原文均不变，且拒绝 `desktop_propose` |
| 抢占/误操作/急停/过期/窗口变化/重启恢复 | **模拟通过** | `test_04`/`test_05`/`test_06`/`test_13` 覆盖敏感/密码/提权/自身/非空白/控件不符/控制字符/重复 ID/冲突/并发第二提案/拒绝/TTL 过期(`expired`)/几何变化/PID 与启动时间变化/显示布局变化/遮挡/前台切走/部分输入 `unknown`/窗口关闭/急停与热键回调停后输入为 0/重启未决标 `unknown` |
| 多屏负坐标与 DPI 缩放（100/125/150%） | **模拟通过 / 实机多屏未测** | `test_07` 单测通过，覆盖负坐标屏、三档缩放、拔屏回落主屏 |
| 受限 Win32 后端（`ctypes` + `SendInput` + `RegisterHotKey`） | **64 位签名已补齐 / 未测实机鼠标键入** | `win32_backend.py`、`overlay.py`、`test_notepad.py` 均已显式声明 pointer-width `argtypes`/`restype`、`WINFUNCTYPE` 回调保活与异常隔离及 UTF-16 代理对支持；`test_14` 验证通过（真实键鼠操作待明日交互桌面实测） |
| Codex `app-server --stdio` 流式协议接入 | **模拟通过 / 实机登录流未测** | `core/desktop_assistant/codex_client.py`；已对照 `codex-cli 0.177.3` 生成 Schema 实现；`test_08`/`test_09` 验证 40ms 批刷、校准不重复、单段返回识别、取消隔离旧轮、过滤推理与密钥脱敏、MCP 配置被拒时自动回退纯聊天 |
| 命名管道 + 受限 stdio MCP 代理 | **实机管道通过** | `pipe_server.py`（SDDL `D:(A;;GA;;;OW)` 仅当前用户）+ `mcp_proxy.py`；`test_11` 在真实 Windows 命名管道完成端到端往返并验证 64 位句柄 `restype` 安全 |
| 现有 EDCA 空间记忆开关与切换隔离 | **模拟通过** | `test_11`/`test_12` 验证切换空间即换 session、撤销授权、清空上下文；检索失败/离线不阻塞当前任务且 ≤256 字 |
| ChatGPT Remote MCP 实验入口（默认关） | **模拟通过 / 实机 ChatGPT 端未测** | `remote_mcp_server.py` 在 `desktop_assistant_enabled && desktop_assistant_remote_enabled` 同时为真时才追加安全子集（默认仅 `desktop_status`/`overlay_message`/`desktop_stop`，`desktop_propose` 另由开关控制）；绝不暴露 `desktop_observe`/`desktop_point`/`desktop_result` |
| Tauri 托盘项 `桌面龙龙（实验性）` | **cargo check 通过 / 未替换 EXE** | `src-tauri/src/main.rs` 仅增 2 行（保留原全部菜单）；`src/App.tsx` 拦截 `desktop_longlong` 跳转设置页；低内存隔离 `cargo check --offline -j 1` 退出码 `0`（5m05s） |
| 设置页实验开关 | **TSC + 隔离 Vite 构建通过** | `src/api/edcaClient.ts` + `src/pages/SettingsPage.tsx`；`tsc --noEmit` 退出 0，`vite build --outDir <scratch>/sandbox_dist` 退出 0，未覆盖正式 `dist/` |
| 原功能回归测试 | **实测通过** | 见第 5 节 |

---

## 4. 文件变更清单

### 新增文件
- `core/desktop_assistant/__init__.py`
- `core/desktop_assistant/models.py`
- `core/desktop_assistant/tools.py`
- `core/desktop_assistant/win32_backend.py`
- `core/desktop_assistant/codex_client.py`
- `core/desktop_assistant/pipe_server.py`
- `core/desktop_assistant/mcp_proxy.py`
- `core/desktop_assistant/service.py`
- `core/desktop_assistant/test_notepad.py`
- `core/desktop_assistant/overlay.py`
- `tests/test_desktop_assistant.py`
- `scripts/start_desktop_longlong.ps1`
- `scripts/desktop_assistant_selftest.ps1`
- `core/group_collaboration.py`（新增 `extract_model_embedded_effort`，修复 Antigravity 内置思考强度后缀与独立 `--effort` 冲突）
- `core/group_chat.py`（`_get_effort_capability` 与 `build_group_agent_argv` 增加内置后缀防护，保留 Codex 与无后缀模型自动调整）
- `tests/test_agy_effort_compat.py`（新增：含自动开关关/开、手动指定、内置/无后缀及 Codex 全矩阵回归）
- `docs/DESKTOP_ASSISTANT_HANDOFF.md`（本文档）

### 修改的现有文件（均做最小化增量改动）
- `core/daemon.py`（保留原有 `/api/study/` 未提交改动；新增懒加载 `_desktop_assistant`、`/api/desktop-assistant/*` 仅桌面端路由、`close()` 清理）
- `core/remote_mcp_server.py`（默认关闭时行为零变化；开启时仅追加安全远程工具子集并走 `/api/desktop-assistant/remote-tool`）
- `src-tauri/src/main.rs`（新增托盘项 `desktop_longlong` 共 2 行）
- `src/App.tsx`（处理 `__EDCA_TRAY_ACTION__('desktop_longlong')` 跳转设置页，避免误调 `setPause`）
- `src/api/edcaClient.ts`（保留原有未提交改动；新增 3 个 API 方法）
- `src/pages/SettingsPage.tsx`（新增默认关闭的「桌面龙龙」及「远程 MCP 实验入口」开关）

### 完整保留的既有未提交改动（未触碰）
- `core/link_gateway.py`、`core/study_chat.py`、`core/usage_ledger.py`、`src/pages/ToolsPage.tsx`、`src/pages/UsagePage.tsx`、`src/study/*`、`tests/test_study_chat.py`、`dist/*`、`EDCA.exe`

---

## 5. 测试命令与真实结果

| 检查项 | 命令 | 真实结果 |
|---|---|---|
| 桌面助手单元/契约/命名管道/64位 ctypes 测试 | `D:\edca_v08_venv\Scripts\python.exe -m unittest tests.test_desktop_assistant -v` | **14 passed / 0 failed / 0 skipped**（含 `test_13` 与 `test_14` Win32 64 位签名检查） |
| 自动思考强度兼容性与群聊联合回归 | `$env:PYTHONPATH=".;tests"; D:\edca_v08_venv\Scripts\python.exe -m unittest tests.test_desktop_assistant tests.test_agy_effort_compat tests.test_p2d_r3_smart_collab tests.test_group_chat tests.test_study_chat tests.test_learn_center -v` | **49 passed / 0 failed / 0 skipped**（6.015s；含 `test_agy_effort_compat` 4/4 全矩阵） |
| 既有 MCP/Hook/Study/Usage 回归 | `D:\edca_v08_venv\Scripts\python.exe -m unittest tests.test_antigravity_mcp_and_hooks tests.test_remote_mcp_chatgpt tests.test_study_chat tests.test_usage_model_merge` | **12 passed / 0 failed / 0 skipped**（5.672s） |
| 核心/预部署/整理回归 | `D:\edca_v08_venv\Scripts\python.exe -m unittest tests.test_phase1_review_fixes tests.test_pre_deploy_fixes tests.test_curation -v` | **31 passed / 0 failed / 0 skipped**（同批未加 `PYTHONPATH=.;tests` 时 `test_public_recall`/`test_mobile_chat` 2 项导入错误，下条已补跑通过） |
| 公开召回/移动端回归 | `$env:PYTHONPATH=".;tests"; D:\edca_v08_venv\Scripts\python.exe -m unittest tests.test_public_recall tests.test_mobile_chat -v` | **16 passed / 0 failed / 0 skipped**（12.205s） |
| TypeScript 类型检查 | `node.exe .\node_modules\typescript\bin\tsc --noEmit` | **EXIT 0**（无错误） |
| 隔离前端构建 | `node.exe .\node_modules\vite\bin\vite.js build --outDir <scratch>\sandbox_dist --emptyOutDir` | **EXIT 0**（`built in 10.93s`，未覆盖正式 `dist/`） |
| 模拟性能采样 | 60 分片 `StreamDeltaBuffer` + 10 轮 `SimulatedBackend` 急停 | 流式缓冲 `P95=47.000 ms`（`MAX=47.000 ms`，不含 UI 呈现时间）；急停 `MAX=0.000 ms`（`<1 ms` 分辨率），停后新增输入 **0** |
| Tauri `cargo check`（低内存隔离目标目录） | `CARGO_INCREMENTAL=0 RUSTFLAGS="-C debuginfo=0" CARGO_BUILD_JOBS=1 cargo check --manifest-path src-tauri\Cargo.toml --offline -j 1 --message-format=short` | **CARGO_CHECK_EXIT=0**（5m05s，`Finished dev profile`，零报错；临时目录已清理，未覆盖正式 `EDCA.exe`） |

> 注：本机 PowerShell 执行策略禁止直接运行 `npx.ps1`，因此前端检查使用 `C:\Users\76327\.ai-manager\runtimes\node\24.22.0\node.exe` 直接调用本地 `tsc` / `vite.js`。

---

## 6. 开发中发现并已修复的问题

1. `core/desktop_assistant/codex_client.py` 最初引用了不存在的 `redact_text`，已改为仓库真实接口 `redact_sensitive_text`。
2. `core/desktop_assistant/codex_client.py` 竞态修复：高速子进程返回 `turn/start` 响应后紧接发送 `delta` / `item/completed` 时，原逻辑在调用线程唤醒后才 `start_turn` 导致首轮丢片；现已在 `_read_loop` 收到 `turn/start` 响应时立即激活缓冲。
3. `core/desktop_assistant/service.py` 未在状态文件不存在时初始化 `_restored_unknown_ids`，已修复。
4. `core/desktop_assistant/pipe_server.py` 补充 `_ready` 事件避免 `start()` 返回后管道尚未 `CreateNamedPipeW` 的竞态，并显式设置 64 位 Windows `ctypes` `argtypes`/`restype` 防止句柄截断。
5. `src/App.tsx` 托盘动作分支增加 `"desktop_longlong"` 拦截，避免误传给 `setPause`。

---

## 7. 未解决问题与明日实机待测项

1. **实机 GUI 与真实鼠标键盘操作（未测）**：需明天在交互式 Windows 桌面启动 `test_notepad.py` 与 `start_desktop_longlong.ps1`，连续 10 轮验证 `Win32DesktopBackend`（`SendInput` Unicode 输入中文标点、物理鼠标/键盘抢占、`Ctrl+Alt+Esc` 全局急停热键注册冲突提示、遮挡检测、只读回验一致）。
2. **真实 Codex 登录流式对话与会话级 MCP 隔离（未测）**：需在登录会话确认 `codex app-server --stdio` 实际是否接受 `thread/start` 的 `config.mcp_servers` 覆写；若被拒绝，当前实现会自动降级为纯聊天并记录 `fallback_reason`。
3. **ChatGPT 远程 MCP 实机验证（未测）**：需由用户确认客户端/套餐/连接状态后，单独开启 `desktop_assistant_remote_enabled` 验证 `desktop_status` 与 `overlay_message`。
4. **Rust/Tauri 桌面壳构建与正式 `dist/` 构建（未执行）**：留待明日 Codex 部署窗口。
5. **60 秒空闲 CPU/私有工作集四态对比测试（未测）**：本轮仅采集了正式 EDCA 基线快照；开浮窗 / 执行器就绪 / 真实 Codex 会话三态需明天实机测完填入报告。
6. **实机多屏/跨 DPI 测试（未测）**：本轮仅完成坐标单测。
7. **未写入 EDCA 长期记忆**：按本轮红线「禁止修改真实用户数据」，本子 Agent 未调用 `edca_save_memory` 写库。
8. **Win32 64 位 `ctypes` 签名已补齐**：`win32_backend.py`、`overlay.py`、`test_notepad.py` 均已完成 pointer-width `argtypes`/`restype`、`WINFUNCTYPE` 保活/异常隔离与 UTF-16 代理对支持，并通过 `test_14` 静态与只读冒烟校验。

---

## 8. 明日 Codex 部署步骤与体验指引

1. **先备份**：备份当前 `D:\EDCA_Desktop_Release\edca_desktop\EDCA.exe`、`dist/` 及 `D:\EDCA_Desktop_Data\data\edca_main.sqlite3`（使用 SQLite 在线备份或停服后拷贝）。
2. **复核代码与补充 Win32 `restype`**：由 `codex验收` 审查本文档第 4 节所列改动文件；确认 `win32_backend.py` 的 64 位句柄签名安全。
3. **沙箱实机冒烟**（先不动正式版）：
   - 终端 1：运行 `D:\edca_v08_venv\Scripts\python.exe -m core.desktop_assistant.test_notepad`
   - 终端 2：运行 `powershell -ExecutionPolicy Bypass -File .\scripts\start_desktop_longlong.ps1 -Mode allow_control`
   - 验证：拖动小窗、切「只指示」确认紫色框不抢焦点不动鼠标、切「允许操作」确认出现「将使用系统鼠标」、输入提案并确认、测试 `Ctrl+Alt+Esc` 与「停止」按钮。
4. **一键自测**：运行 `powershell -ExecutionPolicy Bypass -File .\scripts\desktop_assistant_selftest.ps1`。
5. **构建与部署**（建议先释放内存确保可用内存 > 2.5 GB）：
   - 前端：`node.exe .\node_modules\vite\bin\vite.js build`（生成正式 `dist/`）
   - 桌面壳：复用 `D:\Tools\cargo-target` 执行 `scripts\build_tauri_shell.ps1`（先输出到 staging 目录验证后再替换 `EDCA.exe`）
   - 重启 EDCA 后确认「设置」中「实验开关：桌面龙龙」默认处于**关闭**状态。
6. **如何打开、第一句试什么、如何立刻停下**：
   - **打开**：在「设置」中开启「桌面龙龙」，或点击托盘「桌面龙龙（实验性）」跳转设置；也可独立运行 `scripts\start_desktop_longlong.ps1`。
   - **第一句话**：先在「仅聊天」或「本地演示」发送“你好，测试桌面龙龙”；再开启测试便笺走 `fill_blank_note` 提案“今天先复习高分子器件”。
   - **立即停下**：点击小窗右上角红色**「停止」**按钮，或按全局急停键 **`Ctrl+Alt+Esc`**，或直接移动物理鼠标/切换前台窗口。

---

## 9. 回滚注意事项

1. **软回滚（无需重编）**：在「设置」中关闭「桌面龙龙」及「远程 MCP 实验入口」，重启 EDCA。此时 `desktop_assistant_enabled=false`，不创建命名管道、不注册全局热键、不加载执行器、远程 MCP 不暴露任何桌面工具。
2. **彻底回滚**：恢复第 8.1 步备份的 `EDCA.exe` 与 `dist/`，撤回本轮修改的 6 个既有文件（注意**不要**回滚原本已有的 `/api/study/`、`link_gateway.py`、`usage_ledger.py`、`ToolsPage.tsx`、`UsagePage.tsx`、`src/study/*` 等未提交改动），并确认无残留 `pythonw`/`test_notepad`/`codex app-server` 子进程。
3. **数据安全**：本模块不修改 `edca_main.sqlite3` 既有表结构，仅在 `<data_dir>/config/desktop_assistant_state.json` 保存匿名未决 `request_id` 列表；关闭并删除该文件即彻底清理状态。
