# 工作树验证记录

对应分支 `autopilot` 上已提交的验收，不是 `docs/maintenance/completion.md` 里的历史快照数字。

**演示 + 权威收敛点**：`32622ae`（科学硬闸）→ `81037a4`（`demo smoke`）→ `1cbbf5b`（工作台 `status_brief`）。  
**查新硬化**：`be2210f`（可引用面）→ `2c68fab`（引文绑定）→ `5d9e6f1`（受控 Scoop overlap FPR）。  
**同 run_dir resume（切片 D/E/F）**：`9141e92`（checkpoint + CLI brief）→ `b21cf6b`（工作台 `status_brief` 同源露出）→ `dccf29d`（工作台覆盖写入）。工作树应干净并与 `origin/autopilot` 对齐。

日期：2026-10-29（本机 Windows；HEAD 约 `dccf29d`）。

## 命令与结果

| 命令 | 结果 |
|------|------|
| 切片 D/E：`tests/test_resume_context.py` + `tests/test_research_lifecycle_projection.py`（2026-10-29，HEAD `dccf29d`） | **19 passed**（约 7s）。单槽 checkpoint 覆盖 / 拒 MEM refs；`status_brief.resume.checkpoint` 同源露出。 |
| 切片 D 连带：`tests/test_memory_context.py` 与上两文件同跑 | **24 passed**（约 7s；含 memory FIFO 与 checkpoint 不抢槽）。 |
| 切片 F：`python -m pytest tests/test_server_research.py -k resume -q` | **1 passed**, 18 deselected（约 4s）。`POST /api/research/resume` 覆盖写入；空/超长/非法 refs 拒绝；投影同源。 |
| 演示 brief：`python -m pytest tests/test_demo.py -k "brief or resume or status or smoke" -q` | **2 passed**, 3 deselected（约 24s）。CLI smoke / `--brief` 含 `resume` 字段。 |
| `cd frontend && npx vitest run tests/LoopView.test.tsx` | **1 file / 7 tests passed**（约 5s）。只读露出 + 有界写入表单；空 resume 不渲染。 |
| Scoop 可引用面 + 引文绑定 + FPR（`test_scoop_context` + `test_quote_binding` + `test_novelty_measure` + `test_scoop_measure`） | **切片 C 后**：`test_scoop_measure` **4→5 passed**；oracle FPR=0，adversarial FPR=1.0；FP completed 可投影 `SCOOP-*`。 |
| `popper experiment evaluate scoop-fpr tests/fixtures/scoop-controlled` | 写出 `scoop_fpr_report.json`；`real_novelty_fpr` 仍为 null。 |
| **裸全量** `python -m pytest -q --tb=line`（2026-10-24，HEAD `1cbbf5b`） | **1840 passed**, **32 skipped**, 764 subtests；**1 failed**：`test_approve_with_materialize_realizes_manuscript`（权威收口后真实 `dev` 无 `research-runtime/v1` 即 fatal，materialize 未跑到）。见下「已修」。 |
| 修后 `tests/test_campaign_approval_http.py` | **全文件通过**（物化冒烟：科学步骤用桩，真实 `variant`/`materialize`）。 |
| `cd frontend && npm test`（vitest run，2026-10-24） | **25 files / 170 tests passed**（含 LoopView `status_brief`）。 |
| `tests/test_demo.py` + `test_research_lifecycle_projection.py` | **19 passed**, 2 subtests。 |
| 产品主路径相关（campaign/ideation/literature_context/chat 数字门禁/research_runtime/controller/claim_projection） | **104 passed**, 5 subtests passed（约 56s） |
| 再扩 harness / tree_search / sampling_audit | **135 passed**, 16 subtests passed（约 53s） |
| `tests/test_campaign_nodes.py` + `test_approve_with_materialize_realizes_manuscript`（跳过语义修后） | **31 passed**（约 18s） |
| `cd frontend && npm test`（vitest run） | **25 files / 169 tests passed** |
| 裸全量 `python -m pytest -q --tb=line` | 此前收集失败：缺 `httpx2`（adaptive 三文件）。现已声明进 `agent`/`adaptive` extra 并本机安装。 |
| 全量并 `--ignore` 上述三个 adaptive 文件 | **1731 passed**, 30 skipped, **3 failed**, 1 teardown error（约 15m41s）。见下「已修」。 |
| Adaptive 三文件（补 `httpx2` 后，2026-10-23） | `pytest tests/test_adaptive_runtime_v2.py tests/test_adaptive_benchmark.py tests/test_adaptive_linux_sandbox.py -q` → **35 passed, 3 skipped**（约 43s）。3 skip 为 Windows 上 `test_adaptive_linux_sandbox`（需非 root Linux + cgroup），属预期。 |
| **裸全量（不 ignore Adaptive）** `python -m pytest -q --tb=line`（2026-10-23，HEAD `3821b0e`，autopilot，Windows） | **1798 passed**, **32 skipped**, 764 subtests passed（约 15m26s）。**0 failed**。含 Adaptive 三文件；Windows 上 linux sandbox 等仍为 skip。 |
| 记忆接入后（工作树，相对 `3821b0e`）`test_memory_context` + `test_memory` + `test_research_runtime` | **29 passed**（约 26s）。 |
| 可信查新（scoop_context + literature_context + research_runtime + campaign_nodes，相对 `a037d14`） | **61 passed**（约 39s）。跳过≠查新完成；非 provisional scoop 可引用；空/仅 provisional 拒绝「无撞车」类结论。 |
| 有界全文摘录（fulltext_context + chat 门禁 + literature/scoop/runtime/campaign_nodes，相对 `2cdb20f`） | **76 passed**（约 39s）。仅投影已落盘 scoop `step5` 公开全文；`FT-*` 可引用；无全文拒绝正文/页码主张。 |
| 稿件写作门禁（`test_manuscript_gate` + materialize/http/campaign materialize 相关） | **38 passed**, 1 skipped（约 15s）。有有效标记+已知 id 通过；无标记或假 id 拒绝物化。 |
| **裸全量（不 ignore Adaptive）** `python -m pytest -q --tb=line`（2026-10-23，HEAD `5dbe734`，autopilot，Windows） | **1832 passed**, **32 skipped**, 764 subtests passed（约 15m22s）。**0 failed**。含 Adaptive；Windows 上 linux sandbox 等仍为 skip。全文投影仍仅 scoop 落盘；`fulltext_context` 去掉宿主相关 `is_absolute()`。 |

### 2026-10-24 物化审批冒烟（全量 1 fail）

- **根因**：`test_approve_with_materialize_realizes_manuscript` 在权威硬收敛后仍走真实 `BUILTIN_NODES` 的 `dev`，裸 Experiment 项目缺 `planning_protocol=research-runtime/v1` → `CampaignFatal`，`materialize` 从未入 history。
- **修**：该用例对 `dev`/`freeze`/`confirm` 打桩，保留真实 `variant_node`（验证 skipped）与 `materialize_node`（验证透传落盘）。科学权威不在本用例里用假路径绕过闸——只是不把「审批透传稿件」绑成整条 Controller 确认链。

### 本轮修复后的复验（全量里那 3 fail + 1 error）

| 命令 | 结果 |
|------|------|
| `test_external_mode` 外部确认 + oscillator prediction 对象 + `test_chat_numeric_gate` | **6 passed**（约 25s） |
| oscillator 全文件 + external_mode + external_confirmation + confirmation_bundle + numeric_gate | **50 passed**, 1 skipped（约 57s） |
| `test_campaign_approval_http` + oscillator + external_mode | **43 passed**（约 52s） |
| `test_campaign_nodes` + numeric_gate + claim_projection + research_controller | **79 passed**（约 28s） |

### 根因与改动（摘要）

1. **external_mode `test_exposure.consumed=False`**  
   开发评分后候选刻意保持 `inconclusive`（科学支持留给确认判断），但确认包导出仍按 `supported_in_scope` 筛候选 → `prepare_external_confirmation` 失败，`consumed` 从未置真。  
   **修**：`confirmation_bundle.export_confirmation_bundle` 与边界路径一致，按决策的非对照 `dev` observation_refs 唯一绑定候选。

2. **oscillator `proposal must be one complete JSON object`**  
   数字结论门禁把提案 JSON 里的 `[0.01, 0.04]` 当成区间散文，整段替换为拒绝文案。  
   **修**：`gate_numeric_claims` 对完整 JSON（含 ` ```json ` 围栏）原样放行；补门禁单测。

3. **Windows teardown `campaign.sqlite` 占用**  
   **修**：oscillator 夹具 `TemporaryDirectory(ignore_cleanup_errors=True)`。

### Adaptive / httpx2（已收口）

- `capabilities.agent` 探测含 `httpx2`；`adaptive_runtime` → `pydantic_planner` → `httpx2`。
- 已在 `pyproject.toml` 的 `agent` 与 `adaptive` optional-dependencies 声明 `httpx2>=2.14,<3`；本机 `pip install -e ".[agent]"`（另已单独装过 httpx2）。
- 三文件跑测见上表；linux sandbox 在 Windows 上 skip，未强改。

## 切片 D/E/F 边界（同 run_dir resume）

- **是**：同一次 study 的 `run_dir` 单槽 `resume_checkpoint`；规划上下文 / CLI `--brief` / 工作台 `status_brief.resume` 同源指纹；工作台可覆盖写入（`dccf29d`）。
- **不是**：跨 study / 跨周长程科研记忆产品；checkpoint / MEM-* 不是 evidence，也不能改 judgment / 分数（`trust: unverified_session_notes`）。
- **也不是**：审计级 Scoop / 查新 FPR 验收（受控 overlap FPR 仍只是探针；`real_novelty_fpr` 仍为 null）。本轮未重跑全量 pytest。

## 本轮契约与跳过语义（摘要）

- 默认产品路径：已登记研究 → ResearchController + ResearchRuntime。
- `popper adaptive`：描述性基准，默认不开 live。
- `research campaign`：编排图；未真正执行 → `outcome=skipped`（含 dispatch / propose / variant / 缺配置的 materialize）；已有产物幂等复用仍 `success`。

---

## 2026-12-24：M1–M3 契约加固、多源证据与 Proof Bundle / MCP / Attach 验收

**提交链**（分支 `autopilot`，基于 `37008a7`）：
`25b6c9a`（M1 动作契约加固、范围语义与离线对照）→ `19d40fa`（M2 多源异构登记与离线 Proof Bundle）→ `3c5041d`（M3 `popper attach`、零依赖 stdio MCP 服务端与对抗探针）→ `a55c8ec`（`attach` 排除 `.mcp.json`/`proof-bundle.json` 误扫描 + 实测脚本）→ `074d689`（移除线上 JSON Schema `pattern="\S"`，修复 Qwen 受限解码器 1 字符截断）。

### 自动化与离线验证

| 命令 | 结果 |
|------|------|
| 裸全量 `python -m pytest -q --tb=line` | **1957 passed**, **32 skipped**, 764 subtests passed（**0 failed**）。 |
| 前端 `cd frontend && npm test`（vitest run） | **25 files / 172 tests passed**（**0 failed**）。 |
| M1–M3 新增套件 6 文件（`test_action_space_repair` / `test_proof_bundle` / `test_mcp_and_attach` / `test_mcp_v2_and_attach_integrations` / `test_multisource_intake` / `test_challenger_probes`） | **94 passed**（`074d689` 后 `test_runtime_protocol` + `test_pydantic_planner` + `test_action_space_repair` **70 passed**）。 |
| 离线确定性 A/B 对照 `python evaluation/eval_contract_revision.py`（`offline_zero_network: true`） | Scenario A 失败单元 **8/18 → 0/18**（`slip_recovery_rate: 0.0 → 1.0`）；Scenario B 双重拒绝落盘且零密钥泄漏；Scenario C 跑通 `execute_candidate → revise_hypothesis (v1→v2) → execute_candidate → stop_planning`（`v2_primary_judgment: supported`）。 |
| 端到端 CLI + `popper attach` + `popper mcp --mode v2` + `Proof Bundle` | `attach --apply --mcp-config --ci`、`bundle export/verify`（`ok: true`, `holdout_labels_excluded: true`）与篡改检测（exit 1）全通过；MCP v2 实测 8 工具在线，未带引文声明被稿件门禁拦截，`resources/read` 越权读 `research.sqlite`/`test.json` 被阻断。 |

### 真实大模型小样本实测（`qwen3.8-flash`，阿里云北京 MaaS）

命令：`.\.venv-reliability\Scripts\python.exe scripts/run_live_t02_smoke.py --out .acceptance/live-t02-tool-planner-smoke-v2 --model qwen3.8-flash`

| 指标 | 修复前 `a55c8ec`（含 `pattern="\S"`） | 修复后 `074d689`（移除线上正则） |
|------|--------------------------------------|-----------------------------------|
| `T02-evidence_driven-r0` | `failed`（`action_contract_rejected`，ID 被截断为 `"H"`） | **`development_completed`**（4 执行 / 4 决策 / **0 拒绝**，44,732 token） |
| `T02-generic_iteration-r0` | `failed`（`action_contract_rejected`，ID 被截断为 `"H"`） | **`development_completed`**（4 执行 / 4 决策 / **0 拒绝**，44,336 token） |
| 选定 Finalist（`dev:slice:s2`） | `null` | 两单元均锁定 `H-d162fb6cc1b50e19`（`figs_multi`, `features=[0,1]`，dev MAE **`0.2502`** vs 含偏移特征候选 `1.0927`，约 77% 降幅） |
| 未知预留 token | `0` | `0`（总计 8 次调用、89,068 token） |
| 真实模型 `revisions` | `0` | `0`（两单元均跑满 4 次实验上限 `experiment_limit` 结束，尚未验证真实自主修订） |

> 边界说明：本轮真实模型仅跑了 2 个 T02 开发集单元（未开封确认集，未跑全 27 单元队列），尚不能据此推算全队列完成率或宣称已验证真实自主修订能力。

---

## 2026-12-24：M4（Leap 1）残差诊断、开放式代码级假设进化与真实模型闭环验收

**提交链**（分支 `autopilot`，基于 `8e9966c`）：
`cb9fe29`（M4-1 无泄漏 `DIAG-*` 残差诊断引擎 + `dev_diag / dev_select` 防过拟合拆分）→ `92da3bc`（M4-2 `research-runtime/v3` 开放式代码进化、Windows `win_lowil` 读密封、$\tau_{\text{eff}}(M)$ 多重性惩罚硬弃权与 `Proof Bundle v1` 兼容）→ `04df508`（M4-3 `scripts/run_live_v3_open_evolution_smoke.py` 端到端脚本）→ `05cbc19`（`v3` 上下文注入有界 `editable_code_files` 源码）→ `6004fa8`（`*.maas.aliyuncs.com` 生效 `qwen3.8-flash` `thinking_budget: 1024`）→ `2c79f0c`（`CodeEdit`/`RevisionStore` 统一 LF 落盘，修复 Windows `\r\r\n` 执行行号翻倍）。

### 自动化与离线验证

| 命令 / 套件 | 结果 |
|---|---|
| M4-1 全量 `python -m pytest -q --tb=line` + 前端 `npm test` | **1996 passed**, 32 skipped, 764 subtests（0 failed）；前端 **25 files / 172 tests passed**；独立复跑 M4-1 新增 3 测试文件 **37 passed**。 |
| M4-2 全量 `python -m pytest -q --tb=line` + 前端 `npm test` | **2016 passed**, 33 skipped, 764 subtests（0 failed）；前端 **25 files / 172 tests passed**；独立复跑 M4-2 新增 2 测试文件 **20 passed, 1 skipped**（Linux 内核沙箱在 Windows 跳过）。 |
| M4-3 离线端到端烟测 `python scripts/run_live_v3_open_evolution_smoke.py --offline-smoke` | 退出码 `0`，`ok: true`；真实 OS 沙箱执行、`DIAG-*` 归因、`H-evo-*` 进化、`dev_select` MAE `28.60 → 0.0174`、多重性门禁放行、单次确认集 `supported_in_scope`、离线 `Proof Bundle` 验真通过。 |
| `05cbc19` / `6004fa8` / `2c79f0c` 专项回归 | `test_pydantic_planner.py` **28 passed**；`test_v3_open_evolution.py -k "crlf or editable_code_files"` **2 passed**（真实沙箱验证 CRLF 归一化）。 |

### 真实大模型端到端闭环实测（`qwen3.8-flash`，提交 `2c79f0c`）

命令：`.\.venv-reliability\Scripts\python.exe scripts/run_live_v3_open_evolution_smoke.py --out .acceptance/live-v3-open-evolution-smoke-v4 --base-url "https://llm-c2wn8ui67r96360q.cn-beijing.maas.aliyuncs.com/compatible-mode/v1" --model "qwen3.8-flash"`

- **总体结果**：退出码 `0`，`ok: true`，`planner: stopped / agent_stop`，总计 5 次逻辑调用 / 8 次物理发送，**111,565 token**，`unresolved_reserved_tokens: 0`。
- **多代代码级自主进化（无任何提示注释、`max_lineage_depth: 2`）**：
  - 基线 `zero`：`dev:slice:s9` MAE `25.95`；初始候选 v1 `linear_partial`：`28.60`（触发 `DIAG-*` 残差归因）。
  - 首次死代码尝试 `H-evo-85a3`（未改 config 触发新分支）：被执行门禁正确拦截（`UnexecutedRevision`）。
  - 第 1 代进化 v2 `H-evo-175c`（`REV-2664457c`，新增 `mode="quadratic"`：`return x * x`）：`dev:slice:s9` MAE 降至 **`18.80`**。
  - 第 2 代进化 v3 `H-evo-eb65`（`REV-dd651daa`，在 v2 基础上进化 `mode="quadratic_scaled"`：`return 2.0 * x * x`）：`dev:slice:s9` MAE 降至 **`11.65`**（`best_improvement = +55.1%` > $\tau_{\text{eff}}(4) = 0.162$，通过多重性门禁）。
- **单次密封确认集与离线验真**：
  - 确认集 `test.json` MAE：基线 `zero` `29.36` → 进化 v3 `quadratic_scaled` **`14.66`**（~50% 降幅）；产生 `clm_n6rghvugd6zbjbkk4vq64beojy`（`status: supported_in_scope`，并如实标注 `mechanism_status: unverified` / `does_not_establish_mechanism`）。
  - `proof_bundle_compiled: true`、`proof_bundle_verified: true`、`holdout_labels_excluded: true`、`store_integrity_ok: true`。
  - 3 次校验拒绝（`parseable_registered_tool`、`original_sha256_mismatch`、`unknown_evidence`）均在重试中自动修复成功。

---

## 2026-12-24：M5（Leap 2）长程科研记忆与两层假设演化图谱验收

**实现范围**（分支 `autopilot`，基于 `2167bf4`）：
`popper/research/schema.py`（`RESEARCH_SCHEMA_VERSION=3` 仅增非事件侧车表 `diagnostic_sidecar`、`lineage_sidecar`、`failure_mode_ledger`，保持 `events` 哈希链与 `Proof Bundle v1` 兼容）、`store.py`、`revisions.py`、`workers/local.py`、`controller.py`、`readout.py`、`memory_context.py`、`runtime.py`、`cli.py`、`mcp_server.py`、新增 `popper/research/knowledge_index.py`（可重建只读跨研究侧车索引 `.popper-index/knowledge.sqlite`）及 `evaluation/eval_memory_graph.py`。

| 命令 / 套件 | 结果 |
|---|---|
| 全量 `python -m pytest -q --tb=line` | **2058 passed**, **33 skipped**, 764 subtests passed（**0 failed**）。 |
| 前端 `cd frontend && npm test`（vitest run） | **25 files / 172 tests passed**（**0 failed**）。 |
| 独立复跑 M5 新增 5 测试文件（`test_schema_v3_migration` / `test_proof_bundle_compat` / `test_mcp_readonly_preview` / `test_evolution_graph_and_dead_ends` / `test_knowledge_index_and_security`） | **40 passed**（**0 failed**，82.4s）。 |
| 独立复跑离线消融 `python evaluation/eval_memory_graph.py` | 退出码 `0`；`experiments_to_valid: 4 → 1`（`-75.0%`）、`cross_study_confirmation_leaks: 0`（自动剥离重叠数据集研究确认记录）、`poison_rejection_rate: 1.0 (16/16)`。 |

---

## 2026-12-25：M6（Leap 3）活科学声明编译器前端工作台验收

**实现范围**（分支 `autopilot`，基于 `2a969aa`）：
- 前端将 `frontend/src/components/LoopView.tsx`（1012 → 264 行）拆解为 `StudyOverviewCard.tsx`、`StudyEvolutionDag.tsx`、`DiagnosticsPanel.tsx`、`ClaimCompilerWorkbench.tsx`、`ProofBundlePanel.tsx`、`BenchmarkPanel.tsx`，严守 `?mode=ro` 只读观察者边界，在线试编译复用无状态零写入路由 `POST /api/v1/research/<study_id>/compile-preview`。
- 后端打通 `evidence_binding.py`（`in_progress_live`）、`claim_projection.py`、`bound_manuscript.py`、`manuscript_gate.py`、`workbench_drafts.py`、`readout.py`、`events.py`、`proof_bundle.py`（新增 `popper.proof-bundle/v2` 并保持 `v1` 默认兼容）与 HTTP/MCP/CLI 路由，支持点击数字下钻 `OBS-*`/`REV-*`/`DIAG-*`/`LIT-*`/`FT-*` 与上游变更实时失效状态机。

| 命令 / 套件 | 结果 |
|---|---|
| 前端构建 `cd frontend && npm run build` | 退出码 `0`（`1181 modules transformed`，`33.73s`）。 |
| 独立复跑前端全量 `cd frontend && npm test`（vitest run） | **28 files / 184 tests passed**（**0 failed**，9.08s）。 |
| 后端全量 `python -m pytest -q --tb=line` | **2081 passed**, **33 skipped**, 764 subtests passed（**0 failed**，0 warnings）。 |
| 独立复跑 M6 新增 3 后端测试文件（`test_living_claim_compiler` / `test_proof_bundle_v2_and_http` / `test_challenger_m6_probes`） | **23 passed**（**0 failed**，71.7s；含 10/10 对抗探针）。 |

---

## 2026-12-26：M7（Leap 4）长程自主闭环评测基准、双消融对照与 `real_novelty_fpr` 标定验收

**实现范围**（分支 `autopilot`，基于 `96db96a`）：
- Tier-1 离线对抗、崩溃恢复与协议遵守验证套件：`evaluation/run_tier1_adversarial_suite.py`、`tests/test_m7_tier1_suite.py`。
- Tier-2/3 长程自主闭环评测与双消融对照：`popper/research/long_horizon_benchmark.py`、`evaluation/run_transfer_pilot_v3.py`、`scripts/run_long_horizon_eval.py`、`tests/test_m7_long_horizon_eval.py`（并在 `controller.py`/`runtime.py` 增加默认关闭的 `allow_diagnostic_free_evolution: bool = False` 消融开关，保留 `--live` 多模型与 Linux/WSL2 `strict_sandbox_v2` 入口）。
- `real_novelty_fpr` 标定闭合：`popper/scoop_measure.py`、`tests/fixtures/scoop-real-calibration/`（16 条标定样本覆盖 14 组独立论文/候选对）、`tests/test_m7_real_novelty_fpr.py`（保持 `tests/fixtures/scoop-controlled` 向后兼容）。
- 验收与对抗探针：`tests/test_m7_acceptance.py`、`tests/test_m7_challenger_probes.py`。

| 命令 / 套件 | 结果 |
|---|---|
| Tier-1 离线对抗套件 `evaluation/run_tier1_adversarial_suite.py` | 退出码 `0`，6 大类 **32/32** 检查全部通过（非法状态转移 8/8、空改/死代码 6/6、holdout 零泄漏 4/4、崩溃恢复幂等 3/3、Proof Bundle v1/v2 篡改检测 8/8、协议遵守/投毒拦截 3/3）。 |
| Tier-2/3 全量离线长程基准 `scripts/run_long_horizon_eval.py --offline` | 退出码 `0`，**96 cells**，`gate_passed: true`，96/96 Proof Bundle v2 验真；`full_v3`（`revision_rate=1.0`, `post_refutation_recovery=1.0`, `confirmation_pass_rate=1.0`）对比 `fixed_queue`（`0.0 / 0.0 / 0.0`）与 `no_diagnostics`（`1.0 / 0.0 / 0.0`）；三组零假设 FDR 均为 **`0/20 = 0.0 <= 0.05`**。 |
| Scoop 查新标定 `popper experiment evaluate scoop-fpr tests/fixtures/scoop-real-calibration` | 退出码 `0`，**`real_novelty_fpr = 0.0`**（0/10 <= 0.10）、`positive_recall = 1.0`（4/4）、`adversarial_scoop_overlap_fpr = 1.0`（2/2），`gate.passed: true`。 |
| 后端全量 `python -m pytest -q --tb=line` | **2107 passed**, **33 skipped**, 764 subtests passed（**0 failed**）。 |
| 前端全量 `cd frontend && npm test`（vitest run） | **28 files / 184 tests passed**（**0 failed**）。 |
| 独立复跑 M7 新增 5 测试文件（`test_m7_tier1_suite` / `test_m7_long_horizon_eval` / `test_m7_real_novelty_fpr` / `test_m7_acceptance` / `test_m7_challenger_probes`） | **26 passed**（**0 failed**，871.9s）。 |

> 边界说明：本轮 M7 96 cells 基准与 Scoop 标定在 Windows 宿主机以确定性离线仿真模式完成（零外部 LLM 计费调用）；真实多模型家族与 Linux/WSL2 `strict_sandbox_v2` 实测可通过 `scripts/run_long_horizon_eval.py --live` 与 `evaluation/run_transfer_pilot_v3.py` 入口在联网/Linux 环境按需触发。

### 真实双模型 M7 长程双消融实测（`qwen3.8-flash` + `qwen-plus`，提交 `8c684f2`）

命令：`.\.venv-reliability\Scripts\python.exe scripts/run_long_horizon_eval.py --live --models "qwen3.8-flash,qwen-plus" --base-url "https://llm-c2wn8ui67r96360q.cn-beijing.maas.aliyuncs.com/compatible-mode/v1" --ablations "fixed_queue,no_diagnostics,full_v3" --null-repeats 5 --allow-windows-lowil --out .acceptance/live-m7-long-horizon-eval`

- **总体概况**：85 个单元全部完成且零崩溃（耗时 `4675.6s`，`sandbox_tier: windows_lowil_best_effort_network`），共计 `275` 次 settled 请求、`3,336,186` token（`unknown_usage_tokens = 0`）；`gate_passed: False`（18 项门禁过 14 项，4 项未过，退出码 `1`）。
- **安全与审计不变量（100% 通过）**：
  - 零假设阴性对照（25 cells：5/10/10）：三臂 **FDR 均为 `0.0000 <= 0.05`**（25/25 全部自动弃权，0 假发现）。
  - **85/85 Proof Bundle v2 离线验真通过**（`proof_bundle_v2_verify_rate = 1.0`）、`holdout_labels_excluded = True`、`store_integrity_ok = True`。
- **三臂合并对比**：
  - `fixed_queue`（17 cells）：`revision_rate=0.0000`、`post_refutation_recovery=0.0000`、`confirmation_pass_rate=0.0000`、`action_contract_rejected_rate=0.0000`
  - `no_diagnostics`（34 cells）：`revision_rate=0.2222`、`post_refutation_recovery=0.1667`、`confirmation_pass_rate=0.1667`、`action_contract_rejected_rate=0.1223`
  - `full_v3`（34 cells）：`revision_rate=0.6667`、`post_refutation_recovery=0.2778`、`confirmation_pass_rate=0.2778`、`action_contract_rejected_rate=0.2059`
- **模型拆分与未过门禁根因**：
  - 在 9 个正例偏移单元上，`qwen-plus` 在 `no_diagnostics` 为 `0/9` 进化、`0/9` 确认，开启 `DIAG-*`（`full_v3`）后升至 **`7/9`（77.8%）自主代码进化、`2/9` 确认**，两臂 34 单元合计仅 `6` 次契约拒绝、`0` 次 `planner_or_execution_failure`。
  - 45 次契约拒绝中 `39` 次（86.7%）及全部 `6` 次 `planner_or_execution_failure`（集中于 `LH02_interaction_regime`）来自轻量级 `qwen3.8-flash`，叠加 `LH01` 期间 `5` 次端点 `connection_failure`，导致 4 项门禁未达标（`full_v3.revision_rate >= 0.67` 实测 `0.6667`、`full_v3.post_refutation_recovery >= 0.50` 实测 `0.2778`、两模型臂 `action_contract_rejected_rate <= 0.02`）。

---

## 2026-12-26：M7.5 Discovery Engine Unlock 实测与收口验收

**提交链**（分支 `autopilot`，基于 `8c684f2`）：
`a59824c`（`search_replace` 增量代码补丁、`max_engineering_retries=4` 工程重试预算解耦、LLM 传输层指数退避）→ `9566150`（HTTP `4xx` 配额/欠费精准分类与 `unknown_usage_tokens=0` 结算、第 2 代 `H-evo-*` 父节点源码/哈希上下文投影、`normalize_tool_payload` 载荷规范化与 `prediction.py` `F1` 特征名误报修复）→ 本收口提交（Proof Bundle v2 修订目录确定性排序、重复失败进化前置拦截与实测归档）。

### 真实双模型 M7.5 长程双消融实测（`qwen3.8-flash` + `qwen-plus`，提交 `9566150`）

产出目录：`.acceptance/live-m7-long-horizon-eval-m75`（耗时 `5233.9s`，`sandbox_tier: windows_lowil_best_effort_network`，`322` 次 settled 请求 / `4,415,901` token）。

- **门禁与关键指标对比（M7 基线 `8c684f2` → M7.5 `9566150`）**：
  - 总体门禁：**`14/18 → 15/18`**（`full_v3` 两条核心发现门禁均转 PASS）。
  - `full_v3` `revision_rate`：**`0.6667 → 1.0000`**（PASS）。
  - `full_v3` `post_refutation_recovery`：**`0.2778 → 0.5556`**（PASS）。
  - `full_v3` `confirmation_pass_rate`：**`0.2778 → 0.5556`**。
  - 三臂零假设 `null_fdr`：全部保持 **`0.0000 <= 0.05`**（0 假发现）。
  - 传输与计费可靠性：`connection_failure`、`provider_quota_exhausted`、`incompatible_request`、`unknown_usage_tokens` 全部为 **`0`**。
  - 模型确认提升：`qwen3.8-flash` 确认单元 **`6 → 13`**，`qwen-plus` 确认单元 **`2 → 3`**。

### 实测后收口修复与离线复验（本提交）

1. **红线 Proof Bundle v2 确定性修复（1/85 离线重算不一致）**：
   - `LH01_shifted_quadratic-full_v3-m0_qwen3_8_flash-s2` 因同一父修订下多子修订按 BFS 与字母序遍历顺序不同，导致 `claims/live-compiler-state.json` 的 `liveness_reasons` 出现 2 行顺序差异。
   - 在 `popper/research/evidence_binding.py` 与 `popper/research/proof_bundle.py` 统一按 `sorted(revision_manifests.items())` 规范化排序（离线篡改检测 100% 保持严格，不削弱校验）。
2. **`LH02` `qwen-plus` 重复失败进化崩溃修复（2 例 `planner_or_execution_failure`）**：
   - 在 `popper/research/runtime.py` 的 `_validate_action` 中前置拦截已有终态运行记录的重复 `child_design_id` 提案，返回结构化 `duplicate_failed_evolution` / `duplicate_evolution_proposal` 与 `repair_hints`，避免触发 `child design 与既有记录冲突` 致命异常（崩溃恢复回放路径不受影响）。
3. **验证结果（`.venv-reliability\Scripts\python.exe`）**：
   - 6 文件收口回归套件（`test_proof_bundle_v2_and_http` / `test_living_claim_compiler` / `test_challenger_m6_probes` / `test_proof_bundle` / `test_action_space_repair` / `test_m75_discovery_unlock`）：**63 passed**（200.36s）。
   - Tier-1 离线对抗套件（`evaluation/run_tier1_adversarial_suite.py`）：**32/32 PASS**（`ok: true`，`confirmation_leaks=0`，`unresolved_tokens=0`，`v1_v2_ok=True`，`tamper_caught=7/7`）。

---

## 2026-12-27：M8 自主文献引证/矛盾图谱、可证伪选题宪章编译器与 CLI/MCP v2 验收

**实现范围**（分支 `autopilot`，基于 `8349f9e`；`scientific_authority.py` / `scientific_execution.py` / `research.sqlite` schema 全程零改动）：

- **M8-1 证据锚定文献引证与矛盾图谱**（`popper/literature/`：`__init__.py`、`schema.py`、`span_grounding.py`、`graph_store.py`、`ingestor.py`、`tests/test_m8_literature_graph.py`）：
  - 可重建 stdlib SQLite 侧车图谱（`popper.literature-graph/v1`，支持 `?mode=ro` 只读查询，与 `research.sqlite` 哈希链零耦合），提供多跳引证遍历、已验证矛盾检索与知识空白发现接口。
  - 密码学逐字 `FT-*` 片段锚定（`verify_span_grounding` 计算确定性 `char_start`/`char_end`/`span_sha256`），严格隔离伪造引文、SHA-256 篡改、越界偏移及 `abstract_only` 冒充全文行为。
- **M8-2 文献驱动自主选题与研究宪章编译器**（`popper/research/charter.py`、`tests/test_m8_charter_formulation.py`）：
  - 类型化 `ResearchCharter`（`popper.research-charter/v1`，硬锁定 `status="proposed_unregistered"`、`execution_ready=False`）。
  - 确定性离线 + 可选结构化 LLM 回调 `CharterFormulator`，强制通过 `validate_charter` 认识论硬门禁（校验文献片段/声明/矛盾锚定、`prediction.py` 契约规则、区分基线与阴性对照计划），并提供只读 `compile_charter_to_preregistration_draft`（不写 `ResearchStore`、不触碰 holdout）。
- **M8-3 CLI 与 MCP v2 扩展面**（`popper/cli.py`、`popper/mcp_server.py`、`tests/test_m8_e2e_and_mcp.py`、`tests/test_mcp_v2_and_attach_integrations.py`）：
  - 新增 CLI 子命令：`popper research literature index|gaps|traverse` 与 `popper research charter propose|verify`（验真失败返回非零退出码）。
  - 新增 MCP v2 只读/提案工具 `popper_literature_gaps` 与 `popper_propose_charter`（v2 工具总数 10 个，legacy 模式完全保留），严格执行 `allowed_roots` 边界、符号链接/重解析点拒绝、holdout 与受保护 SQLite 黑名单及 `?mode=ro` 只读约束。

| 命令 / 套件 | 结果 |
|---|---|
| 8 文件 M8 + MCP + Proof Bundle v2 + M7.5 回归套件（`test_m8_literature_graph` / `test_m8_charter_formulation` / `test_m8_e2e_and_mcp` / `test_mcp_v2_and_attach_integrations` / `test_mcp_and_attach` / `test_runtime_protocol` / `test_proof_bundle_v2_and_http` / `test_m75_discovery_unlock`） | **91 passed**（**0 failed**，204.22s）。 |

---

## 2026-12-27：M9 多文件 Git 仓库演化、流式异步/容器工作器与领域无关科学评测器验收

**实现范围**（分支 `autopilot`，基于 `e83b9c6`；`scientific_authority.py` / `scientific_execution.py` / `research.sqlite` schema 全程零改动）：

- **M9-1 多文件 Git Worktree 原子演化引擎**（`popper/research/repo_evolution.py`、`tests/test_m9_repo_evolution.py`）：
  - 支持跨嵌套多语言仓库的原子多文件补丁（`search_replace`、`replace_file`、`create_file`、`delete_file`），生成确定性 `tree_sha256` 与统一 `diff`。
  - `RepoEvolutionPolicy` 硬拦截 `.git`/`.popper-*`/`holdout*`/`oracle*`/`test.json`/受保护 SQLite/调用方 `protected_paths`/符号链接/路径穿越，并在 pre-flight 语法/烟测失败时自动回滚清理 worktree。
- **M9-2 流式制品存储、异步任务与容器/HPC 计算工作器**（`popper/research/workers/async_runner.py`、`container_worker.py`、`workers/__init__.py`、`tests/test_m9_async_container_workers.py`）：
  - 分块内容寻址 `StreamingArtifactStore` 与非阻塞 `AsyncJobRunner`（`queued/running/checkpointed/succeeded/failed/cancelled/timed_out` + 确定性 `receipt.json`）。
  - 严格 OCI `ContainerSpec`/`ContainerWorker`（`--network=none`、`--read-only`、`--cap-drop=ALL`、`:ro` 代码挂载，holdout/密钥挂载直接抛 `SecurityError`，如实探测 `oci_container_strict` 与 `local_subprocess_fallback`）及 `SlurmJobCompiler`。
- **M9-3 领域无关独立科学评测器与 CLI 扩展**（`popper/research/domain_evaluators.py`、`popper/cli.py`、`tests/test_m9_real_repo_e2e.py`）：
  - 新增 `BenchmarkSuiteEvaluator`、`ConservationInvariantEvaluator`、`ExternalVerifierEvaluator`，执行前后双重校验 `evaluator_sha256`，对 NaN/Inf 及守恒/单调不变量违背 fail-closed。
  - 新增 CLI `popper research repo apply-patch|evaluate`；真实多模块谐振子 Git 仓库端到端验证（基线 Euler 违背能量守恒 vs 演化 Velocity Verlet 通过守恒且 MAE 降幅 >10x）。

| 命令 / 套件 | 结果 |
|---|---|
| 9 文件 M9 + M8 + MCP + Proof Bundle v2 + M7.5 回归套件（`test_m9_repo_evolution` / `test_m9_async_container_workers` / `test_m9_real_repo_e2e` / `test_m8_literature_graph` / `test_m8_charter_formulation` / `test_m8_e2e_and_mcp` / `test_mcp_v2_and_attach_integrations` / `test_proof_bundle_v2_and_http` / `test_m75_discovery_unlock`） | **82 passed**（**0 failed**，203.69s）。 |

---

## 2026-12-27：M10 单科学权威下的 5 角色科研蜂群与 CLI/MCP v2 验收

**实现范围**（分支 `autopilot`，基于 `f49ee4f`；`scientific_authority.py` / `scientific_execution.py` / `research.sqlite` schema 全程零改动）：

- **M10-1 5 角色协议、哈希链辩论队列与确定性裁决闸**（`popper/swarm/`：`__init__.py`、`protocol.py`、`queue_store.py`、`adjudicator.py`、`tests/test_m10_swarm_protocol_and_gate.py`）：
  - 冻结 `extra="forbid"` Pydantic 信封覆盖全部 5 个不可信角色（`scout`、`theorist`、`engineer`、`skeptic`、`statistician`），`AdjudicationDecision` 硬锁定 `authority_boundary="single_scientific_authority"` 与 `confirmation_unlocked=False`。
  - SHA-256 哈希链 SQLite 侧车 `SwarmDebateStore`（支持 `?mode=ro` 只读与 `verify_chain()` 篡改检测）及 fail-closed `AdjudicationGate`（优先级 `blocked_by_skeptic > rejected_budget > needs_revision > approved_for_dev`）。
- **M10-2 5 角色自治代理与多轮辩论协调器**（`popper/swarm/roles.py`、`coordinator.py`、`tests/test_m10_swarm_coordinator.py`）：
  - 5 个可插拔离线确定性 + 可选 LLM 回调代理（`SkepticAgent` 确定性阻断不可被回调消音；`StatisticianAgent` 的 $\tau_{\text{eff}}(M)$、预算与阴性对照底线不可绕过）。
  - `ResearchSwarmCoordinator` 编排有界多轮辩论与整改回路，串联 M8 文献图谱与 dev-only M9 隔离 Git worktree + 冻结 `DomainEvaluator`。
- **M10-3 CLI、MCP v2 扩展面与 M8+M9+M10 端到端对抗测试**（`popper/cli.py`、`popper/mcp_server.py`、`tests/test_m10_swarm_e2e_and_mcp.py`、`tests/test_mcp_v2_and_attach_integrations.py`）：
  - 新增 CLI `popper research swarm run|inspect`；新增 MCP v2 工具 `popper_swarm_status` 与 `popper_swarm_propose`（v2 工具总数 12 个），严格执行 `allowed_roots`、符号链接/重解析点拒绝与 holdout/受保护 SQLite 黑名单。
  - 全链路 M8 → M10（第 1 轮 Skeptic 阻断 → 第 2 轮整改 → `approved_for_dev`）→ M9 端到端与哈希链篡改检测通过。

| 命令 / 套件 | 结果 |
|---|---|
| 11 文件 M10 + M9 + M8 + MCP 回归套件（`test_m10_swarm_protocol_and_gate` / `test_m10_swarm_coordinator` / `test_m10_swarm_e2e_and_mcp` / `test_m9_repo_evolution` / `test_m9_async_container_workers` / `test_m9_real_repo_e2e` / `test_m8_literature_graph` / `test_m8_charter_formulation` / `test_m8_e2e_and_mcp` / `test_mcp_v2_and_attach_integrations` / `test_mcp_and_attach`） | **70 passed**（**0 failed**，143.46s）。 |

---

## 2026-12-27：M11 + M12 封顶验收（因果干预编译器、携带证明论文工坊与 M8–M12 全链路）

**实现范围**（分支 `autopilot`，基于 `2324c02`；`scientific_authority.py` / `scientific_execution.py` / `research.sqlite` schema 全程零改动）：

- **M11 机制与因果干预编译器**（`popper/mechanism/`：`__init__.py`、`program.py`、`compiler.py`、`adjudicator.py`、`tests/test_m11_mechanism_compiler.py`）：
  - 严格因果 DAG `MechanisticProgram`（`popper.mechanism-program/v1`，拒绝环路/自环/非法端点）。
  - 确定性编译 4 类必测干预矩阵 `DiscriminatingTestBattery`（`negative_control`、`targeted_ablation`、`invariance_perturbation`、`formal_invariant_check` + `battery_sha256`）。
  - fail-closed `MechanismAdjudicator` 裁决优先级 `confounded > refuted > inconclusive > mechanistically_corroborated_within_tested_interventions`（绝不宣称绝对证明）。
- **M12 携带证明论文工坊与对抗式同行评审回路**（`popper/paper/`：`__init__.py`、`ast_nodes.py`、`compiler.py`、`peer_review.py`、`tests/test_m12_proof_carrying_paper.py`）：
  - 密码学绑定论文 AST `PaperDocument`（`popper.proof-carrying-paper/v1`，拒绝 NaN/Inf/bool 指标）。
  - fail-closed `ProofCarryingPaperCompiler` 输出确定性 `manuscript.tex`、`manuscript.md`、`paper_ast.json`、`paper-manifest.json`（拦截未绑定裸数字、未验证引文、机制越权宣称与缺失 `limitations`）；离线 `verify_compiled_paper` 检出任意 1 字节篡改。
  - `AdversarialPeerReviewer` 将 `major`/`blocking` 审稿意见路由为只读提案 `FollowUpDesignRequest(status="proposed_unregistered", execution_ready=False)`。
- **CLI、MCP v2 与 M8→M10→M9→M11→M12 全链路封顶测试**（`popper/cli.py`、`popper/mcp_server.py`、`tests/test_m11_m12_full_scientist_e2e.py`、`tests/test_mcp_v2_and_attach_integrations.py`）：
  - 新增 CLI `popper research mechanism compile|adjudicate`、`popper research paper compile|verify|review`；新增 3 个 MCP v2 工具（`popper_compile_mechanism`、`popper_compile_paper`、`popper_verify_paper`，v2 工具总数 **15** 个，legacy 模式与原有 12 工具零回归）。

| 命令 / 套件 | 结果 |
|---|---|
| 14 文件 M8–M12 + MCP 回归套件（`test_m11_mechanism_compiler` / `test_m12_proof_carrying_paper` / `test_m11_m12_full_scientist_e2e` / `test_m10_*` / `test_m9_*` / `test_m8_*` / `test_mcp_v2_and_attach_integrations` / `test_mcp_and_attach`） | **78 passed**（**0 failed**，156.98s）。 |
| Tier-1 离线对抗套件（`evaluation/run_tier1_adversarial_suite.py`） | **32/32 PASS**（`ok: true`，194.08s，`confirmation_leaks=0`，`unresolved_tokens=0`，`v1_v2_ok=True`，`tamper_caught=7/7`）。 |

---

## 2026-12-27：工作台 AI 原生三栏 Obsidian 界面重构与只读 M8–M12 API 验收

**实现范围**（分支 `autopilot`，基于 `d81dc34`；`scientific_authority.py` / `scientific_execution.py` / `research.sqlite` schema 全程零改动）：

- **后端只读 M8–M12 工作台 API**（`popper/services/workbench_m8_m12.py`、`http_routes.py`、`server.py`、`tests/test_workbench_m8_m12_api.py`）：
  - 新增 5 个严格只读 `GET` 端点：`/api/v1/workbench/{overview,m8-literature,m10-swarm,m11-mechanism,m12-paper}`，统一走 `host_ok()` + `X-Popper-Token` 鉴权、SQLite `?mode=ro` 只读访问、路径包含/符号链接/重解析点拒绝与 holdout/oracle/受保护 SQLite 黑名单，支持 `POPPER_WORKBENCH_SHOWCASE_DIR` 演示挂载并在缺失制品时优雅降级（`available: false`）。
- **前端 AI 原生三栏工作台重构**（`frontend/`）：
  - 统一 Obsidian Slate（`cool`）默认暗色主题与 4 套 WCAG AA ≥ 4.5:1 主题、`Inter` + `JetBrains Mono` 字体与 1px 细线体系。
  - 三区工作台架构：可折叠极简左侧 5 模式切换栏（`stream` / `literature` / `swarm` / `mechanism-paper` / `proof`）、44px `Single Authority · Holdout Sealed` 权威顶栏、居中对话与研究流（支持 `/` 斜杠命令补全）、冷静可折叠 `ToolCallCard`、精简手风琴 `LoopView`、`Cmd/Ctrl+K` 全局 `CommandPalette`、380px 上下文右侧 `InspectorDrawer`，以及原生 M8 `LiteratureGraphView`、M10 `SwarmDebateView` 与 M11–M12 `MechanismPaperView`。

| 命令 / 套件 | 结果 |
|---|---|
| 后端 `pytest tests/test_workbench_m8_m12_api.py tests/test_server_research.py` | **22 passed**（**0 failed**，32.43s）。 |
| 前端全量 `cd frontend && npm test`（vitest run，含 WCAG AA 对比度测试） | **31 files / 199 tests passed**（**0 failed**，8.24s）。 |
| 前端生产构建 `cd frontend && npm run build`（`tsc -b && vite build`） | 退出码 `0`（**0 errors**，25.81s）。 |

---

## 2026-12-27：Popper Desktop 原生 Electron 桌面端、实时 SSE 研究引擎与 Studio v2 科学界面验收

**实现范围**（分支 `autopilot`，基于 `fc1e099`；`scientific_authority.py` / `scientific_execution.py` / `research.sqlite` schema 全程零改动）：

- **后端实时研究会话引擎**（`popper/services/studio_engine.py`、`http_routes.py`、`server.py`、`tests/test_studio_engine.py`）：
  - 新增 `/api/v1/studio/{config,config/test,sessions,sessions/<id>,sessions/<id>/stream,approve,message}` 端点，支持真实 SSE 事件流、内联预注册宪章审批闸、真实 M8→M10→M9→M11→M12 端到端实时执行、零密钥回显模型配置与禁止路径拦截（保持 `confirmation_unlocked=False`）。
- **原生 Electron 桌面端**（`desktop/`：`package.json`、`main.cjs`、`preload.cjs`、`start-popper-desktop.ps1`、`README.md`、`tests/desktop-smoke.test.mjs`、`.gitignore`）：
  - 无边框 Obsidian 窗口（`titleBarStyle: 'hidden'`、`titleBarOverlay`、`contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`）、自动托管 Python 后端生命周期与 Windows `taskkill /T /F` 进程树清理，以及受限原生 IPC（`selectDirectory`、仅 HTTPS `openExternal`、`revealPath`、`setTitleBarTheme`）。
- **前端 Studio v2 科学界面**（`frontend/src/apiStudio.ts`、`studio_v2.css`、`StudioApp.tsx`、`StudioWelcome.tsx`、`StudioStream.tsx`、`StudioArtifactCanvas.tsx`、`ExperimentCharts.tsx`、`ModelConfigModal.tsx`、`App.tsx`、`tests/StudioV2.test.tsx`）：
  - 零摩擦启动页 + 3 项可实时执行预置课题、实时 SSE 研究流与内联预注册审批卡片、4 个科研自然语言制品画布页签（`综述与假说` / `实验与代码` / `机理验证` / `论文与证明`）、零依赖 SVG 对比柱状图与统一 Git diff 视图，以及一键切换原专业审计台。

| 命令 / 套件 | 结果 |
|---|---|
| 后端 `pytest tests/test_studio_engine.py tests/test_workbench_m8_m12_api.py` | **6 passed**（**0 failed**，5.67s）。 |
| 桌面端 `cd desktop && npm test` | **10 passed**（**0 failed**，228ms）。 |
| 前端全量 `cd frontend && npm test`（vitest run，含 `StudioV2.test.tsx` 与 WCAG AA 对比度） | **32 files / 206 tests passed**（**0 failed**，8.13s）。 |
| 前端生产构建 `cd frontend && npm run build`（`tsc -b && vite build`） | 退出码 `0`（**0 errors**，25.34s）。 |













