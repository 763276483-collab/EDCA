# EDCA Desktop v0.9｜主流 Agent 兼容矩阵与接入说明

> **诚实标注原则**：开发沙盒为 Linux 环境且未安装真实桌面宿主，因此下表中各宿主在未完成 Windows 实机联调前均如实标注“待实测（模拟协议已通过）”或“当前不支持”；只有用户在实机完成真实协议握手与真实消息验证后，桌面端才会切换为“已验证”。

| 客户端 | 形态 | 首选接入通道 | 可查记忆 | 可主动保存 | 自动记用户 | 自动记回复 | 自动供上下文 | 特别约束 |
|---|---|---|---|---|---|---|---|---|
| **Gemini CLI** | CLI | 本地 MCP + `BeforeAgent`/`AfterAgent` | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 按轮次去重重试 |
| **Google Antigravity** | IDE/Agent | 本地 MCP + `PreInvocation`/`Stop` | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 需授权（默认按需查询） | 注入内容可能留宿历史，按用户轮次去重 |
| **Codex CLI** | CLI | 本地 MCP + `UserPromptSubmit`/`Stop` | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 处理 Stop 空回复，遵循信任审核 |
| **Codex 本地应用** | Desktop | 本地 MCP + `UserPromptSubmit`/`Stop` | 待实测 | 待实测 | 待实测 | 待实测 | 待实测 | 与 CLI 独立检测配置 |
| **Claude Code** | CLI | 本地 MCP + `UserPromptSubmit`/`Stop` | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 待实测（协议已测） | 过滤取消、错误及子代理事件 |
| **Cursor** | IDE | 本地 MCP + `beforeSubmitPrompt`/`stop` | 待实测 | 待实测 | 需授权 | 需授权 | 需授权 | 注入上下文可能留在历史 |
| **VS Code (Copilot)** | IDE | 本地 MCP + Agent Hooks | 待实测 | 待实测 | 需授权 | 需授权 | 需授权 | 遵循宿主工具信任弹窗 |
| **Claude Desktop** | Desktop | 本地 MCP 扩展 | 由 Agent 调用时生效 | 由 Agent 调用时生效 | 当前不支持 | 当前不支持 | 当前不支持 | 无原生对话 Hook |
| **OpenClaw** | Runtime | 本地 MCP + 插件事件 | 待实测 | 待实测 | 需授权 | 需授权 | 需授权 | 尊重私密会话标记 |
| **ChatGPT 普通聊天** | Web | 手动导入导出 JSON | 当前不支持 | 当前不支持 | 当前不支持 | 当前不支持 | 当前不支持 | 默认不开公网不建隧道 |
| **ChatGPT Work** | Work | 本地执行器 Hooks/MCP；云端需官方连接器 | 需授权 | 需授权 | 需授权 | 需授权 | 需授权 | 云端与本地分开核验 |

## 给普通用户的一句话说明
只要你的客户端支持本地事件钩子（如 **Gemini CLI、Codex CLI/桌面版、Claude Code**，以及开启授权后的 **Cursor、VS Code Copilot、OpenClaw、Google Antigravity**），在 EDCA 里点一次授权后，你像平时一样自然聊天，EDCA 就会在后台自动记下关键决定并在切换 AI 时自动递上相关记忆；像 **Claude Desktop** 这类仅支持 MCP 工具的客户端，只有在你或 Claude 主动调用“查记忆/存记忆”工具时才会生效；**ChatGPT 普通网页版**不承诺自动同步，可手动导出后导入 EDCA。
