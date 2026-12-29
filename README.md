# Popper

**Popper**（`popper-research`，Pre-Alpha）是一个**本地优先、证据驱动的计算实验决策内核与受限 AI 科研 Agent 平台**。针对 AI 辅助科研中的幻觉、数据泄漏与结果不可复现问题，Popper 将 Agent 编排与科学评估解耦：**先登记可证伪预测，再密封开发集与确认集，由独立评估器裁定三态结论（`supported` / `refuted` / `inconclusive`），模型绝不能修改分数。**

能力边界详见 [docs/capability-boundary.md](docs/capability-boundary.md)，桌面端说明见 [desktop/README.md](desktop/README.md)。

---

## 核心架构与 Agent 设计

Popper 采用**「单科学权威内核 + 分层 Agent 编排 + 协议级门禁」**架构，避免将科研推理、代码执行与计分权威揉成不可审计的黑盒：

```text
React / Electron Studio  │  Python CLI  │  External Coding Agents (via stdio MCP)
                         ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  Agent 编排层（Orchestrator / Campaign / Swarm）                              │
│  · LangGraph + Pydantic-AI 状态图编排（dev / freeze / confirm / scoop）       │
│  · 多角色协作：Proposer / Reviewer / Swarm Debate / Agent 执行反馈循环        │
│  · 有界上下文与记忆：run_dir/memory、resume_checkpoint、LIT / SCOOP / FT 摘录 │
└───────────────────────────────┬──────────────────────────────────────────────┘
                                │ 强制经由 planning_protocol=research-runtime/v1
                                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  单科学权威内核（ResearchController + ResearchRuntime + Scientific Authority）│
│  · 确认集加密密封（cryptography）且仅允许打开一次，零保留集标签泄漏           │
│  · 独立评估器输出 supported / refuted / inconclusive，模型禁止写入分数        │
│  · 执行隔离：--trusted-local / --sandbox 双执行模式                           │
│  · 门禁与验真：数字结论门禁、稿件 claim/ev/ref 门禁、离线 Proof Bundle 验真    │
└──────────────────────────────────────────────────────────────────────────────┘
```

### 关键能力模块

- **受控多 Agent 编排与 Swarm 协作**：基于 `LangGraph`（SQLite Checkpoint）与 `Pydantic-AI` 构建 `Campaign` 编排图，支持假设提出（`proposer`）、代码变体生成、同行评审（`review`）与多视角辩论（`swarm`），并将所有科学写入收口至 `ResearchController` 授权闸。
- **反幻觉上下文与门禁体系**：
  - **查新与文献可引用契约**：仅已落盘且通过校验的 `LIT-*` / `SCOOP-*` / `FT-*` 摘录可进入规划上下文，禁止模型凭空声称“无撞车”或编造论文正文页码。
  - **有界会话记忆**：`run_dir/memory` 与单槽 `resume_checkpoint` 显式标记为 `unverified_session_notes`，不可覆盖独立评估器分数。
  - **稿件门禁（`claim / ev / ref`）**：导出含数字结论的稿件时强制校验 `[[claim:]]` / `[[ev:]]` / `[[ref:]]` 绑定，缺失或伪造 ID 直接拦截。
- **零依赖 stdio MCP 服务端（`popper mcp`）**：纯标准库实现 JSON-RPC 2.0 MCP Server（支持 `legacy` 与 `v2` 模式），允许外部 Coding Agent（Claude Code / Codex / Cursor 等）安全接入研究工作区，在协议层硬阻断原始确认集读取与越权写分。
- **可移植 Proof Bundle 离线验真**：支持将研究事件链、快照、`Observation`、`Judgment` 与 `Claim` 编译为离线 ZIP/目录包（可选 Ed25519 签名），在不暴露私有保留集标签的前提下独立复核。
- **全栈交互与桌面端**：提供 Python CLI、FastAPI + SSE 实时推理流、React 18 / TypeScript 三栏工作台（实验演化 DAG、Monaco 代码视图、Swarm Debate 与 Proof Bundle 面板）及沙箱化 Electron 桌面端。

---

## 技术栈

| 层级 | 技术选型 |
| --- | --- |
| **核心与 Agent** | Python 3.10+、Pydantic v2、LangGraph（SQLite Checkpoint）、Pydantic-AI、标准库 stdio MCP |
| **安全与验真** | `cryptography`（确认集密封与签名）、SQLite 事件链、沙箱执行隔离、Proof Bundle 离线验真 |
| **前端与桌面端** | React 18、TypeScript、Vite、Monaco Editor、SSE 实时流、Electron（`contextIsolation` + `sandbox`） |
| **质量与交付** | pytest（200+ 测试文件）、端到端验收脚本、`wheel` / `sdist` 标准打包 |

---

## 快速开始

### 1. 安装与离线冒烟验证

默认核心演示为已登记研究的完整证据闭环（`ResearchController` + `ResearchRuntime`）：

```powershell
python -m pip install -e .
popper demo smoke
```

或分步执行：

```powershell
popper demo init demo-ode --case ode-convergence
popper research init demo-ode demo-run
popper research run demo-run --trusted-local
popper research confirm demo-run --trusted-local
popper research status demo-run --brief
```

> `research run` / `confirm` 必须显式指定 `--trusted-local` 或 `--sandbox`；确认集只打开一次；判断三态为 `supported / refuted / inconclusive`（`inconclusive` 表示证据不足，并非运行失败）。

### 2. 启动桌面工作台（Electron）

```powershell
.\desktop\start-popper-desktop.ps1
```

### 3. 其他入口

- `popper research campaign`：多阶段 Agent 编排图（`dev / freeze / confirm` 强制走 `research-runtime/v1`）。
- `popper mcp --mode v2 --project .`：以受限 MCP Server 形式向外部 Agent 暴露研究上下文与 Proof Bundle 工具。
- `popper research bundle export|verify`：导出与离线验证 Proof Bundle。
- `popper adaptive`：描述性基准夹具入口（默认关闭 live，科学写入同样受单权威闸口约束）。
