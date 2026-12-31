import {
  AlignLeft,
  BookOpenText,
  CircleCheck,
  Filter,
  GitBranch,
  ListChecks,
  Sparkles,
  Wand2,
} from "lucide-react";

export const types = {
  clean: { label: "清理重复行", icon: Wand2, help: "去掉空行、首尾空格和重复行，保留原顺序。" },
  checklist: { label: "生成清单", icon: ListChecks, help: "把每一行变成可复制的 Markdown 待办事项。" },
  text: { label: "文本模板", icon: AlignLeft, help: "把变量和固定文字组合成新内容。" },
  filter: { label: "筛选行", icon: Filter, help: "只保留包含指定文字的行，区分大小写。" },
  ai: { label: "AI 处理", icon: Sparkles, help: "调用已安装的 AI 处理文本。每一步使用独立会话。" },
  condition: { label: "条件分支", icon: GitBranch, help: "根据上一步输出选择路径，跳到前面的步骤可以重试。" },
  review: { label: "人工确认", icon: CircleCheck, help: "运行暂停，你可以编辑内容后继续，也可以停止。" },
  brief: {
    label: "今日学习简报",
    icon: BookOpenText,
    help: "从本机经验中心读取今日简报。含此步骤的流程仅支持本地处理。",
  },
};
export type Kind = keyof typeof types;
export type Port = "yes" | "no";
export type Edge = { from: string; to: string; port?: Port };
export type Point = { x: number; y: number };
export type Layout = Record<string, Point>;
export type Node = {
  kind: Kind;
  title: string;
  id: string;
  text?: string;
  agent?: string;
  model?: string;
  yes?: string;
  no?: string;
  limit?: number;
};
export type Doc = {
  edges?: Edge[];
  positions?: Layout;
  name: string;
  description: string;
  steps: Node[];
  input: string;
  id?: string;
  version?: number;
  updated?: string;
  daily?: string;
};
export type Saved = Doc & { id: string; version: number; updated: string; daily: string };
export type Agent = { agent_type: string; display_name: string };
export const uid = () => crypto.randomUUID();
export function node(kind: Kind, extra: Partial<Node> = {}): Node {
  const defaults: Partial<Record<Kind, Partial<Node>>> = {
    text: { text: "{{prev}}" },
    ai: { text: "", agent: "codex", model: "" },
    condition: { yes: "next", no: "end", text: "", limit: 2 },
    review: { text: "核对上一步的结果，确认后继续。" },
    filter: { text: "" },
  };
  return { id: uid(), kind, title: types[kind].label, ...defaults[kind], ...extra };
}
export function cloneDoc(d: Doc): Doc {
  return {
    name: d.name,
    description: d.description,
    input: d.input,
    steps: d.steps.map((s) => ({ ...s })),
    ...(d.edges ? { edges: d.edges.map((e) => ({ ...e })) } : {}),
    ...(d.positions ? { positions: structuredClone(d.positions) } : {}),
  };
}
export const templates: Doc[] = [
  {
    name: "一分三 · 会议整理",
    description: "把同一份笔记分给三个步骤，分别提取决定、待办和风险，最后合并输出。",
    input: "决定 周五发布预览版\n待办 小周整理清单\n风险 需要补测小屏布局\n待办 小周整理清单",
    steps: [
      node("clean", { id: "notes", title: "整理会议笔记" }),
      node("filter", { id: "decisions", title: "会议决定", text: "决定" }),
      node("filter", { id: "tasks", title: "待办事项", text: "待办" }),
      node("filter", { id: "risks", title: "风险提醒", text: "风险" }),
      node("text", { id: "report", title: "汇总为会议纪要", text: "{{date}} · 会议纪要\n\n{{prev}}" }),
    ],
    edges: [
      { from: "$in", to: "notes" },
      ...["decisions", "tasks", "risks"].flatMap((id) => [
        { from: "notes", to: id },
        { from: id, to: "report" },
      ]),
      { from: "report", to: "$out" },
    ],
  },
  {
    name: "整理今日待办",
    description: "粘贴散乱的任务，自动去重，整理成带日期的清单。",
    input: "梳理需求\n完成原型\n梳理需求\n回顾测试结果",
    steps: [
      node("clean"),
      node("checklist"),
      node("text", { title: "添加日期与标题", text: "{{date}} · 今日待办\n\n{{prev}}" }),
    ],
  },
  {
    name: "每日学习回顾",
    description: "读取 EDCA 今日学习记录，生成一份带有复盘问题的简报。",
    input: "",
    steps: [
      node("brief"),
      node("text", { title: "添加复盘问题", text: "{{prev}}\n\n明天可以尝试哪一条经验？" }),
    ],
  },
  {
    name: "筛选待处理事项",
    description: "从多行记录中选出标有「待办」的行，交给你确认。",
    input: "待办  整理文档\n完成  需求确认\n待办  测试界面",
    steps: [
      node("condition", { title: "检查待办标记", text: "待办", yes: "next", no: "end" }),
      node("filter", { text: "待办" }),
      node("review"),
      node("checklist"),
    ],
  },
  {
    name: "多 AI 方案评审",
    description: "生成方案、人工核对，再由另一位 AI 评审。可自行更换模型。",
    input: "为一款本地笔记应用设计搜索功能。",
    steps: [
      node("ai", { title: "起草方案", text: "根据以下需求列出实施步骤、风险和验收条件。\n{{prev}}" }),
      node("review", { title: "核对方案", text: "确认方案的范围，删除不希望发送给下一位 AI 的内容。" }),
      node("ai", {
        title: "交叉评审",
        agent: "antigravity",
        text: "按原始需求评审方案，给出修订稿。只输出文字。\n需求：{{input}}\n方案：{{prev}}",
      }),
    ],
  },
  {
    name: "错题复习卡",
    description: "将题目和解题过程整理成复习卡，确认后可以存入记忆。",
    input: "请替换成题目、你的答案和参考答案。",
    steps: [
      node("ai", {
        title: "分析错因",
        text: "从以下材料识别错因，整理知识点、正确思路和一道自测题。材料不足时标明缺口。\n{{prev}}",
      }),
      node("review", { title: "确认复习卡", text: "检查推导和答案，可在此修订。" }),
    ],
  },
];
export function agentPrompt(description: string, available: string[]) {
  return [
    "只输出一个合法 JSON 对象，设计可复用的 EDCA 文本工作流。不要执行任务，不要调用工具，不要使用代码块。",
    '格式 {"name":"简短名称","description":"用途","steps":[{"id":"a","kind":"ai","title":"提炼要点","text":"总结以下材料\\n{{prev}}"}],"edges":[{"from":"$in","to":"a"},{"from":"a","to":"$out"}]}。',
    "画布按连线执行。$in 是输入，$out 是最终输出，两者都不放进 steps。每一步都必须从输入可达、能到达输出，不要形成环。可独立处理的任务尽量分支，分支共享同一输入。多个上游汇合时 {{prev}} 自动包含各路标题和结果。",
    '如需一分三再合并，定义 a,b,c,d,e 五个步骤，连线为 $in→a，a→b，a→c，a→d，b→e，c→e，d→e，e→$out。每条边用 {"from":"a","to":"b"} 对象。条件节点的出线另加 "port":"yes" 或 "port":"no"，两个出口都要有线。',
    "仅当用户指定步骤的执行者时为该步增加 agent 字段，必须从以下标识选择，其他情况省略：" +
      available.join("、"),
    "1 到 10 步，id 为不重复的英文字母，title 必填。只允许以下 kind。clean 逐行去重，checklist 清单，filter 保留包含 text 的行，text 用 text 字段做模板，review 人工检查，ai 文本模型写明 text 指令。变量 {{input}} 初始输入，{{prev}} 上一步输出，{{date}} 日期。第一步的上一步是初始输入。",
    "condition 判断上一步是否包含 text。brief 本机学习简报不能和 ai 混用。用户可另行设置每日时间。不要虚构联网、文件读写、发送或其他执行能力。有不支持的步骤时用 review 请用户手动操作并输入结果。",
    "设计需求如下，仅按此设计模板。不要把私人数据放进默认输入。",
    description,
  ].join("\n");
}
export const dateLabel = (iso?: string) => (iso ? iso.slice(5, 16).replace("T", " ") : "");
export const errText = (e: unknown) => (e instanceof Error ? e.message : "操作失败，请重试。");
