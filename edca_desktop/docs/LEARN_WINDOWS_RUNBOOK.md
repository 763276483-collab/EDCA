# EDCA 经验学习（Harness² 集成）Windows 启停与运维说明

## 1. 模块定位与默认安全边界
- **默认关闭**：经验学习模块默认 `enabled = false`、`schedule_enabled = false`、`allow_paid_model_calls = false`。关闭状态下不启动后台采集、不干扰原有 EDCA 记忆检索与任何回归测试。
- **数据隔离**：使用独立 SQLite WAL 数据库 `<data_dir>\learn\edca_learn.sqlite3`，与个人记忆库（`edca_main.sqlite3` / `edca_desktop.db`）物理分离，绝不默认写回 `personal` 空间。
- **运行隔离**：Windows 主进程仅负责调度、UI、权限校验与账本写入；上游 `google-research/harness2` 运行在 WSL2 Ubuntu 的 `bwrap` 非特权断网只读沙箱内（Python 3.12.16，安装目录全部位于 `D:\EDCA_Harness2_Runtime`）。

## 2. 无密钥配置示例
参考 `learn/config.example.json`。配置保存于 `<data_dir>\learn\learn_config.json`，不包含任何 API Key、Token 或个人密码。

## 3. Windows 启停与升级命令

### 启动 / 停止 EDCA Desktop
- **启动**：双击 `启动EDCA桌面端.bat`（或桌面快捷方式 `EDCA Desktop v0.9`），在顶部导航栏进入「经验学习」页面即可开启/关闭模块。
- **前端修改后重新构建**：
  ```powershell
  $env:PATH = "C:\Users\76327\.ai-manager\runtimes\node\24.22.0;" + $env:PATH
  Set-Location "D:\EDCA_Desktop_Release\edca_desktop"
  & "C:\Users\76327\.ai-manager\runtimes\node\24.22.0\npm.cmd" run build
  ```
- **彻底停止后台服务**：在 EDCA「设置」页点击彻底退出后台服务，或调用 `POST /api/system/shutdown`。

### 经验学习数据库迁移与回退
```powershell
Set-Location "D:\EDCA_Desktop_Release\edca_desktop"
& "D:\edca_v08_venv\Scripts\python.exe" scripts\learn_migrate.py --data-dir D:\EDCA_Desktop_Data --status
& "D:\edca_v08_venv\Scripts\python.exe" scripts\learn_migrate.py --data-dir D:\EDCA_Desktop_Data --up
# 如需回滚（仅删除 learn 独立库的 v1 表，绝不影响个人记忆库）：
& "D:\edca_v08_venv\Scripts\python.exe" scripts\learn_migrate.py --data-dir D:\EDCA_Desktop_Data --down
```

## 4. 四类执行性质区分（严格诚实标注）
| 标签（`execution_kind`） | 含义 | 是否消耗付费模型 | 是否可替代模型实测 |
| :--- | :--- | :--- | :--- |
| `upstream_demo` | 上游官方 `harness2-demo` 演示（`demo_only`） | 否（$0） | 否 |
| `real_h2_deterministic_adapter` | 真实接入上游 `harness2.core.schedule.run_domain` + `Propose-Probe-Compose` + `Library`（WSL2 `bwrap` 隔离，确定性离线编辑器） | 否（$0） | 仅验证接线、差异守卫、跨任务库传递与判分闭环，不替代大模型实测 |
| `offline_replay` | 四组（A/B/C/D）60 题未见集 + 5000 次配对 Bootstrap 离线回放 | 否（$0） | 否；仅验证评估框架与统计口径，线上默认保持影子运行 |
| `live_model` | 经宿主白名单代理脱敏发送公开材料调用获准模型实跑 | 是（需显式开启并设独立预算上限） | 是（当前默认禁用，列为未验证项） |

## 5. 当前未验证项
- 未执行真实付费模型（OpenCode / Codex + Vertex AI / 商业 LLM API）的 60 题未见集实跑；所有付费实跑开关默认禁用，须由用户在独立预算与宿主代理白名单下另行开启。
- 未接入任何社交平台自动发帖（严禁未经授权发布）。
