# EDCA Desktop v0.9 快速上手与卸载说明

**大模型整理历史记忆**　从侧栏「整理」选择同空间会话或粘贴对话，预览后选本机大模型或复制给 AI，最后逐条勾选。参见 [历史记忆整理指南](MEMORY_CURATOR.md)。

1. 在 Windows 10/11 x64 构建机运行 `.\scripts\build_windows.ps1` 生成 `EDCA_0.9.0_x64-setup.exe`（仅当前用户安装，安装后最终用户无需配置 Python 或 Node）。
2. 打开后在欢迎页选择「先体验示例」（独立沙盒库，一键清空）或「连接第一个 Agent」。
3. 托盘随时可见：支持暂停 15 分钟、暂停到手动恢复、私密模式（同时停止发送记忆）、恢复与彻底退出（停止后台且不被 Hook 复活）。
4. 卸载前运行 `.\scripts\uninstall_cleanup.ps1`，精准撤销 EDCA 配置条目并保留用户后续独立修改，由用户明确选择保留或删除 `%LOCALAPPDATA%\EDCA` 数据。
