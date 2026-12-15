# EDCA v0.8 M1.3｜本地混合检索 + Hydrogen 单次回答实验工程包

本压缩包严格按《EDCA-v0.8-M1.3-Hydrogen (1).md》与《EDCA-Hydrogen-Reader (1).md》构建，完整保留未修改的同级旧工程 `edca_v08/` 与 `edca_v08_m1_2/`，并在 `edca_v08_m1_3/` 中提供**一键交给 Agent 部署运行**的全套代码、隔离协议、封存新题与只读复算脚本。

## 目录结构（对齐执行单第 9 节交付表）

```text
├── edca_v08/                          # 完整保留的 v0.8 基础工程（未改动）
├── edca_v08_m1_2/                     # 完整保留的 M1.2 向量化与双时间工程（未改动）
└── edca_v08_m1_3/                     # 本轮独立 M1.3 工程
    ├── README.md                      # 本文档
    ├── AGENT_DEPLOY_RUNBOOK.md        # 给执行 Agent 的一步步部署与隔离操作手册
    ├── config_m1_3.json               # B=256字符、Fixed-D、5条件、382上限与 seed=42 集中配置
    ├── deploy_agent.py                # 一键部署主控 CLI（init-check/prepare-retrievals/dispatch/status/score/recompute）
    ├── requirements.txt               # 本地 BGE 检索依赖
    ├── prompts/
    │   └── EDCA-Hydrogen-Reader.md    # Hydrogen 读题子代理唯一任务指令（原样封存）
    ├── data/                          # 仅父代理与评分端可见（Hydrogen 严禁访问）
    │   ├── regression_60_*.json       # 回归 60 题（保留兼容标注）
    │   ├── unseen_24_*.json           # 全新自审冻结的 12 组 / 24 道陌生配对挑战题 + 审校稿 + 审计报告
    │   ├── smoke_4.json               # 4 条独立冒烟题（含隔离金丝雀标记）
    │   └── fixed_splits.json          # seed=42 预固定 pilot_12 / remaining_48 / unseen_12 / H09 两分支
    ├── edca_m13/                      # 核心实现（快照V_t、Fixed-D封装、共享前缀打包器、Hydrogen协议与7阶段编排）
    ├── scores/                        # 三层评分(Cover/Shown/Grounded)、匿名盲评队列、聚类重采样与成本统计
    ├── recompute/                     # 只读复算校验器（快照一致、零泄漏、K2前缀不变、引用回溯、字符守恒）
    ├── tests/                         # 13 项本地边界单测（0 Hydrogen 调用）
    ├── manifest/                      # SHA-256 初始封存清单（seal_manifest_m1_3.json）
    └── retrieval/, requests/, predictions/, usage/  # 运行产物目录
```

请直接把本压缩包交给部署 Agent，并让它阅读 `edca_v08_m1_3/AGENT_DEPLOY_RUNBOOK.md` 开始执行。
