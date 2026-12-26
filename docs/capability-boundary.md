# 能力边界

包名 popper-research，状态 Pre-Alpha。这是本地优先的计算实验决策内核：先登记可证伪预测，密封开发集与确认集，由独立评估器计分，再给出 supported / refuted / inconclusive。确认集只打开一次。模型不能改分数。

**产品策略（故意保留）**：入口可以有 registered / adaptive / campaign 三种，**科学权威只有一条**（Controller + `scientific_execution` / 授权闸）。不把三套实现揉成一个巨类——对用户更好用，也更不容易改崩基准。

**演示冻结**：默认只演示已登记研究的证据闭环。一条命令：`popper demo smoke`（或逐步 `demo init` → `research init/run/confirm`，再用 `research status --brief` 读摘要）。工作台 `/api/research` 投影含同款 `status_brief`（`read_as` / 最新判断 / 完整性）；空 Study 引导对齐 `demo smoke` → `serve --research-run`。审计级查新 FPR、接第三方技能库、开放写论文、物理并类——故意延后。验收见 `docs/maintenance/working-tree-verification.md`。

## 现在能演示的

- 冻结计分任务上的开发循环，以及一次确认（离线冒烟：`popper demo smoke`）。
- 判断三态：supported、refuted、inconclusive；短摘要不会把 inconclusive 当成失败。
- FIGS 与 Adaptive 目前的结局是证据不足（inconclusive）。这不能当成新发现，也不能当成某种策略更优。
- 有界能力（均非开放 agent）：文献 / 查新 / 已下载全文摘录进规划且必须引用真实 id；会话记忆笔记；聊天数字结论门禁；稿件物化的 claim/ev/ref 门禁。

## 还不能当产品用的

- 通用文献阅读 agent（开放拉取 PDF、任意综述）
- 审计级可信查新（受控语料 FPR / 反证幻觉率验收产品）
- 关键词新颖性分数
- 占位语料
- 自动写论文 / 一键生成 Nature 全文（见下节：仅有 claim 门禁的稿件校验）
- 湿实验或理论证明
- 跨会话、跨周的长程科研记忆（停一周再接着读文献、续写项目叙事）

Ideation 的 novelty 与 `corpus_seed` 是非科学脚手架。没有真实检索近邻之前，默认不输出 novelty 数值分数。

## 查新（Scoop）：跳过≠完成，非 provisional 可引用

Campaign 的 scoop 步骤缺模型、非 trusted-local 或配置不足时 outcome 为 skipped，不是 success；provisional（全文不足）为 retryable，都不能当成「查新已完成」。前端阶段「查新（Scoop）」只在 history 记 success 时标完成。

已落盘且 `status=completed` 的 scoop 命中可按稳定 id（`SCOOP-*`）、来源、DOI/arXiv、标题与截断摘录进入规划上下文（最多 12 条）。**可引用集合进一步收紧为**：completed ∩ step4 选中 ∩ step5 `access=fulltext`（匹配键 `paper_id`）；未选中或仅 abstract 的检索命中不可引用。provisional 报告不进入可引用集合。规划动作若声称依据查新 / scoop / prior art / 无撞车，必须引用上下文里允许的 `SCOOP-*` 或 `LIT-*` id；查新为空或仅 provisional、又无文献命中时，直接拒绝，不让模型写「查新完成/无撞车」。

这仍不是审计级 FPR 验收产品，也不接第三方技能库或通用全文阅读。离线 A3 可用 `--quote-corpus` 按 Scoop step5 同款字面引文绑定规则测幻觉率子指标；`real_novelty_fpr` 仍为未测，不能当成 Scoop 管线 FPR 验收。另有 `popper experiment evaluate scoop-fpr`：在冻结 fixture 上跑离线 `ScoopRun`，报告独立字段 `controlled_scoop_overlap_fpr`（oracle plumbing）与 `adversarial_scoop_overlap_fpr`（区分度探针）；与 A3 的 RejectionReview `fpr` 分离，也不能当成生产查新验收。

## 有界全文摘录（已下载公开 HTTPS 产物）

若 study / campaign 的 scoop 深潜已落盘公开 PDF 全文（`step5` 中 `access=fulltext`，且 `papers/*.txt` 在仓库根下），可把**截断摘录**投影进规划上下文：稳定 id（`FT-*`）、可关联的 `LIT-*` / `SCOOP-*`、DOI/arXiv、可选页码或字符偏移、截断正文。条数与字符有上限。

规划或聊天若声称依据「论文正文 / 某页说了…」，必须引用这些 `FT-*` id；没有已下载全文时直接拒绝，不让模型凭空写页码或正文。不自动对整个互联网拉全文；只使用已落盘、且 fulltext 模块已接受的公开 HTTPS 产物。

**全文投影范围：仅 scoop 落盘。** literature 检索命中等其它路径没有与 scoop `step5`+`papers/*.txt` 同级的稳定全文契约，因此不发明假路径并入 `fulltext_context`。

这是有界摘录引用，不是通用阅读 agent，也不是论文写作。

## 稿件写作门禁（不是自动写论文）

物化 / 导出稿件若含数字结论或科学主张，必须带 `[[claim:]]` / `[[ev:]]` / `[[ref:]]` 标记，且引用的 `observation_id` 或 `LIT-` / `SCOOP-` / `FT-*` 必须在当前 study 上下文可引用。缺标记或 id 无效 → 门禁失败，拒绝物化，不能静默当成论文完成。前端不得把门禁失败画成导出成功。

已有 materialize / 模板路径只加强校验与失败语义；产品仍不是自动写论文工具。

## 会话记忆（已进研究循环，仍有界）

本次 study 的 `run_dir/memory` 会进入规划上下文：工作记忆摘要与有界的短期条目（假设修订摘要、判断三态摘要、拒绝原因等）。循环在关键动作落盘后可写入短条目；条数与长度有上限，不会把全文聊天灌进记忆。

记忆只是未验证的会话笔记（`trust: unverified_session_notes`）。它不能覆盖独立评估分数，也不能改写 judgment 三态；模型仍不能改分。`MEM-*` 不能当作 observation 引用。CLI `popper research memory` 仍可用，主循环不再是唯一入口。

同一次 study 的 `run_dir` 可写单槽 `resume_checkpoint`（`popper research memory note`，工作台亦可覆盖写入同 run_dir checkpoint），规划上下文与 CLI / 工作台 `status_brief` 同源带只读 `resume` 指纹（停在哪一步 / 人工意图）；仍是未验证笔记，不能当 evidence。这不是跨 study、跨周长程科研记忆产品。切片 D/E/F 本机复验见 `docs/maintenance/working-tree-verification.md`。

## 执行权与默认入口

默认产品路径：已登记研究走 `popper research init` → `popper research run` / `confirm`（ResearchController + ResearchRuntime）。CLI 默认 help 与本文件以此为准。

1. 已登记项目的科学执行权在 ResearchController + ResearchRuntime。
2. `popper adaptive` 是描述性基准夹具。默认不开 live。经 `ScientificRuntime.open_adaptive` 进入；**确认集**经 `authorize_confirmation`；**judgment / 终态假设**经 `authorize_evidence_write`；评估发布走 `scientific_execution`（禁止 Adaptive 私自 `record_judgment`）。
3. `popper research campaign` / Orchestrator 是编排图，**不是** `ScientificRuntime`。科学结果仍落 ResearchStore。**dev / freeze / confirm** 必须 `planning_protocol=research-runtime/v1` 并走 ResearchController；旧 `Experiment.search/freeze/confirm` 旁路已关闭。编排步骤因缺查询、缺模型、非 trusted-local 或缺前置而未真正执行时，outcome 是 skipped，不是 success。

硬闸见 `scientific_authority.py` / `scientific_execution.py`（含 Adaptive worker 调度）/ `runtime_facade.py`。产品入口收敛为「科学会话 + 编排」两层，不把三套实现揉成一个巨类，也不增加第五个循环。

聊天不推进实验，也不改评测数字。

## 文献摘录与只读问答

已经落在本次 study 或 campaign 里的检索命中，可以按稳定 id、来源、DOI 或 arXiv、标题和一段截断摘录进入规划上下文，最多 12 条。两个标识都没有时，不把别的字符串装成 DOI 或 arXiv。规划动作如果声称依据文献，必须引用这些 id；调用方明确要求文献依据而命中为空时，直接拒绝，不让模型现写综述。不引用文献的计算实验动作仍按原规则执行。

摘要级文献摘录仍不读取全文 PDF。已下载全文的有界摘录引用见上一节。查新引用规则见更上节。

聊天仍然只读：不推进实验，不写事件链，不改评测数字。助手若给出测量值、百分比、区间、p 值或改善幅度，必须同时带上本次 study 的 observation_id，或上下文里已有的文献 / scoop / 全文摘录 id。没有这些标识的数字结论会改成一段拒绝，不会当成科学结论。声称「论文正文 / 某页」而无 `FT-*` 时同样拒绝。

这些补充不能当成项目已经能独立做科研。

## Proof Bundle、多源接入、工作区接入与受限 MCP 服务端

- **多源异构数据捆绑接入与核验（`popper research intake-bundle|verify-intake`）**：支持基于声明式 bundle 清单登记多源数据集、主表保留集封存绑定及跨源连接覆盖率摘要（`.popper-intake/multisource-manifest.json` + `IntakeLog` 哈希链），可通过 `verify-intake` 离线复核清单摘要与事件链。`SECOND_BATCH_IDS`（`cif`、`poscar`、`pdb`、`sdf`、`fastq`）仍被明确拒绝，不内置未批准解析器；所有摘要与规划上下文投影严格零保留集标签泄漏（不含 `holdout_rows` / `holdout_labels` / `holdout_ids`）。
- **可移植 Proof Bundle 编译器与离线验真（`popper research bundle export|verify`）**：从 `research.json`、`research.sqlite`、冻结 `experiment.json`、接入摘要承诺（`intake-commitments.json` 与 `data-card.json`）、不可变 `CodeRevision`、评估制品与 `project_claim` 投影句编译为离线 ZIP/目录包（可选 Ed25519 签名）。`verify` 在无宿主工作区、无私有保留集标签的前提下离线重算文件哈希、事件链、快照状态、`Observation` selector 值、`Judgment` 区间裁定与 `Claim` 投影句。Proof Bundle **绝不包含** `holdout-seal.json`、`oracle-private.json`、`holdout_rows` 或 `holdout_labels`；对未完结或未证实研究如实标注 `partial` / `abstained` / `inconclusive`，不替代独立机构审计。
- **工作区接入向导（`popper attach`）**：默认只读扫描本地数据集（CSV/JSON/Parquet/FASTA 及已批准适配器）、训练/评估脚本、稿件与已有 Popper 制品，返回 `unverified_discovery` 计划，不修改任何文件（未传 `--apply` 时传入 `--mcp-config` 或 `--ci` 直接拒绝，保持计划模式纯只读）。显式传入 `--apply` 时才调用 `intake` 封存确认集并写入 `.popper-attach.json`（`schema_version="popper.attach/v1"`）；配合 `--mcp-config` / `--ci`（可选 `--force`）可写出 `.mcp.json`（启动 `popper mcp --mode v2 --project .`）与 `.github/workflows/popper-verify.yml`（调用 `popper research bundle verify proof-bundle.zip`）；绝不覆盖已有 `holdout-seal.json`、`experiment.json` 或 `research.sqlite`，也绝不伪造 `experiment.json` 或 `train/dev/test` 划分。
- **零依赖 stdio MCP 服务端（`popper mcp`）**：默认 `--mode legacy`（`PopperMCPServer`）通过纯标准库 JSON-RPC 2.0 暴露 7 个受限工具（`popper.study_status`、`popper.preview_context`、`popper.intake_inspect`、`popper.propose_hypothesis`、`popper.create_design`、`popper.compile_proof_bundle`、`popper.verify_proof_bundle`）与只读资源（`popper://study/<study_id>/status|claims`、`popper://intake/<rel>/data-card`）；`--mode v2`（`MCPServer`，支持 `--project`、`--run-dir` 及按请求匹配 `Content-Length` 与 JSONL 帧格式）暴露 8 个受限工具（`popper_study_status`、`popper_context_preview`、`popper_verify_store`、`popper_check_manuscript`、`popper_multisource_status`、`popper_compile_proof`、`popper_verify_proof`、`popper_memory_note`）及 `popper://intake/<rel>/multisource`。两种模式均将所有路径（含 `research.json["project"]`）强制限定在 `--root` 根路径内，拒绝逃逸/悬空符号链接与 Windows 重解析点，阻断 `holdout-seal.json`、`oracle-private.json`、`test.json`、`holdout.sqlite`、直接 `.sqlite*` 文件及 `experiment.json["test"]` 声明文件读取；写提案走 `ResearchStore.execute_command`（`create_design` 固定 `execution_ready=false`）或有界会话笔记（`popper_memory_note`，非评测权威）；`confirm` / `confirm_signed`、`record_judgment`、终态假设状态写入及原始保留集读取均被显式禁止，外部编码代理不能绕过单科学权威，也不支持自动写论文。

## M8–M12 科研大脑与携带证明闭环（保留单科学权威与零泄漏边界）

- **M8 证据锚定文献图谱与自主选题宪章（`popper/literature/`、`popper/research/charter.py`）**：基于可重建 SQLite 侧车图谱（`?mode=ro`，与 `research.sqlite` 哈希链零耦合）和逐字 `FT-*` 片段 SHA-256 锚定识别跨论文矛盾与知识空白，生成 `ResearchCharter`（硬锁定 `status="proposed_unregistered"`、`execution_ready=false`）及只读预注册草稿；伪造引文与 `abstract_only` 冒充全文一律隔离，永不直接写入 `ResearchStore` 或触碰 holdout。
- **M9 多文件 Git 仓库演化、流式异步/容器工作器与领域无关科学评测器（`repo_evolution.py`、`workers/async_runner.py`、`workers/container_worker.py`、`domain_evaluators.py`）**：支持隔离 Git worktree 多文件补丁（硬拦截 `.git`/`holdout*`/`oracle*`/`test.json`/冻结评测器与符号链接）、分块内容寻址流式制品、严格 OCI 容器（`--network=none --read-only --cap-drop=ALL`，拒绝 holdout/密钥挂载并如实区分 `oci_container_strict` 与 `local_subprocess_fallback`）及执行前后校验 `evaluator_sha256` 的领域无关评测器（对 NaN/Inf 及守恒/单调不变量违背 fail-closed）。
- **M10 单科学权威下的 5 角色科研蜂群（`popper/swarm/`）**：`scout` / `theorist` / `engineer` / `skeptic` / `statistician` 均为不可信提案/审查角色，记录落入可重建 SHA-256 哈希链侧车 `SwarmDebateStore`，由确定性 fail-closed `AdjudicationGate` 裁决（`blocked_by_skeptic > rejected_budget > needs_revision > approved_for_dev`）；`Skeptic` 确定性阻断与 `Statistician` $\tau_{\text{eff}}(M)$/预算底线不可被 LLM 回调绕过，蜂群始终 `authority_boundary="single_scientific_authority"` 且 `confirmation_unlocked=false`。
- **M11 因果干预编译器（`popper/mechanism/`）与 M12 携带证明论文工坊（`popper/paper/`）**：`MechanisticProgram` 强制 DAG 无环并编译 4 类必测干预矩阵（阴性对照、定向消融、不变性扰动、形式不变量），最高仅裁决为 `mechanistically_corroborated_within_tested_interventions`（绝不宣称绝对因果证明）；`ProofCarryingPaperCompiler` 将绑定指标/引文/机制裁决的 AST 编译为确定性 LaTeX/Markdown 与 `paper-manifest.json`（拦截裸数字、未验证引文、机制越权宣称与缺失 `limitations`，离线 `verify_compiled_paper` 检出任意 1 字节篡改），`AdversarialPeerReviewer` 仅产出只读 `FollowUpDesignRequest(status="proposed_unregistered", execution_ready=false)`。
- **受限 MCP v2 工具面扩展至 15 个工具**：在原有 8 工具基础上增量扩展 M8（`popper_literature_gaps`、`popper_propose_charter`）、M10（`popper_swarm_status`、`popper_swarm_propose`）与 M11/M12（`popper_compile_mechanism`、`popper_compile_paper`、`popper_verify_paper`），全部维持 `allowed_roots` 边界、符号链接/重解析点拒绝、holdout/受保护 SQLite 黑名单与零保留集读取；`--mode legacy` 7 工具与单科学权威闸（`scientific_authority.py` / `scientific_execution.py`）保持不变。
