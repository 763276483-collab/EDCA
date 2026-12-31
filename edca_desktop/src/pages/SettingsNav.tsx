import React, { useState } from "react";
import {
  AudioLines, Boxes, Cpu, DatabaseBackup, Keyboard, Layers3, Monitor, Search, ShieldCheck, Type,
} from "lucide-react";
import type { SettingsTarget } from "../skydive/state";

export type SettingsKey = SettingsTarget | "general" | "maintenance" | "models" | "backup";
const items = [
  ["skydive-settings", AudioLines, "语音与控制", "AI助手 收音 模式 热词 唤醒词 免按键 连续对话 鼠标 口令 龙龙 麦克风"],
  ["skydive-appearance", Type, "悬浮外观", "AI助手 位置 字体 大小 颜色 回答框 输入条 批注 自动摆放 悬浮球"],
  ["skydive-model-config", Cpu, "模型设置", "AI助手 模型切换 连接 API 密钥 Codex MiniMax OpenAI 视觉模型"],
  ["skydive-permissions", ShieldCheck, "应用与权限", "AI助手 隐私 看屏 截图 截屏 外部视觉 控制 授权 白名单 仅指示 远程 MCP"],
  ["skydive-keys", Keyboard, "热键与设备", "AI助手 语音识别 F8 快捷键 兼容回退 便笺"],
  ["general", Monitor, "常规与外观", "主题 深色 浅色 启动 开机自启 后台 窗口"],
  ["maintenance", Layers3, "记忆维护", "融合工坊 已归档会话 历史 重整 整理 合并 备份 原文 导入"],
  ["models", Boxes, "离线模型", "小模型 存储 BGE UIE 按需 目录 路径 检索"],
  ["backup", DatabaseBackup, "备份与退出", "导出 JSON 示例沙盒 数据 后台 进程 服务"],
] as const;

export function SettingsNav({page, select}: {page: SettingsKey; select: (page: SettingsKey) => void}) {
  const [query, setQuery] = useState("");
  const words = query.trim().toLowerCase().replace(/ai\s+助手/g, "ai助手").split(/\s+/);
  const matching = items.filter(([, , label, tags]) =>
    words.every(w => (label + " " + tags).toLowerCase().includes(w)));
  function go(key: SettingsKey) {
    select(key);
    setQuery("");
  }
  return <nav className="settings-nav" aria-label="设置分区">
    <h2>设置</h2>
    <label><Search size={15}/><input type="search" placeholder="搜索设置" value={query} aria-label="搜索设置"
      onChange={e => setQuery(e.target.value)} onKeyDown={e => {
        if (!e.nativeEvent.isComposing && e.key === "Enter" && matching.length) go(matching[0][0]);
        if (e.key === "Escape") setQuery("");
      }}/></label>
    {(["AI 助手", "EDCA"] as const).map(group => {
      const list = matching.filter(([key]) => key.startsWith("skydive-") === (group === "AI 助手"));
      if (!list.length) return null;
      return <section key={group}>
        <h3>{group}</h3>
        {list.map(([key, Icon, label]) =>
          <button key={key} type="button" aria-current={key === page ? "page" : undefined} onClick={() => go(key)}>
            <Icon size={16}/>{label}
          </button>)}
      </section>;
    })}
    {!matching.length && <span role="status">找不到相关设置</span>}
  </nav>;
}
