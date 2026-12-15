# EDCA Desktop v0.9｜实测交付报告与已知限制

## 1. 本地核心与协议实测结果（真实 127.0.0.1 守护进程 + SQLite WAL）

执行命令：`python3 tests/test_desktop_core.py` -> **4/4 端到端测试套件全部通过（OK）**

- **场景一（页声跨 Agent 完整闭环）**：Gemini CLI `BeforeAgent` 自动写入“页声 / 横屏双页”且本轮不自答 → 重复重放幂等不重复建库 → 全新 Claude Code 会话通过 `UserPromptSubmit` 与 MCP 均准确找回“页声、横屏双页” → 提问句本身不再误入长期记忆 → 跨空间越权请求（`proj_secret`）严格零泄漏 → 诚实记录 `delivery_status = "provided_to_agent"` → 修订为“先做朗读”后新会话准确区分当前计划与此前计划 → 删除后检索返回 0 条。
- **场景二（安全、隐私与退出防复活）**：错误 Token 返回 HTTP 401；虚构 API Key、Bearer Token、6 位验证码在入库与外发前自动脱敏；暂停 15 分钟阻断写入；私密模式同时阻断写入与对 Agent 返回记忆；彻底退出后后续 Hook 静默放行 `{}` 且绝不复活后台。
- **场景三（宿主特性、配置安全修补与示例隔离）**：验证 Antigravity 同轮次去重与默认按需模式、Claude Code 子代理/空回复过滤、配置差异预览/自动备份/幂等重装/保留用户后续修改的精准回滚、一次性配对码不含长期密钥、独立示例沙盒一键清空不污染主库。
- **场景四（1,000 条真实 SQLite 热检索性能）**：20 次查询均值 **67.33 ms**、P50 **46.77 ms**、P95 **118.65 ms**（远低于 800 ms 热超时上限；词面模式，未加载 BGE 权重）。

## 2. 环境边界与已知限制（诚实记录，绝不造假）

1. **Windows 安装包构建**：当前交付环境为 Linux x86_64，无 Windows SDK、Node.js、Rust/Tauri 与 PyInstaller，因此**未直接产出 `.exe` 二进制安装程序**，交付完整可构建源码与一键构建脚本 `scripts/build_windows.ps1` / `build_sidecar.ps1` / `uninstall_cleanup.ps1`，在 Windows 10/11 x64 构建机执行即可生成 `EDCA_0.9.0_x64-setup.exe` 与 SHA-256。
2. **真实宿主联调与 Windows 登录自启**：沙盒内未安装真实 Gemini CLI、Antigravity、Codex、Claude Code 及 Windows 登录会话，`docs/COMPATIBILITY_MATRIX.md` 中各客户端实机状态均如实标注为 `待实测（协议已测）`，需在 Windows 本机安装后复验。
3. **界面预览图口径**：`screenshots/` 中 4 张高清 PNG 由本工程真实 `src/styles/tokens.css` 与原创矢量图标经 WeasyPrint 渲染生成，用于审阅视觉与排版质量，**非 Windows Tauri 窗口实机截屏**。
4. **旧版研究资产保留**：完整保留未改动的同级目录 `edca_v08/`、`edca_v08_m1_2/` 与 `edca_v08_m1_3/`。
