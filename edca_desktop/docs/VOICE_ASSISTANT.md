# EDCA Desktop 本地语音助手（Windows 电脑端）

> 更新日期：2026-12-19｜备份目录：`D:\EDCA_Desktop_Release\backups\voice_assistant_20261219_183623`

## 一、实现范围与架构

- **常驻后台采集（不依赖界面可见性）**：直接集成在现有 `core/daemon.py` 守护进程中，复用 `127.0.0.1:47821` 本地鉴权 IPC 和原有启动脚本，**未新建独立桌面应用**，**未修改现有电源计划**。
- **数据与隐私边界**：
  - 全部依赖与模型位于 `D:` 盘（`D:\edca_v08_venv` 与 `D:\EDCA_Desktop_Release\edca_desktop\models\voice\`）。
  - **原始麦克风音频默认不落盘**（仅短时驻留内存环形缓冲用于跟话捕获）。
  - **MiniMax API Key 严格存储在 Windows 凭据管理器**（`EDCA_Desktop/Voice/MiniMax_API_Key`），绝不写入 SQLite、JSON、前端、日志或源码。
  - **锁屏保护**：调用 Win32 `OpenInputDesktopW` 实时检测桌面锁定状态，锁屏时拒绝派发新任务且不播报私密结果，绝不绕过锁屏。
  - **回声抑制**：TTS 播报期间暂停 KWS 处理 + 250ms 尾音保护，支持一键/快捷键打断播报。

## 二、新增/修改文件清单

**新增核心模块（`core/voice/`）**：
- `core/voice/__init__.py`
- `core/voice/config.py`：默认配置（`wake_word` 默认为空，不预设固定名称；`tts_mode` 默认 `"local"`）。
- `core/voice/secrets.py`：纯 `ctypes` Windows 凭据管理器读写删封装。
- `core/voice/system_state.py`：锁屏检测、`GetSystemPowerStatus`、GBK 兼容 `powercfg` 只读查询、`winsound.Beep` 提示音。
- `core/voice/kws_encoder.py`：对接 `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20` 词表的自定义中英唤醒词编码与校验器。
- `core/voice/tts.py`：`LocalWindowsTTS`（离线 `System.Speech`）与 `MiniMaxStreamingTTS`（官方 T2A V2 流式 PCM，只发脱敏简短摘要）双平级引擎及 `TTSManager`。
- `core/voice/agent_runner.py`：Agent CLI 探测、单次指定解析（不覆盖默认）、风险拦截与本机确认、`(agent, cwd)` 会话隔离、严格 `argv` + `stdin` 调用（禁用 `shell=True` 与跳过权限参数）。
- `core/voice/hotkey.py`：Win32 `RegisterHotKey` 全局热键监听（默认 `Ctrl+Alt+V`，未配置唤醒词时仍可用）。
- `core/voice/engine.py`：`VoiceAssistantService` 主引擎（常驻麦克风、预卷缓冲、VAD、本地 ASR、试唤醒、去重、重连、事件日志）。

**新增前端与测试**：
- `src/pages/VoicePage.tsx`：语音助手管理页（顶部导航新增「语音」）。
- `tests/test_voice_assistant.py`：全隔离单元测试与 HTTP 端到端测试（不触碰 `D:\EDCA_Desktop_Data`）。

**最小修改文件（均已备份）**：
- `core/daemon.py`（挂载 `self.voice`、`app.close()` 回收及 `/api/voice/*` 路由）
- `src/api/edcaClient.ts`（新增 `voice*` 接口封装）
- `src/App.tsx`（顶部导航增加「语音」入口并渲染 `VoicePage`）
- `requirements.txt`（追加 `sherpa-onnx`、`sounddevice`、`pypinyin`）

**本地模型（`models/voice/`）**：
- `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`（中英双语 3M Zipformer KWS，使用 `int8` encoder/joiner + `tokens.txt` + `en.phone`）
- `sherpa-onnx-paraformer-zh-small-2024-03-09`（离线中文轻量 ASR，`model.int8.onnx`）

## 三、启动与回滚说明

### 加载新版后台服务
当前已在运行的旧后台守护进程（`PID 2776 / 24720`）不会自动热重载 Python 代码：
1. 在 EDCA 界面「设置 → 彻底退出 EDCA 后台服务」（或重启电脑/任务管理器结束旧 `pythonw.exe -m core.daemon`）。
2. 双击桌面图标 `EDCA Desktop v0.9` 重新启动，顶部导航即可看到「语音」。

### 一键回滚
将 `D:\EDCA_Desktop_Release\backups\voice_assistant_20261219_183623\` 下的 5 个文件覆盖回工程原位置，删除 `core\voice\`、`src\pages\VoicePage.tsx`、`tests\test_voice_assistant.py` 与 `models\voice\`，然后重新执行 `npm.cmd run build` 并重启后台服务。

## 四、待实测项（需真人/实机环境确认）

- 真人喊话实测：自定义中文/英文唤醒词在安静与日常背景噪声下的唤醒率、误唤醒率及同音误识别表现。
- 自然熄屏长时稳定性测试：接电开盖，在自然熄屏后 1、10、30 分钟分别记录麦克风帧数、识别结果、是否意外亮屏、首声延迟与资源占用。
- MiniMax 真实付费接口联调：用户自行在「API 语音」填入有效 API Key 后实测音色试听、流式首声延迟与额度/断网提示。
- Antigravity / DSH 实际登录后端到端只读任务联调；WorkBuddy 若官方后续提供外部 CLI 入口再行接入。
