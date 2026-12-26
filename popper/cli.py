import argparse
import json
import os
import sys
from pathlib import Path

from .core import Experiment, ProtocolError, canonical, initialize, portable_path, read_json
from .demo import (
    CASES as DEMO_CASES,
    initialize_demo,
    run_offline_smoke,
    summarize_research_status,
)
from .evaluation import Evaluator
from .brownfield import Brownfield
from .campaign_nodes import BUILTIN_NODES, DEFAULT_CAMPAIGN_STEPS
from .corpus import Corpus
from .corpus_seed import seed as seed_corpus
from .evidence import EvidenceStore, MetricsRegistry, run_checks
from .gates import evaluate_gate, read_gate_context
from .ideation import IdeationRun
from .isolation import isolation_status
from .memory import Memory
from .novelty_measure import run as run_a3
from .scoop_measure import run as run_scoop_fpr
from .orchestrator import Orchestrator
from .materialize import Materializer
from .manuscript_flow import ManuscriptFlow
from .observability import Tracer
from .proposer import make_proposer
from .review import RejectionReview
from .reproduction import ReproductionTask, initialize_reproduction, inspect_reproduction
from .vendors import VendorRegistry
from .harness import names as harness_names, resolve as resolve_harness
from .research import DeepSeekResearchPolicy, ResearchController
from .research.followup import create_followup_study
from .research.revisions import RevisionDiffArchive, RevisionStore
from .research.workers import RemoteWorker


def _reject_dual_exec_mode(args):
    """--trusted-local 与 --sandbox 互斥：同时提供直接拒绝，避免混淆执行边界。"""
    if getattr(args, "trusted_local", False) and getattr(args, "sandbox", False):
        raise ProtocolError("--trusted-local 与 --sandbox 互斥，只能选择一种执行边界")


def _build_code_harness(name, base_url, model, diagnostics_dir):
    """按名构造编码 Agent 接入；未指定时返回 None，由控制器从策略推导。

    需要端点的接入（``from_endpoint``）必须显式给出 --base-url/--model：缺端点时
    直接报错，而不是退回到「没有提案者」再在执行阶段失败。
    """
    if not name:
        return None
    harness_cls = resolve_harness(name)
    if hasattr(harness_cls, "from_endpoint"):
        if not (base_url and model):
            raise ProtocolError(f"--harness {name} 需要同时提供 --base-url 和 --model")
        return harness_cls.from_endpoint(base_url, model, diagnostics_dir)
    return harness_cls()


def main(argv=None):
    effective = list(sys.argv[1:] if argv is None else argv)
    if effective and effective[0] == 'adaptive':
        from .research.adaptive_benchmark import main as adaptive_main
        try:
            return adaptive_main(effective[1:])
        except (ProtocolError, OSError, ValueError, KeyError, TypeError) as error:
            print(f'Popper adaptive: {error}', file=sys.stderr)
            return 2
    parser = argparse.ArgumentParser(
        prog="popper",
        description=("Popper Pre-Alpha：计算实验决策内核。"
                     "默认产品路径是已登记研究（research init/run/confirm → "
                     "ResearchController + ResearchRuntime）；"
                     "`popper adaptive` 是描述性基准（默认不开 live）；"
                     "`research campaign` 是编排图，不是主科研路径。"))
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="从随包非 ML 模板建立离线科研项目")
    demo_commands = demo.add_subparsers(dest="demo_command", required=True)
    demo_init = demo_commands.add_parser("init", help="在空目录中创建并初始化示例")
    demo_init.add_argument("project", type=Path)
    demo_init.add_argument("--case", choices=DEMO_CASES, default="ode-convergence")
    demo_smoke = demo_commands.add_parser(
        "smoke", help="离线冒烟：demo → research init/run/confirm，输出人读摘要")
    demo_smoke.add_argument("--case", choices=DEMO_CASES, default="ode-convergence")
    demo_smoke.add_argument(
        "--root", type=Path, default=None,
        help="可选空根目录；默认使用临时目录")
    research = commands.add_parser(
        "research",
        help="已登记研究主路径（ResearchController）；另含 campaign 编排与想法/语料/证据/稿件")
    research_commands = research.add_subparsers(dest="research_command", required=True)
    research_init = research_commands.add_parser("init", help="从已初始化实验建立研究契约与假设")
    research_init.add_argument("project", type=Path)
    research_init.add_argument("run_dir", type=Path)
    research_init.add_argument("--budget-cap", type=float, default=None)
    research_init.add_argument("--base-url", default=None,
                               help="可选 OpenAI 兼容端点，用模型生成可证伪假设")
    research_init.add_argument("--model", default=None)
    research_init.add_argument("--holdout-contract", type=Path, default=None)
    research_init.add_argument("--holdout-public-key", type=Path, default=None,
                               help="独立取得的服务 Ed25519 公钥文本文件；必须在研究开始前固定")
    intake = research_commands.add_parser("intake", help="哈希原始表、封存确认集并写数据卡")
    intake.add_argument("project", type=Path)
    intake.add_argument("--raw", required=True)
    intake.add_argument("--split-strategy", required=True)
    intake.add_argument("--seed", type=int, required=True)
    intake.add_argument("--train-ratio", required=True)
    intake.add_argument("--dev-ratio", required=True)
    intake.add_argument("--holdout-ratio", required=True)
    intake.add_argument("--source-note", required=True)
    intake.add_argument("--format", default=None)
    intake.add_argument("--column", default=None)
    intake.add_argument("--id-column", default=None)
    intake.add_argument("--id-lists", default=None)
    intake.add_argument("--target-column", default=None)
    intake_bundle = research_commands.add_parser(
        "intake-bundle", help="登记多源异构数据捆绑包并封存主键对齐")
    intake_bundle.add_argument("project", type=Path)
    intake_bundle.add_argument("--spec", type=Path, required=True)
    intake_bundle.add_argument("--no-existing-seal", action="store_true")
    verify_intake = research_commands.add_parser(
        "verify-intake", help="校验多源数据接入清单与哈希链")
    verify_intake.add_argument("project", type=Path)
    recipe = research_commands.add_parser("recipe", help="预处理配方的提案、批准与编译")
    recipe_commands = recipe.add_subparsers(dest="recipe_command", required=True)
    recipe_propose = recipe_commands.add_parser("propose")
    recipe_propose.add_argument("project", type=Path)
    recipe_propose.add_argument("--recipe", required=True)
    recipe_approve = recipe_commands.add_parser("approve")
    recipe_approve.add_argument("project", type=Path)
    recipe_approve.add_argument("--proposal", required=True)
    recipe_compile = recipe_commands.add_parser("compile")
    recipe_compile.add_argument("project", type=Path)
    recipe_compile.add_argument("--proposal", required=True)
    recipe_compile.add_argument("--evaluator", required=True)
    adapter = research_commands.add_parser("adapter", help="登记并批准格式适配器")
    adapter_commands = adapter.add_subparsers(dest="adapter_command", required=True)
    adapter_register = adapter_commands.add_parser("register")
    adapter_register.add_argument("project", type=Path)
    adapter_register.add_argument("--id", required=True)
    adapter_register.add_argument("--suffix", action="append", required=True)
    adapter_register.add_argument("--magic", required=True)
    adapter_register.add_argument("--record-shape", required=True)
    adapter_register.add_argument("--implementation", required=True)
    adapter_approve = adapter_commands.add_parser("approve")
    adapter_approve.add_argument("project", type=Path)
    adapter_approve.add_argument("--id", required=True)
    adapter_approve.add_argument("--approver", required=True)
    formulate = research_commands.add_parser("formulate", help="提案并批准研究问题书")
    formulate_commands = formulate.add_subparsers(dest="formulate_command", required=True)
    formulate_propose = formulate_commands.add_parser("propose")
    formulate_propose.add_argument("project", type=Path)
    formulate_propose.add_argument("--proposal", required=True)
    formulate_approve = formulate_commands.add_parser("approve")
    formulate_approve.add_argument("project", type=Path)
    formulate_approve.add_argument("--proposal", required=True)
    contract = research_commands.add_parser("contract", help="编译或查看声明式任务契约")
    contract_commands = contract.add_subparsers(dest="contract_command", required=True)
    contract_compile = contract_commands.add_parser("compile")
    contract_compile.add_argument("--contract", required=True)
    contract_inspect = contract_commands.add_parser("inspect")
    contract_inspect.add_argument("--contract", required=True)
    metrics = research_commands.add_parser("metrics", help="登记一项尚未进入计分表的指标")
    metrics_commands = metrics.add_subparsers(dest="metrics_command", required=True)
    metrics_register = metrics_commands.add_parser("register")
    metrics_register.add_argument("project", type=Path)
    metrics_register.add_argument("--id", required=True)
    metrics_register.add_argument("--implementation", required=True)
    metrics_register.add_argument("--fixture", required=True)
    metrics_register.add_argument("--approver", required=True)
    followup = research_commands.add_parser(
        "followup", help="以新独立确认集和新候选创建后继预注册实验及 Study")
    followup.add_argument("parent_run_dir", type=Path)
    followup.add_argument("new_project", type=Path)
    followup.add_argument("new_run_dir", type=Path)
    followup.add_argument("--candidates-json", type=Path, required=True)
    followup.add_argument("--new-test", type=Path, required=True)
    followup.add_argument("--budget", type=int, required=True)
    followup.add_argument("--objective", default=None)
    for research_name in ("run", "confirm"):
        sub = research_commands.add_parser(research_name)
        sub.add_argument("run_dir", type=Path)
        sub.add_argument("--trusted-local", action="store_true")
        sub.add_argument("--sandbox", action="store_true")
        sub.add_argument("--worker-url", default=None,
                         help="远端分离式 worker 服务端基址（如 https://box:8670）；"
                              "留空则用本地 LocalWorker")
        sub.add_argument("--base-url", default=None,
                         help="run 可选：让模型从内核允许的动作中选择")
        sub.add_argument("--model", default=None)
        if research_name == "run":
            sub.add_argument("--max-steps", type=int, default=None)
            sub.add_argument("--auto-confirm", action="store_true",
                             help="达到开发阈值后自动冻结并一次性消费确认集")
            sub.add_argument("--autonomous-design", action="store_true", help="在冻结研究包络内自主新增并执行实验")
            sub.add_argument("--max-model-tokens", type=int, default=50000)
            sub.add_argument("--max-model-calls", type=int, default=10)
            sub.add_argument("--max-wall-clock-minutes", type=int, default=60)
            sub.add_argument("--autonomous-code", action="store_true",
                             help="由模型实现选中假设；生成代码只在 --sandbox worker 中执行")
            sub.add_argument("--harness", choices=harness_names(), default=None,
                             help="指定实现代码的编码 Agent 接入（默认从 --base-url/--model 推导）")
    research_status = research_commands.add_parser("status")
    research_status.add_argument("run_dir", type=Path)
    research_status.add_argument(
        "--brief", action="store_true",
        help="只输出人读摘要（phase / judgment / integrity）")
    planning = research_commands.add_parser('plan', help='通过公共研究运行时执行冻结候选规划')
    planning.add_argument('run_dir', type=Path)
    planning.add_argument('--session', default='default')
    planning.add_argument('--profile', choices=('fixed_queue', 'generic_iteration', 'evidence_driven'),
                          default='evidence_driven')
    planning.add_argument('--max-experiments', type=int, default=None)
    planning.add_argument('--max-decisions', type=int, default=9)
    planning.add_argument('--trusted-local', action='store_true')
    planning.add_argument('--sandbox', action='store_true')
    planning.add_argument('--base-url', default=None)
    planning.add_argument('--model', default=None)
    planning.add_argument('--max-model-tokens', type=int, default=50000)
    planning.add_argument('--max-model-calls', type=int, default=10)
    planning.add_argument('--context-only', action='store_true')
    benchmark = research_commands.add_parser(
        "benchmark", help="运行内置 ODE/算法吞吐的离线跨领域 Research Kernel 基准")
    benchmark.add_argument("out_dir", type=Path)
    benchmark.add_argument("--case", action="append", choices=("ode-convergence", "throughput-sort"))
    benchmark.add_argument("--trusted-local", action="store_true")
    verify_benchmark = research_commands.add_parser(
        "verify-benchmark", help="重新核验跨领域基准报告与保留的原始研究证据")
    verify_benchmark.add_argument("out_dir", type=Path)
    bundle = research_commands.add_parser(
        "bundle", help="编译或离线验证可移植 Proof Bundle")
    bundle_commands = bundle.add_subparsers(dest="bundle_command", required=True)
    bundle_export = bundle_commands.add_parser(
        "export", help="将研究 run_dir 编译为离线可验证 Proof Bundle")
    bundle_export.add_argument("run_dir", type=Path)
    bundle_export.add_argument("out_path", type=Path)
    bundle_export.add_argument("--format", choices=("zip", "dir"), default="zip")
    bundle_export.add_argument("--bundle-version", choices=("v1", "v2"), default="v1",
                               help="Proof Bundle 格式版本（v1 默认兼容；v2 含诊断与演化旁路表）")
    bundle_export.add_argument("--manuscript-json", type=Path, default=None)
    bundle_export.add_argument("--sign-key", type=Path, default=None,
                               help="可选 Ed25519 私钥 PEM 文件，用于签名 Proof Bundle")
    bundle_verify = bundle_commands.add_parser(
        "verify", help="离线校验 Proof Bundle 完整性、事件链与声明重算")
    bundle_verify.add_argument("bundle_path", type=Path)
    bundle_verify.add_argument("--public-key", type=Path, default=None,
                               help="可选 Ed25519 公钥 PEM 文件")
    bundle_verify.add_argument("--require-signature", action="store_true")
    literature = research_commands.add_parser(
        "literature", help="M8 证据锚定文献引用与矛盾图谱（只读/可重建索引）")
    literature_commands = literature.add_subparsers(dest="literature_command", required=True)
    lit_index = literature_commands.add_parser(
        "index", help="导入结构化语料包或 Scoop 目录并构建文献图谱索引")
    lit_index.add_argument("--corpus", type=Path, required=True, help="语料 JSON 文件或目录 / Scoop 目录")
    lit_index.add_argument("--index", type=Path, required=True, help="文献图谱 SQLite 索引路径")
    lit_index.add_argument("--rebuild", action="store_true", help="清空旧索引并全量重建")
    lit_gaps = literature_commands.add_parser(
        "gaps", help="查询已验证矛盾与知识空白")
    lit_gaps.add_argument("--index", type=Path, required=True, help="文献图谱 SQLite 索引路径")
    lit_gaps.add_argument("--topic", default=None, help="可选主题过滤词")
    lit_gaps.add_argument("--limit", type=int, default=10, help="返回空白条目上限")
    lit_traverse = literature_commands.add_parser(
        "traverse", help="从指定论文多跳遍历引用关系图")
    lit_traverse.add_argument("--index", type=Path, required=True, help="文献图谱 SQLite 索引路径")
    lit_traverse.add_argument("--paper", required=True, help="起始 paper_id")
    lit_traverse.add_argument("--hops", type=int, default=2, help="最大跳数（默认 2）")
    lit_traverse.add_argument("--grounded-only", action="store_true", help="仅遍历已锚定引文边")
    charter = research_commands.add_parser(
        "charter", help="M8 基于文献空白的自主研究宪章提案与离线核验")
    charter_commands = charter.add_subparsers(dest="charter_command", required=True)
    charter_propose = charter_commands.add_parser(
        "propose", help="基于文献图谱空白生成未注册研究宪章草案")
    charter_propose.add_argument("--index", type=Path, required=True, help="文献图谱 SQLite 索引路径")
    charter_propose.add_argument("--out", type=Path, required=True, help="输出 ResearchCharter JSON 路径")
    charter_propose.add_argument("--topic", default=None, help="可选主题过滤词")
    charter_propose.add_argument("--max-gaps", type=int, default=3, help="纳入宪章的最大空白数")
    charter_propose.add_argument("--evaluator", default="mae-v1", help="目标评估器 ID")
    charter_propose.add_argument("--threshold", type=float, default=0.05, help="最小有效改进阈值")
    charter_verify = charter_commands.add_parser(
        "verify", help="针对文献图谱离线核验研究宪章的 span 锚定与认识论门禁")
    charter_verify.add_argument("--charter", type=Path, required=True, help="ResearchCharter JSON 路径")
    charter_verify.add_argument("--index", type=Path, required=True, help="文献图谱 SQLite 索引路径")
    repo_cmd = research_commands.add_parser(
        "repo", help="M9 多文件 Git 仓库演化补丁与领域无关冻结评估器")
    repo_commands = repo_cmd.add_subparsers(dest="repo_command", required=True)
    repo_apply = repo_commands.add_parser(
        "apply-patch", help="在隔离工作树中原子应用多文件补丁并执行预检")
    repo_apply.add_argument("--repo", type=Path, required=True, help="源 Git 仓库或项目目录")
    repo_apply.add_argument("--patch", type=Path, required=True, help="RepoPatchSet JSON 文件路径")
    repo_apply.add_argument("--out", type=Path, default=None, help="可选目标工作树目录")
    repo_apply.add_argument("--protected", action="append", default=None, help="额外冻结保护路径（可重复）")
    repo_eval = repo_commands.add_parser(
        "evaluate", help="使用冻结 SHA-256 校验的领域无关评估器评估工作树")
    repo_eval.add_argument("--worktree", type=Path, required=True, help="候选工作树目录")
    repo_eval.add_argument("--evaluator", type=Path, required=True, help="冻结评估器脚本路径")
    repo_eval.add_argument("--expected-sha256", required=True, help="评估器脚本的预期 64 位 SHA-256")
    repo_eval.add_argument(
        "--kind", choices=("benchmark", "conservation", "external"), default="benchmark",
        help="评估器类型（benchmark / conservation / external）")
    repo_eval.add_argument("--evaluator-id", default=None, help="可选评估器 ID")
    repo_eval.add_argument("--timeout", type=float, default=60.0, help="评估器超时时间（秒）")
    swarm_cmd = research_commands.add_parser(
        "swarm", help="M10 单科学权威下的 5 角色科研蜂群辩论与裁定门禁")
    swarm_commands = swarm_cmd.add_subparsers(dest="swarm_command", required=True)
    swarm_run = swarm_commands.add_parser(
        "run", help="运行多轮 5 角色科研蜂群辩论（可选执行 M9 工作树补丁与冻结 dev 评估）")
    swarm_run.add_argument("--literature-index", type=Path, required=True, help="M8 文献图谱 SQLite 索引路径")
    swarm_run.add_argument("--debate-db", type=Path, required=True, help="M10 哈希链辩论队列 SQLite 路径")
    swarm_run.add_argument("--topic", default=None, help="可选研究主题过滤词")
    swarm_run.add_argument("--max-rounds", type=int, default=3, help="最大辩论轮次（默认 3）")
    swarm_run.add_argument("--dev-budget", type=int, default=4, help="可用 dev 实验预算（默认 4）")
    swarm_run.add_argument("--repo", type=Path, default=None, help="可选 M9 Git 仓库目录")
    swarm_run.add_argument("--patch", type=Path, default=None, help="可选 RepoPatchSet JSON 文件")
    swarm_run.add_argument("--evaluator", type=Path, default=None, help="可选 M9 冻结评估器脚本")
    swarm_run.add_argument("--expected-sha256", default=None, help="冻结评估器预期 64 位 SHA-256")
    swarm_run.add_argument(
        "--evaluator-kind", choices=("benchmark", "conservation", "external"), default="benchmark",
        help="可选评估器类型（默认 benchmark）")
    swarm_run.add_argument("--protected", action="append", default=None, help="额外冻结保护路径（可重复）")
    swarm_inspect = swarm_commands.add_parser(
        "inspect", help="只读检查并校验蜂群辩论队列哈希链与裁定记录")
    swarm_inspect.add_argument("--debate-db", type=Path, required=True, help="M10 辩论队列 SQLite 路径")
    mech_cmd = research_commands.add_parser(
        "mechanism", help="M11 机制与因果干预编译器及裁定门禁")
    mech_commands = mech_cmd.add_subparsers(dest="mechanism_command", required=True)
    mech_compile = mech_commands.add_parser(
        "compile", help="将因果 DAG 机制程序编译为 4 类判别干预测试组")
    mech_compile.add_argument("--program", type=Path, required=True, help="MechanisticProgram JSON 路径")
    mech_compile.add_argument("--out", type=Path, required=True, help="输出 DiscriminatingTestBattery JSON 路径")
    mech_adj = mech_commands.add_parser(
        "adjudicate", help="根据干预测试结果执行 fail-closed 机制裁定")
    mech_adj.add_argument("--battery", type=Path, required=True, help="DiscriminatingTestBattery JSON 路径")
    mech_adj.add_argument("--results", type=Path, required=True, help="InterventionTestResult 列表 JSON 路径")
    mech_adj.add_argument("--out", type=Path, default=None, help="可选输出 MechanismVerdict JSON 路径")
    execute_design = research_commands.add_parser(
        "execute-design", help="在沙箱中执行匹配已预注册候选的冻结设计")
    execute_design.add_argument("run_dir", type=Path)
    execute_design.add_argument("--design", required=True,
                                help="已冻结的 ExperimentDesign ID")
    execute_design.add_argument("--worker-url", default=None,
                                help="远端分离式 worker 服务端基址")
    migrate_diffs = research_commands.add_parser(
        "migrate-diffs",
        help="从不可变 parent/child 快照生成旧 revision Diff 旁路证明（不改写身份）")
    migrate_diffs.add_argument("run_dir", type=Path)
    migrate_diffs.add_argument("--revision", default=None,
                               help="只迁移指定 REV-*；缺省审计全部 revision")
    prepare_confirmation = research_commands.add_parser("prepare-confirmation")
    prepare_confirmation.add_argument("run_dir", type=Path)
    accept_confirmation = research_commands.add_parser("accept-confirmation")
    accept_confirmation.add_argument("run_dir", type=Path)
    accept_confirmation.add_argument("receipt", type=Path)
    research_implement = research_commands.add_parser(
        "implement", help="让模型实现候选假设，并在受限 worker 中运行开发集")
    research_implement.add_argument("run_dir", type=Path)
    research_implement.add_argument("--hypothesis", required=True)
    research_implement.add_argument("--base-url", required=True)
    research_implement.add_argument("--model", required=True)
    research_implement.add_argument("--parent-revision", default=None)
    research_implement.add_argument("--gpu-count", type=int, default=0)
    research_implement.add_argument("--worker-url", default=None,
                                   help="远端分离式 worker 服务端基址")
    research_implement.add_argument("--harness", choices=harness_names(), default=None,
                                    help="指定实现代码的编码 Agent 接入（默认从 --base-url/--model 推导）")
    experiment = commands.add_parser(
        "experiment", help="实验项目：生命周期推进 / 复现任务 / 确定性验收")
    experiment_commands = experiment.add_subparsers(dest="experiment_command", required=True)
    vendor = commands.add_parser("vendor", help="检查并调用已登记的开源能力组件")
    vendor_commands = vendor.add_subparsers(dest="vendor_command", required=True)
    web = commands.add_parser("serve", help="打开本地实验工作台")
    web.add_argument("project", type=Path)
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--trusted-local", action="store_true")
    web.add_argument("--campaign", type=Path, default=None,
                     help="监控并交互审批该 campaign 运行目录（含 vendor 步骤时须位于 workspace "
                          "integrations/runs 内；仅实验模式生效）")
    web.add_argument("--research-run", type=Path, action="append", default=None,
                     help="登记研究 run 目录（可重复传参）：工作台假设环只读展示该目录 "
                          "research.sqlite 的真实研究状态（假设/观察/修订/决策/反思）")
    web.add_argument("--workspace-root", type=Path, action="append", default=None,
                     help="登记额外工作区根目录（可重复传参）：每个根持有独立的 Quest "
                          "工作区与稿件产物，登记持久化，工作台侧栏可切换当前根")
    web.add_argument("--chat-base-url", default=os.environ.get("POPPER_CHAT_BASE_URL"),
                     help="自由对话的 BYOK OpenAI 兼容端点（HTTPS 或本机 HTTP；key 走 "
                          "环境变量 POPPER_API_KEY）。未配置时工作台如实显示未配置，"
                          "拒绝发送对话")
    web.add_argument("--chat-model", default=os.environ.get("POPPER_CHAT_MODEL"),
                     help="自由对话使用的模型名（须与 --chat-base-url 成对提供）")
    corpus = research_commands.add_parser("corpus", help="领域语料库与社区共享协议（opt-in）")
    corpus_commands = corpus.add_subparsers(dest="corpus_command", required=True)
    for name in ("init", "stats", "list-community", "verify-community"):
        sub = corpus_commands.add_parser(name)
        sub.add_argument("corpus_dir", type=Path)
        if name == "verify-community":
            sub.add_argument("--source", type=Path, default=None)
    corpus_add = corpus_commands.add_parser("add")
    corpus_add.add_argument("corpus_dir", type=Path)
    corpus_add.add_argument("--type", required=True,
                            choices=("gap", "contradiction", "negative_result", "foresight"))
    corpus_add.add_argument("--literature", required=True)
    corpus_add.add_argument("--description", required=True)
    corpus_add.add_argument("--novelty", choices=("major", "incremental", "trivial"), default=None)
    corpus_add.add_argument("--support-level",
                            choices=("full", "partial", "none", "unavailable"), default=None)
    corpus_share = corpus_commands.add_parser("share")
    corpus_share.add_argument("corpus_dir", type=Path)
    corpus_share.add_argument("--record", required=True)
    corpus_seed = corpus_commands.add_parser("seed", help="批量导入领域语料种子（幂等，可增量）")
    corpus_seed.add_argument("corpus_dir", type=Path)
    corpus_seed.add_argument("--count", type=int, default=200)
    corpus_seed.add_argument("--seed-file", type=Path, default=None, help="外部种子 JSON")
    ideation = research_commands.add_parser("ideate", help="生成层候选创新点（ideation + novelty + 预注册）")
    ideate_commands = ideation.add_subparsers(dest="ideate_command", required=True)
    ideate_register = ideate_commands.add_parser("register", help="登记一个组合算子")
    ideate_register.add_argument("run_dir", type=Path)
    ideate_register.add_argument("--name", required=True)
    ideate_register.add_argument("--a", required=True)
    ideate_register.add_argument("--b", required=True)
    ideate_register.add_argument("--order", choices=("A->B", "B->A"), default="A->B")
    ideate_new = ideate_commands.add_parser("new", help="由语料生成候选卡")
    ideate_new.add_argument("corpus_dir", type=Path)
    ideate_new.add_argument("run_dir", type=Path)
    ideate_new.add_argument("--operator", default="gap-to-problem",
                            help="基础算子名或已登记的组合算子名")
    ideate_new.add_argument("--question")
    metrics_list = metrics_commands.add_parser("list")
    metrics_list.add_argument("--registry", type=Path, default=None)
    evidence = research_commands.add_parser("evidence", help="claim registry + 稿件校验（CS 语义版）")
    evidence_commands = evidence.add_subparsers(dest="evidence_command", required=True)
    ev_claim = evidence_commands.add_parser("claim", help="登记一个 claim")
    ev_claim.add_argument("store_dir", type=Path)
    ev_claim.add_argument("claim_id")
    ev_claim.add_argument("--text", required=True)
    ev_claim.add_argument("--category", choices=("claim", "note", "method", "observation", "reference"),
                         default="claim")
    ev_ref = evidence_commands.add_parser("reference", help="登记引用状态")
    ev_ref.add_argument("store_dir", type=Path)
    ev_ref.add_argument("reference_id")
    ev_ref.add_argument("--status", choices=("real", "potential", "hallucinated"), default="real")
    ev_ref.add_argument("--metadata-artifact", type=Path,
                        help="status=real 时必需：解析器保存且含 reference_id/doi/url/id 的 JSON")
    ev_bind = evidence_commands.add_parser("bind", help="绑定 evidence 到 claim")
    ev_bind.add_argument("store_dir", type=Path)
    ev_bind.add_argument("claim_id")
    ev_bind.add_argument("evidence_id")
    ev_bind.add_argument("--value", required=True)
    ev_bind.add_argument("--source", required=True)
    ev_bind.add_argument("--artifact", required=True)
    ev_bind.add_argument("--selector", required=True,
                         help="JSON 点路径（如 metrics.accuracy）或 text:字面值")
    ev_fix = evidence_commands.add_parser("fix", help="局部修复 claim 的证据绑定")
    ev_fix.add_argument("store_dir", type=Path)
    ev_fix.add_argument("claim_id")
    ev_fix.add_argument("evidence_id")
    ev_check = evidence_commands.add_parser("check", help="对稿件运行离线校验")
    ev_check.add_argument("store_dir", type=Path)
    ev_check.add_argument("manuscript", type=Path)
    gate = experiment_commands.add_parser("gate", help="挂载点门禁（L0 确定性 + L1 语义+统计）")
    gate_run = gate.add_subparsers(dest="gate_command", required=True)
    gate_eval = gate_run.add_parser("evaluate", help="评估一个门禁挂载点的 context JSON")
    gate_eval.add_argument("context_path", type=Path)
    evaluate = experiment_commands.add_parser(
        "evaluate", help="评测验收 + 消融回归 + 验收报告（确定性，无 LLM）")
    evaluate_commands = evaluate.add_subparsers(dest="evaluate_command", required=True)
    eval_replay = evaluate_commands.add_parser("replay", help="A4a 机械复现：离线 replay 重算 delta 一致性")
    eval_replay.add_argument("project_dir", type=Path)
    eval_ablation = evaluate_commands.add_parser("ablation", help="消融回归（记录型，不重跑模型）")
    eval_ablation.add_argument("project_dir", type=Path)
    eval_ablation.add_argument("--remove", required=True, choices=("search", "gate", "replay"))
    eval_report = evaluate_commands.add_parser("report", help="汇总 A4a/A4b/A2/可复现包/语料·门禁就绪度")
    eval_report.add_argument("project_dir", type=Path)
    eval_a3 = evaluate_commands.add_parser("a3", help="A3 查新可靠性：受控语料 FPR + 反证幻觉率（确定性）")
    eval_a3.add_argument("case_dir", type=Path)
    eval_a3.add_argument(
        "--quote-corpus", type=Path, default=None,
        help="可选 JSON：literature_id → 全文；用 Scoop 同款引文绑定规则测幻觉率（仍非审计 Scoop FPR）")
    eval_scoop_fpr = evaluate_commands.add_parser(
        "scoop-fpr",
        help="受控 Scoop 重叠 FPR（离线 fixture ScoopRun；与 A3 分离，非审计级）")
    eval_scoop_fpr.add_argument("corpus_dir", type=Path,
                                help="含 manifest.json 的 scoop-controlled 语料目录")
    eval_scoop_fpr.add_argument("--out-dir", type=Path, default=None,
                                help="报告输出目录（默认写 corpus_dir/scoop_fpr_report.json）")
    review = research_commands.add_parser("review-risk", help="拒稿风险预检（R1-R7 + 7-mode）")
    review.add_argument("--report", type=Path, default=None,
                        help="风险输入 report JSON（各风险判定字段）")
    review.add_argument("--manuscript", type=Path, default=None, help="稿件文件（与 evidence 联用）")
    review.add_argument("--evidence-dir", type=Path, default=None, help="evidence store 目录")
    brownfield = experiment_commands.add_parser("brownfield", help="Brownfield 稿件路径（已有稿件+代码）")
    bf_commands = brownfield.add_subparsers(dest="bf_command", required=True)
    bf_load = bf_commands.add_parser("load")
    bf_load.add_argument("workspace", type=Path)
    bf_load.add_argument("--recursive", action="store_true")
    bf_ingest = bf_commands.add_parser("ingest")
    bf_ingest.add_argument("workspace", type=Path)
    bf_ingest.add_argument("--confirm-all", action="store_true")
    bf_reproduce = bf_commands.add_parser("reproduce")
    bf_reproduce.add_argument("workspace", type=Path)
    bf_reproduce.add_argument("--paper-values-json", type=Path, default=None)
    bf_reproduce.add_argument("--tolerance", type=float, default=0.05)
    bf_audit = bf_commands.add_parser("audit")
    bf_audit.add_argument("workspace", type=Path)
    bf_audit.add_argument("--evidence-dir", type=Path, required=True)
    bf_audit.add_argument("--manuscript", type=Path, required=True)
    bf_gap = bf_commands.add_parser("gap-report")
    bf_gap.add_argument("workspace", type=Path)
    bf_gap.add_argument("--evidence-dir", type=Path, default=None)
    bf_gap.add_argument("--manuscript", type=Path, default=None)
    bf_gap.add_argument("--report-json", type=Path, default=None)
    materialize = research_commands.add_parser(
        "materialize", help="物化层：稿件模板 + 复现包（确定性交付）")
    materialize_commands = materialize.add_subparsers(dest="materialize_command", required=True)
    mat_manuscript = materialize_commands.add_parser("manuscript", help="由 manuscript JSON 渲染稿件模板")
    mat_manuscript.add_argument("project_dir", type=Path)
    mat_manuscript.add_argument("out_dir", type=Path)
    mat_manuscript.add_argument("--manuscript-json", type=Path, required=True)
    mat_manuscript.add_argument("--template", choices=("md", "tex", "docx", "pdf"), default="md")
    mat_evidence = materialize_commands.add_parser(
        "evidence", help="从已验证的 Research Claim 生成确定性证据附录")
    mat_evidence.add_argument("project_dir", type=Path)
    mat_evidence.add_argument("research_run_dir", type=Path)
    mat_evidence.add_argument("out_dir", type=Path)
    mat_verify_evidence = materialize_commands.add_parser(
        "verify-evidence", help="对照当前研究库和制品重新校验证据附录")
    mat_verify_evidence.add_argument("project_dir", type=Path)
    mat_verify_evidence.add_argument("research_run_dir", type=Path)
    mat_verify_evidence.add_argument("out_dir", type=Path)
    for command, help_text in (
            ("bound-draft", "从全部已验证 Claim 生成结构化稿件草稿"),
            ("verify-bound-draft", "重新校验稿件、草稿结构与权威研究证据")):
        bound_parser = materialize_commands.add_parser(command, help=help_text)
        bound_parser.add_argument("project_dir", type=Path)
        bound_parser.add_argument("research_run_dir", type=Path)
        bound_parser.add_argument("evidence_dir", type=Path)
        bound_parser.add_argument("out_dir", type=Path)
        bound_parser.add_argument("--manuscript-json", type=Path, required=True)
    mat_repro = materialize_commands.add_parser(
        "repro", help="导出代码、输入和已确认摘要；可显式包含原始证据以便携 replay")
    mat_repro.add_argument("project_dir", type=Path)
    mat_repro.add_argument("out_dir", type=Path)
    mat_repro.add_argument("--include-raw-evidence", action="store_true",
                           help="包含可能敏感的原始预测、日志与状态库，并在临时解压目录实际 replay")
    paper = research_commands.add_parser("paper", help="稿件事务流编排（写作/投稿/传播）")
    paper_commands = paper.add_subparsers(dest="paper_command", required=True)
    paper_submit = paper_commands.add_parser("submit", help="提交：reviewed->submitted（含 submit 前 gap 报告）")
    paper_submit.add_argument("project", type=Path)
    paper_submit.add_argument("--manuscript", type=Path, required=True, help="稿件文件（供 gap 检查）")
    paper_submit.add_argument("--evidence-dir", type=Path, default=None, help="EvidenceStore 目录")
    paper_submit.add_argument("--reason", default=None)
    paper_publish = paper_commands.add_parser("publish", help="发表：submitted->published")
    paper_publish.add_argument("project", type=Path)
    paper_publish.add_argument("--manuscript", type=Path, default=None)
    paper_publish.add_argument("--reason", default=None)
    paper_compile = paper_commands.add_parser(
        "compile", help="M12 编译携带密码学证据绑定的论文（LaTeX + Markdown + manifest）")
    paper_compile.add_argument("--doc", type=Path, required=True, help="PaperDocument JSON 路径")
    paper_compile.add_argument("--out-dir", type=Path, required=True, help="编译输出目录")
    paper_compile.add_argument("--literature-index", type=Path, default=None, help="可选 M8 文献图谱 SQLite 索引")
    paper_verify = paper_commands.add_parser(
        "verify", help="M12 离线校验已编译论文的 SHA-256、证据绑定与认识论门禁")
    paper_verify.add_argument("--paper-dir", type=Path, required=True, help="已编译论文目录")
    paper_verify.add_argument("--literature-index", type=Path, default=None, help="可选 M8 文献图谱 SQLite 索引")
    paper_review = paper_commands.add_parser(
        "review", help="M12 运行对抗同行评审并生成只读后续实验提案")
    paper_review.add_argument("--paper-dir", type=Path, required=True, help="已编译论文目录")
    paper_review.add_argument("--literature-index", type=Path, default=None, help="可选 M8 文献图谱 SQLite 索引")
    for command, help_text in (
            ("review-bound", "校验证据绑定草稿并记录人工审校状态"),
            ("submit-bound", "校验证据绑定草稿后记录本地提交状态"),
            ("publish-bound", "重新校验证据绑定草稿后记录本地发布状态")):
        bound_paper = paper_commands.add_parser(command, help=help_text)
        bound_paper.add_argument("project", type=Path)
        bound_paper.add_argument("research_run_dir", type=Path)
        bound_paper.add_argument("evidence_dir", type=Path)
        bound_paper.add_argument("--manuscript", type=Path, required=True)
        bound_paper.add_argument("--draft-spec-json", type=Path, required=True)
        bound_paper.add_argument("--reason", required=command == "review-bound",
                                 default=None)
    paper_revert = paper_commands.add_parser("revert", help="回退到更早状态（必须携带原因）")
    paper_revert.add_argument("project", type=Path)
    paper_revert.add_argument("to", choices=("draft", "reviewed", "submitted", "published"))
    paper_revert.add_argument("--reason", required=True)
    paper_revert.add_argument("--manuscript", type=Path, default=None)
    paper_recover = paper_commands.add_parser(
        "recover-projection", help="显式恢复单个仅写入 JSON、未写入事件链的稿件迁移")
    paper_recover.add_argument("project", type=Path)
    paper_recover.add_argument("--manuscript", type=Path, required=True)
    paper_recover.add_argument("--reason", required=True)
    paper_status = paper_commands.add_parser("status", help="查看稿件状态")
    paper_status.add_argument("project", type=Path)
    paper_share = paper_commands.add_parser("share", help="登记稿件去向（复用 corpus.share 契约）")
    paper_share.add_argument("project", type=Path)
    paper_share.add_argument("--manuscript", type=Path, default=None)
    paper_share.add_argument("--destination", default=None, help="去向（预印本/发表/社区池）")
    paper_share.add_argument("--community-dir", type=Path, default=None, help="社区共享池目录")
    campaign = research_commands.add_parser(
        "campaign", help="编排图（可恢复；科学结果仍落 ResearchStore，跳过≠完成）")
    campaign_commands = campaign.add_subparsers(dest="campaign_command", required=True)
    camp_init = campaign_commands.add_parser("init", help="初始化 campaign（步骤以 JSON 传入；缺省用内置默认编排）")
    camp_init.add_argument("run_dir", type=Path)
    camp_init.add_argument("--objective", required=True)
    camp_init.add_argument("--steps-json", type=Path, default=None,
                           help="步骤清单 JSON（key/needs）；缺省用内置 Idea→文献→Scoop→Arbor→dev→freeze→confirm→materialize")
    camp_run = campaign_commands.add_parser("run", help="执行 campaign（内置节点接线真实 Popper 命令）")
    camp_run.add_argument("run_dir", type=Path)
    camp_run.add_argument("--project", type=Path, required=True, help="Popper 实验项目目录（须已 init）")
    camp_run.add_argument("--trusted-local", action="store_true")
    camp_run.add_argument("--sandbox", action="store_true")
    camp_run.add_argument("--base-url", default=None, help="BYOK OpenAI 兼容端点（idea/scoop 依赖）")
    camp_run.add_argument("--model", default=None)
    camp_run.add_argument("--refresh-fulltext", action="store_true", help="重试全文并归档旧查新结果")
    camp_run.add_argument("--queries-json", type=Path, default=None, help="文献检索查询列表 JSON")
    camp_run.add_argument("--start-year", type=int, default=2015)
    camp_run.add_argument("--end-year", type=int, default=2026)
    camp_run.add_argument("--materialize-json", type=Path, default=None,
                          help="稿件 JSON {manuscript, template, disclosure}")
    camp_run.add_argument("--proposal-approved", action="store_true",
                          help="审批 code-propose 产物并物化变体项目（code-materialize 需显式审批）")
    camp_run.add_argument("--allow-provisional", action="store_true",
                          help="放行 provisional Scoop 报告（桥接/dispatch 默认不放行）")
    camp_run.add_argument("--config-index", type=int, default=0,
                          help="变体物化的配置索引（0=baseline，后续=candidates）")
    camp_status = campaign_commands.add_parser("status", help="查看 campaign 进度")
    camp_status.add_argument("run_dir", type=Path)
    memory = research_commands.add_parser(
        "memory", help="上下文三层记忆（工作/短期/长期 + 指针外置 + 驱逐）")
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)
    mem_working = memory_commands.add_parser("working")
    mem_working.add_argument("memory_dir", type=Path)
    mem_working.add_argument("--text", required=True)
    mem_working.add_argument("--clear", action="store_true")
    mem_summary = memory_commands.add_parser("summary")
    mem_summary.add_argument("memory_dir", type=Path)
    mem_summary.add_argument("--json", type=Path, default=None, help="写入短期摘要的 JSON 文件")
    mem_push = memory_commands.add_parser("push")
    mem_push.add_argument("memory_dir", type=Path)
    mem_push.add_argument("--content", required=True)
    mem_push.add_argument("--importance", type=float, default=1.0)
    mem_eject = memory_commands.add_parser("evict")
    mem_eject.add_argument("memory_dir", type=Path)
    mem_eject.add_argument("--target", type=int, default=0)
    mem_snap = memory_commands.add_parser("snapshot")
    mem_snap.add_argument("memory_dir", type=Path)
    mem_note = memory_commands.add_parser(
        "note", help="写入同 run_dir 有界笔记；resume_checkpoint 为单槽覆盖")
    mem_note.add_argument("run_dir", type=Path, help="研究 run_dir（笔记落在 run_dir/memory）")
    mem_note.add_argument("--kind", default="resume_checkpoint",
                          choices=("resume_checkpoint", "action_note", "hypothesis_revision",
                                   "judgment_outcome", "rejection_reason"))
    mem_note.add_argument("--text", required=True)
    mem_note.add_argument("--ref", action="append", default=[],
                          help="可重复；checkpoint 仅允许 OBS-/LIT-/SCOOP-/FT-*")
    mem_note.add_argument("--study-id", default=None)
    observe = research_commands.add_parser("observe", help="V1.5 可观测性：trace / spans / privacy")
    observe_commands = observe.add_subparsers(dest="observe_command", required=True)
    obs_trace = observe_commands.add_parser("trace")
    obs_trace.add_argument("run_dir", type=Path)
    obs_trace.add_argument("--type", required=True)
    obs_trace.add_argument("--model", required=True)
    obs_trace.add_argument("--token-in", dest="token_in", type=int, default=0)
    obs_trace.add_argument("--token-out", dest="token_out", type=int, default=0)
    obs_trace.add_argument("--latency-ms", dest="latency_ms", type=int, default=0)
    obs_trace.add_argument("--event", default="")
    observe_commands.add_parser("spans").add_argument("run_dir", type=Path)
    observe_commands.add_parser("privacy").add_argument("run_dir", type=Path)
    vendor_commands.add_parser("inspect")
    idea_next = vendor_commands.add_parser("idea-next")
    idea_next.add_argument("run_dir", type=Path)
    idea_next.add_argument("--query")
    idea_next.add_argument("--base-url")
    idea_next.add_argument("--model")
    idea_to_arbor = vendor_commands.add_parser("idea-to-arbor")
    idea_to_arbor.add_argument("idea_run_dir", type=Path)
    idea_to_arbor.add_argument("arbor_run_dir", type=Path)
    idea_to_arbor.add_argument("--parent", default="n0")
    paper_search = vendor_commands.add_parser("paper-search")
    paper_search.add_argument("run_dir", type=Path)
    paper_search.add_argument("--query", action="append", required=True)
    paper_search.add_argument("--start-year", type=int, required=True)
    paper_search.add_argument("--end-year", type=int, required=True)
    paper_search.add_argument("--max-papers", type=int, default=10)
    paper_search.add_argument("--sources", nargs="+")
    paper_search.add_argument("--min-score", type=int)
    paper_search.add_argument("--no-parallel", action="store_true")
    paper_search.add_argument("--trusted-local", action="store_true")
    scoop_run = vendor_commands.add_parser("scoop-run")
    scoop_run.add_argument("idea_run_dir", type=Path)
    scoop_run.add_argument("scoop_run_dir", type=Path)
    scoop_run.add_argument("--base-url", required=True)
    scoop_run.add_argument("--model", required=True)
    scoop_run.add_argument("--refresh-fulltext", action="store_true", help="重试全文获取并归档旧的下游证据")
    scoop_run.add_argument("--start-year", type=int, default=2022)
    scoop_run.add_argument("--end-year", type=int, default=2026)
    scoop_run.add_argument("--trusted-local", action="store_true")
    scoop_status = vendor_commands.add_parser("scoop-status")
    scoop_status.add_argument("scoop_run_dir", type=Path)
    scoop_to_arbor = vendor_commands.add_parser("scoop-to-arbor")
    scoop_to_arbor.add_argument("idea_run_dir", type=Path)
    scoop_to_arbor.add_argument("scoop_run_dir", type=Path)
    scoop_to_arbor.add_argument("arbor_run_dir", type=Path)
    scoop_to_arbor.add_argument("--parent", default="n0")
    scoop_to_arbor.add_argument("--allow-provisional", action="store_true")
    arbor_evaluate = vendor_commands.add_parser("arbor-evaluate")
    arbor_evaluate.add_argument("arbor_run_dir", type=Path)
    arbor_evaluate.add_argument("experiment_dir", type=Path)
    arbor_evaluate.add_argument("--node", required=True)
    arbor_evaluate.add_argument("--candidate-index", type=int, required=True)
    arbor_evaluate.add_argument("--trusted-local", action="store_true")
    arbor_dispatch = vendor_commands.add_parser("arbor-dispatch")
    arbor_dispatch.add_argument("idea_run_dir", type=Path)
    arbor_dispatch.add_argument("scoop_run_dir", type=Path)
    arbor_dispatch.add_argument("arbor_run_dir", type=Path)
    arbor_dispatch.add_argument("experiment_dir", type=Path)
    arbor_dispatch.add_argument("--node", required=True)
    arbor_dispatch.add_argument("--base-url", required=True)
    arbor_dispatch.add_argument("--model", required=True)
    arbor_dispatch.add_argument("--allow-provisional", action="store_true")
    arbor_dispatch.add_argument("--trusted-local", action="store_true")
    research_snapshot = vendor_commands.add_parser("research-snapshot")
    research_snapshot.add_argument("arbor_run_dir", type=Path)
    research_snapshot.add_argument("experiment_dir", type=Path)
    code_propose = vendor_commands.add_parser("code-propose")
    code_propose.add_argument("idea_run_dir", type=Path)
    code_propose.add_argument("scoop_run_dir", type=Path)
    code_propose.add_argument("proposal_run_dir", type=Path)
    code_propose.add_argument("experiment_dir", type=Path)
    code_propose.add_argument("--base-url", required=True)
    code_propose.add_argument("--model", required=True)
    code_materialize = vendor_commands.add_parser("code-materialize")
    code_materialize.add_argument("proposal_run_dir", type=Path)
    code_materialize.add_argument("experiment_dir", type=Path)
    code_materialize.add_argument("--config-index", type=int, default=0)
    code_materialize.add_argument("--approved", action="store_true")
    arbor_init = vendor_commands.add_parser("arbor-init")
    arbor_init.add_argument("run_dir", type=Path)
    arbor_init.add_argument("--objective", required=True)
    arbor_init.add_argument("--dev-eval", required=True)
    arbor_init.add_argument("--test-eval", required=True)
    arbor_init.add_argument("--material", default=".")
    arbor_init.add_argument("--metric-direction", choices=("min", "max"), default="max")
    arbor_init.add_argument("--branching", type=int, default=3)
    arbor_init.add_argument("--max-depth", type=int, default=2)
    arbor_init.add_argument("--budget", type=int, default=12)
    for name in ("arbor-observe", "arbor-status", "arbor-validate", "arbor-state", "arbor-cycle"):
        sub = vendor_commands.add_parser(name)
        sub.add_argument("run_dir", type=Path)
    arbor_add = vendor_commands.add_parser("arbor-add")
    arbor_add.add_argument("run_dir", type=Path)
    arbor_add.add_argument("--parent", required=True)
    arbor_add.add_argument("--hypothesis", required=True)
    arbor_evidence = vendor_commands.add_parser("arbor-evidence")
    arbor_evidence.add_argument("run_dir", type=Path)
    arbor_evidence.add_argument("--node", required=True)
    arbor_evidence.add_argument("--dev-score", type=float, required=True)
    arbor_evidence.add_argument("--result", required=True)
    arbor_evidence.add_argument("--insight", required=True)
    arbor_evidence.add_argument("--branch-ref", required=True)
    arbor_propagate = vendor_commands.add_parser("arbor-propagate")
    arbor_propagate.add_argument("run_dir", type=Path)
    arbor_propagate.add_argument("--node", required=True)
    arbor_propagate.add_argument("--insight", required=True)
    arbor_propagate.add_argument("--to-root", action="store_true")
    arbor_prune = vendor_commands.add_parser("arbor-prune")
    arbor_prune.add_argument("run_dir", type=Path)
    arbor_prune.add_argument("--node", required=True)
    arbor_prune.add_argument("--reason", required=True)
    arbor_merge = vendor_commands.add_parser("arbor-merge")
    arbor_merge.add_argument("run_dir", type=Path)
    arbor_merge.add_argument("--node", required=True)
    arbor_merge.add_argument("--test-score", type=float, required=True)
    arbor_merge.add_argument("--branch-ref", required=True)
    for name in ("init", "scan", "search", "freeze", "confirm", "status", "report", "replay", "recover"):
        sub = experiment_commands.add_parser(name)
        sub.add_argument("project", type=Path)
        if name in ("search", "confirm"):
            sub.add_argument("--trusted-local", action="store_true",
                             help="执行已信任代码（无文件写作用域）")
            sub.add_argument("--sandbox", action="store_true",
                             help="OS 沙箱执行：Windows 低完整性文件写作用域（仅运行工作区可写）")
        if name == "search":
            sub.add_argument("--base-url", help="OpenAI-compatible /v1 URL；会发送目标、候选配置和开发集指标")
            sub.add_argument("--model")
        if name == "recover":
            sub.add_argument("--runner-stopped", action="store_true", help="确认原执行进程已结束")
        if name == "replay":
            sub.add_argument("--portable", action="store_true",
                             help="只跳过原宿主身份比较；仍校验输入、评估器、事件与逐样本预测")
    reproduce = experiment_commands.add_parser("reproduce", help="运行通用论文复现任务")
    reproduce_commands = reproduce.add_subparsers(dest="reproduce_command", required=True)
    for name in ("inspect", "init", "run", "verify", "status", "recover"):
        sub = reproduce_commands.add_parser(name)
        sub.add_argument("project", type=Path)
        if name in {"run", "verify"}:
            sub.add_argument("--trusted-local", action="store_true")
        if name == "recover":
            sub.add_argument("--runner-stopped", action="store_true", required=True,
                             help="确认原执行进程已结束")
    archive = experiment_commands.add_parser("archive", help="审计日志压缩归档（冷存储分层，不删除原库）")
    archive.add_argument("project", type=Path)
    isolation = experiment_commands.add_parser("isolation", help="安全边界 / 隔离状态自检")
    isolation.add_argument("project", type=Path)
    worker = research_commands.add_parser(
        "worker", help="研究 worker 运行时：分离式执行与 /v1/jobs 远端服务")
    worker_commands = worker.add_subparsers(dest="worker_command", required=True)
    supervise = worker_commands.add_parser("supervise", help=argparse.SUPPRESS,
                                           description="分离式 supervisor：detached 执行单个 job（隐藏命令）")
    supervise.add_argument("root", type=Path)
    supervise.add_argument("job_id")
    supervise.add_argument("--revisions", type=Path, default=None)
    worker_serve = worker_commands.add_parser(
        "serve", help="以 /v1/jobs REST 暴露 LocalWorker（部署到云端 GPU 盒子）")
    worker_serve.add_argument("jobs_root", type=Path)
    worker_serve.add_argument("--revisions", type=Path, required=True,
                              help="不可变 CodeRevision 仓库根目录")
    worker_serve.add_argument("--host", default="0.0.0.0")
    worker_serve.add_argument("--port", type=int, default=8670)
    worker_serve.add_argument("--token-env", default="POPPER_WORKER_TOKEN")
    search = commands.add_parser(
        "search", help="封存确认集后，在开发集上做最多 8 步代码树搜索")
    search.add_argument("--project", type=Path, required=True)
    search.add_argument("--run-dir", type=Path, required=True)
    search.add_argument("--data", type=Path, default=None, help="CSV 数据表；与已有实验二选一")
    search.add_argument("--target", default=None, help="目标列")
    search.add_argument("--metric", choices=("mse", "mae"), default=None)
    search.add_argument("--baseline", type=Path, default=None, help="基线 model.py")
    search.add_argument("--max-steps", type=int, default=8)
    search.add_argument("--trusted-local", action="store_true")
    search.add_argument("--sandbox", action="store_true")
    search.add_argument("--base-url", default=None)
    search.add_argument("--model", default=None)
    search.add_argument("--harness", choices=harness_names(), default=None)
    search.add_argument("--transport-column", default=None,
                        help="准备数据时写死的迁移列；与 --transport-threshold 同时给出")
    search.add_argument("--transport-threshold", default=None,
                        help="搜索为该列 ≤ 阈值，确认为该列 > 阈值；必须在准备数据时声明")
    search.add_argument("--claim-columns", default=None,
                        help="准备数据时声明的断言列；比值时依次为分子,分母")
    search.add_argument("--claim-relation", choices=("column", "ratio"), default="column",
                        help="column 使用该列；ratio 使用分子除以分母")
    search.add_argument("--claim-direction", choices=("positive", "negative"), default=None,
                        help="事先写死的方向；省略则只在搜索集上锁定一次")
    attach_cmd = commands.add_parser(
        "attach", help="扫描现有科研工作区并可选接入 .popper-intake / 初始化研究")
    attach_cmd.add_argument("workspace", type=Path)
    attach_cmd.add_argument("--apply", action="store_true")
    attach_cmd.add_argument("--data", default=None)
    attach_cmd.add_argument("--target", default=None)
    attach_cmd.add_argument("--split-column", default=None)
    attach_cmd.add_argument("--source-note", default="Attached local workspace dataset")
    attach_cmd.add_argument("--split-strategy", default=None)
    attach_cmd.add_argument("--seed", type=int, default=42)
    attach_cmd.add_argument("--train-ratio", default="0.6")
    attach_cmd.add_argument("--dev-ratio", default="0.2")
    attach_cmd.add_argument("--holdout-ratio", default="0.2")
    attach_cmd.add_argument("--run-dir", type=Path, default=None)
    attach_cmd.add_argument("--mcp-config", action="store_true")
    attach_cmd.add_argument("--ci", action="store_true")
    attach_cmd.add_argument("--force", action="store_true")
    mcp_cmd = commands.add_parser(
        "mcp", help="以零依赖 stdio JSON-RPC 2.0 启动受限 MCP 服务端")
    mcp_cmd.add_argument(
        "--root", type=Path, action="append", default=None,
        help="允许访问的工作区根目录（可重复；默认当前工作目录）")
    mcp_cmd.add_argument(
        "--mode", choices=("legacy", "v2"), default="legacy",
        help="MCP 服务端模式：legacy（默认 7 工具 JSONL）或 v2（8 工具 + Content-Length/JSONL）")
    mcp_cmd.add_argument(
        "--project", type=Path, default=None,
        help="可选默认项目目录（v2 模式）")
    mcp_cmd.add_argument(
        "--run-dir", type=Path, default=None,
        help="可选默认研究运行目录（v2 模式）")
    args = parser.parse_args(argv)
    experiment = None
    research_controller = None
    try:
        if args.command == "search":
            if bool(args.base_url) != bool(args.model):
                raise ProtocolError("--base-url 和 --model 必须同时提供")
            if any(item is not None for item in (args.data, args.target, args.metric)) and not (
                    args.data and args.target and args.metric):
                raise ProtocolError("数据表、目标列和指标必须同时提供")
            baseline = args.baseline
            if args.data is not None and baseline is None:
                baseline = Path(__file__).resolve().parent / "research" / "baselines" / "mean_model.py"
            if args.model and args.harness is None:
                args.harness = "json_agent"
            if args.harness is None and not args.model:
                from .harness.local_search import LocalSearchHarness
                harness = LocalSearchHarness()
            else:
                harness = _build_code_harness(args.harness, args.base_url, args.model,
                                              args.run_dir / "model-diagnostics")
            from .research.search_session import declared_claim, declared_transport, start_search
            claim = None
            if args.claim_columns or args.claim_direction or args.claim_relation != "column":
                claim = declared_claim(args.claim_columns, args.claim_direction, args.claim_relation)
            result = start_search(
                args.project, args.run_dir, data=args.data, target=args.target,
                metric=args.metric, baseline=baseline, max_steps=args.max_steps,
                trusted_local=args.trusted_local, sandboxed=args.sandbox,
                harness=harness,
                transport=declared_transport(args.transport_column, args.transport_threshold),
                claim=claim)
        elif args.command == "demo":
            if args.demo_command == "smoke":
                result = run_offline_smoke(root=args.root, case=args.case)
            else:
                result = initialize_demo(args.project, args.case)
        elif args.command == "serve":
            if bool(args.chat_base_url) != bool(args.chat_model):
                raise ProtocolError("--chat-base-url 和 --chat-model 必须同时提供")
            from .server import serve
            serve(args.project, args.port, args.trusted_local, args.campaign,
                  research_runs=tuple(args.research_run or ()),
                  workspace_roots=tuple(args.workspace_root or ()),
                  chat_base_url=args.chat_base_url, chat_model=args.chat_model)
            return 0
        elif args.command == "research":
            if args.research_command == "worker":
                if args.worker_command == "supervise":
                    from .research.workers.supervisor import supervise_job
                    result = supervise_job(args.root, args.job_id, args.revisions)
                else:
                    from .research.workers.server import serve as serve_worker
                    serve_worker(args.jobs_root, args.revisions, args.host, args.port,
                                 args.token_env)
                    return 0
            elif args.research_command == "literature":
                from .literature import LiteratureGraphStore, ingest_corpus
                if args.literature_command == "index":
                    with LiteratureGraphStore(args.index, readonly=False) as lit_store:
                        summary = ingest_corpus(lit_store, args.corpus, rebuild=args.rebuild)
                        result = {
                            "index_path": str(Path(args.index).resolve()),
                            **summary,
                            "stats": lit_store.stats(),
                        }
                elif args.literature_command == "gaps":
                    with LiteratureGraphStore(args.index, readonly=True) as lit_store:
                        gaps = lit_store.find_knowledge_gaps(limit=args.limit, topic=args.topic)
                        contradictions = lit_store.find_contradictions(
                            topic=args.topic, verified_only=True
                        )
                        result = {
                            "index_path": str(Path(args.index).resolve()),
                            "stats": lit_store.stats(),
                            "contradictions": contradictions,
                            "gaps": [g.to_dict() for g in gaps],
                        }
                else:
                    with LiteratureGraphStore(args.index, readonly=True) as lit_store:
                        result = lit_store.traverse_citations(
                            args.paper,
                            max_hops=args.hops,
                            grounded_only=args.grounded_only,
                        )
            elif args.research_command == "charter":
                from .literature import LiteratureGraphStore
                from .research.charter import (
                    CharterFormulator,
                    compile_charter_to_preregistration_draft,
                    load_charter,
                    save_charter,
                    validate_charter,
                )
                if args.charter_command == "propose":
                    with LiteratureGraphStore(args.index, readonly=True) as lit_store:
                        formulator = CharterFormulator(
                            evaluator_id=args.evaluator,
                            threshold=args.threshold,
                        )
                        charter_obj = formulator.propose(
                            lit_store,
                            topic=args.topic,
                            max_gaps=args.max_gaps,
                        )
                        validation = validate_charter(charter_obj, lit_store)
                        if not validation.ok:
                            raise ProtocolError(
                                "Proposed charter failed validation: "
                                + "; ".join(f"{i.code}({i.path})" for i in validation.issues)
                            )
                        saved_path = save_charter(charter_obj, args.out)
                        draft = compile_charter_to_preregistration_draft(charter_obj, lit_store)
                        result = {
                            "status": "proposed",
                            "charter_path": str(saved_path.resolve()),
                            "charter": charter_obj.to_dict(),
                            "validation": validation.to_dict(),
                            "preregistration_draft": draft,
                        }
                else:
                    raw_charter = load_charter(args.charter)
                    with LiteratureGraphStore(args.index, readonly=True) as lit_store:
                        validation = validate_charter(raw_charter, lit_store)
                        result = validation.to_dict()
            elif args.research_command == "repo":
                from .research.repo_evolution import (
                    MultiFileRepoEvolutionEngine,
                    RepoEvolutionPolicy,
                    RepoPatchSet,
                    compute_repo_tree_sha256,
                )
                if args.repo_command == "apply-patch":
                    patch_set = RepoPatchSet.from_json_file(args.patch)
                    policy = RepoEvolutionPolicy(
                        protected_paths=tuple(args.protected or ()),
                    )
                    engine = MultiFileRepoEvolutionEngine(args.repo, policy=policy)
                    try:
                        evo_res = engine.apply(
                            patch_set,
                            target_dir=args.out,
                            cleanup_on_failure=True,
                        )
                        result = evo_res.to_dict()
                    except ProtocolError as exc:
                        result = {
                            "ok": False,
                            "rolled_back": True,
                            "error": str(exc),
                        }
                else:
                    from .research.domain_evaluators import (
                        BenchmarkSuiteEvaluator,
                        ConservationInvariantEvaluator,
                        ExternalVerifierEvaluator,
                    )
                    eval_id = args.evaluator_id or f"{args.kind}:{args.evaluator.name}"
                    tree_sha = (
                        compute_repo_tree_sha256(args.worktree)
                        if args.worktree.is_dir() and not args.worktree.is_symlink()
                        else ""
                    )
                    if args.kind == "benchmark":
                        evaluator = BenchmarkSuiteEvaluator(
                            evaluator_id=eval_id,
                            evaluator_path=args.evaluator,
                            expected_sha256=args.expected_sha256,
                            timeout_s=args.timeout,
                        )
                    elif args.kind == "conservation":
                        evaluator = ConservationInvariantEvaluator(
                            evaluator_id=eval_id,
                            invariants=[],
                            evaluator_path=args.evaluator,
                            expected_sha256=args.expected_sha256,
                            timeout_s=args.timeout,
                        )
                    else:
                        evaluator = ExternalVerifierEvaluator(
                            evaluator_id=eval_id,
                            command=[
                                sys.executable,
                                str(args.evaluator.resolve()),
                                "--worktree",
                                "{worktree}",
                            ],
                            evaluator_path=args.evaluator,
                            expected_sha256=args.expected_sha256,
                            timeout_s=args.timeout,
                        )
                    receipt = evaluator.evaluate(
                        args.worktree,
                        candidate_tree_sha256=tree_sha,
                    )
                    result = receipt.to_dict()
            elif args.research_command == "swarm":
                from .swarm import SwarmDebateStore
                if args.swarm_command == "inspect":
                    with SwarmDebateStore(args.debate_db, readonly=True) as debate_store:
                        result = {
                            "debate_db": str(Path(args.debate_db).resolve()),
                            "chain_verification": debate_store.verify_chain(),
                            "summary": debate_store.summary(),
                            "decisions": debate_store.list_decisions(),
                        }
                else:
                    from .literature import LiteratureGraphStore
                    from .swarm.coordinator import ResearchSwarmCoordinator
                    repo_engine = None
                    patch_set = None
                    evaluator = None
                    if args.repo is not None:
                        from .research.repo_evolution import (
                            MultiFileRepoEvolutionEngine,
                            RepoEvolutionPolicy,
                        )
                        policy = RepoEvolutionPolicy(
                            protected_paths=tuple(args.protected or ()),
                        )
                        repo_engine = MultiFileRepoEvolutionEngine(args.repo, policy=policy)
                    if args.patch is not None:
                        from .research.repo_evolution import RepoPatchSet
                        patch_set = RepoPatchSet.from_json_file(args.patch)
                    if args.evaluator is not None:
                        if not args.expected_sha256:
                            raise ProtocolError("--evaluator 需要同时提供 --expected-sha256")
                        from .research.domain_evaluators import (
                            BenchmarkSuiteEvaluator,
                            ConservationInvariantEvaluator,
                            ExternalVerifierEvaluator,
                        )
                        eval_id = f"{args.evaluator_kind}:{args.evaluator.name}"
                        if args.evaluator_kind == "benchmark":
                            evaluator = BenchmarkSuiteEvaluator(
                                evaluator_id=eval_id,
                                evaluator_path=args.evaluator,
                                expected_sha256=args.expected_sha256,
                            )
                        elif args.evaluator_kind == "conservation":
                            evaluator = ConservationInvariantEvaluator(
                                evaluator_id=eval_id,
                                invariants=[],
                                evaluator_path=args.evaluator,
                                expected_sha256=args.expected_sha256,
                            )
                        else:
                            evaluator = ExternalVerifierEvaluator(
                                evaluator_id=eval_id,
                                command=[
                                    sys.executable,
                                    str(args.evaluator.resolve()),
                                    "--worktree",
                                    "{worktree}",
                                ],
                                evaluator_path=args.evaluator,
                                expected_sha256=args.expected_sha256,
                            )
                    with (
                        LiteratureGraphStore(args.literature_index, readonly=True) as lit_store,
                        SwarmDebateStore(args.debate_db, readonly=False) as debate_store,
                    ):
                        coord = ResearchSwarmCoordinator(
                            debate_store,
                            literature_store=lit_store,
                            repo_engine=repo_engine,
                            evaluator=evaluator,
                            patch_set=patch_set,
                            max_rounds=args.max_rounds,
                            dev_budget=args.dev_budget,
                        )
                        run_res = coord.run(topic=args.topic)
                        result = run_res.to_dict()
            elif args.research_command == "mechanism":
                from .mechanism import InterventionCompiler, MechanismAdjudicator
                if args.mechanism_command == "compile":
                    raw_prog = read_json(args.program)
                    battery = InterventionCompiler().compile(raw_prog)
                    result = battery.to_dict()
                    args.out.parent.mkdir(parents=True, exist_ok=True)
                    args.out.write_text(
                        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                        encoding="utf-8",
                    )
                else:
                    raw_battery = read_json(args.battery)
                    raw_results = read_json(args.results)
                    if isinstance(raw_results, dict) and isinstance(raw_results.get("results"), list):
                        raw_results = raw_results["results"]
                    verdict = MechanismAdjudicator().adjudicate(raw_battery, raw_results)
                    result = verdict.to_dict()
                    if args.out is not None:
                        args.out.parent.mkdir(parents=True, exist_ok=True)
                        args.out.write_text(
                            json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                            encoding="utf-8",
                        )
            elif args.research_command == "init":
                if bool(args.base_url) != bool(args.model):
                    raise ProtocolError("--base-url 和 --model 必须同时提供")
                policy = (DeepSeekResearchPolicy(args.base_url, args.model,
                                                 args.run_dir / "model-diagnostics")
                          if args.model else None)
                result = ResearchController.initialize(
                    args.project, args.run_dir, policy=policy,
                    budget_cap=args.budget_cap,
                    confirmation_contract=read_json(args.holdout_contract) if args.holdout_contract else None,
                    confirmation_public_key=args.holdout_public_key.read_text(encoding="utf-8").strip()
                    if args.holdout_public_key else None)
            elif args.research_command == "intake":
                from .research.intake import intake as intake_project
                result = intake_project(
                    args.project, raw=args.raw, split_strategy=args.split_strategy,
                    seed=args.seed, train_ratio=args.train_ratio, dev_ratio=args.dev_ratio,
                    holdout_ratio=args.holdout_ratio, source_note=args.source_note,
                    format=args.format, column=args.column, id_column=args.id_column,
                    id_lists=args.id_lists, target_column=args.target_column)
                print(canonical(result))
                return 0
            elif args.research_command == "intake-bundle":
                from .research.multisource import register_multisource_bundle
                spec_path = args.spec
                if not spec_path.exists():
                    rel_spec = portable_path(str(args.spec))
                    if rel_spec is not None and (args.project / rel_spec).exists():
                        spec_path = args.project / rel_spec
                result = register_multisource_bundle(
                    args.project,
                    read_json(spec_path),
                    allow_existing_seal=not args.no_existing_seal,
                )
                print(canonical(result))
                return 0
            elif args.research_command == "verify-intake":
                from .research.multisource import verify_multisource_bundle
                result = verify_multisource_bundle(args.project)
                print(canonical(result))
                return 0
            elif args.research_command == "recipe":
                from .research.recipe import approve_recipe, compile_recipe, propose_recipe
                if args.recipe_command == "propose":
                    result = propose_recipe(args.project, args.recipe)
                elif args.recipe_command == "approve":
                    result = approve_recipe(args.project, args.proposal)
                else:
                    result = compile_recipe(args.project, args.proposal, args.evaluator)
                print(canonical(result))
                return 0
            elif args.research_command == "adapter":
                from .research.intake import approve_adapter, register_adapter
                if args.adapter_command == "register":
                    result = register_adapter(
                        args.project, adapter_id=args.id, suffixes=args.suffix,
                        magic=args.magic, record_shape=args.record_shape,
                        implementation=args.implementation)
                else:
                    result = approve_adapter(
                        args.project, adapter_id=args.id, approver=args.approver)
                print(canonical(result))
                return 0
            elif args.research_command == "formulate":
                from .research.formulate import approve_problem, propose_problem
                if args.formulate_command == "propose":
                    result = propose_problem(args.project, read_json(args.proposal))
                else:
                    result = approve_problem(args.project, args.proposal)
                print(canonical(result))
                return 0
            elif args.research_command == "contract":
                from .research.contract import compile_contract, inspect_contract
                contract_body = read_json(args.contract)
                if args.contract_command == "compile":
                    compiled = compile_contract(contract_body)
                    result = {"evaluator_id": compiled.evaluator_id,
                              "evaluator_hash": compiled.evaluator_hash}
                else:
                    result = inspect_contract(contract_body)
                print(canonical(result))
                return 0
            elif args.research_command == "metrics" and args.metrics_command == "register":
                from .research.metrics import register_metric
                result = register_metric(
                    args.project, args.id, args.implementation, args.fixture, args.approver)
                print(canonical(result))
                return 0
            elif args.research_command == "followup":
                result = create_followup_study(
                    args.parent_run_dir, args.new_project, args.new_run_dir,
                    read_json(args.candidates_json), args.new_test,
                    budget=args.budget, objective=args.objective)
            elif args.research_command == "migrate-diffs":
                archive = RevisionDiffArchive(args.run_dir / "revisions")
                result = (archive.migrate(args.revision) if args.revision
                          else archive.migrate_all())
            elif args.research_command == "corpus":
                corpus = Corpus(args.corpus_dir)
                if args.corpus_command == "init":
                    result = corpus.initialize()
                elif args.corpus_command == "add":
                    result = corpus.add(args.type, args.literature, args.description,
                                        args.novelty, support_level=args.support_level)
                elif args.corpus_command == "share":
                    result = corpus.share(args.record)
                elif args.corpus_command == "stats":
                    result = corpus.stats()
                elif args.corpus_command == "list-community":
                    result = {"records": corpus.list_community()}
                elif args.corpus_command == "seed":
                    result = seed_corpus(args.corpus_dir, count=args.count,
                                         seed_file=args.seed_file)
                else:
                    result = corpus.verify_community(args.source)
            elif args.research_command == "ideate":
                run = IdeationRun(args.run_dir)
                if args.ideate_command == "register":
                    result = run.register_operator(args.name, args.a, args.b, args.order)
                else:
                    corpus = Corpus(args.corpus_dir)
                    card = run.ideate(corpus, operator=args.operator, question=args.question)
                    result = {"card": card, "commit": run.commit(card)}
            elif args.research_command == "metrics":
                registry = MetricsRegistry(args.registry)
                result = {"metrics": registry.load()}
            elif args.research_command == "evidence":
                store = EvidenceStore(args.store_dir)
                if args.evidence_command == "claim":
                    result = store.register_claim(args.claim_id, args.text, args.category)
                elif args.evidence_command == "reference":
                    result = store.register_reference(args.reference_id, args.status,
                                                       metadata_artifact=args.metadata_artifact)
                elif args.evidence_command == "bind":
                    result = store.bind(args.claim_id, args.evidence_id, args.value,
                                        args.source, args.artifact, selector=args.selector)
                elif args.evidence_command == "fix":
                    result = store.fix_claim(args.claim_id, args.evidence_id)
                else:
                    result = run_checks(args.manuscript, store)
            elif args.research_command == "review-risk":
                report = read_json(args.report) if args.report else None
                store = EvidenceStore(args.evidence_dir) if args.evidence_dir else None
                reviewer = RejectionReview(store, args.manuscript)
                if args.manuscript:
                    result = reviewer.from_manuscript(args.manuscript, report)
                else:
                    result = reviewer.assess(report)
            elif args.research_command == "materialize":
                if args.materialize_command in {"evidence", "verify-evidence"}:
                    from .research.evidence_binding import (export_research_evidence,
                                                            verify_research_evidence)
                    fn = (export_research_evidence if args.materialize_command == "evidence"
                          else verify_research_evidence)
                    result = fn(args.project_dir, args.research_run_dir, args.out_dir)
                elif args.materialize_command in {"bound-draft", "verify-bound-draft"}:
                    from .research.bound_manuscript import (materialize_bound_draft,
                                                            verify_bound_draft)
                    fn = (materialize_bound_draft
                          if args.materialize_command == "bound-draft"
                          else verify_bound_draft)
                    result = fn(args.project_dir, args.research_run_dir,
                                args.evidence_dir, args.manuscript_json, args.out_dir)
                elif args.materialize_command == "manuscript":
                    materializer = Materializer(args.project_dir)
                    manuscript_json = read_json(args.manuscript_json)
                    result = materializer.materialize(manuscript_json, args.out_dir,
                                                      args.template)
                else:
                    materializer = Materializer(args.project_dir)
                    result = materializer.build_repro_package(
                        args.out_dir, include_raw_evidence=args.include_raw_evidence)
            elif args.research_command in {"benchmark", "verify-benchmark"}:
                from .research.benchmark import (run_cross_domain_benchmark,
                                                 verify_cross_domain_benchmark)
                result = (run_cross_domain_benchmark(
                    args.out_dir, args.case, trusted_local=args.trusted_local)
                    if args.research_command == "benchmark" else
                    verify_cross_domain_benchmark(args.out_dir))
            elif args.research_command == "paper":
                if args.paper_command in {"compile", "verify", "review"}:
                    from contextlib import nullcontext
                    from .literature import LiteratureGraphStore
                    from .paper import (
                        AdversarialPeerReviewer,
                        ProofCarryingPaperCompiler,
                        verify_compiled_paper,
                    )
                    lit_ctx = (
                        LiteratureGraphStore(args.literature_index, readonly=True)
                        if args.literature_index is not None
                        else nullcontext(None)
                    )
                    with lit_ctx as lit_store:
                        if args.paper_command == "compile":
                            raw_doc = read_json(args.doc)
                            comp_res = ProofCarryingPaperCompiler().compile(
                                raw_doc, args.out_dir, literature_store=lit_store
                            )
                            result = comp_res.to_dict()
                        elif args.paper_command == "verify":
                            ver_res = verify_compiled_paper(
                                args.paper_dir, literature_store=lit_store
                            )
                            result = ver_res.to_dict()
                        else:
                            rev_res = AdversarialPeerReviewer().review(
                                args.paper_dir, literature_store=lit_store
                            )
                            result = rev_res.to_dict()
                else:
                    # 给 main() 末尾的 finally 去关：内联构造会让这个 sqlite 句柄没人接，
                    # 而在进程内调用 main()（工作台与测试都是）时它会一直开着。
                    experiment = Experiment(args.project)
                    flow = ManuscriptFlow(experiment)
                    if args.paper_command == "submit":
                        result = flow.submit(args.manuscript, args.evidence_dir, args.reason)
                    elif args.paper_command == "review-bound":
                        result = flow.review_bound(
                            args.manuscript, args.research_run_dir, args.evidence_dir,
                            args.draft_spec_json, args.reason)
                    elif args.paper_command == "submit-bound":
                        result = flow.submit_bound(
                            args.manuscript, args.research_run_dir, args.evidence_dir,
                            args.draft_spec_json, args.reason)
                    elif args.paper_command == "publish":
                        result = flow.publish(args.manuscript, args.reason)
                    elif args.paper_command == "publish-bound":
                        result = flow.publish_bound(
                            args.manuscript, args.research_run_dir, args.evidence_dir,
                            args.draft_spec_json, args.reason)
                    elif args.paper_command == "revert":
                        result = flow.revert(args.manuscript, args.to, args.reason)
                    elif args.paper_command == "recover-projection":
                        result = flow.recover_interrupted_projection(
                            args.manuscript, args.reason)
                    elif args.paper_command == "share":
                        result = flow.share(args.manuscript, args.destination, args.community_dir)
                    else:
                        result = flow.status()
            elif args.research_command == "campaign":
                orch = Orchestrator(args.run_dir)
                if args.campaign_command == "init":
                    steps = (read_json(args.steps_json) if args.steps_json
                             else DEFAULT_CAMPAIGN_STEPS)
                    result = orch.init(args.objective, steps)
                elif args.campaign_command == "run":
                    _reject_dual_exec_mode(args)
                    mode = "trusted_local" if args.trusted_local else \
                        ("sandboxed" if args.sandbox else None)
                    if mode is None:
                        raise ProtocolError("campaign run 需要 --trusted-local 或 --sandbox")
                    manifest = orch._load()
                    # vendor 节点（idea/literature/scoop/arbor/dispatch/propose/variant）要求
                    # 运行目录位于 workspace 根 integrations/runs 内（VendorRegistry._run_dir 约束）；
                    # 纯 Experiment 步骤（dev/freeze/confirm/materialize）不受限。
                    if any(s["key"] in {"idea", "literature", "scoop", "arbor",
                                        "dispatch", "propose", "variant"}
                           for s in manifest.get("steps", [])):
                        runs_root = (VendorRegistry().project_root / "integrations" / "runs").resolve()
                        if not args.run_dir.resolve().is_relative_to(runs_root):
                            raise ProtocolError(
                                "含 vendor 步骤时 campaign run_dir 必须位于 "
                                "<workspace>/integrations/runs 内")
                    config = {
                        "project": str(args.project.resolve()),
                        "mode": mode,
                        "base_url": args.base_url,
                        "model": args.model,
                        "queries": read_json(args.queries_json) if args.queries_json else None,
                        "start_year": args.start_year,
                        "end_year": args.end_year,
                        "materialize": read_json(args.materialize_json)
                        if args.materialize_json else None,
                        "proposal_approved": args.proposal_approved,
                        "allow_provisional": args.allow_provisional,
                        "refresh_fulltext": args.refresh_fulltext,
                        "config_index": args.config_index,
                        "objective": (manifest.get("objective") or ""),
                    }
                    result = orch.run(nodes=BUILTIN_NODES, config=config)
                else:
                    result = orch._load()
            elif args.research_command == "memory":
                if args.memory_command == "note":
                    from .research.memory_context import record_memory_entry
                    entry_id = record_memory_entry(
                        args.run_dir, args.kind, args.text,
                        refs=args.ref, study_id=args.study_id)
                    result = {"status": "recorded", "id": entry_id, "kind": args.kind,
                              "run_dir": str(args.run_dir)}
                else:
                    mem = Memory(args.memory_dir)
                    if args.memory_command == "working":
                        if args.clear:
                            mem.clear_working()
                            result = {"status": "cleared"}
                        else:
                            mem.set_working(args.text)
                            result = {"status": "set", "bytes": mem.working_size()}
                    elif args.memory_command == "summary":
                        if args.json:
                            mem.set_summary(read_json(args.json))
                        result = {"summary": mem.summary()}
                    elif args.memory_command == "push":
                        result = mem.externalize(args.content, args.importance)
                    elif args.memory_command == "evict":
                        evicted = mem.evict(args.target)
                        result = {"evicted": evicted, "count": len(evicted)}
                    else:
                        result = mem.snapshot()
            elif args.research_command == "observe":
                tracer = Tracer(args.run_dir)
                if args.observe_command == "trace":
                    span = {"type": args.type, "model": args.model,
                            "token_in": args.token_in, "token_out": args.token_out,
                            "latency_ms": args.latency_ms, "event": args.event}
                    tracer.trace(span)
                    result = {"status": "traced", "count": len(tracer.spans())}
                elif args.observe_command == "spans":
                    result = {"spans": tracer.spans()}
                else:
                    result = {"privacy_clean": tracer.privacy_scan()}
            elif args.research_command == "bundle":
                from .research.proof_bundle import compile_proof_bundle, verify_proof_bundle
                if args.bundle_command == "export":
                    sign_pem = (
                        args.sign_key.read_text(encoding="utf-8")
                        if args.sign_key else None
                    )
                    result = compile_proof_bundle(
                        args.run_dir,
                        args.out_path,
                        format=args.format,
                        manuscript_json=args.manuscript_json,
                        signing_private_key_pem=sign_pem,
                        bundle_version=args.bundle_version,
                    )
                else:
                    pub_pem = (
                        args.public_key.read_text(encoding="utf-8")
                        if args.public_key else None
                    )
                    result = verify_proof_bundle(
                        args.bundle_path,
                        public_key_pem=pub_pem,
                        require_signature=args.require_signature,
                    )
            else:
                if args.research_command in {"run", "confirm", "implement"}:
                    if bool(args.base_url) != bool(args.model):
                        raise ProtocolError("--base-url 和 --model 必须同时提供")
                    policy = (DeepSeekResearchPolicy(args.base_url, args.model,
                                                     args.run_dir / "model-diagnostics")
                              if args.model else None)
                else:
                    policy = None
                is_readonly_cmd = (
                    (args.research_command == "status")
                    or (args.research_command == "plan" and getattr(args, "context_only", False))
                )
                worker = None
                if getattr(args, "worker_url", None):
                    worker = RemoteWorker(
                        args.worker_url,
                        revisions=RevisionStore(
                            args.run_dir / "revisions",
                            create=not is_readonly_cmd,
                        ),
                    )
                research_controller = ResearchController(
                    args.run_dir,
                    policy=policy,
                    worker=worker,
                    harness=_build_code_harness(
                        getattr(args, "harness", None),
                        getattr(args, "base_url", None),
                        getattr(args, "model", None),
                        args.run_dir / "model-diagnostics",
                    ),
                    readonly=is_readonly_cmd,
                )
                if args.research_command == 'plan':
                    if bool(args.base_url) != bool(args.model):
                        raise ProtocolError('--base-url 和 --model 必须同时提供')
                    from .research.runtime import ResearchRuntime
                    if args.context_only:
                        result = ResearchRuntime.preview_context(research_controller, profile=args.profile)
                    else:
                        from .transport.pydantic_planner import PydanticPlannerClient
                        from .model_budget import ModelRequestBudget
                        model_requests = None
                        try:
                            call = None
                            if args.model:
                                model_requests = ModelRequestBudget(args.run_dir / 'planning-model-requests.sqlite',
                                    global_tokens=args.max_model_tokens, global_calls=args.max_model_calls,
                                    scope=args.session, scope_tokens=args.max_model_tokens,
                                    scope_calls=args.max_model_calls, unknown_usage_policy='reserve')
                                call = PydanticPlannerClient(args.base_url, args.model,
                                    diagnostics_dir=args.run_dir / 'model-diagnostics', request_budget=model_requests)
                            result = research_controller.planning_runtime(session_id=args.session, profile=args.profile,
                                max_experiments=args.max_experiments, max_decisions=args.max_decisions).run(
                                    call, trusted_local=args.trusted_local, sandboxed=args.sandbox)
                            if model_requests:
                                result['model_request_usage'] = model_requests.snapshot()
                        finally:
                            if model_requests:
                                model_requests.close()
                elif args.research_command == "run":
                    model_requests = None
                    planning_client = None
                    is_open_planning = research_controller.uses_open_planning()
                    if (research_controller.uses_registered_planning() or is_open_planning) and args.model:
                        from .model_budget import ModelRequestBudget
                        from .transport.pydantic_planner import PydanticPlannerClient
                        budget_scope = 'open-run' if is_open_planning else 'registered-run'
                        model_requests = ModelRequestBudget(args.run_dir / 'planning-model-requests.sqlite',
                            global_tokens=args.max_model_tokens, global_calls=args.max_model_calls,
                            scope=budget_scope, scope_tokens=args.max_model_tokens,
                            scope_calls=args.max_model_calls, unknown_usage_policy='reserve')
                        planning_client = PydanticPlannerClient(args.base_url, args.model,
                            diagnostics_dir=args.run_dir / 'model-diagnostics', request_budget=model_requests)
                    elif args.autonomous_design:
                        if not args.model or not args.base_url:
                            raise ProtocolError("自主设计需要可记账的模型端点")
                        if args.harness not in {None, "json_agent"}:
                            raise ProtocolError("自主设计需要可记账的 JSON 模型接入")
                        from .model_budget import ModelRequestBudget
                        from .scoop import make_json_client
                        from .harness.json_agent import JSONAgentHarness
                        model_requests = ModelRequestBudget(args.run_dir / "model-requests.sqlite",
                            global_tokens=args.max_model_tokens, global_calls=args.max_model_calls,
                            scope="autonomous-design", scope_tokens=args.max_model_tokens, scope_calls=args.max_model_calls)
                        call = make_json_client(args.base_url, args.model, args.run_dir / "model-diagnostics",
                                                request_budget=model_requests)
                        research_controller.policy._call = call
                        research_controller.harness = JSONAgentHarness(call, args.model)
                        from .research.envelope import build_envelope, save_envelope, load_envelope
                        from .research.prediction import research_contract
                        if load_envelope(args.run_dir) is None:
                            manifest = research_controller.manifest
                            save_envelope(args.run_dir, build_envelope(manifest["study_id"],
                                max_dev_runs=args.max_steps or 4, max_model_tokens=args.max_model_tokens,
                                max_wall_clock_minutes=args.max_wall_clock_minutes,
                                code_files=research_controller.exp.state()["spec"]["code_files"],
                                state_version=research_controller.store.get("study", manifest["study_id"])["state_version"],
                                allowed_actions=("design_dev", "implement", "repair", "execute_dev"),
                                contract_sha256=research_contract(manifest)))
                    try:
                        result = research_controller.run(
                            args.trusted_local, args.sandbox, args.max_steps,
                            args.auto_confirm, args.autonomous_code, autonomous_design=args.autonomous_design,
                            planning_client=planning_client)
                        if model_requests is not None:
                            result["model_request_usage"] = model_requests.snapshot()
                    finally:
                        if model_requests is not None:
                            model_requests.close()
                elif args.research_command == "confirm":
                    from .research.search_session import lock_claim_card, record_split_confirmation
                    lock_claim_card(research_controller.project)
                    result = research_controller.confirm(args.trusted_local, args.sandbox)
                    split_confirmation = record_split_confirmation(
                        research_controller, sandboxed=args.sandbox,
                        trusted_local=args.trusted_local)
                    if split_confirmation is not None:
                        result = {**result, "split_confirmation": split_confirmation}
                elif args.research_command == "implement":
                    result = research_controller.implement(
                        args.hypothesis, args.parent_revision, args.gpu_count)
                elif args.research_command == "execute-design":
                    result = research_controller.execute_registered_design(args.design)
                elif args.research_command == "prepare-confirmation":
                    result = research_controller.prepare_external_confirmation()
                elif args.research_command == "accept-confirmation":
                    result = research_controller.accept_external_confirmation(read_json(args.receipt))
                else:
                    result = research_controller.status()
                    if getattr(args, "brief", False):
                        from .research.resume_context import project_resume_context
                        result = {
                            **result,
                            "resume": project_resume_context(
                                args.run_dir,
                                phase=result.get("phase"),
                                integrity_ok=bool(
                                    (result.get("integrity") or {}).get("ok")),
                            ),
                        }
                        result = summarize_research_status(result)
        elif args.command == "experiment" and args.experiment_command == "reproduce":
            if args.reproduce_command == "inspect":
                result = inspect_reproduction(args.project)
            elif args.reproduce_command == "init":
                result = initialize_reproduction(args.project)
            else:
                task = ReproductionTask(args.project)
                if args.reproduce_command == "run":
                    result = task.run(args.trusted_local)
                elif args.reproduce_command == "verify":
                    result = task.verify(args.trusted_local)
                elif args.reproduce_command == "recover":
                    result = task.recover_interrupted()
                else:
                    result = task.audit()
        elif args.command == "experiment" and args.experiment_command == "gate":
            result = evaluate_gate(read_gate_context(args.context_path))
        elif args.command == "experiment" and args.experiment_command == "brownfield":
            bf = Brownfield(args.workspace)
            if args.bf_command == "load":
                result = bf.load(True)  # B1 递归扫描整个工作区
            elif args.bf_command == "ingest":
                result = bf.ingest(args.confirm_all)
            elif args.bf_command == "reproduce":
                paper = read_json(args.paper_values_json) if args.paper_values_json else {}
                result = bf.reproduce(paper, args.tolerance)
            elif args.bf_command == "audit":
                store = EvidenceStore(args.evidence_dir)
                result = bf.audit(store, args.manuscript)
            else:
                store = EvidenceStore(args.evidence_dir) if args.evidence_dir else None
                reviewer_report = read_json(args.report_json) if args.report_json else None
                result = bf.gap_report(store, args.manuscript, reviewer_report)
        elif args.command == "vendor":
            registry = VendorRegistry()
            if args.vendor_command == "inspect":
                result = registry.inspect()
            elif args.vendor_command == "idea-next":
                result = registry.idea_next(args.run_dir, args.query,
                                            args.base_url, args.model)
            elif args.vendor_command == "idea-to-arbor":
                result = registry.idea_to_arbor(
                    args.idea_run_dir, args.arbor_run_dir, args.parent)
            elif args.vendor_command == "paper-search":
                result = registry.paper_search(args.run_dir, args.query, args.start_year,
                                               args.end_year, args.max_papers, args.sources,
                                               args.min_score, not args.no_parallel,
                                               args.trusted_local)
            elif args.vendor_command == "scoop-run":
                result = registry.scoop_run(args.idea_run_dir, args.scoop_run_dir,
                                            args.base_url, args.model,
                                            args.start_year, args.end_year,
                                            refresh_fulltext=args.refresh_fulltext,
                                            trusted_local=args.trusted_local)
            elif args.vendor_command == "scoop-status":
                result = registry.scoop_status(args.scoop_run_dir)
            elif args.vendor_command == "scoop-to-arbor":
                result = registry.scoop_to_arbor(
                    args.idea_run_dir, args.scoop_run_dir, args.arbor_run_dir,
                    args.parent, args.allow_provisional)
            elif args.vendor_command == "arbor-evaluate":
                result = registry.arbor_evaluate(
                    args.arbor_run_dir, args.experiment_dir, args.node,
                    args.candidate_index, args.trusted_local)
            elif args.vendor_command == "arbor-dispatch":
                result = registry.arbor_dispatch(
                    args.idea_run_dir, args.scoop_run_dir, args.arbor_run_dir,
                    args.experiment_dir, args.node, args.base_url, args.model,
                    args.trusted_local, args.allow_provisional)
            elif args.vendor_command == "research-snapshot":
                result = registry.research_snapshot(args.arbor_run_dir, args.experiment_dir)
            elif args.vendor_command == "code-propose":
                result = registry.code_propose(
                    args.idea_run_dir, args.scoop_run_dir, args.proposal_run_dir,
                    args.experiment_dir, args.base_url, args.model)
            elif args.vendor_command == "code-materialize":
                result = registry.code_materialize(
                    args.proposal_run_dir, args.experiment_dir,
                    args.config_index, args.approved)
            elif args.vendor_command == "arbor-init":
                result = registry.arbor_init(args.run_dir, args.objective, args.dev_eval,
                                             args.test_eval, args.material, args.metric_direction,
                                             args.branching, args.max_depth, args.budget)
            elif args.vendor_command == "arbor-state":
                result = registry.arbor_state(args.run_dir)
            elif args.vendor_command == "arbor-cycle":
                result = registry.arbor_cycle(args.run_dir)
            elif args.vendor_command == "arbor-add":
                result = registry.arbor_add(args.run_dir, args.parent, args.hypothesis)
            elif args.vendor_command == "arbor-evidence":
                result = registry.arbor_evidence(args.run_dir, args.node, args.dev_score,
                                                  args.result, args.insight, args.branch_ref)
            elif args.vendor_command == "arbor-propagate":
                result = registry.arbor_propagate(args.run_dir, args.node, args.insight, args.to_root)
            elif args.vendor_command == "arbor-prune":
                result = registry.arbor_prune(args.run_dir, args.node, args.reason)
            elif args.vendor_command == "arbor-merge":
                result = registry.arbor_merge(args.run_dir, args.node, args.test_score,
                                               args.branch_ref)
            else:
                result = registry.arbor_read(args.run_dir, args.vendor_command.removeprefix("arbor-"))
        elif args.command == "observe":
            tracer = Tracer(args.run_dir)
            if args.observe_command == "trace":
                span = {"type": args.type, "model": args.model,
                        "token_in": args.token_in, "token_out": args.token_out,
                        "latency_ms": args.latency_ms, "event": args.event}
                tracer.trace(span)
                result = {"status": "traced", "count": len(tracer.spans())}
            elif args.observe_command == "spans":
                result = {"spans": tracer.spans()}
            else:
                result = {"privacy_clean": tracer.privacy_scan()}
        elif args.command == "experiment" and args.experiment_command == "init":
            result = initialize(args.project)
        elif args.command == "experiment" and args.experiment_command == "scan":
            root = args.project.resolve()
            if not root.is_dir():
                raise ProtocolError("项目目录不存在")
            # Read-only, bounded, explicit-file ingestion. No environment or hidden-file scanning.
            files = []
            for path in root.iterdir():
                if path.is_file() and path.suffix.lower() in {".py", ".md", ".tex", ".json"}:
                    files.append({"path": path.name, "bytes": path.stat().st_size})
            result = {"project": str(root), "files": sorted(files, key=lambda f: f["path"]),
                      "adapter": "registered_python_mse", "ready_for_init": (root / "experiment.json").is_file(),
                      "scope": "顶层文件清单；不自动推断实验语义"}
        elif args.command == "experiment" and args.experiment_command == "evaluate":
            if args.evaluate_command == "a3":
                result = run_a3(args.case_dir, quote_corpus=args.quote_corpus)
            elif args.evaluate_command == "scoop-fpr":
                result = run_scoop_fpr(args.corpus_dir, out_dir=args.out_dir)
            else:
                evaluator = Evaluator(args.project_dir)
                if args.evaluate_command == "replay":
                    result = evaluator.replay_check()
                elif args.evaluate_command == "ablation":
                    result = evaluator.ablation(remove=args.remove)
                else:
                    result = evaluator.acceptance_report()
        elif args.command == "experiment" and args.experiment_command == "archive":
            experiment = Experiment(args.project)
            result = experiment.archive_events(Path(args.project) / ".popper" / "archive")
        elif args.command == "experiment" and args.experiment_command == "isolation":
            result = isolation_status(args.project)
        elif args.command == "attach":
            if (args.mcp_config or args.ci) and not args.apply:
                raise ProtocolError("写入 .mcp.json 或 CI 工作流需要显式传入 --apply")
            from .research.attach import attach_workspace
            result = attach_workspace(
                args.workspace,
                apply=args.apply,
                data=args.data,
                target_column=args.target,
                split_column=args.split_column,
                source_note=args.source_note,
                split_strategy=args.split_strategy,
                seed=args.seed,
                train_ratio=args.train_ratio,
                dev_ratio=args.dev_ratio,
                holdout_ratio=args.holdout_ratio,
                run_dir=args.run_dir,
            )
            if args.apply and (args.mcp_config or args.ci):
                from .attach import write_attach_integrations
                result["attach_integrations"] = write_attach_integrations(
                    args.workspace,
                    write_mcp_config=args.mcp_config,
                    write_ci_workflow=args.ci,
                    force=args.force,
                )
        elif args.command == "mcp":
            if args.mode == "v2":
                from .mcp_server import MCPServer
                roots = tuple(args.root) if args.root else (
                    tuple(dict.fromkeys(p for p in (args.project, args.run_dir) if p is not None))
                    or (Path.cwd(),)
                )
                server = MCPServer(
                    roots,
                    default_project=args.project,
                    default_run_dir=args.run_dir,
                )
                return server.serve_stdio()
            from .mcp_server import PopperMCPServer
            roots = tuple(args.root) if args.root else (Path.cwd(),)
            server = PopperMCPServer(roots)
            return server.serve()
        else:
            experiment = Experiment(args.project)
            if args.experiment_command == "search":
                if bool(args.base_url) != bool(args.model):
                    raise ProtocolError("--base-url 和 --model 必须同时提供")
                _reject_dual_exec_mode(args)
                proposer = make_proposer(args.base_url, args.model) if args.model else None
                result = experiment.search(trusted_local=args.trusted_local,
                                           sandboxed=args.sandbox, proposer=proposer)
            elif args.experiment_command == "confirm":
                _reject_dual_exec_mode(args)
                result = experiment.confirm(args.trusted_local, args.sandbox)
            elif args.experiment_command == "recover":
                if not args.runner_stopped:
                    raise ProtocolError("先停止原执行进程，再使用 --runner-stopped")
                result = experiment.recover()
            else:
                result = (experiment.replay(portable=args.portable)
                          if args.experiment_command == "replay" else
                          getattr(experiment,
                                  args.experiment_command
                                  if args.experiment_command != "status" else "state")())
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        if (args.command == "research" and args.research_command == "benchmark"
                and result["status"] != "passed"):
            return 1
        if (args.command == "research" and args.research_command == "bundle"
                and args.bundle_command == "verify" and not result.get("ok")):
            return 1
        if (args.command == "research" and args.research_command == "charter"
                and args.charter_command == "verify" and not result.get("ok")):
            return 1
        if (args.command == "research" and args.research_command == "repo"
                and args.repo_command == "apply-patch" and not result.get("ok")):
            return 1
        if (args.command == "research" and args.research_command == "repo"
                and args.repo_command == "evaluate" and not result.get("passed")):
            return 1
        if (args.command == "research" and args.research_command == "swarm"
                and args.swarm_command == "run" and result.get("outcome") != "approved_for_dev"):
            return 1
        if (args.command == "research" and args.research_command == "swarm"
                and args.swarm_command == "inspect"
                and not (result.get("chain_verification") or {}).get("ok")):
            return 1
        if (args.command == "research" and args.research_command == "mechanism"
                and args.mechanism_command == "adjudicate"
                and result.get("mechanism_status") != "mechanistically_corroborated_within_tested_interventions"):
            return 1
        if (args.command == "research" and args.research_command == "paper"
                and args.paper_command in {"compile", "verify"} and not result.get("ok")):
            return 1
        if (args.command == "research" and args.research_command == "paper"
                and args.paper_command == "review" and result.get("decision") != "accept_verified"):
            return 1
        if args.command == "demo" and args.demo_command == "smoke" and not result.get("ok"):
            return 1
        return 0
    except (ProtocolError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"Popper: {error}", file=sys.stderr)
        return 2
    finally:
        if experiment:
            experiment.close()
        if research_controller:
            research_controller.close()
