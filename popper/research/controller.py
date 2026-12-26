"""可恢复的证据驱动 Research Controller（R1/R3 首个真实执行切片）。"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from .. import sandbox
from ..core import (Experiment, ProtocolError, _require_holdout_seal, canonical,
                    dataset, digest, evaluator_pack, file_hash, inside, model_inputs,
                    portable_path, read_json, repeat_values, score, write_json)
from ..harness import for_policy as harness_for_policy
from .actions import (ADD_CONTROL, REQUEST_CONFIRMATION, RUN_EXPERIMENT, STOP,
                      CONCLUDE_SCOPE_BOUNDARY, IMPLEMENT_REVISION,
                      REQUEST_SCOPE_BOUNDARY_CONFIRMATION,
                      REPAIR_IMPLEMENTATION, ActionProposal)
from .context import build_context
from .contracts import (Decision, DesignStatus, ExperimentDesign, Hypothesis,
                        HypothesisStatus, Observation, RunStatus, Study,
                        StudyStatus)
from .evaluation_service import IndependentEvaluator, scoring_code_hash
from .diagnostics import (extract_dev_split_policy,
                          generate_and_store_diagnostics, load_diagnostics,
                          partition_dev_rows, record_failure_diagnostic)
from .models import EvidenceDrivenPolicy
from .revisions import (CodeEdit, RevisionStore,
                        resolve_code_edit_replacement,
                        source_control_provenance)
from .runtime_facade import OPEN_PLANNING_PROTOCOL, REGISTERED_PLANNING_PROTOCOLS
from .store import ResearchStore
from .workers import (JobSpec, LocalWorker, TERMINAL_JOB_STATUSES, Worker,
                      job_invocation, staged_input_artifacts)


def _format_execution_gate_hint(execution_gate, *, error_type=None):
    """Build crisp, secret-free diagnostic feedback for worker execution failures."""
    if error_type == "UnexecutedRevision":
        if isinstance(execution_gate, dict):
            if execution_gate.get("reason") == "trace_incomplete":
                return (
                    "Execution trace did not complete before exit; check for runtime, "
                    "syntax, or import errors in the edited code."
                )
            files_info = execution_gate.get("files") or {}
            unexecuted_parts = []
            for rel_path in sorted(files_info):
                row = files_info.get(rel_path) or {}
                changed = row.get("changed_lines") or []
                executed = row.get("executed_changed_lines") or []
                if changed and not executed:
                    line_preview = ", ".join(str(n) for n in changed[:12])
                    if len(changed) > 12:
                        line_preview += ", ..."
                    unexecuted_parts.append(f"{rel_path} lines [{line_preview}]")
            if unexecuted_parts:
                return (
                    f"Edited lines did not execute: {'; '.join(unexecuted_parts)}. "
                    "If you added a new mode or branch, pass matching config_overrides "
                    "(e.g. {'mode': '<new_mode>'}) or modify the currently active code path."
                )
        return (
            "Edited code statements did not execute during dev evaluation. "
            "Check config_overrides to ensure any new mode/branch is activated, "
            "or edit the active code path directly."
        )
    if error_type in {
        "SyntaxError", "IndentationError", "TabError", "ImportError",
        "ModuleNotFoundError", "NameError", "TypeError", "AttributeError",
        "KeyError", "ValueError", "ZeroDivisionError", "RuntimeError",
    }:
        return (
            f"Worker execution failed with {error_type} before producing valid metrics; "
            "fix the code edit or config_overrides and retry."
        )
    return None


class RevisionExecutionError(ProtocolError):
    """A completed worker failure, eligible for bounded implementation repair."""

    def __init__(self, revision_id, status, error_type, *, execution_gate=None, detail=None):
        self.revision_id = revision_id
        self.status = status
        self.error_type = error_type
        self.execution_gate = execution_gate if isinstance(execution_gate, dict) else None
        self.detail = detail if isinstance(detail, str) and detail.strip() else None
        message = f"CodeRevision 执行失败: {status}/{error_type}"
        if self.detail:
            message = f"{message} ({self.detail})"
        super().__init__(message)


def research_lifecycle_phase(study_status, core_phase, decisions, *,
                             external_frozen=False, external_submitted=False):
    """Pure presentation of the Controller lifecycle; never an authorization.

    Both the executing Controller and the read-only workbench projection use
    this ordering. Readers must not construct a Controller, whose initialization
    reconciles reservations and worker state.
    """
    if study_status != StudyStatus.ACTIVE.value:
        return study_status
    if external_frozen:
        return ("external_confirmation_pending" if external_submitted
                else "external_preparation_incomplete")
    if core_phase in {"confirming", "confirmation_failed"}:
        return core_phase
    if core_phase == "completed":
        return "ready_for_confirmation"
    if not isinstance(core_phase, str):
        return "unavailable"
    if decisions and decisions[-1]["action"] in {
            REQUEST_CONFIRMATION, REQUEST_SCOPE_BOUNDARY_CONFIRMATION}:
        return "ready_for_confirmation"
    return "researching"


class ResearchController:
    _readonly: bool = False

    @staticmethod
    def adaptive_runtime(directory, contract, data_paths, baseline_source, **kwargs):
        """Explicit v2 factory; legacy constructors and candidate declarations stay frozen."""
        from .adaptive_runtime import AdaptiveResearchRuntime
        return AdaptiveResearchRuntime(directory, contract, data_paths, baseline_source, **kwargs)
    """在已初始化 Popper 实验上执行自主、可审计的研究决策循环。"""

    MANIFEST = "research.json"

    @classmethod
    def initialize(cls, project, run_dir, policy=None, budget_cap=None,
                   confirmation_contract=None, confirmation_public_key=None):
        project, run_dir = Path(project).resolve(), Path(run_dir).resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = run_dir / cls.MANIFEST
        if manifest_path.exists():
            controller = cls(run_dir, policy=policy)
            try:
                return controller.status()
            finally:
                controller.close()
        exp = Experiment(project)
        try:
            state = exp.verify_inputs()
            spec = state["spec"]
        finally:
            exp.close()
        if state["phase"] != "searching":
            raise ProtocolError("只能从尚未冻结、未消费确认集的实验初始化 research")
        followup_lineage = None
        if "followup-lineage.json" in spec.get("provenance_files", []):
            from .followup import validate_followup_lineage
            followup_lineage = validate_followup_lineage(
                read_json(project / "followup-lineage.json"), spec,
                state["input_hashes"][spec["test"]])
        pack = evaluator_pack(state["evaluator_id"])
        dev_rows = dataset(project / spec["dev"], state["evaluator_id"])
        init_protocol = (
            read_json(project / "judgment-protocol.json")
            if "judgment-protocol.json" in spec.get("provenance_files", [])
            else None
        )
        split_policy = extract_dev_split_policy(
            spec, init_protocol, evaluator_id=state["evaluator_id"]
        )
        if split_policy is not None:
            planning_protocol = (spec.get("metadata") or {}).get("planning_protocol")
            if planning_protocol not in REGISTERED_PLANNING_PROTOCOLS:
                raise ProtocolError(
                    "dev_split_policy is only permitted with planning_protocol in "
                    "{'research-runtime/v1', 'research-runtime/v3'}"
                )
            partition_dev_rows(
                dev_rows,
                state["evaluator_id"],
                split_policy,
                groups=(init_protocol.get("groups") if init_protocol else None),
                analysis_slices=spec.get("analysis_slices"),
                analysis_slice_splits=spec.get("analysis_slice_splits"),
            )
        registered_repeat_values = repeat_values(pack, dev_rows, spec)
        repeat_unit = pack.repeat_unit()
        external_confirmation = None
        if (confirmation_contract is None) != (confirmation_public_key is None):
            raise ProtocolError("确认合同与独立固定的服务公钥必须同时提供")
        if confirmation_contract is not None:
            if set(spec.get('analysis_slice_splits',['dev','test']))!={'dev','test'}:
                raise ProtocolError('外部签名确认尚不支持按阶段限定的分析切片；不能忽略该范围配置')
            if 'confirmation_train' in spec:
                raise ProtocolError('外部确认合同尚不支持 confirmation_train 重拟合；不能静默改变训练身份')
            if getattr(pack, "units_from_data", False):
                raise ProtocolError("数据内分析单元尚不能使用外部确认合同")
            from .confirmation_contracts import validate_contract
            contract = validate_contract(confirmation_contract, confirmation_public_key)
            expected = {"train_sha256": state["input_hashes"][spec["train"]],
                        "dev_sha256": state["input_hashes"][spec["dev"]],
                        "evaluator_id": state["evaluator_id"], "evaluator_hash": state["evaluator_hash"],
                        "scoring_code_sha256": scoring_code_hash(), "seeds": spec["seeds"],
                        "min_effect": spec["min_improvement"]}
            for name, value in expected.items():
                if contract[name] != value:
                    raise ProtocolError(f"确认合同与预注册开发实验不一致: {name}")
            slices = spec.get("analysis_slices", [])
            if contract.get("analysis_slices", []) != slices or (
                    slices and contract["schema_version"] != "2.0"):
                raise ProtocolError("确认合同未冻结预注册分析切片")
            external_confirmation = {"contract": confirmation_contract,
                                     "pinned_public_key": confirmation_public_key}
        policy = policy or EvidenceDrivenPolicy()
        generated = (policy.generate_hypotheses(spec["objective"], spec["candidates"])
                     if hasattr(policy, "generate_hypotheses") else None)
        if generated is None:
            generated = [_default_hypothesis(config, spec["metric"])
                         for config in spec["candidates"]]
        if len(generated) != len(spec["candidates"]):
            raise ProtocolError("假设数量必须与预注册候选数量相同")

        input_identity = {"input_hashes": state["input_hashes"],
                          "evaluator_hash": state["evaluator_hash"]}
        family_id = "F-" + digest(input_identity)[:16]
        study_id = "S-" + digest({"family_id": family_id, "run_dir": str(run_dir)})[:16]
        control_hypothesis_id = "H-control-" + digest(spec["baseline"])[:12]
        candidate_ids = ["H-" + digest({"index": i, "config": config})[:16]
                         for i, config in enumerate(spec["candidates"])]
        configs = {control_hypothesis_id: spec["baseline"]}
        configs.update(zip(candidate_ids, spec["candidates"]))
        cap = float(budget_cap if budget_cap is not None else spec["budget"] + 3)
        from .intake import STUDY_BUDGET_FLOOR, assert_study_budget_floor
        if cap < STUDY_BUDGET_FLOOR:
            raise ProtocolError("research budget 至少需要覆盖基线、一个候选和两次确认计分")
        assert_study_budget_floor(project, cap)
        manifest = {
            "schema_version": "1.0", "project": str(project), "study_id": study_id,
            'judgment_schema': 'research-judgment/v1',
            "family_id": family_id, "control_hypothesis_id": control_hypothesis_id,
            "candidate_hypothesis_ids": candidate_ids, "configs": configs,
            "metric": spec["metric"], "scorer_id": state["evaluator_id"],
            "scorer_hash": state["evaluator_hash"],
            # seeds 为 1.0 兼容投影；repeat_* 才是领域中立语义。分析单元域包
            # 在 dev 划分上冻结实际 block/unit ID，而不是伪造训练种子。
            "seeds": registered_repeat_values,
            "repeat_unit": repeat_unit,
            "repeat_values": registered_repeat_values,
            "scoring_code_sha256": scoring_code_hash(),
            "min_meaningful_effect": spec["min_improvement"],
            "analysis_slices": spec.get("analysis_slices", []),
            "budget_cap": cap, "input_identity": input_identity,
            "capability_mode": ("model_generated_hypotheses" if generated and
                                hasattr(policy, "generate_hypotheses")
                                else "registered_hypothesis_baseline"),
            "policy": getattr(policy, "name", type(policy).__name__),
            "hypotheses": generated,
        }
        from .prediction import build_prediction
        manifest["schema_version"] = "2.0"
        manifest["prediction_contract"] = build_prediction(state["evaluator_id"],
            spec["min_improvement"], scope=digest(input_identity))
        from .formulate import load_approved_explanations
        explanations = load_approved_explanations(project)
        if explanations:
            manifest["explanations"] = explanations
        if external_confirmation is not None:
            manifest["external_confirmation"] = external_confirmation
        if followup_lineage is not None:
            manifest["followup_lineage"] = followup_lineage
        write_json(manifest_path, manifest)
        store = ResearchStore(run_dir / "research.sqlite")
        try:
            from .intake import import_intake_events, record_study_budget
            import_intake_events(store, project)
            scope = canonical({"project": str(project),
                               "manifest_sha256": file_hash(manifest_path),
                               "trust": "development_evaluation_in_separate_process_same_account"})
            store.create_study(Study(study_id, family_id, spec["objective"], scope,
                                     data_exposure=(spec["train"], spec["dev"]),
                                     budget_cap=cap))
            if followup_lineage is not None:
                store.lineage.add_edge(
                    study_id=study_id,
                    source_kind="study",
                    source_id=followup_lineage["parent_study_id"],
                    relation="followup_lineage",
                    target_kind="study",
                    target_id=study_id,
                    metadata={
                        "kind": followup_lineage.get("kind"),
                        "parent_manifest_sha256": followup_lineage.get("parent_manifest_sha256"),
                        "parent_input_identity_sha256": followup_lineage.get("parent_input_identity_sha256"),
                    },
                )
            if (project / ".popper-intake" / "intake.sqlite").is_file():
                record_study_budget(project, budget_cap=cap, family_id=family_id,
                                    study_id=study_id, run_dir=run_dir)
            _create_hypothesis_and_design(
                store, manifest, control_hypothesis_id,
                {"mechanism": "预注册基线作为方向统一效应的对照",
                 "applicability": "当前固定开发划分",
                 "predictions": ["提供候选比较的控制值"],
                 "falsification": ["基线无法成功执行或独立重算"],
                 "alternatives": []}, is_control=True)
            for hypothesis_id, hypothesis in zip(candidate_ids, generated):
                _create_hypothesis_and_design(store, manifest, hypothesis_id, hypothesis)
            if 'judgment-protocol.json' in spec.get('provenance_files', []):
                protocol = read_json(project / 'judgment-protocol.json')
                for alternate_id in protocol.get('hypothesis_predictions', {}):
                    if alternate_id in candidate_ids:
                        continue
                    alternate_config = spec['candidates'][0]
                    if 'hypothesis_contrasts' in protocol:
                        primary = next(h for h,c in protocol['hypothesis_contrasts'].items() if c['alternative_id']==alternate_id)
                        alternate_config = manifest['configs'][primary]
                    shadow = {**manifest, 'configs': {**manifest['configs'], alternate_id: alternate_config}}
                    _create_hypothesis_and_design(store, shadow, alternate_id, {
                        'mechanism': 'Performance lies within the frozen practical-equivalence interval',
                        'applicability': 'Frozen analysis units and registered scope',
                        'predictions': [canonical(protocol['hypothesis_predictions'][alternate_id])],
                        'falsification': ['Confidence interval falls outside the registered interval'],
                        'alternatives': ['The registered candidate exceeds its frozen effect threshold']})
        finally:
            store.close()
        controller = cls(run_dir, policy=policy)
        try:
            return controller.status()
        finally:
            controller.close()

    def __init__(self, run_dir, policy=None, worker=None, harness=None, *, readonly: bool = False):
        self.run_dir = Path(run_dir).resolve()
        self.manifest_path = self.run_dir / self.MANIFEST
        if not self.manifest_path.is_file():
            raise ProtocolError("research 尚未初始化")
        self.manifest = read_json(self.manifest_path)
        self.project = Path(self.manifest["project"]).resolve()
        self._readonly = bool(readonly)
        self.exp = Experiment(self.project, readonly=self._readonly)
        self.store = ResearchStore(self.run_dir / "research.sqlite", readonly=self._readonly)
        try:
            self.policy = policy or EvidenceDrivenPolicy()
            # 编码 Agent 只提案；写入权、预算与覆盖门禁仍在内核（RevisionStore/本类）手里。
            # 自带 propose_revision 的策略被降级成 harness 的一种，控制器不再直连提案者。
            self.harness = harness or harness_for_policy(self.policy)
            self.evaluator = None if self._readonly else IndependentEvaluator(
                self.project, self.run_dir / "evaluations")
            self.revisions = RevisionStore(self.run_dir / "revisions", create=not self._readonly)
            # 可通过构造注入替换后端（默认本地分离式 worker），面向 Worker Protocol 解耦。
            self.worker: Worker = worker if worker is not None else LocalWorker(
                self.run_dir / "jobs", self.revisions, create=not self._readonly)
            for design in self.store.list("design"):
                if design.get("execution_config") is not None and design.get("study_id") == self.manifest["study_id"]:
                    hid = design["hypothesis_id"]
                    self.manifest["configs"][hid] = design["execution_config"]
                    if hid not in self.manifest["candidate_hypothesis_ids"]:
                        self.manifest["candidate_hypothesis_ids"].append(hid)
            self._verify_inputs()
            # 启动对账：回收上次崩溃/中断遗留的开发集悬空预留，不依赖崩溃前补偿是否跑完。
            if not self._readonly:
                self.store.reconcile_budget(self.manifest["study_id"])
        except Exception:
            # 构造失败也必须归还 sqlite 句柄：未关闭的连接会锁住研究库，
            # 让上层无法删除/重建研究目录，也让失败原因被后续错误掩盖。
            self.close()
            raise

    def _require_writable(self):
        if getattr(self, "_readonly", False):
            raise ProtocolError("只读 ResearchController 禁止写入")

    def close(self):
        if getattr(self, "store", None):
            self.store.close()
            self.store = None
        if getattr(self, "exp", None):
            self.exp.close()
            self.exp = None

    def _verify_inputs(self):
        integrity = self.store.verify()
        if not integrity["ok"]:
            raise ProtocolError(f"research store 完整性失败: {integrity['reason']}")
        study = self.store.get("study", self.manifest["study_id"])
        scope = json.loads(study["scope"])
        if file_hash(self.manifest_path) != scope["manifest_sha256"]:
            raise ProtocolError("research manifest 已修改；不能静默继续")
        bound_scoring_code = self.manifest.get("scoring_code_sha256")
        if bound_scoring_code is not None and bound_scoring_code != scoring_code_hash():
            raise ProtocolError("独立计分实现与 study 注册版本不同；旧研究不能静默继续")
        state = self.exp.verify_inputs()
        current = {"input_hashes": state["input_hashes"],
                   "evaluator_hash": state["evaluator_hash"]}
        if current != self.manifest["input_identity"]:
            raise ProtocolError("底层实验身份与 research manifest 不一致")
        self._dev_split_config(state)
        if not getattr(self, "_readonly", False):
            for job in self.worker.list_jobs():
                if job["status"] in TERMINAL_JOB_STATUSES:
                    self.worker.collect(job["job_id"])
            # 重连：把「停在 running 但 supervisor 已死」的 job 判基础设施失败（不重跑）。
            self.worker.reap_stale()
        external = self._external_submission_record()
        if external is not None:
            from .confirmation_bundle import verify_bundle
            enrollment = self.manifest["external_confirmation"]
            bundle, _ = verify_bundle(self._external_bundle_dir(), enrollment["pinned_public_key"])
            if digest(bundle) != external["submission_sha256"]:
                raise ProtocolError("已冻结的独立确认提交发生变化")
            receipt_path = self.run_dir / "external-confirmation" / "result.json"
            result_decision = self.store.get("decision", "DEC-result-" + bundle["submission_id"])
            if receipt_path.exists():
                from .confirmation_contracts import validate_result
                envelope = read_json(receipt_path)
                validate_result(envelope, enrollment["contract"], bundle, enrollment["pinned_public_key"])
                if result_decision is not None and json.loads(result_decision["rationale"])["external_receipt_sha256"] != digest(envelope):
                    raise ProtocolError("独立确认回执与已记录结论不同")
            elif result_decision is not None:
                raise ProtocolError("已记录的独立确认回执缺失")
        return state

    def _registered_protocol_for_state(self, state):
        spec = state["spec"]
        if "judgment-protocol.json" in spec.get("provenance_files", []):
            proto_path = self.project / "judgment-protocol.json"
            if proto_path.is_file():
                return read_json(proto_path)
        return None

    def _dev_split_config(self, state):
        spec = state["spec"]
        protocol = self._registered_protocol_for_state(state)
        split_policy = extract_dev_split_policy(
            spec, protocol, evaluator_id=state["evaluator_id"]
        )
        if split_policy is not None:
            planning_protocol = (spec.get("metadata") or {}).get("planning_protocol")
            if planning_protocol not in REGISTERED_PLANNING_PROTOCOLS:
                raise ProtocolError(
                    "dev_split_policy is only permitted with planning_protocol in "
                    "{'research-runtime/v1', 'research-runtime/v3'}"
                )
        return split_policy, protocol

    def _baseline_diag_inputs(self):
        control_id = self.manifest["control_hypothesis_id"]
        control_design_id = self._current_design_id(control_id)
        baseline_obs = self._observation_for_design(control_design_id, "dev")
        if baseline_obs is None:
            return None, None
        artifact_id = baseline_obs.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            return None, None
        req_path = Path(artifact_id).parent / "request.json"
        if not req_path.is_file():
            return None, None
        req = read_json(req_path)
        preds = req.get("predictions")
        if not isinstance(preds, list) or not preds:
            return None, None
        return baseline_obs["run_id"], preds

    def _predictions_from_evaluation(self, state, evaluated, core_result=None):
        artifact_id = evaluated.get("artifact_id") if isinstance(evaluated, dict) else None
        eval_request = None
        eval_dir = None
        if isinstance(artifact_id, str) and artifact_id.strip():
            eval_dir = Path(artifact_id).parent
            req_path = eval_dir / "request.json"
            if req_path.is_file():
                eval_request = read_json(req_path)
                preds = eval_request.get("predictions")
                if isinstance(preds, list) and preds:
                    return eval_dir.name, preds, eval_request
        if core_result is not None:
            core_run_dir = self.project / ".popper" / "runs" / core_result["run_id"]
            invocation = evaluator_pack(state["evaluator_id"]).invocation()
            preds = []
            for point in core_result.get("per_seed", []):
                p = core_run_dir / invocation.prediction_name(point["seed"])
                if p.is_file():
                    preds.append({"seed": point["seed"], "path": str(p), "sha256": file_hash(p)})
            eval_run_id = eval_dir.name if eval_dir is not None else core_result["run_id"]
            return eval_run_id, preds, eval_request
        return None, [], eval_request

    def _finalize_dev_folds_and_diagnostics(
        self,
        *,
        state,
        run_id,
        design_id,
        hypothesis_id,
        evaluated,
        predictions,
        eval_run_id,
        eval_request=None,
    ):
        split_policy, protocol = self._dev_split_config(state)
        groups = protocol.get("groups") if protocol else None
        allowed_row_ids = None
        source_split = "dev"
        if split_policy is not None:
            folds = self.evaluator.score_dev_folds(
                state,
                eval_run_id,
                predictions,
                split_policy,
                split="dev",
                groups=groups,
            )
            allowed_row_ids = folds["dev_diag_ids"]
            source_split = "dev_diag"
        if hypothesis_id == self.manifest["control_hypothesis_id"]:
            return
        pack = evaluator_pack(state["evaluator_id"])
        from ..domains.protocol import ALIGNED_PREDICTION
        has_aligned_preds = bool(predictions) and all(
            isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and Path(item["path"]).is_file()
            for item in predictions
        )
        if (
            split_policy is None
            and getattr(pack, "task_shape", None) == ALIGNED_PREDICTION
            and not has_aligned_preds
        ):
            return
        hypothesis = self.store.get("hypothesis", hypothesis_id)
        hyp_version = hypothesis["version"] if hypothesis else 1
        baseline_run_id, baseline_predictions = self._baseline_diag_inputs()
        diag = generate_and_store_diagnostics(
            run_dir=self.run_dir,
            project=self.project,
            spec=state["spec"],
            study_id=self.manifest["study_id"],
            run_id=run_id,
            design_id=design_id,
            hypothesis_id=hypothesis_id,
            hypothesis_version=hyp_version,
            input_hashes=state["input_hashes"],
            evaluator_id=state["evaluator_id"],
            predictions=predictions,
            evaluation_request=eval_request,
            request_sha256=(
                evaluated.get("request_sha256") if isinstance(evaluated, dict) else None
            ),
            baseline_run_id=baseline_run_id,
            baseline_predictions=baseline_predictions,
            protocol=protocol,
            allowed_row_ids=allowed_row_ids,
            source_split=source_split,
            split="dev",
        )
        self._record_diagnostic_sidecar(diag)

    def _record_diagnostic_sidecar(self, diag):
        if getattr(self, "_readonly", False) or not isinstance(diag, dict):
            return
        diag_id = diag.get("diag_id")
        if not isinstance(diag_id, str) or not diag_id:
            return
        summary = {
            "n_rows": diag.get("n_rows"),
            "metric": diag.get("metric"),
            "residual_quantiles": diag.get("residual_quantiles", {}),
            "worst_subgroups": list(diag.get("worst_subgroups", []))[:3],
            "feature_error_signals": list(diag.get("feature_error_signals", []))[:5],
            "execution_failure_mode": diag.get("execution_failure_mode"),
        }
        self.store.diagnostic_sidecars.upsert(
            diag_id=diag_id,
            study_id=diag["study_id"],
            run_id=diag["run_id"],
            design_id=diag["design_id"],
            hypothesis_id=diag["hypothesis_id"],
            hypothesis_version=diag["hypothesis_version"],
            source_split=diag["source_split"],
            artifact_sha256=digest(diag),
            summary=summary,
        )
        self.store.lineage.add_edge(
            study_id=diag["study_id"],
            source_kind="run",
            source_id=diag["run_id"],
            relation="diagnosed_as",
            target_kind="diagnostic",
            target_id=diag_id,
            metadata={
                "hypothesis_id": diag["hypothesis_id"],
                "hypothesis_version": diag["hypothesis_version"],
                "source_split": diag["source_split"],
            },
        )

    def _record_dev_failure_diagnostic(
        self, *, run_id, design_id, hypothesis_id, error, stage, state=None
    ):
        if hypothesis_id == self.manifest["control_hypothesis_id"]:
            return
        source_split = "dev"
        dataset_sha256 = ""
        if isinstance(state, dict):
            spec = state.get("spec") or {}
            dev_rel = spec.get("dev")
            if isinstance(dev_rel, str):
                dataset_sha256 = (state.get("input_hashes") or {}).get(dev_rel, "")
            try:
                split_policy, _ = self._dev_split_config(state)
                if split_policy is not None:
                    source_split = "dev_diag"
            except Exception:
                pass
        else:
            try:
                spec = read_json(self.project / "experiment.json")
                dev_rel = spec.get("dev")
                if isinstance(dev_rel, str):
                    dataset_sha256 = (
                        self.manifest.get("input_identity", {})
                        .get("input_hashes", {})
                        .get(dev_rel, "")
                    )
                protocol = (
                    read_json(self.project / "judgment-protocol.json")
                    if "judgment-protocol.json" in spec.get("provenance_files", [])
                    and (self.project / "judgment-protocol.json").is_file()
                    else None
                )
                if (
                    extract_dev_split_policy(
                        spec, protocol, evaluator_id=self.manifest.get("scorer_id")
                    )
                    is not None
                ):
                    source_split = "dev_diag"
            except Exception:
                pass
        hypothesis = self.store.get("hypothesis", hypothesis_id)
        hyp_version = hypothesis["version"] if hypothesis else 1
        error_type = (
            str(getattr(error, "error_type", None) or type(error).__name__)
            if isinstance(error, RevisionExecutionError)
            else type(error).__name__
        )
        try:
            diag = record_failure_diagnostic(
                run_dir=self.run_dir,
                study_id=self.manifest["study_id"],
                run_id=run_id,
                design_id=design_id,
                hypothesis_id=hypothesis_id,
                hypothesis_version=hyp_version,
                evaluator_id=self.manifest["scorer_id"],
                metric=self.manifest["metric"],
                error_type=error_type,
                stage=stage,
                reason=str(error),
                non_finite_count=0,
                source_split=source_split,
                split="dev",
                dataset_sha256=dataset_sha256,
            )
            if not getattr(self, "_readonly", False) and isinstance(diag, dict):
                self._record_diagnostic_sidecar(diag)
                run_row = self.store.get("run", run_id)
                raw_cfg = self.manifest.get("configs", {}).get(hypothesis_id)
                clean_cfg = (
                    {k: v for k, v in raw_cfg.items() if k != "_revision_id"}
                    if isinstance(raw_cfg, dict) else {}
                )
                failure_mode = diag.get("execution_failure_mode") or {}
                self.store.failure_modes.record(
                    study_id=self.manifest["study_id"],
                    hypothesis_id=hypothesis_id,
                    hypothesis_version=hyp_version,
                    design_id=design_id,
                    revision_id=run_row.get("revision_id") if run_row else None,
                    source_split=source_split,
                    failure_kind="execution_failure",
                    signature_payload={
                        "config_sig": clean_cfg,
                        "failure_kind": "execution_failure",
                        "top_feature_index": None,
                        "error_type": failure_mode.get("error_type") or error_type,
                    },
                    pattern={
                        "config_signature": clean_cfg,
                        "error_type": failure_mode.get("error_type") or error_type,
                        "stage": failure_mode.get("stage") or stage,
                        "reason": failure_mode.get("reason") or error_type,
                    },
                    diagnostic_refs=[diag["diag_id"]],
                )
        except Exception:
            pass

    def _external_bundle_dir(self):
        return self.run_dir / "external-confirmation" / "bundle"

    def _external_submission_record(self):
        records = [item for item in self.store.list("decision")
                   if item["study_id"] == self.manifest["study_id"]
                   and item["action"] == "freeze_external_confirmation"]
        if len(records) > 1:
            raise ProtocolError("同一研究不能冻结多份独立确认提交")
        return json.loads(records[0]["rationale"]) if records else None

    def _external_is_frozen(self):
        return self._external_submission_record() is not None or self._external_bundle_dir().exists()

    def _require_scoring_binding(self):
        if self.manifest.get("scoring_code_sha256") is None:
            raise ProtocolError(
                "旧 research 未绑定计分源码，只允许读取和审计；请创建新的 research 运行目录。"
                "新目录仍使用原研究家族预算，不能把历史分数与新计分实现混用")

    def _write_prediction_successor(self, tested_explanation_id, baseline, observation,
                                    threshold, revised_mechanism=None):
        """预测没达到冻结阈值时写下后继提案。工程失败不走这里。"""
        from .successor import successor_for_failure, write_successor_proposal
        from .prediction import evaluate_prediction
        spec = read_json(self.project / "experiment.json")
        holdout_sha = self.manifest["input_identity"]["input_hashes"][spec["test"]]
        study = self.store.get("study", self.manifest["study_id"])
        if self.manifest.get("prediction_contract") and revised_mechanism is None:
            revised_mechanism = (f"待验证后继研究：基于开发观察设计不同干预的对照，"
                                 f"在新确认数据上检验 {self.manifest['metric']['name']}，"
                                 "不据本次阈值结果裁定机制胜负。")
        proposal = successor_for_failure(
            explanations=self.manifest["explanations"],
            tested_explanation_id=tested_explanation_id,
            observation_refs=(baseline["observation_id"], observation["observation_id"]),
            parent_threshold=threshold,
            parent_question=study["question"],
            parent_holdout_sha256=holdout_sha,
            revised_mechanism=revised_mechanism,
            prediction_result=(evaluate_prediction(self.manifest["prediction_contract"],
                    baseline["value"] - observation["value"] if self.manifest["metric"]["direction"] == "min"
                    else observation["value"] - baseline["value"],
                    repeat_unit=self.manifest.get("repeat_unit", "train_seed"))
                if self.manifest.get("prediction_contract") else None))
        write_successor_proposal(self.run_dir, proposal)

    def _record(self, proposal, observation_refs=(), budget_request=0.0):
        judgments = [j for j in self.store.list('judgment')
                     if j['observation_refs'] and set(j['observation_refs']) == set(observation_refs)]
        study = self.store.get("study", self.manifest["study_id"])
        ordinal = len(self.store.list("decision")) + 1
        decision_id = "DEC-" + digest({"ordinal": ordinal,
                                        "proposal": proposal.as_dict(),
                                        "refs": list(observation_refs)})[:18]
        return self.store.add_decision(Decision(
            decision_id, self.manifest["study_id"], study["state_version"],
            tuple(observation_refs), proposal.kind, proposal.alternatives,
            proposal.rationale, budget_request,
            actor=proposal.source, model=proposal.model,
            judgment_refs=tuple(j['judgment_id'] for j in judgments)))

    def _update_judgments(self, baseline, observation):
        if self.manifest.get('judgment_schema') != 'research-judgment/v1':
            return []  # Old runs remain not_recorded; never manufacture historical judgments.
        descriptor = None
        ids = [observation['hypothesis_id']]
        state = self._verify_inputs()
        if 'judgment-protocol.json' in state['spec'].get('provenance_files', []):
            protocol=read_json(self.project/'judgment-protocol.json')
            from .comparison_registry import compare
            ids, descriptor = compare(self, baseline, observation, protocol)
        references = (baseline['observation_id'], observation['observation_id'])
        result = []
        from .scientific_authority import authorize_evidence_write
        with authorize_evidence_write(actor='research_controller'):
            for hid in ids:
                version = self.store.get('hypothesis', hid)['version']
                existing = [j for j in self.store.list('judgment')
                            if j['hypothesis_id'] == hid and j['hypothesis_version'] == version
                            and tuple(j['observation_refs']) == references
                            and j['comparison_artifact'] == descriptor]
                result.append(existing[-1] if existing else self.store.record_judgment(
                    hid, version, references, comparison_artifact=descriptor))
        if not getattr(self, "_readonly", False):
            for item in result:
                if item.get("scope") != "dev" or item.get("new_judgment") != "refuted":
                    continue
                hid = item["hypothesis_id"]
                hver = item["hypothesis_version"]
                design_id = (
                    observation.get("design_id")
                    if hid == observation.get("hypothesis_id")
                    else _design_id(hid, hver)
                )
                run_id = (
                    observation.get("run_id")
                    if hid == observation.get("hypothesis_id")
                    else None
                )
                run_row = self.store.get("run", run_id) if run_id else None
                revision_id = run_row.get("revision_id") if run_row else None
                raw_cfg = self.manifest.get("configs", {}).get(hid)
                clean_cfg = (
                    {k: v for k, v in raw_cfg.items() if k != "_revision_id"}
                    if isinstance(raw_cfg, dict) else {}
                )
                diag_rows = [
                    d for d in self.store.list_diagnostic_sidecars(item["study_id"])
                    if d.get("hypothesis_id") == hid and d.get("hypothesis_version") == hver
                ]
                latest_diag = diag_rows[-1] if diag_rows else None
                diag_refs = [d["diag_id"] for d in diag_rows[-2:]] if diag_rows else []
                top_signals = (
                    list((latest_diag.get("summary") or {}).get("feature_error_signals") or [])[:3]
                    if latest_diag else []
                )
                top_feat_idx = top_signals[0].get("feature_index") if top_signals else None
                self.store.failure_modes.record(
                    study_id=item["study_id"],
                    hypothesis_id=hid,
                    hypothesis_version=hver,
                    design_id=design_id,
                    revision_id=revision_id,
                    source_split="dev",
                    failure_kind="refuted_judgment",
                    signature_payload={
                        "config_sig": clean_cfg,
                        "failure_kind": "refuted_judgment",
                        "top_feature_index": top_feat_idx,
                        "error_type": None,
                    },
                    pattern={
                        "config_signature": clean_cfg,
                        "top_feature_index": top_feat_idx,
                        "top_feature_signals": top_signals,
                        "reason": item.get("reason") or "refuted_judgment",
                    },
                    evidence_refs=list(item.get("observation_refs") or []),
                    diagnostic_refs=diag_refs,
                )
        return result

    def _mark_development_scored(self, hypothesis_id):
        """开发观察只表示已评分。科学支持留给确认判断。"""
        hypothesis = self.store.get("hypothesis", hypothesis_id)
        if hypothesis["status"] == HypothesisStatus.UNTESTED.value:
            self.store.set_hypothesis_status(
                hypothesis_id, hypothesis["version"], HypothesisStatus.INCONCLUSIVE)

    def _apply_confirmation_statuses(self, judgments):
        mapping = {"supported": HypothesisStatus.SUPPORTED_IN_SCOPE,
                   "refuted": HypothesisStatus.CONTRADICTED_IN_SCOPE,
                   "inconclusive": HypothesisStatus.INCONCLUSIVE,
                   "not_evaluated": HypothesisStatus.INCONCLUSIVE}
        allowed = set(self.manifest["candidate_hypothesis_ids"])
        from .scientific_authority import authorize_evidence_write
        with authorize_evidence_write(actor='research_controller'):
            for judgment in judgments:
                if judgment.get("scope") != "confirmation" or judgment["hypothesis_id"] not in allowed:
                    continue
                target = mapping[judgment["new_judgment"]]
                hypothesis = self.store.get("hypothesis", judgment["hypothesis_id"])
                if hypothesis["status"] != target.value:
                    self.store.set_hypothesis_status(
                        judgment["hypothesis_id"], hypothesis["version"], target)

    def _observation_for_design(self, design_id, scope="dev"):
        rows = [o for o in self.store.list("observation")
                if o.get("design_id") == design_id and o.get("scope") == scope]
        if not rows:
            return None
        if scope != "dev" or len(rows) == 1:
            return rows[0]
        from .tree_search import representative_observation
        return representative_observation(rows, self.manifest["metric"]["direction"])

    def _record_development_observations(self, run_id, evaluated, scope="dev"):
        """Persist the global score and every preregistered diagnostic slice."""
        common = {"run_id": run_id, "scorer_id": self.manifest["scorer_id"],
                  "unit": self.manifest["metric"]["name"],
                  "artifact_id": evaluated["artifact_id"],
                  "artifact_sha256": evaluated["artifact_sha256"],
                  "evaluator_service_hash": evaluated["service_sha256"],
                  "trust": evaluated["trust"]}
        observation_id = "OBS-" + digest(
            {"run_id": run_id, "request": evaluated["request_sha256"], "scope": scope})[:18]
        self.store.observations.add(Observation(
            observation_id, value=evaluated["mean"], uncertainty=evaluated["std"],
            scope=scope, selector="mean", **common))
        if scope != "dev":
            return self.store.get("observation", observation_id)
        for index, item in enumerate(evaluated.get("slices", [])):
            scope = f"dev:slice:{item['slice_id']}"
            slice_id = "OBS-" + digest(
                {"run_id": run_id, "request": evaluated["request_sha256"], "scope": scope})[:18]
            self.store.observations.add(Observation(
                slice_id, value=item["mean"], uncertainty=item["std"], scope=scope,
                selector=f"slices.{index}.mean", **common))
        return self.store.get("observation", observation_id)

    def _current_design_id(self, hypothesis_id):
        hypothesis = self.store.get("hypothesis", hypothesis_id)
        return _design_id(hypothesis_id, hypothesis["version"])

    def _registered_revision(self, state, design_id):
        """把项目已注册代码镜像为不可变、内容寻址的 CodeRevision（无编辑）。

        已注册实现不经过 propose_revision，拿不到编辑，无法用 RevisionStore.create；
        这里复刻 confirmation_runner 的「冻结注册候选」做法，直接落一份 immutable
        快照，让已注册实现与生成 revision 共用同一条分离式 worker 执行路径。
        """
        spec = state["spec"]
        identity = {
            "kind": "registered_implementation_dev",
            "design_id": design_id,
            "source_input_hashes": state["input_hashes"],
            "source_control": source_control_provenance(self.project, spec["code_files"]),
            "diff_sha256": digest(""),
            "entrypoint": spec["entrypoint"],
            "files": {name: state["input_hashes"][name] for name in spec["code_files"]},
        }
        revision_id = "REV-" + digest(identity)[:24]
        target = (self.revisions.root / revision_id).resolve()
        if target.exists():
            manifest = self.revisions.verify(revision_id)
            if manifest["identity"] != identity:
                raise ProtocolError("registered revision identity 冲突")
            return manifest
        staging = (self.revisions.root / (revision_id + ".staging")).resolve()
        try:
            code_dir = staging / "code"
            for name in spec["code_files"]:
                source = (self.project / name).resolve()
                if not source.is_file() or file_hash(source) != state["input_hashes"][name]:
                    raise ProtocolError(f"已注册代码发生修改: {name}")
                destination = code_dir / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
            files = {str(path.relative_to(code_dir)).replace("\\", "/"): file_hash(path)
                     for path in sorted(code_dir.rglob("*.py"))}
            manifest = {"schema_version": "1.0", "revision_id": revision_id,
                        "identity": identity, "entrypoint": spec["entrypoint"],
                        "registered_code_files": sorted(spec["code_files"]),
                        "added_code_files": [], "files": files,
                        "diff": "",
                        "status": "immutable"}
            staging.mkdir(parents=True, exist_ok=True)
            write_json(staging / "revision.json", manifest)
            staging.rename(target)
            return manifest
        except Exception:
            if staging.exists() and staging.is_relative_to(self.revisions.root):
                shutil.rmtree(staging)
            raise

    def _dev_sealed_paths(self, state):
        spec = state["spec"]
        candidates = [
            inside(self.project, spec["test"]),
            inside(self.project, spec["dev"]),
        ]
        for path in (
            self.project / "oracle-private.json",
            self.project / ".popper-intake" / "holdout-seal.json",
            self.project / ".popper-intake" / "holdout.sqlite",
            self.project / ".popper" / "state.db",
            self.run_dir / "research.sqlite",
        ):
            if path.is_file() and not path.is_symlink():
                candidates.append(path.resolve())
        seen = set()
        result = []
        for path in candidates:
            resolved = Path(path).resolve()
            if resolved not in seen:
                seen.add(resolved)
                result.append(resolved)
        return result

    def _staged_inputs(self, invocation, inputs_dir, state, rows, config, evaluator_id, *, split='dev'):
        """按声明的输入角色落位输入制品，返回 InputArtifact tuple。

        落位名与 job_invocation() 生成的 args 同源（都来自 invocation.inputs），
        否则域包换个输入基名就会静默产生「候选读不到输入」的失败。
        """
        sources = {}
        for role, basename in invocation.inputs:
            target = inputs_dir / basename
            if role == "train":
                train = state['spec'].get('confirmation_train',state['spec']['train']) if split=='test' else state['spec']['train']
                sources[role] = (self.project / train, state["input_hashes"][train])
            elif role == "inputs":
                write_json(target, model_inputs(rows, evaluator_id))
                sources[role] = (target, file_hash(target))
            elif role == "config":
                staged_config = (
                    {k: v for k, v in config.items() if k != "_revision_id"}
                    if isinstance(config, dict) else config
                )
                write_json(target, staged_config)
                sources[role] = (target, file_hash(target))
            else:
                raise ProtocolError(f"未支持的调用输入角色: {role!r}")
        return staged_input_artifacts(invocation, sources)

    def _evaluate_registered_via_worker(self, config, design_id, sandboxed=True,
                                        revision=None, should_cancel=None):
        """通过分离式 worker 执行已注册代码（dev split）。

        与 ``self.exp.evaluate()`` 的同步路径产出相同的核心 result 契约，只是把 seed 执行
        从控制器调用栈迁到 worker（detach + 可重连），并复用 ``register_run`` /
        ``complete_run`` 分离出的 DB 生命周期，避免打破 freeze/confirm/replay。

        ``sandboxed`` 透传到 JobSpec：True 走沙箱后端（生成代码的安全保证），False 走
        trusted-local 进程组（无后端平台可用，用户自负代码可信）。

        已注册实现（控制基线 / 未生成 revision 的候选）走本方法。**生成代码 revision
        的候选在 test split 上确认** 走 ``_evaluate_via_worker(..., split="test", revision=...)``，
        以便对齐 holdout 封读窗口并复用 dev 阶段已落盘的不可变 revision。
        """
        state = self.exp.verify_inputs()
        revision = revision or self._registered_revision(state, design_id)
        return self._evaluate_via_worker(config, design_id, revision, "dev",
                                         sandboxed=sandboxed, should_cancel=should_cancel)

    def _evaluate_via_worker(self, config, design_id, revision, split="dev", sandboxed=True,
                             should_cancel=None):
        """通过分离式 worker 执行给定 CodeRevision，并把核心 run 注册/完成到 Experiment。

        与 ``self.exp.evaluate()`` 同步路径产出相同的核心 result 契约，只是把执行迁到
        worker（detach + 可重连）。``split`` 决定数据划分；``split="test"`` 启用
        holdout sealing（保留集读隔离窗口覆盖整段 Worker 执行）。

        ``revision`` 是已 ``verify`` 的 CodeRevision manifest。已注册实现需先经
        ``_registered_revision`` 落一份不可变快照再传入；生成代码 revision 直接复用
        dev 阶段已落盘的 revision（revision_id 与 dev run 一致）。

        ``sandboxed`` 透传到 JobSpec：True 走沙箱后端（生成代码的安全保证），False 走
        trusted-local 进程组（无后端平台可用，用户自负代码可信）。
        """
        if split == "test":
            # 必须在 register_run（提交 test_consumed）之前确认本平台能封住保留集，
            # 否则用户会在没有任何隔离的情况下白丢一次测试访问。与 evaluate() 内
            # 同样的检查互补：test split 必然经过 begin_confirmation → _evaluate_via_worker，
            # 所以这里先过门，begin_confirmation 里的同一检查是兜底。
            _require_holdout_seal(sandboxed, "test")
        rid, state, prior = self.exp.register_run(config, split)
        if prior is not None:
            return prior
        started = time.monotonic()
        try:
            spec = state["spec"]
            evaluator_id = state["evaluator_id"]
            revision_id = revision["revision_id"]
            revision_sha = file_hash(self.revisions.path(revision_id) / "revision.json")
            run_dir = self.exp.home / "runs" / rid
            run_dir.mkdir(parents=True, exist_ok=True)
            rows = dataset(self.project / spec[split], evaluator_id)
            inputs_dir = self.run_dir / "revision-inputs" / revision_id
            inputs_dir.mkdir(parents=True, exist_ok=True)
            pack = evaluator_pack(evaluator_id)
            artifacts = self._staged_inputs(
                pack.invocation(), inputs_dir, state, rows, config, evaluator_id, split=split)
            protocol = self._registered_protocol_for_state(state)
            expect_model_audit = (
                protocol is not None
                and protocol.get('schema') != 'open-unit-ci/v1'
            )
            should_seal_dev = (
                sandboxed
                and split == "dev"
                and (
                    self.uses_open_planning()
                    or revision.get("identity", {}).get("kind") != "registered_implementation_dev"
                )
            )
            if sandboxed and split == "test":
                sealed = [inside(self.project, spec["test"])]
            elif should_seal_dev:
                sealed = self._dev_sealed_paths(state)
            else:
                sealed = []
            sealed_arg = tuple(str(p) for p in sealed) if sealed else ()
            seed_specs = []
            # 重复单位取值与 core.evaluate 同源：分析单元域包从本划分数据导出，
            # 训练种子/独立重复域包取预注册 seeds。本处曾经直接读 spec["seeds"]，
            # 会让「单元取自数据」的域包一个作业都不产生。
            for seed in repeat_values(pack, rows, spec):
                args, outputs = job_invocation(pack, seed)
                output = outputs[0]
                if expect_model_audit:
                    outputs = (*outputs, f'outputs/model-audit-{seed}.json')
                job = JobSpec(
                    idempotency_key=f"{rid}:seed:{seed}:{split}-v1",
                    revision_id=revision_id, revision_manifest_sha256=revision_sha,
                    design_id=design_id, entrypoint=spec["entrypoint"],
                    args=args, inputs=artifacts, outputs=outputs,
                    timeout_seconds=spec["timeout_seconds"],
                    mem_limit_mb=spec.get("mem_limit_mb"), sandboxed=sandboxed,
                    sealed_reads=sealed_arg)
                seed_specs.append((seed, job, output))
            # 保留集读隔离窗口必须覆盖整段 Worker 执行（submit→poll→collect→score）：
            # 候选进程在任何时刻都读不到测试标签文件。控制器自身在窗口内不需要
            # 再读该文件——rows 已在窗口外读入内存，scoring 也用内存 rows。
            with sandbox.sealed_reads(sealed):
                job_ids = [job.job_id for _, job, _ in seed_specs]
                launched = []
                def stop_launched(ids):
                    pending = set(ids)
                    for jid in list(pending):
                        status = self.worker.poll(jid)
                        if status["status"] in TERMINAL_JOB_STATUSES:
                            pending.remove(jid)
                        else:
                            self.worker.cancel(jid)
                    deadline = time.monotonic() + spec["timeout_seconds"] + 120.0
                    while pending:
                        for jid in list(pending):
                            status = self.worker.poll(jid)
                            if status["status"] in TERMINAL_JOB_STATUSES:
                                pending.remove(jid)
                        if not pending:
                            return
                        if time.monotonic() >= deadline:
                            self.worker.reap_stale(list(pending))
                            if any(self.worker.poll(jid)["status"] not in
                                   TERMINAL_JOB_STATUSES for jid in pending):
                                raise ProtocolError("取消已请求，但 Worker 未确认全部进入终态")
                            return
                        time.sleep(0.2)
                for _, job, _ in seed_specs:
                    if should_cancel is not None and should_cancel():
                        stop_launched(launched)
                        raise ProtocolError("设计执行已取消")
                    self.worker.launch(job)
                    launched.append(job.job_id)
                deadline = time.monotonic() + spec["timeout_seconds"] + 120.0
                while True:
                    statuses = {job_id: self.worker.poll(job_id) for job_id in job_ids}
                    if should_cancel is not None and should_cancel():
                        stop_launched(job_ids)
                        raise ProtocolError("设计执行已取消")
                    if all(status["status"] in TERMINAL_JOB_STATUSES
                           for status in statuses.values()):
                        break
                    if time.monotonic() >= deadline:
                        self.worker.reap_stale(job_ids)
                        statuses = {job_id: self.worker.poll(job_id) for job_id in job_ids}
                        if all(status["status"] in TERMINAL_JOB_STATUSES
                               for status in statuses.values()):
                            break
                        raise ProtocolError("已注册实现 job 未在期限内进入终态")
                    time.sleep(0.5)
                points = []
                for seed, job, output in seed_specs:
                    receipt = self.worker.collect(job.job_id)
                    if receipt["status"] != "succeeded":
                        raise ProtocolError(
                            f"已注册实现执行失败: {receipt['status']}/{receipt.get('error_type')}")
                    prediction_path = run_dir / pack.invocation().prediction_name(seed)
                    if expect_model_audit:
                        audit_bytes = self.worker.read_artifact(job.job_id, f'outputs/model-audit-{seed}.json')
                        (run_dir/f'model-audit-{seed}.json').write_bytes(audit_bytes)
                    self.worker.fetch_artifact(job.job_id, output, prediction_path)
                    points.append({"seed": seed,
                                   "value": score(rows, read_json(prediction_path), evaluator_id,
                                                  unit=seed)})
            result = self.exp.build_result(rid, state, config, split, points, started, sandboxed)
            self.exp.complete_run(rid, result)
            return result
        except Exception as error:
            self.exp.fail_run(rid, type(error).__name__)
            raise ProtocolError(
                f"执行失败 {rid}: {type(error).__name__}: {error}") from error

    def _execute_development(self, hypothesis_id, proposal, trusted_local, sandboxed,
                             *, design_id=None, config=None, should_cancel=None):
        design_id = design_id or self._current_design_id(hypothesis_id)
        config = self.manifest["configs"][hypothesis_id] if config is None else config
        existing = self._observation_for_design(design_id)
        if existing:
            return existing
        prior_runs = [r for r in self.store.list("run") if r["design_id"] == design_id]
        recoverable = next((r for r in reversed(prior_runs)
                            if r["status"] in {RunStatus.QUEUED.value,
                                               RunStatus.RUNNING.value,
                                               RunStatus.SUCCEEDED.value}), None)
        attempt = len(prior_runs) + (0 if recoverable else 1)
        run_id = (recoverable["run_id"] if recoverable
                  else f"RUN-{design_id}-{attempt}")
        # Freeze the exact registered implementation before the Research Run is
        # created.  The run event and snapshot then carry a cryptographic source
        # binding instead of relying on a naming convention or mutable project
        # files to reconstruct provenance later.
        registered_revision = self._registered_revision(self._verify_inputs(), design_id)
        registered_revision_id = registered_revision["revision_id"]
        registered_revision_sha = file_hash(
            self.revisions.path(registered_revision_id) / "revision.json")
        ledger = self.store.budget(self.manifest["study_id"])
        try:
            if recoverable is None:
                # 记账 + Run 登记 + 状态推进同库同事务：登记失败时预留一并回滚，
                # 不会留下悬空预留，因此不再需要手写 settle(0.0) 补偿。
                with self.store.transaction():
                    reservation = ledger.reserve(self.manifest["family_id"], run_id, 1.0)
                    self._record(proposal, budget_request=1.0)
                    self.store.runs.register(
                        run_id, design_id, revision_id=registered_revision_id,
                        revision_manifest_sha256=registered_revision_sha)
                    self.store.runs.set_status(run_id, RunStatus.RUNNING)
            else:
                reservation = ledger.reserve(self.manifest["family_id"], run_id, 1.0)
                if recoverable["status"] == RunStatus.QUEUED.value:
                    self.store.runs.set_status(run_id, RunStatus.RUNNING)
            try:
                state = self._verify_inputs()
                receipt_path = self.run_dir / "receipts" / f"{run_id}.json"
                if recoverable and recoverable["status"] == RunStatus.SUCCEEDED.value:
                    if not receipt_path.is_file():
                        raise ProtocolError("成功 Run 缺少评估回执，不能猜测 Observation")
                    receipt = read_json(receipt_path)
                    result = receipt["core_result"]
                    registered = next((r for r in self.exp.results("dev")
                                       if r["run_id"] == result.get("run_id")), None)
                    if registered != result:
                        raise ProtocolError("恢复回执与底层权威 Run 不一致")
                    evaluated = self.evaluator.score_core_result(state, result)
                else:
                    result = self._evaluate_registered_via_worker(
                        config, design_id,
                        sandboxed=sandboxed, revision=registered_revision,
                        should_cancel=should_cancel)
                    evaluated = self.evaluator.score_core_result(state, result)
                if abs(float(evaluated["mean"]) - float(result["mean"])) > 1e-12:
                    self.store.set_study_status(self.manifest["study_id"],
                                                StudyStatus.INTEGRITY_FAILED)
                    self.store.runs.set_status(run_id, RunStatus.CANCELLED)
                    ledger.settle(reservation["reservation_id"], 1.0)
                    raise ProtocolError("底层结果与独立评估结果不一致")
                (self.run_dir / "receipts").mkdir(parents=True, exist_ok=True)
                write_json(self.run_dir / "receipts" / f"{run_id}.json",
                           {"core_result": result, "evaluation": evaluated})
                eval_run_id, eval_predictions, eval_request = self._predictions_from_evaluation(
                    state, evaluated, core_result=result
                )
                self._finalize_dev_folds_and_diagnostics(
                    state=state,
                    run_id=run_id,
                    design_id=design_id,
                    hypothesis_id=hypothesis_id,
                    evaluated=evaluated,
                    predictions=eval_predictions,
                    eval_run_id=eval_run_id or result["run_id"],
                    eval_request=eval_request,
                )
                if self.store.get("run", run_id)["status"] == RunStatus.RUNNING.value:
                    self.store.runs.set_status(run_id, RunStatus.SUCCEEDED)
                observation = self._record_development_observations(run_id, evaluated)
                if reservation["status"] == "reserved":
                    ledger.settle(reservation["reservation_id"], 1.0)
                return observation
            except Exception as error:
                current = self.store.get("run", run_id)
                if current and current["status"] == RunStatus.RUNNING.value:
                    self.store.runs.set_status(run_id, RunStatus.IMPLEMENTATION_FAILED)
                if reservation["status"] == "reserved":
                    ledger.settle(reservation["reservation_id"], 1.0)
                self._record_dev_failure_diagnostic(
                    run_id=run_id,
                    design_id=design_id,
                    hypothesis_id=hypothesis_id,
                    error=error,
                    stage="development",
                    state=locals().get("state"),
                )
                raise
        finally:
            ledger.close()

    def execute_registered_candidate(self, hypothesis_id, *, expected_version, trusted_local=False,
                                     sandboxed=False, should_cancel=None):
        """One frozen candidate execution, independent of strategy/point-estimate decisions."""
        self._require_writable()
        if trusted_local==sandboxed:
            raise ProtocolError('必须明确选择 trusted_local 或 sandbox')
        self._verify_inputs(); self._require_scoring_binding()
        study=self.store.get('study',self.manifest['study_id'])
        if study['state_version']!=expected_version:
            raise ProtocolError('候选执行基于陈旧状态版本')
        if (study['status']!=StudyStatus.ACTIVE.value or self.exp.state()['phase']!='searching'
                or self._external_is_frozen() or self._registered_selection() is not None):
            raise ProtocolError('开发执行通道已关闭')
        if hypothesis_id not in self.manifest['candidate_hypothesis_ids']:
            raise ProtocolError('未注册的候选假设')
        from .project_adapter import project_adapter_for
        adapter = project_adapter_for(self)
        adapter.require_execution_support()
        if sandboxed: self._require_sandbox_backend()
        control=self.manifest['control_hypothesis_id']
        baseline=self._execute_development(control,ActionProposal(RUN_EXPERIMENT,'冻结基线',control),
                                           trusted_local,sandboxed,should_cancel=should_cancel)
        observation=self._execute_development(hypothesis_id,ActionProposal(RUN_EXPERIMENT,'冻结候选执行',hypothesis_id),
                                              trusted_local,sandboxed,should_cancel=should_cancel)
        return self._compare_registered_development(self._current_design_id(hypothesis_id),
                                                    self._current_design_id(control), adapter)

    def _compare_registered_development(self, design_id, control_design_id, adapter=None):
        from .project_adapter import project_adapter_for
        adapter = adapter or project_adapter_for(self)
        adapter.preflight()
        primary = adapter.primary_scope_id()
        judgments = []
        baseline = observation = None
        for scope in adapter.comparison_scope_ids():
            scope_baseline = self._observation_for_design(control_design_id, scope)
            scope_observation = self._observation_for_design(design_id, scope)
            if scope_baseline is None or scope_observation is None:
                raise ProtocolError('缺少注册比较范围的独立观察')
            scoped = self._update_judgments(scope_baseline, scope_observation)
            if scope == primary:
                baseline, observation, judgments = scope_baseline, scope_observation, scoped
        if baseline is None or observation is None:
            raise ProtocolError('缺少注册主范围的独立观察')
        return {'observation':observation,'baseline':baseline,'judgments':judgments,
                'state_version':self.store.get('study',self.manifest['study_id'])['state_version']}

    def planning_runtime(self, *, session_id='default', profile='evidence_driven',
                         max_experiments=None, max_decisions=9,
                         synthesis_reserve_steps=None,
                         max_engineering_retries=None,
                         allow_diagnostic_free_evolution: bool = False):
        """Shared typed planning boundary; it never authorizes confirmation."""
        if type(allow_diagnostic_free_evolution) is not bool:
            raise ProtocolError("allow_diagnostic_free_evolution must be a bool (必须是布尔值)")
        from .runtime import ResearchRuntime
        kwargs = {}
        if allow_diagnostic_free_evolution:
            kwargs['allow_diagnostic_free_evolution'] = True
        if max_engineering_retries is not None:
            kwargs['max_engineering_retries'] = max_engineering_retries
        return ResearchRuntime(self, session_id=session_id, profile=profile,
                               max_experiments=max_experiments, max_decisions=max_decisions,
                               synthesis_reserve_steps=synthesis_reserve_steps,
                               **kwargs)

    def revise_registered_hypothesis(self, hypothesis_id, *, mechanism, applicability,
                                     predictions, evidence_refs, expected_version):
        """Append an unexecuted registered hypothesis and its design atomically.

        This capability changes explanatory text. Numeric predictions, selectors
        and execution configurations remain bound to the frozen project protocol.
        Evaluated candidates require a separately registered follow-up project.
        """
        from dataclasses import fields
        self._require_writable()
        self._verify_inputs()
        if (self.exp.state()['phase'] != 'searching' or self._external_is_frozen()
                or self._registered_selection() is not None):
            raise ProtocolError('开发修订通道已关闭')
        if hypothesis_id not in self.manifest['candidate_hypothesis_ids']:
            raise ProtocolError('修订需要已注册候选')
        from .runtime_protocol import parse_action
        proposal = parse_action({'kind': 'revise_hypothesis', 'hypothesis_id': hypothesis_id,
            'mechanism': mechanism, 'applicability': applicability, 'predictions': list(predictions),
            'rationale': 'Registered explanatory revision', 'evidence_refs': list(evidence_refs)})
        if not proposal.evidence_refs:
            raise ProtocolError('修订必须引用独立证据')
        for ref in proposal.evidence_refs:
            observation = self.store.get('observation', ref)
            if (not observation or observation['study_id'] != self.manifest['study_id']
                    or not observation['scope'].startswith('dev')):
                raise ProtocolError('修订证据不是当前研究的开发观察')
        targets = [hypothesis_id]
        spec = self.exp.state()['spec']
        if 'judgment-protocol.json' in spec.get('provenance_files', []):
            protocol = read_json(self.project / 'judgment-protocol.json')
            alternate = protocol.get('hypothesis_contrasts', {}).get(hypothesis_id, {}).get('alternative_id')
            if alternate:
                targets.append(alternate)
        with self.store.transaction():
            study = self.store.get('study', self.manifest['study_id'])
            if study['state_version'] != expected_version:
                raise ProtocolError('修订基于陈旧状态版本')
            for target in targets:
                current = self.store.get('hypothesis', target)
                old = self.store.get('design', self._current_design_id(target))
                if any(o['design_id'] == old['design_id'] for o in self.store.list('observation')):
                    raise ProtocolError('已评估版本不能通过文本修订重新解释历史结论')
                version = current['version'] + 1
                self.store.revise_hypothesis(Hypothesis(
                    target, current['study_id'], version, current['version'],
                    proposal.mechanism if target == hypothesis_id else current['mechanism'],
                    proposal.applicability,
                    tuple(proposal.predictions if target == hypothesis_id else current['predictions']),
                    tuple(current['falsification']), tuple(current['alternatives'])))
                data = {f.name: old[f.name] for f in fields(ExperimentDesign) if f.name in old}
                data.update(design_id=_design_id(target, version), status=DesignStatus.DRAFT)
                if data.get('proposal'):
                    data['proposal'] = {**data['proposal'], 'expected_hypothesis_version': version}
                for name in ('interventions', 'splits', 'seeds'):
                    data[name] = tuple(data[name])
                self.store.create_design(ExperimentDesign(**data))
                self.store.freeze_design(data['design_id'])
                self.store.lineage.add_edge(
                    study_id=current['study_id'],
                    source_kind='hypothesis',
                    source_id=f"{target}@v{current['version']}",
                    relation='revised_to',
                    target_kind='hypothesis',
                    target_id=f"{target}@v{version}",
                    metadata={'design_id': data['design_id']},
                )
                for ref in proposal.evidence_refs:
                    self.store.lineage.add_edge(
                        study_id=current['study_id'],
                        source_kind='observation',
                        source_id=ref,
                        relation='informed_revision',
                        target_kind='hypothesis',
                        target_id=f"{target}@v{version}",
                        metadata={'target': target},
                    )
        return self.store.get('hypothesis', hypothesis_id)

    def prepare_registered_baseline(self, *, trusted_local=False, sandboxed=False,
                                    should_cancel=None):
        self._require_writable()
        if trusted_local == sandboxed:
            raise ProtocolError('必须明确选择 trusted_local 或 sandbox')
        self._verify_inputs(); self._require_scoring_binding()
        if (self.exp.state()['phase'] != 'searching' or self._external_is_frozen()
                or self._registered_selection() is not None):
            raise ProtocolError('开发执行通道已关闭')
        from .project_adapter import project_adapter_for
        project_adapter_for(self).require_execution_support()
        if sandboxed:
            self._require_sandbox_backend()
        control = self.manifest['control_hypothesis_id']
        return self._execute_development(control, ActionProposal(RUN_EXPERIMENT, '冻结基线', control),
                                         trusted_local, sandboxed, should_cancel=should_cancel)

    def execute_registered_design(self, design_id, *, sandboxed=True,
                                  should_cancel=None):
        """Execute a frozen Agent design against one already preregistered candidate.

        This does not add a candidate to the core experiment or alter research.json.
        The new design keeps its own Run/Observation identity while the core budget,
        immutable registered-code snapshot and independent evaluator stay in force.
        """
        self._require_writable()
        if not sandboxed:
            raise ProtocolError("Agent 设计执行必须使用 sandbox")
        self._require_sandbox_backend()
        state = self._verify_inputs()
        self._require_scoring_binding()
        if (state["phase"] != "searching" or self._external_is_frozen()
                or self._registered_selection() is not None):
            raise ProtocolError("开发搜索已关闭，不能执行新设计")
        study = self.store.get("study", self.manifest["study_id"])
        if study["status"] != StudyStatus.ACTIVE.value:
            raise ProtocolError("只有 active study 可以执行设计")
        design = self.store.get("design", design_id)
        if design is None or design["study_id"] != self.manifest["study_id"]:
            raise ProtocolError("设计不属于当前 study")
        if design["status"] != DesignStatus.FROZEN.value:
            raise ProtocolError("设计必须先冻结")
        hypothesis_id = design["hypothesis_id"]
        hypothesis = self.store.get("hypothesis", hypothesis_id)
        if (hypothesis is None or hypothesis["study_id"] != self.manifest["study_id"]
                or hypothesis["version"] != design["hypothesis_version"]):
            raise ProtocolError("设计绑定的假设版本已过期")
        if (hypothesis["status"] != HypothesisStatus.UNTESTED.value
                and self._observation_for_design(design_id) is None):
            raise ProtocolError("只有未检验假设可以启动新的设计实验")
        configs = self.manifest["configs"]
        candidate_id = next((candidate_id for candidate_id in
                             self.manifest["candidate_hypothesis_ids"]
                             if design["interventions"] == [canonical(configs[candidate_id])]), None)
        if candidate_id is None:
            raise ProtocolError("设计干预未匹配预注册候选")
        config = configs[candidate_id]
        if digest(config) not in {digest(item) for item in state["spec"]["candidates"]}:
            raise ProtocolError("底层实验未预注册该候选")
        has_own_run = any(run["design_id"] == design_id for run in self.store.list("run"))
        if not has_own_run and self._observation_for_design(design_id) is None and any(
                digest(result["config"]) == digest(config)
                for result in self.exp.results("dev")):
            raise ProtocolError("候选配置已有开发结果，不能作为新设计的独立证据重复登记")
        control = canonical(configs[self.manifest["control_hypothesis_id"]])
        if design["control"] != control or design["baseline"] != control:
            raise ProtocolError("设计对照与预注册基线不一致")
        metric = self.manifest["metric"]
        if (design["metric"] != metric["name"]
                or design["metric_direction"] != metric["direction"]
                or design["scorer_id"] != self.manifest["scorer_id"]
                or design["analysis_unit"] != self.manifest["repeat_unit"]
                or design["seeds"] != self.manifest["repeat_values"]
                or design["min_meaningful_effect"] != self.manifest["min_meaningful_effect"]
                or "dev" not in design["splits"]):
            raise ProtocolError("设计评估协议与预注册研究不一致")
        proposal = ActionProposal(
            RUN_EXPERIMENT, f"冻结设计 {design_id} 复用预注册候选 {candidate_id}",
            hypothesis_id, alternatives=("保留未执行设计",),
            source="research_controller")
        if self.uses_registered_planning() or self.uses_open_planning():
            from .project_adapter import project_adapter_for
            project_adapter_for(self).require_execution_support()
            if hypothesis_id != candidate_id:
                raise ProtocolError('新规划项目只能执行绑定预登记预测的候选；新假设需要独立注册的后续项目')
            self.prepare_registered_baseline(sandboxed=True, should_cancel=should_cancel)
        observation = self._execute_development(
            hypothesis_id, proposal, trusted_local=False, sandboxed=True,
            design_id=design_id, config=config, should_cancel=should_cancel)
        if self.uses_registered_planning() or self.uses_open_planning():
            observation = self._compare_registered_development(design_id,
                self._current_design_id(self.manifest['control_hypothesis_id']))['observation']
        current = self.store.get("hypothesis", hypothesis_id)
        if current["status"] == HypothesisStatus.UNTESTED.value:
            self.store.set_hypothesis_status(
                hypothesis_id, current["version"], HypothesisStatus.INCONCLUSIVE)
        return observation

    def implement(self, hypothesis_id, parent_revision_id=None, gpu_count=0,
                  should_cancel=None, search_node=False, fidelity=None, seen_diffs=None,
                  node_kind=None, design_reservation=None, search_nodes=None):
        """Generate, freeze, execute and independently score one code revision.

        Generated code always goes through LocalWorker's OS sandbox. There is no
        trusted-local switch on this path.
        """
        self._require_writable()
        self._verify_inputs()
        self._require_scoring_binding()
        if self._external_is_frozen():
            raise ProtocolError("独立确认提交已冻结，不能继续生成或修复代码")
        if self.harness is None:
            raise ProtocolError(
                "当前策略不能生成代码；请配置支持 propose_revision 的模型策略，"
                "或改用 --harness 指定编码 Agent 接入")
        hypothesis = self.store.get("hypothesis", hypothesis_id)
        if hypothesis is None or hypothesis_id == self.manifest["control_hypothesis_id"]:
            raise ProtocolError("只能为当前 study 的候选 hypothesis 实现代码")
        if hypothesis["study_id"] != self.manifest["study_id"]:
            raise ProtocolError("hypothesis 不属于当前 study")
        design_id = self._current_design_id(hypothesis_id)
        existing = self._observation_for_design(design_id)
        if existing and not search_node:
            # Do not generate a fresh, unexecuted revision and attach old evidence.
            return {"revision": None, "observation": existing,
                    "status": "already_observed"}
        parent = self.revisions.verify(parent_revision_id) if parent_revision_id else None
        if parent:
            if (parent["identity"]["hypothesis_id"] != hypothesis_id
                    or parent["identity"]["design_id"] != design_id):
                raise ProtocolError("父 revision 必须属于同一 hypothesis/design")
            code_root = self.revisions.path(parent_revision_id) / "code"
            source_hashes = parent["files"]
        else:
            state = self._verify_inputs()
            code_root = self.project
            source_hashes = {name: state["input_hashes"][name]
                             for name in state["spec"]["code_files"]}
        code_files = [{"path": name, "sha256": sha,
                       "content": (code_root / name).read_text(encoding="utf-8")}
                      for name, sha in sorted(source_hashes.items())]
        previous_failure = None
        if parent_revision_id:
            previous_jobs = self.worker.list_receipts()
            failed = [r for r in previous_jobs
                      if r.get("revision_id") == parent_revision_id
                      and r.get("status") != "succeeded"]
            if failed:
                previous_failure = self.worker.failure_context(failed[-1]["job_id"])
        question = self.store.get("study", self.manifest["study_id"])["question"]
        if search_node:
            from .search_memory import research_notes
            question = research_notes(self.store, self.manifest, question, nodes=search_nodes)
        proposed = self.harness.propose_revision(
            question, hypothesis,
            self.manifest["configs"][hypothesis_id], code_files,
            parent_revision=parent_revision_id, failure=previous_failure)
        if search_node:
            from .search_session import accept_search_claim
            accept_search_claim(self.project, proposed.get("claim"))
        if search_node:
            from .tree_search import reject_duplicate
            if not proposed["edits"]:
                raise ProtocolError("搜索节点必须给出代码修改")
            reject_duplicate(proposed["edits"], seen_diffs if seen_diffs is not None else set())
        proposal_source = self.harness.name
        proposal_model = getattr(self.harness, "model", None)
        if not proposed["edits"]:
            if parent_revision_id is not None:
                raise ProtocolError("implementation repair cannot discard its parent revision")
            proposal = ActionProposal(
                RUN_EXPERIMENT,
                f"{proposed['rationale']} implementation_mode=registered_implementation",
                hypothesis_id, alternatives=("generate_code_revision",),
                source=proposal_source, model=proposal_model)
            observation = self._execute_development(
                hypothesis_id, proposal, trusted_local=False, sandboxed=True)
            return {"status": "registered_implementation", "revision": None,
                    "receipts": [], "observation": observation}
        revision = self.revisions.create(
            self.project, hypothesis_id, design_id, proposed["edits"],
            actor=proposal_source, parent_revision_id=parent_revision_id,
            node_kind=node_kind if search_node else None)
        revision_id = revision["revision_id"]
        revision_sha = file_hash(self.revisions.path(revision_id) / "revision.json")
        action = REPAIR_IMPLEMENTATION if parent_revision_id else IMPLEMENT_REVISION
        proposal = ActionProposal(
            action, f"{proposed['rationale']} CodeRevision={revision_id}", hypothesis_id,
            alternatives=("保留原始实现",), source=proposal_source, model=proposal_model)
        run_id = "RUN-" + digest({"revision_id": revision_id, "split": "dev"})[:24]
        ledger = self.store.budget(self.manifest["study_id"])
        # C1: core.runs 的 rid（uuid）独立于 controller 的 run_id（revision 摘要）。
        # core.runs 用于 freeze/confirm/replay 选 best candidate + 落核心 result；
        # controller run_id 用于 research Run / budget / observations。两者通过
        # config_hash 关联（register_run 用 config_hash，freeze 用 config 选 best）。
        # None 表示尚未 register（异常路径可能未到达），fail_run/complete_run 跳过。
        core_rid = None
        core_prior = None
        core_state = None
        core_started = 0.0
        try:
            existing_run = self.store.get("run", run_id)
            if existing_run and existing_run["status"] in {
                    RunStatus.INFRA_FAILED.value, RunStatus.IMPLEMENTATION_FAILED.value,
                    RunStatus.CANCELLED.value}:
                raise ProtocolError(
                    "该 CodeRevision 已终态失败；修复必须创建带 parent_revision 的新版本")
            # 记账 + Run 登记 + 状态推进同库同事务：登记失败时预留一并回滚。
            with self.store.transaction():
                reservation = design_reservation or ledger.reserve(self.manifest["family_id"], run_id, 1.0)
                if existing_run is None:
                    self._record(proposal, budget_request=1.0)
                    self.store.runs.register(
                        run_id, design_id, revision_id=revision_id,
                        revision_manifest_sha256=revision_sha)
                    self.store.runs.set_status(run_id, RunStatus.RUNNING)
                elif existing_run["status"] == RunStatus.QUEUED.value:
                    self.store.runs.set_status(run_id, RunStatus.RUNNING)
            state = self._verify_inputs()
            # C1: 把 candidate 的 dev run 也注册到 core.runs（让 freeze 能选出该候选）。
            # registered-implementation 路径已在 _evaluate_registered_via_worker 内做
            # 同样的事；生成代码 revision 路径此前只在 store.runs 登记，core.runs 缺
            # 该候选 → freeze 报「需要成功的基线和至少一个候选」。register_run 是原子的：
            # 失败回滚，不留 running；prior 非 None 表示同 config_hash+split 已完成过
            # （理论上 controller 的 existing_run 检查会先拦下重复执行），此时不重写
            # core.runs，Worker 仍跑以收集 receipts/execution_gate，但不再 complete_run。
            config = self.manifest["configs"][hypothesis_id]
            if search_node:
                # 搜索节点记在研究库。核心实验库只保留首次完成的开发运行，避免同一配置
                # 的后续节点耗尽预注册次数或改写已完成结果。
                core_rid, core_state, core_prior = None, None, {"search_node": True}
            else:
                core_rid, core_state, core_prior = self.exp.register_run(config, "dev")
            core_started = time.monotonic()
            inputs_dir = self.run_dir / "revision-inputs" / revision_id
            inputs_dir.mkdir(parents=True, exist_ok=True)
            dev_rows = dataset(self.project / state["spec"]["dev"], state["evaluator_id"])
            pack = evaluator_pack(state["evaluator_id"])
            all_seeds = list(repeat_values(pack, dev_rows, state["spec"]))
            declared_smoke = getattr(pack, "smoke_repeat_limit", None)
            if callable(declared_smoke):
                declared_smoke = declared_smoke()
            smoke_count = (declared_smoke if (fidelity == "ladder" or search_node)
                           and isinstance(declared_smoke, int)
                           and 1 <= declared_smoke < len(all_seeds)
                           else 1 if fidelity == "ladder" and len(all_seeds) > 1 else len(all_seeds))
            artifacts = self._staged_inputs(
                pack.invocation(), inputs_dir, state, dev_rows,
                config, state["evaluator_id"])
            predictions = []
            receipts = []
            seed_specs = []
            seed_outputs = []
            # 保真度阶梯或域包声明的冒烟子集先跑。失败就不再启动其余单位；
            # 通过后才跑完全部单位。冒烟评分单独记录，不能进入决策或 Claim。
            sealed = self._dev_sealed_paths(state)
            sealed_arg = tuple(str(p) for p in sealed)
            for seed in all_seeds:
                args, outputs = job_invocation(pack, seed)
                output = outputs[0]
                spec = JobSpec(
                    idempotency_key=f"{run_id}:seed:{seed}:execution-v1", revision_id=revision_id,
                    revision_manifest_sha256=revision_sha, design_id=design_id,
                    entrypoint=revision["entrypoint"],
                    args=args, inputs=artifacts, outputs=outputs,
                    timeout_seconds=state["spec"]["timeout_seconds"],
                    mem_limit_mb=state["spec"].get("mem_limit_mb"), gpu_count=gpu_count,
                    require_edit_coverage=True, sealed_reads=sealed_arg)
                seed_specs.append(spec)
                seed_outputs.append((seed, output))
            # 异步 submit→poll→collect：控制器不阻塞于单个 seed 的执行，每个 spec 由
            # 分离 supervisor（或注入 executor 的进程内路径）推进。GPU job 串行以免
            # 多个 seed 争抢同一批设备；CPU job 保持并发。
            job_ids = [spec.job_id for spec in seed_specs]
            max_in_flight = 1 if gpu_count else len(seed_specs)
            wave_limit = smoke_count if smoke_count < len(seed_specs) else len(seed_specs)
            batches = (len(seed_specs) + max_in_flight - 1) // max_in_flight
            deadline = time.monotonic() + max(
                spec.timeout_seconds for spec in seed_specs) * batches + 120.0
            next_to_launch = 0
            in_flight = 0
            with sandbox.sealed_reads(sealed):
                while next_to_launch < len(seed_specs) or in_flight > 0:
                    while next_to_launch < wave_limit and next_to_launch < len(seed_specs) and in_flight < max_in_flight:
                        self.worker.launch(seed_specs[next_to_launch])
                        next_to_launch += 1
                        in_flight += 1
                    statuses = {}
                    while True:
                        if should_cancel is not None and should_cancel():
                            for jid in job_ids[:next_to_launch]:
                                if self.worker.poll(jid)["status"] not in TERMINAL_JOB_STATUSES:
                                    self.worker.cancel(jid)
                        statuses = {jid: self.worker.poll(jid)
                                    for jid in job_ids[:next_to_launch]}
                        if any(s["status"] in TERMINAL_JOB_STATUSES
                               for s in statuses.values()):
                            break
                        if time.monotonic() >= deadline:
                            self.worker.reap_stale(job_ids[:next_to_launch])
                            statuses = {jid: self.worker.poll(jid)
                                        for jid in job_ids[:next_to_launch]}
                            if any(s["status"] in TERMINAL_JOB_STATUSES
                                   for s in statuses.values()):
                                break
                            raise ProtocolError("本地 worker job 未在期限内进入终态")
                        time.sleep(0.5)
                    in_flight = sum(1 for s in statuses.values()
                                    if s["status"] not in TERMINAL_JOB_STATUSES)
                    if wave_limit < len(seed_specs) and in_flight == 0 and job_ids:
                        smoke_statuses = [statuses.get(jid, {}).get("status") for jid in job_ids[:wave_limit]]
                        if smoke_statuses and all(item == "succeeded" for item in smoke_statuses):
                            wave_limit = len(seed_specs)
                        elif any(item in TERMINAL_JOB_STATUSES for item in smoke_statuses):
                            break
                for spec, (seed, output) in zip(seed_specs[:next_to_launch], seed_outputs[:next_to_launch]):
                    receipt = self.worker.collect(spec.job_id)
                    receipts.append(receipt)
                    if receipt["status"] != "succeeded":
                        target = (RunStatus.CANCELLED if receipt["status"] == "cancelled" else
                                  RunStatus.INFRA_FAILED if receipt["status"] == "infrastructure_failed"
                                  else RunStatus.IMPLEMENTATION_FAILED)
                        self.store.runs.set_status(run_id, target)
                        ledger.settle(reservation["reservation_id"], 1.0)
                        raise RevisionExecutionError(
                            revision_id, receipt["status"], receipt.get("error_type"))
                    predictions_dir = self.run_dir / "predictions" / run_id
                    predictions_dir.mkdir(parents=True, exist_ok=True)
                    output_path = predictions_dir / pack.invocation().prediction_name(seed)
                    self.worker.fetch_artifact(spec.job_id, output, output_path)
                    predictions.append({"seed": seed, "path": str(output_path),
                                        "sha256": file_hash(output_path)})
            smoke_evaluated = None
            if smoke_count < len(predictions) and not getattr(pack, "units_from_data", False):
                smoke_state = {**state, "spec": {**state["spec"], "seeds": [
                    item["seed"] for item in predictions[:smoke_count]]}}
                smoke_evaluated = self.evaluator.score_artifacts(
                    smoke_state, "dev", run_id + "-smoke", predictions[:smoke_count])
            evaluated = self.evaluator.score_artifacts(state, "dev", run_id, predictions)
            eval_run_id = (
                Path(evaluated["artifact_id"]).parent.name
                if isinstance(evaluated, dict)
                and isinstance(evaluated.get("artifact_id"), str)
                and evaluated["artifact_id"].strip()
                else run_id
            )
            eval_req_path = (
                Path(evaluated["artifact_id"]).parent / "request.json"
                if isinstance(evaluated, dict)
                and isinstance(evaluated.get("artifact_id"), str)
                and evaluated["artifact_id"].strip()
                else None
            )
            eval_request = (
                read_json(eval_req_path)
                if eval_req_path is not None and eval_req_path.is_file()
                else None
            )
            self._finalize_dev_folds_and_diagnostics(
                state=state,
                run_id=run_id,
                design_id=design_id,
                hypothesis_id=hypothesis_id,
                evaluated=evaluated,
                predictions=predictions,
                eval_run_id=eval_run_id,
                eval_request=eval_request,
            )
            # 搜索的第一次成功才写入核心实验库，供 freeze 看到这个候选配置。
            # 后续节点不再注册，避免同一配置耗尽预注册次数或改写已完成结果。
            if search_node:
                try:
                    reg_rid, reg_state, reg_prior = self.exp.register_run(config, "dev")
                except ProtocolError:
                    reg_rid, reg_state, reg_prior = None, None, {"skipped": True}
                if reg_prior is None and reg_rid is not None:
                    core_result = self.exp.build_result(
                        reg_rid, reg_state, config, "dev", evaluated["per_seed"],
                        core_started, True)
                    self.exp.complete_run(reg_rid, core_result)
            elif core_prior is None and core_rid is not None:
                core_result = self.exp.build_result(
                    core_rid, core_state, config, "dev", evaluated["per_seed"],
                    core_started, True)
                self.exp.complete_run(core_rid, core_result)
            if self.store.get("run", run_id)["status"] == RunStatus.RUNNING.value:
                self.store.runs.set_status(run_id, RunStatus.SUCCEEDED)
            if smoke_evaluated is not None:
                self._record_development_observations(run_id, smoke_evaluated, scope="dev:smoke")
            observation = self._record_development_observations(run_id, evaluated)
            if reservation["status"] == "reserved":
                ledger.settle(reservation["reservation_id"], 1.0)
            return {"status": "succeeded", "revision": revision,
                    "receipts": receipts,
                    "observation": observation}
        except Exception as error:
            current = self.store.get("run", run_id)
            if current and current["status"] == RunStatus.RUNNING.value:
                self.store.runs.set_status(run_id, RunStatus.IMPLEMENTATION_FAILED)
            # C1: core.runs 也要从 running 推进到 failed，否则后续 register_run 会
            # 以「已有运行中的实验」拒绝。fail_run 是 idempotent 的：rid 不存在时
            # sqlite UPDATE 影响 0 行，不抛错。core_rid 为 None 表示 register_run
            # 本身就失败（已回滚，无 running 留下），跳过。
            if core_rid is not None and core_prior is None:
                try:
                    self.exp.fail_run(core_rid, type(error).__name__)
                except Exception:
                    pass
            latest = design_reservation or ledger.reserve(self.manifest["family_id"], run_id, 1.0)
            if latest["status"] == "reserved":
                ledger.settle(latest["reservation_id"], 1.0)
            self._record_dev_failure_diagnostic(
                run_id=run_id,
                design_id=design_id,
                hypothesis_id=hypothesis_id,
                error=error,
                stage="worker_execution" if isinstance(error, RevisionExecutionError) else "development",
                state=locals().get("state"),
            )
            raise
        finally:
            ledger.close()

    def execute_revision(self, revision_id, gpu_count=0, should_cancel=None):
        """Execute an approved immutable revision through the normal gates.

        The frozen revision is reconstructed as exact edits against its source and
        fed through ``implement``.  This deliberately reuses the existing budget,
        Run, sandbox, evaluator and Observation path instead of granting the
        worktree subsystem a second execution authority.
        """
        self._require_writable()
        revision = self.revisions.verify(revision_id)
        identity = revision["identity"]
        parent_id = identity.get("parent_revision_id")
        if parent_id:
            parent = self.revisions.verify(parent_id)
            if (identity.get("hypothesis_id") != parent["identity"].get("hypothesis_id")
                    or identity.get("design_id") != parent["identity"].get("design_id")):
                raise ProtocolError("后继 revision 与父版本的 hypothesis/design 不一致")
            source_files = parent["files"]
        else:
            state = self._verify_inputs()
            source_files = {name: state["input_hashes"][name]
                            for name in state["spec"]["code_files"]}
            if identity.get("source_input_hashes") != state["input_hashes"]:
                raise ProtocolError("初始 revision 的预注册输入摘要已变化")
            from .revisions import source_control_provenance
            if identity.get("source_control") != source_control_provenance(
                    self.project, state["spec"]["code_files"]):
                raise ProtocolError("初始 revision 的 Git 锚点已变化")
        missing = sorted(set(source_files) - set(revision["files"]))
        if missing:
            raise ProtocolError("revision 删除了来源代码文件")
        code_root = self.revisions.path(revision_id) / "code"
        edits = []
        for name, current_hash in sorted(revision["files"].items()):
            original_hash = source_files.get(name)
            if current_hash == original_hash:
                continue
            edits.append(CodeEdit(
                name, (code_root / name).read_text(encoding="utf-8"), original_hash))
        if not edits:
            raise ProtocolError("revision 相对来源没有实际代码修改")
        actor = identity.get("actor")
        if not isinstance(actor, str) or not actor:
            raise ProtocolError("后继 revision 缺少有效 actor")

        class FrozenRevisionHarness:
            name = actor
            model = None

            @staticmethod
            def propose_revision(*_args, **_kwargs):
                return {"rationale": "execute approved immutable revision",
                        "edits": edits}

        previous_harness = self.harness
        self.harness = FrozenRevisionHarness()
        try:
            result = self.implement(
                identity["hypothesis_id"], parent_revision_id=parent_id,
                gpu_count=gpu_count, should_cancel=should_cancel)
        finally:
            self.harness = previous_harness
        executed = result.get("revision")
        if executed is not None and executed.get("revision_id") != revision_id:
            raise ProtocolError("批准 revision 无法按冻结身份重建")
        if result.get("status") == "already_observed":
            run_id = "RUN-" + digest({"revision_id": revision_id, "split": "dev"})[:24]
            run = self.store.get("run", run_id)
            observation = self._observation_for_design(identity["design_id"], "dev")
            if (run is None or run.get("revision_id") != revision_id
                    or observation is None or observation.get("run_id") != run_id):
                raise ProtocolError("该 design 已由不同 revision 产生观察，不能冒充当前执行")
            result = {**result, "observation": observation}
        return {**result, "requested_revision_id": revision_id}

    def _implement_with_repair(self, hypothesis_id):
        """Repair one worker implementation failure; never retry integrity/infra errors."""
        try:
            return self.implement(hypothesis_id)
        except RevisionExecutionError as error:
            if error.status != "implementation_failed":
                raise
            context = build_context(self.store, self.manifest["study_id"], self.manifest)
            if context["budget"]["available"] < 1:
                raise
            return self.implement(hypothesis_id, parent_revision_id=error.revision_id)

    def _reflect_observation(self, baseline, observation):
        from .reflection import build_reflection_context, parse_reflection
        reflection_id = "REF-" + digest({"study_id": self.manifest["study_id"],
                                         "observation_id": observation["observation_id"]})[:18]
        existing = self.store.get("reflection", reflection_id)
        if existing:
            return existing
        context = build_context(self.store, self.manifest["study_id"], self.manifest)
        reflection_context = build_reflection_context(
            context, baseline, observation, observation["hypothesis_id"])
        result = parse_reflection(self.policy.reflect(reflection_context), reflection_context)
        return self.store.apply_reflection(
            reflection_id, self.manifest["study_id"], result,
            context["study"]["state_version"],
            actor=getattr(self.policy, "name", type(self.policy).__name__),
            model=getattr(self.policy, "model", None))

    def _resume_reflections(self, baseline):
        """Complete analyses interrupted after scoring, before choosing new work."""
        candidates = set(self.manifest["candidate_hypothesis_ids"])
        for observation in self.store.list("observation"):
            if observation.get("scope") != "dev" or observation["hypothesis_id"] not in candidates:
                continue
            self._update_judgments(baseline, observation)
            self._mark_development_scored(observation["hypothesis_id"])
            self._reflect_observation(baseline, observation)

    def _reflection_terminal(self):
        context = build_context(self.store, self.manifest["study_id"], self.manifest)
        if not context["reflections"]:
            return False
        latest = context["reflections"][-1]
        if latest["action"] in {STOP, CONCLUDE_SCOPE_BOUNDARY}:
            self.store.set_study_status(self.manifest["study_id"],
                StudyStatus.BUDGET_EXHAUSTED if context["budget"]["available"] < 1
                else StudyStatus.CONCLUDED)
            return True
        return latest["action"] in {REQUEST_CONFIRMATION,
                                    REQUEST_SCOPE_BOUNDARY_CONFIRMATION}

    def _require_sandbox_backend(self):
        """没有沙箱后端时立刻给出可行路径，而不是让它在 job 里变成基础设施失败。

        沙箱后端注册表（``popper/sandbox/__init__.py``）已登记 Windows 低完整性
        （``win_lowil``）与 Linux bubblewrap（``linux_bwrap``，需 bwrap 能建非特权命名空间）；
        macOS seatbelt 尚未实现。两者都不可用的平台上 ``--sandbox`` 必须显式指出
        ``--trusted-local`` 人工路径——否则用户会被「自主代码只能用 --sandbox」和
        「本平台没有沙箱」同时堵死。具体措辞由 `sandbox.no_backend_message()` 统一提供。
        """
        if sandbox.available():
            return
        raise ProtocolError(sandbox.no_backend_message()
                            + "（--autonomous-code 依赖沙箱，在本平台不可用；"
                              "见 docs/技术方案.md §2.2）")

    def _run_tree_search(self, baseline, max_steps, should_cancel):
        """在同一候选上搜索多个代码节点。达到开发阈值后只请求确认，不消费确认集。"""
        import random

        from .envelope import assert_active, load_envelope, write_usage
        from .search_memory import journal_summary
        from .tree_search import best_node, choose_action, node_record
        hypothesis_id = self.manifest["candidate_hypothesis_ids"][0]
        nodes, seen = [], set()
        consecutive_provider_failures = 0
        limit = 8 if max_steps is None else max_steps
        direction = self.manifest["metric"]["direction"]
        for step in range(limit):
            if should_cancel is not None and should_cancel():
                raise ProtocolError("研究执行已取消")
            envelope = load_envelope(self.run_dir)
            tokens_used = getattr(self.harness, "tokens_used", 0)
            if callable(tokens_used):
                tokens_used = tokens_used()
            if envelope is not None:
                study = self.store.get("study", self.manifest["study_id"])
                assert_active(envelope, dev_runs_used=step, tokens_used=tokens_used,
                              state_version=study["state_version"])
                write_usage(self.run_dir, dev_runs_used=step, tokens_used=tokens_used)
                self.store.record_envelope_approval(envelope)
            decision = choose_action(nodes, direction=direction, rng=random.Random(step))

            def write_progress(dev_runs):
                winner = best_node(nodes, direction)
                write_json(self.run_dir / "search-progress.json", {
                    "step": step + 1, "max_steps": limit, "nodes": len(nodes),
                    "buggy": sum(1 for node in nodes if node["status"] == "buggy"),
                    "best_value": None if winner is None else winner["value"],
                    "dev_runs_used": dev_runs,
                    "max_dev_runs": None if envelope is None else envelope["max_dev_runs"],
                    "tokens_used": tokens_used,
                    "max_model_tokens": None if envelope is None else envelope["max_model_tokens"],
                    "node_summaries": [{
                        "id": node["node_id"], "parent_id": node["parent_id"],
                        "kind": node["kind"], "status": node["status"],
                        "value": node.get("value"), "error_type": node.get("error_type"),
                    } for node in nodes],
                })

            write_progress(step)
            parent = next((node for node in nodes if node["node_id"] == decision["parent_id"]), None)
            depth = 0 if parent is None else parent["depth"] + 1
            try:
                outcome = self.implement(
                    hypothesis_id, parent_revision_id=None if parent is None else parent.get("revision_id"),
                    search_node=True, fidelity="ladder", seen_diffs=seen, should_cancel=should_cancel,
                    node_kind=decision["kind"], search_nodes=list(nodes))
            except RevisionExecutionError as error:
                failed = node_record(f"node-{step}", decision["kind"], decision["parent_id"],
                                     depth, "buggy", revision_id=error.revision_id)
                failed["error_type"] = error.error_type
                nodes.append(failed)
                write_progress(step)
                continue
            except ProtocolError as error:
                message = str(error)
                if "模型调用失败" in message:
                    from ..request_lifecycle import cancellable_wait
                    consecutive_provider_failures += 1
                    if consecutive_provider_failures >= 3:
                        raise ProtocolError('连续三次模型基础设施失败，研究已停止；保留已完成节点') from error
                    cancellable_wait(1, should_cancel)
                    failed = node_record(
                        f"node-{step}", decision["kind"], decision["parent_id"], depth, "buggy")
                    failed["error_type"] = "ProtocolError"
                    nodes.append(failed)
                    write_progress(step)
                    continue
                if "重复节点" not in message and "必须给出代码修改" not in message:
                    raise
                failed = node_record(
                    f"node-{step}", decision["kind"], decision["parent_id"], depth,
                    "duplicate" if "重复节点" in message else "buggy")
                failed["error_type"] = "duplicate" if "重复节点" in message else "ProtocolError"
                nodes.append(failed)
                write_progress(step)
                continue
            observation = outcome["observation"]
            consecutive_provider_failures = 0
            revision = outcome.get("revision") or {}
            scored = node_record(
                f"node-{step}", decision["kind"], decision["parent_id"], depth, "scored",
                observation["value"], observation.get("scope", "dev"), revision.get("revision_id"))
            nodes.append(scored)
            write_progress(step + 1)
            self._mark_development_scored(hypothesis_id)
        winner = best_node(nodes, direction)
        if winner is not None:
            summary = journal_summary(nodes, direction)
            self._record(ActionProposal(
                REQUEST_CONFIRMATION,
                f"树搜索用完 {len(nodes)} 个已尝试节点中的 {limit} 步预算，"
                f"代表节点 {summary['representative']}。未提前因开发阈值停止。"
                f"冒烟失败不会进入结论。",
                hypothesis_id, source="tree_search"))
        return self.status()

    def _latest_open_revision_for_hypothesis(self, hypothesis_id):
        study_id = self.manifest["study_id"]
        design_ids = set()
        for design in reversed(self.store.list("design")):
            if design.get("study_id") != study_id or design.get("hypothesis_id") != hypothesis_id:
                continue
            design_ids.add(design["design_id"])
            proposal = design.get("proposal")
            if isinstance(proposal, dict) and isinstance(proposal.get("revision_id"), str):
                rev = self.revisions.verify(proposal["revision_id"])
                if rev["identity"].get("kind") != "registered_implementation_dev":
                    return rev["revision_id"]
        for run in reversed(self.store.list("run")):
            if run.get("study_id") != study_id or run.get("design_id") not in design_ids:
                continue
            rev_id = run.get("revision_id")
            if isinstance(rev_id, str) and rev_id:
                rev = self.revisions.verify(rev_id)
                if rev["identity"].get("kind") != "registered_implementation_dev":
                    return rev["revision_id"]
        return None

    def resolve_open_evolution(self, proposal, *, parent_revision_id=None):
        from .project_adapter import OpenRegisteredProjectAdapter, project_adapter_for
        from .runtime_protocol import EvolveHypothesis, parse_action

        if not isinstance(proposal, EvolveHypothesis):
            proposal = parse_action(proposal, allow_evolve=True)
            if not isinstance(proposal, EvolveHypothesis):
                raise ProtocolError("evolve_open_hypothesis 需要 EvolveHypothesis 提案")
        state = self.exp.verify_inputs()
        adapter = project_adapter_for(self)
        if not isinstance(adapter, OpenRegisteredProjectAdapter):
            raise ProtocolError("当前项目未启用开放式研究规划协议 research-runtime/v3")
        parent_hid = proposal.parent_hypothesis_id
        if (
            parent_hid == self.manifest["control_hypothesis_id"]
            or parent_hid not in self.manifest["candidate_hypothesis_ids"]
        ):
            raise ProtocolError("parent_hypothesis_id 必须是当前研究的非对照候选假设")
        parent_hyp = self.store.get("hypothesis", parent_hid)
        if parent_hyp is None or parent_hyp.get("study_id") != self.manifest["study_id"]:
            raise ProtocolError("parent_hypothesis_id 不属于当前研究")

        resolved_parent_rev = (
            parent_revision_id
            if parent_revision_id is not None
            else self._latest_open_revision_for_hypothesis(parent_hid)
        )
        if resolved_parent_rev is not None:
            parent_rev = self.revisions.verify(resolved_parent_rev)
            if parent_rev["identity"].get("source_input_hashes") != state["input_hashes"]:
                raise ProtocolError("父 revision 必须属于同一项目输入")
            code_root = self.revisions.path(resolved_parent_rev) / "code"
            parent_files = {
                rel: {
                    "sha256": file_hash(code_root / rel),
                    "content": (code_root / rel).read_text(encoding="utf-8"),
                }
                for rel in sorted(parent_rev["files"])
            }
        else:
            parent_files = {}
            for rel in state["spec"]["code_files"]:
                norm = portable_path(rel)
                if norm is not None:
                    parent_files[norm] = {
                        "sha256": state["input_hashes"][rel],
                        "content": (self.project / rel).read_text(encoding="utf-8"),
                    }

        parent_config = self.manifest["configs"][parent_hid]
        if self.manifest.get("prediction_contract"):
            from .prediction import validate_prediction_text
            for text in proposal.predictions:
                try:
                    validate_prediction_text(text, self.manifest["scorer_id"])
                except ProtocolError as pred_err:
                    pred_err.details = [
                        {"path": "action.predictions", "rule": "prediction_metric_mismatch"}
                    ]
                    raise pred_err from None
        validated = adapter.validate_evolution_proposal(
            proposal, parent_files=parent_files, parent_config=parent_config
        )
        resolved_edits = []
        for edit in proposal.code_edits:
            norm_path = portable_path(edit.path)
            parent_content = (
                parent_files[norm_path]["content"]
                if norm_path in parent_files
                else None
            )
            resolved_replacement = resolve_code_edit_replacement(
                edit, parent_content, path=norm_path or edit.path
            )
            orig_sha = edit.original_sha256
            if orig_sha is None and norm_path in parent_files:
                orig_sha = parent_files[norm_path]["sha256"]
            resolved_edits.append((norm_path, resolved_replacement, orig_sha))
        child_identity = {
            "study_id": self.manifest["study_id"],
            "parent_hypothesis_id": parent_hid,
            "parent_revision_id": resolved_parent_rev,
            "mechanism": proposal.mechanism,
            "applicability": proposal.applicability,
            "predictions": list(proposal.predictions),
            "edits": [
                {
                    "path": norm_path,
                    "replacement_sha256": digest(resolved_replacement),
                }
                for norm_path, resolved_replacement, _orig_sha in resolved_edits
            ],
            "config": validated["merged_config"],
        }
        child_hypothesis_id = "H-evo-" + digest(child_identity)[:16]
        child_design_id = _design_id(child_hypothesis_id, 1)
        edits = [
            CodeEdit(norm_path, resolved_replacement, orig_sha)
            for norm_path, resolved_replacement, orig_sha in resolved_edits
        ]
        return {
            "state": state,
            "adapter": adapter,
            "proposal": proposal,
            "parent_revision_id": resolved_parent_rev,
            "parent_files": parent_files,
            "parent_config": parent_config,
            "validated": validated,
            "edits": edits,
            "child_hypothesis_id": child_hypothesis_id,
            "child_design_id": child_design_id,
        }

    def _engineering_failure_run_count(self) -> int:
        """Count pure implementation_failed dev designs with no recorded metric observation."""
        study_id = self.manifest["study_id"]
        control_id = self.manifest.get("control_hypothesis_id")
        designs = {
            d["design_id"]: d
            for d in (self.store.list("design") or [])
            if d.get("study_id") in {None, study_id} and isinstance(d.get("design_id"), str)
        }
        control_design_ids = {
            did for did, d in designs.items()
            if d.get("hypothesis_id") == control_id
        }
        if control_id:
            control_design_ids.add("D-" + control_id.removeprefix("H-"))
        observed_designs = set()
        observed_runs = set()
        for obs in (self.store.list("observation") or []):
            if obs.get("study_id") not in {None, study_id}:
                continue
            if isinstance(obs.get("design_id"), str):
                observed_designs.add(obs["design_id"])
            if isinstance(obs.get("run_id"), str):
                observed_runs.add(obs["run_id"])
        failed_designs = set()
        for run in (self.store.list("run") or []):
            if run.get("study_id") not in {None, study_id}:
                continue
            rid = run.get("run_id", "")
            if rid.startswith("RUN-confirm-") or rid.startswith("RUN-ext-"):
                continue
            if run.get("status") != RunStatus.IMPLEMENTATION_FAILED.value:
                continue
            did = run.get("design_id")
            if not did or did in control_design_ids:
                continue
            design = designs.get(did)
            if design and design.get("hypothesis_id") == control_id:
                continue
            if did in observed_designs or rid in observed_runs:
                continue
            failed_designs.add(did)
        return len(failed_designs)

    def evolve_open_hypothesis(self, proposal, *, expected_version: int,
                               sandboxed: bool = True, parent_revision_id: str | None = None,
                               should_cancel=None,
                               allow_diagnostic_free_evolution: bool = False,
                               max_engineering_retries: int = 4) -> dict:
        """Create, freeze, execute in sandbox, and independently score an evolved hypothesis."""
        self._require_writable()
        if type(allow_diagnostic_free_evolution) is not bool:
            raise ProtocolError("allow_diagnostic_free_evolution must be a bool (必须是布尔值)")
        if type(max_engineering_retries) is not int or max_engineering_retries < 0:
            raise ProtocolError("max_engineering_retries must be a non-negative integer")
        if not sandboxed:
            raise ProtocolError("自主生成代码只能使用 --sandbox，不能 trusted-local 执行")
        self._require_sandbox_backend()
        state = self._verify_inputs()
        self._require_scoring_binding()
        if not self.uses_open_planning():
            raise ProtocolError("当前项目未启用开放式研究规划协议 research-runtime/v3")
        study = self.store.get("study", self.manifest["study_id"])
        if study["state_version"] != expected_version:
            raise ProtocolError("假设进化基于陈旧状态版本")
        if (
            study["status"] != StudyStatus.ACTIVE.value
            or state["phase"] != "searching"
            or self._external_is_frozen()
            or self._registered_selection() is not None
        ):
            raise ProtocolError("开发执行通道已关闭")

        resolved = self.resolve_open_evolution(proposal, parent_revision_id=parent_revision_id)
        proposal = resolved["proposal"]
        adapter = resolved["adapter"]
        adapter.require_execution_support()
        parent_hid = proposal.parent_hypothesis_id
        resolved_parent_rev = resolved["parent_revision_id"]
        child_hypothesis_id = resolved["child_hypothesis_id"]
        child_design_id = resolved["child_design_id"]

        if not proposal.evidence_refs:
            err = ProtocolError("进化假设必须引用独立开发观察 OBS-*")
            err.details = [{"path": "action.evidence_refs", "rule": "evidence_required"}]
            raise err
        for ref in proposal.evidence_refs:
            obs = self.store.get("observation", ref)
            if (
                not obs
                or obs.get("study_id") != self.manifest["study_id"]
                or not str(obs.get("scope", "")).startswith("dev")
            ):
                err = ProtocolError("进化证据不是当前研究的开发观察")
                err.details = [{"path": "action.evidence_refs", "rule": "unknown_evidence"}]
                raise err

        diag_entries = load_diagnostics(self.run_dir)
        known_diags = {d["diag_id"] for d in diag_entries}
        if not set(proposal.diagnostic_refs) <= known_diags:
            err = ProtocolError("进化假设引用了未知的诊断制品")
            err.details = [{"path": "action.diagnostic_refs", "rule": "unknown_diagnostic"}]
            raise err
        parent_has_diag = any(d.get("hypothesis_id") == parent_hid for d in diag_entries)
        parent_hyp = self.store.get("hypothesis", parent_hid)
        parent_design_ids = {
            d["design_id"]
            for d in self.store.list("design")
            if d.get("study_id") == self.manifest["study_id"] and d.get("hypothesis_id") == parent_hid
        }
        parent_has_failed_run = any(
            r.get("study_id") == self.manifest["study_id"]
            and r.get("design_id") in parent_design_ids
            and r.get("status") in {
                RunStatus.IMPLEMENTATION_FAILED.value,
                RunStatus.INFRA_FAILED.value,
                RunStatus.CANCELLED.value,
            }
            for r in self.store.list("run")
        )
        parent_has_judgment = any(
            j.get("study_id") == self.manifest["study_id"]
            and j.get("hypothesis_id") == parent_hid
            and j.get("new_judgment") in {"refuted", "inconclusive"}
            for j in self.store.list("judgment")
        )
        parent_status_requires_diag = bool(
            parent_hyp and parent_hyp.get("status") in {
                HypothesisStatus.INCONCLUSIVE.value,
                HypothesisStatus.CONTRADICTED_IN_SCOPE.value,
            }
        )
        if (
            not allow_diagnostic_free_evolution
            and (parent_has_diag or parent_has_failed_run or parent_has_judgment or parent_status_requires_diag)
            and not proposal.diagnostic_refs
        ):
            err = ProtocolError("基于已有诊断或失败/未决假设进化时必须引用 diagnostic_refs")
            err.details = [{"path": "action.diagnostic_refs", "rule": "diagnostic_ref_required"}]
            raise err

        revision = self.revisions.create(
            self.project,
            child_hypothesis_id,
            child_design_id,
            resolved["edits"],
            actor="open_evolution",
            parent_revision_id=resolved_parent_rev,
            require_substantive_change=True,
            allow_cross_hypothesis_parent=True,
        )
        revision_id = revision["revision_id"]
        revision_sha = file_hash(self.revisions.path(revision_id) / "revision.json")
        child_config = {**resolved["validated"]["merged_config"], "_revision_id": revision_id}

        control_id = self.manifest["control_hypothesis_id"]
        control_canon = canonical(self.manifest["configs"][control_id])
        proposal_meta = {
            "parent_hypothesis_id": parent_hid,
            "parent_revision_id": resolved_parent_rev,
            "revision_id": revision_id,
            "diagnostic_refs": list(proposal.diagnostic_refs),
            "evidence_refs": list(proposal.evidence_refs),
        }
        with self.store.transaction():
            existing_hyp = self.store.get("hypothesis", child_hypothesis_id)
            existing_design = self.store.get("design", child_design_id)
            if existing_hyp is None:
                predictions = tuple(proposal.predictions)
                if self.manifest.get("prediction_contract"):
                    from .prediction import validate_prediction_text
                    for text in predictions:
                        validate_prediction_text(text, self.manifest["scorer_id"])
                self.store.add_hypothesis(Hypothesis(
                    child_hypothesis_id,
                    self.manifest["study_id"],
                    1,
                    None,
                    proposal.mechanism,
                    proposal.applicability,
                    predictions,
                    ("方向统一效应未达到预注册最小有意义阈值",),
                    ("差异由训练随机性或实现细节解释",),
                ))
            elif existing_hyp.get("study_id") != self.manifest["study_id"]:
                raise ProtocolError("child hypothesis 不属于当前研究")
            if existing_design is None:
                self.store.create_design(ExperimentDesign(
                    child_design_id,
                    child_hypothesis_id,
                    interventions=(canonical(child_config),),
                    control=control_canon,
                    baseline=control_canon,
                    metric=self.manifest["metric"]["name"],
                    scorer_id=self.manifest["scorer_id"],
                    metric_direction=self.manifest["metric"]["direction"],
                    analysis_unit=self.manifest.get("repeat_unit", "train_seed"),
                    splits=("dev", "confirmation"),
                    seeds=tuple(self.manifest.get("repeat_values", self.manifest["seeds"])),
                    min_meaningful_effect=self.manifest["min_meaningful_effect"],
                    status=DesignStatus.DRAFT,
                    prediction_contract=self.manifest.get("prediction_contract"),
                    execution_config=child_config,
                    proposal=proposal_meta,
                ))
                self.store.freeze_design(child_design_id)
            else:
                if (
                    existing_design.get("execution_config") != child_config
                    or existing_design.get("proposal") != proposal_meta
                ):
                    raise ProtocolError("child design 与既有记录冲突")
                if existing_design["status"] == DesignStatus.DRAFT.value:
                    self.store.freeze_design(child_design_id)
            self.store.lineage.add_edge(
                study_id=self.manifest["study_id"],
                source_kind="hypothesis",
                source_id=parent_hid,
                relation="evolved_to",
                target_kind="hypothesis",
                target_id=child_hypothesis_id,
                metadata={"child_design_id": child_design_id},
            )
            if resolved_parent_rev:
                self.store.lineage.add_edge(
                    study_id=self.manifest["study_id"],
                    source_kind="code_revision",
                    source_id=resolved_parent_rev,
                    relation="mutated_to",
                    target_kind="code_revision",
                    target_id=revision_id,
                    metadata={"child_hypothesis_id": child_hypothesis_id},
                )
            for diag_ref in proposal.diagnostic_refs:
                self.store.lineage.add_edge(
                    study_id=self.manifest["study_id"],
                    source_kind="diagnostic",
                    source_id=diag_ref,
                    relation="triggered_evolution",
                    target_kind="hypothesis",
                    target_id=child_hypothesis_id,
                    metadata={"parent_hypothesis_id": parent_hid},
                )

        policy_summary = adapter.synthesis_policy()
        self.exp.authorize_autonomous_candidate(
            child_config,
            max_dev_runs=max(1, int(state["spec"]["budget"]) + max_engineering_retries),
            study_id=self.manifest["study_id"],
            policy_sha256=digest(policy_summary),
        )
        self.manifest["configs"][child_hypothesis_id] = child_config
        if child_hypothesis_id not in self.manifest["candidate_hypothesis_ids"]:
            self.manifest["candidate_hypothesis_ids"].append(child_hypothesis_id)

        control_design_id = self._current_design_id(control_id)
        if self._observation_for_design(control_design_id, "dev") is None:
            self._execute_development(
                control_id,
                ActionProposal(
                    RUN_EXPERIMENT,
                    "先执行预注册基线，建立方向统一效应的控制值。",
                    control_id,
                    source="research_controller",
                ),
                trusted_local=False,
                sandboxed=True,
                should_cancel=should_cancel,
            )
            self.store.set_hypothesis_status(control_id, 1, HypothesisStatus.INCONCLUSIVE)

        existing_obs = self._observation_for_design(child_design_id, "dev")
        if existing_obs is not None:
            self._mark_development_scored(child_hypothesis_id)
            compared = self._compare_registered_development(
                child_design_id, control_design_id, adapter
            )
            return {
                "hypothesis_id": child_hypothesis_id,
                "design_id": child_design_id,
                "revision_id": revision_id,
                "observation": compared["observation"],
                "baseline": compared["baseline"],
                "judgments": compared["judgments"],
                "state_version": compared["state_version"],
            }

        run_id = "RUN-" + digest({"revision_id": revision_id, "split": "dev"})[:24]
        existing_run = self.store.get("run", run_id)
        if existing_run and existing_run["status"] in {
            RunStatus.INFRA_FAILED.value,
            RunStatus.IMPLEMENTATION_FAILED.value,
            RunStatus.CANCELLED.value,
        }:
            raise RevisionExecutionError(
                revision_id, existing_run["status"], "PriorTerminalFailure"
            )

        evo_proposal = ActionProposal(
            IMPLEMENT_REVISION,
            f"Open evolution {child_hypothesis_id} CodeRevision={revision_id}",
            child_hypothesis_id,
            alternatives=("保留父假设实现",),
            source="open_evolution",
        )
        ledger = self.store.budget(self.manifest["study_id"])
        prior_engineering_failures = self._engineering_failure_run_count()
        core_rid = None
        core_prior = None
        core_state = None
        core_started = 0.0
        reservation = None
        try:
            with self.store.transaction():
                reservation = ledger.reserve(self.manifest["family_id"], run_id, 1.0)
                if existing_run is None:
                    self._record(evo_proposal, budget_request=1.0)
                    self.store.runs.register(
                        run_id,
                        child_design_id,
                        revision_id=revision_id,
                        revision_manifest_sha256=revision_sha,
                    )
                    self.store.runs.set_status(run_id, RunStatus.RUNNING)
                elif existing_run["status"] == RunStatus.QUEUED.value:
                    self.store.runs.set_status(run_id, RunStatus.RUNNING)

            state = self._verify_inputs()
            receipt_path = self.run_dir / "receipts" / f"{run_id}.json"
            if existing_run and existing_run["status"] == RunStatus.SUCCEEDED.value:
                if not receipt_path.is_file():
                    raise ProtocolError("成功 Run 缺少评估回执，不能猜测 Observation")
                receipt = read_json(receipt_path)
                core_result = receipt["core_result"]
                registered = next(
                    (r for r in self.exp.results("dev") if r["run_id"] == core_result.get("run_id")),
                    None,
                )
                if registered != core_result:
                    raise ProtocolError("恢复回执与底层权威 Run 不一致")
                evaluated = self.evaluator.score_core_result(state, core_result)
                eval_run_id, predictions, eval_request = self._predictions_from_evaluation(
                    state, evaluated, core_result=core_result
                )
            else:
                core_rid, core_state, core_prior = self.exp.register_run(child_config, "dev")
                core_started = time.monotonic()
                inputs_dir = self.run_dir / "revision-inputs" / revision_id
                inputs_dir.mkdir(parents=True, exist_ok=True)
                dev_rows = dataset(self.project / state["spec"]["dev"], state["evaluator_id"])
                pack = evaluator_pack(state["evaluator_id"])
                all_seeds = list(repeat_values(pack, dev_rows, state["spec"]))
                artifacts = self._staged_inputs(
                    pack.invocation(), inputs_dir, state, dev_rows,
                    child_config, state["evaluator_id"], split="dev",
                )
                sealed = self._dev_sealed_paths(state)
                sealed_arg = tuple(str(p) for p in sealed)
                seed_specs = []
                seed_outputs = []
                for seed in all_seeds:
                    args, outputs = job_invocation(pack, seed)
                    output = outputs[0]
                    spec = JobSpec(
                        idempotency_key=f"{run_id}:seed:{seed}:execution-v1",
                        revision_id=revision_id,
                        revision_manifest_sha256=revision_sha,
                        design_id=child_design_id,
                        entrypoint=revision["entrypoint"],
                        args=args,
                        inputs=artifacts,
                        outputs=outputs,
                        timeout_seconds=state["spec"]["timeout_seconds"],
                        mem_limit_mb=state["spec"].get("mem_limit_mb"),
                        require_edit_coverage=True,
                        sandboxed=True,
                        sealed_reads=sealed_arg,
                    )
                    seed_specs.append(spec)
                    seed_outputs.append((seed, output))

                job_ids = [spec.job_id for spec in seed_specs]
                predictions = []
                deadline = time.monotonic() + max(
                    spec.timeout_seconds for spec in seed_specs
                ) + 120.0
                with sandbox.sealed_reads(sealed):
                    launched = []
                    for spec in seed_specs:
                        if should_cancel is not None and should_cancel():
                            for jid in launched:
                                if self.worker.poll(jid)["status"] not in TERMINAL_JOB_STATUSES:
                                    self.worker.cancel(jid)
                            raise ProtocolError("设计执行已取消")
                        self.worker.launch(spec)
                        launched.append(spec.job_id)
                    while True:
                        if should_cancel is not None and should_cancel():
                            for jid in job_ids:
                                if self.worker.poll(jid)["status"] not in TERMINAL_JOB_STATUSES:
                                    self.worker.cancel(jid)
                            raise ProtocolError("设计执行已取消")
                        statuses = {jid: self.worker.poll(jid) for jid in job_ids}
                        if all(s["status"] in TERMINAL_JOB_STATUSES for s in statuses.values()):
                            break
                        if time.monotonic() >= deadline:
                            self.worker.reap_stale(job_ids)
                            statuses = {jid: self.worker.poll(jid) for jid in job_ids}
                            if all(s["status"] in TERMINAL_JOB_STATUSES for s in statuses.values()):
                                break
                            raise ProtocolError("本地 worker job 未在期限内进入终态")
                        time.sleep(0.5)
                    for spec, (seed, output) in zip(seed_specs, seed_outputs):
                        receipt = self.worker.collect(spec.job_id)
                        if receipt["status"] != "succeeded":
                            target = (
                                RunStatus.CANCELLED
                                if receipt["status"] == "cancelled"
                                else RunStatus.INFRA_FAILED
                                if receipt["status"] == "infrastructure_failed"
                                else RunStatus.IMPLEMENTATION_FAILED
                            )
                            self.store.runs.set_status(run_id, target)
                            refund_engineering_retry = (
                                target == RunStatus.IMPLEMENTATION_FAILED
                                and prior_engineering_failures < max_engineering_retries
                            )
                            if reservation and reservation["status"] == "reserved":
                                ledger.settle(
                                    reservation["reservation_id"],
                                    0.0 if refund_engineering_retry else 1.0,
                                )
                            gate = receipt.get("execution_gate")
                            detail = _format_execution_gate_hint(
                                gate, error_type=receipt.get("error_type")
                            )
                            raise RevisionExecutionError(
                                revision_id,
                                receipt["status"],
                                receipt.get("error_type"),
                                execution_gate=gate,
                                detail=detail,
                            )
                        predictions_dir = self.run_dir / "predictions" / run_id
                        predictions_dir.mkdir(parents=True, exist_ok=True)
                        output_path = predictions_dir / pack.invocation().prediction_name(seed)
                        self.worker.fetch_artifact(spec.job_id, output, output_path)
                        predictions.append({
                            "seed": seed,
                            "path": str(output_path),
                            "sha256": file_hash(output_path),
                        })

                evaluated = self.evaluator.score_artifacts(state, "dev", run_id, predictions)
                if core_prior is None and core_rid is not None:
                    core_result = self.exp.build_result(
                        core_rid,
                        core_state,
                        child_config,
                        "dev",
                        evaluated["per_seed"],
                        core_started,
                        True,
                    )
                    self.exp.complete_run(core_rid, core_result)
                else:
                    core_result = core_prior
                (self.run_dir / "receipts").mkdir(parents=True, exist_ok=True)
                write_json(
                    receipt_path,
                    {"core_result": core_result, "evaluation": evaluated},
                )
                eval_run_id = (
                    Path(evaluated["artifact_id"]).parent.name
                    if isinstance(evaluated, dict)
                    and isinstance(evaluated.get("artifact_id"), str)
                    and evaluated["artifact_id"].strip()
                    else run_id
                )
                eval_req_path = (
                    Path(evaluated["artifact_id"]).parent / "request.json"
                    if isinstance(evaluated, dict)
                    and isinstance(evaluated.get("artifact_id"), str)
                    and evaluated["artifact_id"].strip()
                    else None
                )
                eval_request = (
                    read_json(eval_req_path)
                    if eval_req_path is not None and eval_req_path.is_file()
                    else None
                )

            self._finalize_dev_folds_and_diagnostics(
                state=state,
                run_id=run_id,
                design_id=child_design_id,
                hypothesis_id=child_hypothesis_id,
                evaluated=evaluated,
                predictions=predictions,
                eval_run_id=eval_run_id or run_id,
                eval_request=eval_request,
            )
            if self.store.get("run", run_id)["status"] == RunStatus.RUNNING.value:
                self.store.runs.set_status(run_id, RunStatus.SUCCEEDED)
            self._record_development_observations(run_id, evaluated)
            if reservation and reservation["status"] == "reserved":
                ledger.settle(reservation["reservation_id"], 1.0)
            self._mark_development_scored(child_hypothesis_id)
            compared = self._compare_registered_development(
                child_design_id, control_design_id, adapter
            )
            return {
                "hypothesis_id": child_hypothesis_id,
                "design_id": child_design_id,
                "revision_id": revision_id,
                "observation": compared["observation"],
                "baseline": compared["baseline"],
                "judgments": compared["judgments"],
                "state_version": compared["state_version"],
            }
        except Exception as error:
            current = self.store.get("run", run_id)
            if current and current["status"] == RunStatus.RUNNING.value:
                self.store.runs.set_status(run_id, RunStatus.IMPLEMENTATION_FAILED)
                current = self.store.get("run", run_id)
            if core_rid is not None and core_prior is None:
                try:
                    self.exp.fail_run(core_rid, type(error).__name__)
                except Exception:
                    pass
            has_recorded_obs = self._observation_for_design(child_design_id, "dev") is not None
            refund_engineering_retry = (
                not has_recorded_obs
                and current is not None
                and current.get("status") == RunStatus.IMPLEMENTATION_FAILED.value
                and prior_engineering_failures < max_engineering_retries
            )
            if reservation and reservation["status"] == "reserved":
                ledger.settle(
                    reservation["reservation_id"],
                    0.0 if refund_engineering_retry else 1.0,
                )
            self._record_dev_failure_diagnostic(
                run_id=run_id,
                design_id=child_design_id,
                hypothesis_id=child_hypothesis_id,
                error=error,
                stage="worker_execution" if isinstance(error, RevisionExecutionError) else "development",
                state=locals().get("state"),
            )
            raise
        finally:
            ledger.close()

    def run(self, trusted_local=False, sandboxed=False, max_steps=None, auto_confirm=False,
            autonomous_code=False, should_cancel=None, search=None, autonomous_design=False,
            planning_client=None):
        self._require_writable()
        def check_cancelled():
            if should_cancel is not None and should_cancel():
                raise ProtocolError("研究执行已取消")

        check_cancelled()
        # Reject unsupported invocation parameters before reading project state
        # or entering either planning route. No execution context is needed to
        # explain a missing proposal capability.
        if autonomous_design:
            autonomous_code = True
        if trusted_local == sandboxed:
            raise ProtocolError("research run 必须且只能选择 --trusted-local 或 --sandbox")
        if autonomous_code and not sandboxed:
            raise ProtocolError("自主生成代码只能使用 --sandbox，不能 trusted-local 执行")
        if sandboxed:
            self._require_sandbox_backend()
        if autonomous_code and self.harness is None:
            if getattr(self, "exp", None) is None or not self.uses_open_planning():
                raise ProtocolError("--autonomous-code 需要支持提案的模型策略或 --harness 接入")
        if self.uses_open_planning():
            if autonomous_code and auto_confirm:
                raise ProtocolError("自主代码开发与最终确认必须分离；当前版本不允许自动消费确认集")
            if auto_confirm and self.manifest.get("external_confirmation"):
                raise ProtocolError("独立确认需先 prepare-confirmation，再导入已签名回执")
            if self.store.get('study', self.manifest['study_id'])['status'] != StudyStatus.ACTIVE.value:
                return self.status()
            if self._registered_selection() is not None:
                return self.confirm(trusted_local, sandboxed, should_cancel) if auto_confirm else self.status()
            if hasattr(self.policy, '_call') and planning_client is None:
                raise ProtocolError('开放规划的模型客户端必须由调用方绑定请求预算')
            limit = self.exp.state()['spec']['budget']
            if max_steps is not None:
                if type(max_steps) is not int or max_steps < 0:
                    raise ProtocolError('max_steps 必须是非负整数')
                limit = min(limit, max_steps)
            runtime = self.planning_runtime(
                session_id='open-run',
                max_experiments=limit,
                synthesis_reserve_steps=1,
            )
            planned = runtime.run(
                planning_client,
                trusted_local=trusted_local,
                sandboxed=sandboxed,
                should_cancel=should_cancel,
            )
            if planned['planner']['status'] == 'stopped' and planned['finalist']:
                self.prepare_registered_selection(selection_receipt=planned['finalist']['selection_receipt'])
                if auto_confirm:
                    self.confirm(trusted_local, sandboxed, should_cancel)
            return {**self.status(), 'planning_runtime': planned}
        if self.uses_registered_planning():
            if autonomous_code or autonomous_design:
                raise ProtocolError('当前冻结项目适配器未声明生成代码的执行与制品验证权限')
            if self.store.get('study', self.manifest['study_id'])['status'] != StudyStatus.ACTIVE.value:
                return self.status()
            if self._registered_selection() is not None:
                return self.confirm(trusted_local, sandboxed, should_cancel) if auto_confirm else self.status()
            if hasattr(self.policy, '_call') and planning_client is None:
                raise ProtocolError('注册规划的模型客户端必须由调用方绑定请求预算')
            limit = self.exp.state()['spec']['budget']
            if max_steps is not None:
                if type(max_steps) is not int or max_steps < 0:
                    raise ProtocolError('max_steps 必须是非负整数')
                limit = min(limit, max_steps)
            runtime = self.planning_runtime(session_id='registered-run', max_experiments=limit)
            planned = runtime.run(planning_client, trusted_local=trusted_local,
                                  sandboxed=sandboxed, should_cancel=should_cancel)
            if planned['planner']['status'] == 'stopped' and planned['finalist']:
                self.prepare_registered_selection(selection_receipt=planned['finalist']['selection_receipt'])
                if auto_confirm:
                    self.confirm(trusted_local, sandboxed, should_cancel)
            return {**self.status(), 'planning_runtime': planned}
        if autonomous_code and auto_confirm:
            raise ProtocolError("自主代码开发与最终确认必须分离；当前版本不允许自动消费确认集")
        if auto_confirm and self.manifest.get("external_confirmation"):
            raise ProtocolError("独立确认需先 prepare-confirmation，再导入已签名回执")
        if max_steps is not None and (type(max_steps) is not int or max_steps < 0):
            raise ProtocolError("max_steps 必须是非负整数")
        if search is None:
            search = bool(autonomous_code and not hasattr(self.policy, "reflect"))
        self._verify_inputs()
        self._require_scoring_binding()
        before = self.status()
        if self._external_is_frozen():
            return before
        core_phase = self.exp.state()["phase"]
        if core_phase in {"confirming", "confirmation_failed"}:
            return before
        if core_phase == "completed":
            # Once test access was consumed, only finalize from saved results.
            # Never re-enter policy selection or reflect on confirmation feedback.
            return self.confirm(trusted_local, sandboxed) if auto_confirm else before
        if before["phase"] == "ready_for_confirmation":
            return self.confirm(trusted_local, sandboxed) if auto_confirm else before
        study = self.store.get("study", self.manifest["study_id"])
        if study["status"] != StudyStatus.ACTIVE.value:
            return self.status()
        control_id = self.manifest["control_hypothesis_id"]
        control_design = self._current_design_id(control_id)
        baseline = self._observation_for_design(control_design)
        if baseline is None:
            baseline = self._execute_development(
                control_id,
                ActionProposal(RUN_EXPERIMENT, "先执行预注册基线，建立方向统一效应的控制值。",
                               control_id, source="research_controller"),
                trusted_local, sandboxed, should_cancel=should_cancel)
            self.store.set_hypothesis_status(control_id, 1, HypothesisStatus.INCONCLUSIVE)

        if autonomous_design:
            from .autonomy import run_autonomous
            return run_autonomous(self, baseline, max_steps, should_cancel)
        if search:
            if not (autonomous_code and sandboxed):
                raise ProtocolError("实验树搜索只能在沙箱中的自主代码模式下运行")
            return self._run_tree_search(baseline, max_steps, should_cancel)

        steps = 0
        if hasattr(self.policy, "reflect"):
            self._resume_reflections(baseline)
            if self._reflection_terminal():
                status = self.status()
                return (self.confirm(trusted_local, sandboxed)
                        if auto_confirm and status["phase"] == "ready_for_confirmation" else status)
        while max_steps is None or steps < max_steps:
            check_cancelled()
            context = build_context(self.store, self.manifest["study_id"], self.manifest)
            latest = context["reflections"][-1] if context["reflections"] else None
            pending = next((candidate for candidate in context["candidates"]
                            if latest and latest["action"] == ADD_CONTROL
                            and candidate["hypothesis_id"] == latest["next_hypothesis_id"]
                            and candidate["status"] == "untested"), None)
            proposal = (ActionProposal(RUN_EXPERIMENT, latest["rationale"],
                                       pending["hypothesis_id"], source=latest["actor"],
                                       model=latest.get("model")) if pending else self.policy.choose(context))
            if self.manifest.get("explanations"):
                from .question_proposer import (bind_primary_explanation,
                                                require_explanation_action)
                if pending:
                    proposal = bind_primary_explanation(
                        proposal, self.manifest["explanations"])
                proposal = require_explanation_action(
                    proposal, self.manifest["explanations"])
            if proposal.kind == REQUEST_CONFIRMATION:
                self._record(proposal)
                return self.confirm(trusted_local, sandboxed) if auto_confirm else self.status()
            if proposal.kind == STOP:
                self._record(proposal)
                target = (StudyStatus.BUDGET_EXHAUSTED
                          if context["budget"]["available"] < 1 else StudyStatus.CONCLUDED)
                self.store.set_study_status(self.manifest["study_id"], target)
                return self.status()
            if proposal.kind != RUN_EXPERIMENT:
                raise ProtocolError(f"策略在选择阶段返回非法动作: {proposal.kind}")
            hypothesis_id = proposal.hypothesis_id
            try:
                if autonomous_code:
                    observation = self._implement_with_repair(hypothesis_id)["observation"]
                else:
                    observation = self._execute_development(
                        hypothesis_id, proposal, trusted_local, sandboxed,
                        should_cancel=should_cancel)
            except ProtocolError as error:
                check_cancelled()
                self.store.set_hypothesis_status(
                    hypothesis_id, self.store.get("hypothesis", hypothesis_id)["version"],
                    HypothesisStatus.INCONCLUSIVE)
                self._record(ActionProposal(
                    ADD_CONTROL, f"实现或基础设施失败，不把它解释为科学反证：{type(error).__name__}",
                    hypothesis_id, source="research_controller"))
                steps += 1
                continue
            direction = self.manifest["metric"]["direction"]
            delta = (baseline["value"] - observation["value"] if direction == "min"
                     else observation["value"] - baseline["value"])
            threshold = self.manifest["min_meaningful_effect"]
            self._update_judgments(baseline, observation)
            self._mark_development_scored(hypothesis_id)
            if hasattr(self.policy, "reflect"):
                self._reflect_observation(baseline, observation)
                steps += 1
                if self._reflection_terminal():
                    status = self.status()
                    return (self.confirm(trusted_local, sandboxed)
                            if auto_confirm and status["phase"] == "ready_for_confirmation" else status)
                continue
            remaining = any(h["status"] == "untested" for h in
                            build_context(self.store, self.manifest["study_id"],
                                          self.manifest)["candidates"])
            analysis = self.policy.after_observation(
                hypothesis_id, delta, threshold, remaining)
            explanations = self.manifest.get("explanations")
            revised_mechanism = None
            tested_explanation_id = proposal.explanation_id
            if explanations:
                from .agenda import has_contrasts, verdict
                if has_contrasts(explanations) and not self.manifest.get("prediction_contract"):
                    outcome = verdict(explanations, delta, threshold)
                    if outcome["positive_killed"] and analysis.kind == STOP:
                        spec = read_json(self.project / "experiment.json")
                        holdout_sha = self.manifest["input_identity"]["input_hashes"][spec["test"]]
                        question = self.store.get("study", self.manifest["study_id"])["question"]
                        revised_mechanism = self.policy.revise_mechanism(
                            killed_id=outcome["killed_explanation_id"],
                            surviving_id=outcome["surviving_explanation_id"],
                            delta=delta, threshold=threshold, explanations=explanations,
                            parent_question=question, parent_holdout_sha256=holdout_sha)
                        tested_explanation_id = outcome["killed_explanation_id"]
                    elif not outcome["positive_killed"]:
                        killed = outcome["killed_explanation_id"]
                        analysis = ActionProposal(
                            analysis.kind,
                            f"{analysis.rationale} 内核判定已杀掉解释 {killed}。",
                            analysis.hypothesis_id, analysis.alternatives,
                            source="research_controller",
                            explanation_id=killed)
            self._record(analysis,
                         observation_refs=(baseline["observation_id"],
                                           observation["observation_id"]))
            if analysis.kind == STOP and explanations:
                self._write_prediction_successor(
                    tested_explanation_id, baseline, observation, threshold,
                    revised_mechanism=revised_mechanism)
            steps += 1
            if analysis.kind == REQUEST_CONFIRMATION:
                return self.confirm(trusted_local, sandboxed) if auto_confirm else self.status()
        return self.status()

    def confirm(self, trusted_local=False, sandboxed=False, should_cancel=None):
        """Confirm under the original descriptive development eligibility gate."""
        self._require_writable()
        if self.uses_registered_planning() or self.uses_open_planning():
            receipt = self.prepare_registered_selection()
            return self.confirm_registered_candidate(receipt['hypothesis_id'],
                expected_version=receipt['state_version'], selection_receipt=receipt,
                trusted_local=trusted_local, sandboxed=sandboxed, should_cancel=should_cancel)
        return self._confirm_candidate(trusted_local, sandboxed, should_cancel)

    def uses_registered_planning(self):
        protocol = self.exp.state()['spec'].get('metadata', {}).get('planning_protocol')
        if protocol not in {None, 'research-runtime/v1', OPEN_PLANNING_PROTOCOL}:
            raise ProtocolError('未支持的研究规划协议，不能退回旧执行通道')
        return protocol == 'research-runtime/v1'

    def uses_open_planning(self) -> bool:
        protocol = self.exp.state()['spec'].get('metadata', {}).get('planning_protocol')
        if protocol not in {None, 'research-runtime/v1', OPEN_PLANNING_PROTOCOL}:
            raise ProtocolError('未支持的研究规划协议，不能退回旧执行通道')
        return protocol == OPEN_PLANNING_PROTOCOL

    def _registered_selection(self):
        decisions = [d for d in self.store.list('decision')
                     if d['actor'] == 'registered_confirmation_controller'
                     and d['action'] == REQUEST_CONFIRMATION]
        return json.loads(decisions[-1]['rationale']) if decisions else None

    def prepare_registered_selection(self, *, selection_receipt=None):
        """Freeze a verified selection without executing or consuming holdout."""
        self._require_writable()
        from .project_adapter import project_adapter_for
        prior = self._registered_selection()
        if prior is not None:
            if selection_receipt is not None and selection_receipt != prior:
                raise ProtocolError('已登记确认选择不能替换')
            selection_receipt = prior
        elif selection_receipt is None:
            selection_receipt = project_adapter_for(self).confirmation_selection_receipt()
        if selection_receipt is None:
            raise ProtocolError('没有当前版本的有效独立开发证据，不能冻结确认选择')
        return self._register_confirmation_selection(selection_receipt['hypothesis_id'],
            expected_version=selection_receipt['state_version'], selection_receipt=selection_receipt)

    def confirm_registered_candidate(self, hypothesis_id, *, expected_version,
                                     selection_receipt, trusted_local=False,
                                     sandboxed=False, should_cancel=None):
        """Confirm a selection under an initialization-frozen assessment policy.

        Selection is replayed from successful, current-version independent
        development evidence. A model assessment never makes a candidate eligible.
        The selection Decision is an authorization identity, not a second result
        ledger; saved core results remain the only recovery execution authority.
        """
        self._require_writable()
        if trusted_local == sandboxed:
            raise ProtocolError("research confirm 必须且只能选择 --trusted-local 或 --sandbox")
        if should_cancel is not None and should_cancel():
            raise ProtocolError("独立确认已取消；已消费的确认资源不会重试")
        selection_receipt = self._register_confirmation_selection(hypothesis_id,
            expected_version=expected_version, selection_receipt=selection_receipt)
        return self._confirm_candidate(trusted_local, sandboxed, should_cancel,
                                       registered_selection=selection_receipt)

    def _register_confirmation_selection(self, hypothesis_id, *, expected_version, selection_receipt):
        self._verify_inputs()
        self._require_scoring_binding()
        if self.manifest.get("external_confirmation"):
            raise ProtocolError("该研究使用外部签名确认，不能用本地选择确认替代")
        state = self.exp.state()
        protocol_name = "judgment-protocol.json"
        if protocol_name not in state["spec"].get("provenance_files", []):
            raise ProtocolError("研究初始化时未冻结候选选择确认策略")
        protocol = read_json(self.project / protocol_name)
        policy = protocol.get("confirmation_policy")
        if (not isinstance(policy, dict)
                or policy.get("schema") != "selected_by_registered_dev_metric/v1"):
            raise ProtocolError("研究初始化时未冻结候选选择确认策略")
        if (not isinstance(selection_receipt, dict)
                or selection_receipt.get("schema") != "registered-dev-selection/v1"
                or selection_receipt.get("hypothesis_id") != hypothesis_id
                or selection_receipt.get("state_version") != expected_version
                or type(expected_version) is not int
                or selection_receipt.get("receipt_sha256") != digest(
                    {key: value for key, value in selection_receipt.items()
                     if key != "receipt_sha256"})):
            raise ProtocolError("冻结候选选择回执身份或摘要不合法")
        from .project_adapter import project_adapter_for
        replay = project_adapter_for(self).confirmation_selection_receipt()
        if replay is None:
            raise ProtocolError("没有当前版本的有效独立开发证据，不能确认")
        # A recorded authorization survives state advances caused by its own
        # confirmation Runs/Observations, while every selected evidence identity
        # and the frozen metric must still replay exactly.
        replay = {**replay, "state_version": expected_version}
        replay["receipt_sha256"] = digest(
            {key: value for key, value in replay.items() if key != "receipt_sha256"})
        if replay != selection_receipt:
            raise ProtocolError("候选选择与冻结开发规则重算不一致")
        if (policy.get("selection_metric", replay["selection_metric"])
                != replay["selection_metric"]):
            raise ProtocolError("候选选择指标与冻结确认策略不一致")
        decision_id = "DEC-registered-confirm-" + selection_receipt["receipt_sha256"][:24]
        prior = self.store.get("decision", decision_id)
        study = self.store.get("study", self.manifest["study_id"])
        if prior is not None:
            if (prior["actor"] != "registered_confirmation_controller"
                    or prior["action"] != REQUEST_CONFIRMATION
                    or prior["rationale"] != canonical(selection_receipt)):
                raise ProtocolError("已登记确认选择回执冲突")
        else:
            if study["state_version"] != expected_version:
                raise ProtocolError("确认选择基于陈旧状态版本")
            if study["status"] != StudyStatus.ACTIVE.value or state["phase"] != "searching":
                raise ProtocolError("只能从活动研究的开发阶段登记确认选择")
            self.store.add_decision(Decision(
                decision_id, self.manifest["study_id"], expected_version,
                (selection_receipt["observation_id"],), REQUEST_CONFIRMATION, (),
                canonical(selection_receipt), 0.0,
                actor="registered_confirmation_controller"))
        return selection_receipt

    def _confirm_candidate(self, trusted_local=False, sandboxed=False, should_cancel=None,
                           *, registered_selection=None):
        def check_cancelled():
            if should_cancel is not None and should_cancel():
                raise ProtocolError("独立确认已取消；已消费的确认资源不会重试")

        check_cancelled()
        if trusted_local == sandboxed:
            raise ProtocolError("research confirm 必须且只能选择 --trusted-local 或 --sandbox")
        if sandboxed:
            self._require_sandbox_backend()
        self._require_scoring_binding()
        if self.manifest.get("external_confirmation"):
            raise ProtocolError("该研究已登记独立确认服务，不能用本地测试替代；请 prepare-confirmation")
        current_status = self.status()
        if current_status["phase"] == StudyStatus.CONCLUDED.value:
            return current_status
        if (current_status["decisions"] and current_status["decisions"][-1]["action"]
                == REQUEST_SCOPE_BOUNDARY_CONFIRMATION):
            raise ProtocolError("范围边界结论必须由预登记切片的独立签名保留集确认")
        if registered_selection is not None:
            selected = next((c for c in current_status["candidates"]
                             if c["hypothesis_id"] == registered_selection["hypothesis_id"]), None)
        else:
            selected = next((c for c in current_status["candidates"]
                             if c["status"] == HypothesisStatus.SUPPORTED_IN_SCOPE.value), None)
            if selected is None:
                from .dev_threshold import first_candidate_past_dev_threshold
                past = first_candidate_past_dev_threshold(
                    self.manifest, current_status["observations"])
                selected = next((c for c in current_status["candidates"]
                                 if c["hypothesis_id"] == past), None)
        core_state = self.exp.state()
        if selected is None and core_state["phase"] == "completed":
            # A failed final status write may follow the candidate's transition
            # to inconclusive. Recover only the candidate already frozen and run.
            confirmation_runs = self.store.list("run")
            selected = next((c for c in current_status["candidates"]
                if self.manifest["configs"][c["hypothesis_id"]] == core_state["selected"]
                and any(r["design_id"] == self._current_design_id(c["hypothesis_id"])
                        and r["run_id"].startswith(f"RUN-confirm-candidate-{c['hypothesis_id']}")
                        for r in confirmation_runs)), None)
        if selected is None:
            raise ProtocolError("没有达到开发阈值的假设，不能消费最终确认集")
        selected_observation = (self.store.get("observation", registered_selection["observation_id"])
                                if registered_selection is not None else
                                self._observation_for_design(
                                    self._current_design_id(selected["hypothesis_id"]), "dev"))
        if registered_selection is not None and core_state["phase"] != "searching":
            if core_state.get("selected") != self.manifest["configs"][selected["hypothesis_id"]]:
                raise ProtocolError("底层冻结候选与研究确认选择不一致")
        # 若 selected 候选的 dev observation 来自生成代码 revision，则在 test split
        # 上必须经 Worker 执行该 revision（holdout 封读窗口覆盖整段执行），
        # 而不能用 evaluate() 跑原始注册代码冒充——那会让「测试结果」对应的代码
        # 与「dev 阶段冻结的候选」不一致。本块定位 revision manifest，供后续路由。
        selected_revision = None
        for manifest_path in (self.run_dir / "revisions").glob("REV-*/revision.json"):
            revision = read_json(manifest_path)
            revision_run = "RUN-" + digest(
                {"revision_id": revision["revision_id"], "split": "dev"})[:24]
            if selected_observation and selected_observation["run_id"] == revision_run:
                # verify 重算文件 SHA-256 与 manifest 摘要，确保 revision 自 dev
                # 阶段以来未被篡改；任何篡改在这里失败，不会带到 test 集执行。
                selected_revision = self.revisions.verify(revision["revision_id"])
                break
        if selected_revision is not None and not sandboxed:
            raise ProtocolError("生成代码修订的确认阶段禁止 --trusted-local，必须使用 --sandbox")
        state = self._verify_inputs()
        control_id = self.manifest["control_hypothesis_id"]
        pairs = [("control", control_id), ("candidate", selected["hypothesis_id"])]
        confirmation_revisions = {}
        for label, hypothesis_id in pairs:
            design_id = self._current_design_id(hypothesis_id)
            revision = (selected_revision if label == "candidate" and selected_revision is not None
                        else self._registered_revision(state, design_id))
            revision_id = revision["revision_id"]
            confirmation_revisions[label] = (
                revision_id,
                file_hash(self.revisions.path(revision_id) / "revision.json"))
        ledger = self.store.budget(self.manifest["study_id"])
        reservations = {}

        def reserve_confirmation(run_id):
            # Older controllers registered local confirmation items as dev.
            # Preserve those identities and their settled amounts during replay;
            # new items are never eligible for development-budget reclamation.
            row = ledger._conn.execute(
                "SELECT kind FROM reservations WHERE family_id=? AND item=?",
                (self.manifest["family_id"], run_id)).fetchone()
            return ledger.reserve(self.manifest["family_id"], run_id, 1.0,
                                  kind=row[0] if row is not None else "confirmation")

        def release_unstarted():
            for run_id, (reservation, _) in reservations.items():
                current = self.store.get("run", run_id)
                if current and current["status"] in {RunStatus.QUEUED.value, RunStatus.RUNNING.value}:
                    self.store.runs.set_status(run_id, RunStatus.CANCELLED)
                if reservation["status"] == "reserved":
                    ledger.settle(reservation["reservation_id"], 0.0)

        def finish_failed_confirmation():
            # The core commits test_consumed before launching either test. Only
            # searching/frozen establish that it is safe to refund this attempt.
            consumed = self.exp.state()["phase"] not in {"searching", "frozen"}
            completed_configs = ({canonical(result["config"])
                                  for result in self.exp.results("test")} if consumed else set())
            for run_id, (reservation, hypothesis_id) in reservations.items():
                current = self.store.get("run", run_id)
                executed = canonical(self.manifest["configs"][hypothesis_id]) in completed_configs
                if current and current["status"] == RunStatus.QUEUED.value:
                    self.store.runs.set_status(run_id, RunStatus.CANCELLED)
                elif current and current["status"] == RunStatus.RUNNING.value:
                    # A scorer failure does not undo a completed core execution.
                    # Keep that Run succeeded so recovery can score its saved
                    # predictions without running the held-out experiment again.
                    target = (RunStatus.SUCCEEDED if consumed and executed else
                              RunStatus.INFRA_FAILED if consumed else RunStatus.CANCELLED)
                    self.store.runs.set_status(run_id, target)
                if reservation["status"] == "reserved":
                    ledger.settle(reservation["reservation_id"], 1.0 if consumed else 0.0)

        try:
            phase = self.exp.state()["phase"]
            if phase == "confirming":
                raise ProtocolError("底层确认仍在执行或已中断；请先显式 recover，不能再次消费测试")
            if phase == "confirmation_failed":
                # Reconcile outstanding records left by an older controller or
                # an interrupted invocation, while refusing another test attempt.
                for run in self.store.list("run"):
                    for label, hypothesis_id in pairs:
                        prefix = f"RUN-confirm-{label}-{hypothesis_id}"
                        if run["run_id"] == prefix or run["run_id"].startswith(prefix + "-attempt-"):
                            reservation = reserve_confirmation(run["run_id"])
                            reservations[run["run_id"]] = (reservation, hypothesis_id)
                raise ProtocolError("底层确认已失败并消费测试访问，禁止重复执行")

            attempt = 1
            while True:
                reservations = {}
                run_ids = {}
                retry_preparation = False
                for label, hypothesis_id in pairs:
                    suffix = f"-attempt-{attempt}" if attempt > 1 else ""
                    run_id = f"RUN-confirm-{label}-{hypothesis_id}{suffix}"
                    reservation = reserve_confirmation(run_id)
                    reservations[run_id] = (reservation, hypothesis_id)
                    current = self.store.get("run", run_id)
                    if reservation["status"] == "settled" and reservation["spent"] == 0.0:
                        # A refunded item cannot be re-reserved. Use a fresh Run
                        # identity, retaining the cancelled attempt in history.
                        retry_preparation = True
                        continue
                    if current and current["status"] in {
                            RunStatus.CANCELLED.value, RunStatus.INFRA_FAILED.value,
                            RunStatus.IMPLEMENTATION_FAILED.value}:
                        if phase in {"searching", "frozen"}:
                            retry_preparation = True
                            continue
                        raise ProtocolError("确认 Run 已终态失败，不能复用其执行或预算")
                    run_ids[label] = run_id
                if not retry_preparation:
                    break
                # Inspect both identities before advancing: a crash during
                # cleanup may have refunded only the first reservation.
                release_unstarted()
                attempt += 1
            # Reserve the complete pair before creating any running records.
            for label, hypothesis_id in pairs:
                run_id = run_ids[label]
                if self.store.get("run", run_id) is None:
                    revision_id, revision_sha = confirmation_revisions[label]
                    self.store.runs.register(
                        run_id, self._current_design_id(hypothesis_id),
                        revision_id=revision_id,
                        revision_manifest_sha256=revision_sha)
                if self.store.get("run", run_id)["status"] == RunStatus.QUEUED.value:
                    self.store.runs.set_status(run_id, RunStatus.RUNNING)
            phase = self.exp.state()["phase"]
            if phase == "searching":
                if registered_selection is None:
                    self.exp.freeze()
                else:
                    self.exp.freeze(selected_config=self.manifest["configs"][selected["hypothesis_id"]])
                phase = "frozen"
            if phase == "frozen":
                check_cancelled()
                # begin → evaluate(baseline) + (evaluate(candidate) | Worker(candidate))
                # → finalize。candidate 经 Worker 路径的条件：其 dev observation
                # 来自生成代码 revision（见 selected_revision 捕获）。其余候选
                # （控制基线 / 未生成代码的候选）走 evaluate() 同步路径。
                # begin_confirmation 已提交 test_consumed，所以下面的 evaluate /
                # _evaluate_via_worker 看到 phase=confirming 才会接受 test split。
                core_state = self.exp.begin_confirmation(trusted_local, sandboxed)
                try:
                    baseline = self.exp.evaluate(
                        core_state["spec"]["baseline"], "test", trusted_local, sandboxed)
                    check_cancelled()
                    if selected_revision is not None:
                        candidate = self._evaluate_via_worker(
                            core_state["selected"],
                            self._current_design_id(selected["hypothesis_id"]),
                            selected_revision, "test", sandboxed=sandboxed)
                    else:
                        candidate = self.exp.evaluate(
                            core_state["selected"], "test", trusted_local, sandboxed)
                    check_cancelled()
                    self.exp.finalize_confirmation(baseline, candidate)
                except Exception:
                    # begin 之后、finalize 之前的失败（执行中断、超时、scoring 不一致）
                    # 必须把 phase 从 confirming 推进到 confirmation_failed，否则用户
                    # 只能 recover，但 recover 也只是把它转成 confirmation_failed。
                    # 与原 Experiment.confirm 同步路径的 except 行为对齐。finalize 内部
                    # 自己已经做这件事，这里只兜底执行阶段的失败。
                    self.exp.mark_confirmation_failed()
                    raise
            elif phase != "completed":
                raise ProtocolError(f"底层实验不能确认: phase={phase}")
            test_results = {canonical(r["config"]): r for r in self.exp.results("test")}
            observations = []
            for label, hypothesis_id in pairs:
                run_id = run_ids[label]
                reservation = reservations[run_id][0]
                existing = self._observation_for_design(self._current_design_id(hypothesis_id), "confirmation")
                if existing and existing["run_id"] == run_id:
                    observations.append(existing)
                    if reservation["status"] == "reserved":
                        ledger.settle(reservation["reservation_id"], 1.0)
                    continue
                result = test_results.get(canonical(self.manifest["configs"][hypothesis_id]))
                if result is None:
                    raise ProtocolError("确认结果缺少预注册基线或冻结候选")
                evaluated = self.evaluator.score_core_result(state, result)
                if abs(float(evaluated["mean"]) - float(result["mean"])) > 1e-12:
                    raise ProtocolError("确认结果与独立评估重算不一致")
                if self.store.get("run", run_id)["status"] == RunStatus.RUNNING.value:
                    self.store.runs.set_status(run_id, RunStatus.SUCCEEDED)
                observation_id = "OBS-confirm-" + digest(
                    {"run_id": run_id, "request": evaluated["request_sha256"]})[:18]
                if self.store.get("observation", observation_id) is None:
                    self.store.observations.add(Observation(
                        observation_id, run_id, self.manifest["scorer_id"],
                        evaluated["mean"], unit=self.manifest["metric"]["name"],
                        uncertainty=evaluated["std"], scope="confirmation",
                        artifact_id=evaluated["artifact_id"],
                        artifact_sha256=evaluated["artifact_sha256"], selector="mean",
                        evaluator_service_hash=evaluated["service_sha256"],
                        trust=evaluated["trust"]))
                observations.append(self.store.get("observation", observation_id))
                if reservation["status"] == "reserved":
                    ledger.settle(reservation["reservation_id"], 1.0)
            direction = self.manifest["metric"]["direction"]
            delta = (observations[0]["value"] - observations[1]["value"]
                     if direction == "min" else
                     observations[1]["value"] - observations[0]["value"])
            passed = delta >= self.manifest["min_meaningful_effect"]
            observation_refs = tuple(o["observation_id"] for o in observations)
            judgments = self._update_judgments(observations[0], observations[1])
            self._apply_confirmation_statuses(judgments)
            already_recorded = any(
                d["actor"] == "confirmation_controller" and d["action"] == STOP
                and tuple(d["observation_refs"]) == observation_refs
                for d in self.store.list("decision"))
            if not already_recorded:
                self._record(ActionProposal(
                    STOP, f"独立进程确认的方向统一效应为 {delta:.8g}；"
                          f"预注册阈值为 {self.manifest['min_meaningful_effect']:.8g}；"
                          f"描述性阈值={'达标' if passed else '未达标'}；科研判断="
                          + ','.join(j['new_judgment'] for j in judgments) + '；不证明机制。',
                    alternatives=("新的独立数据复现",), source="confirmation_controller"),
                    observation_refs=observation_refs)
            confirmation_decision = next(
                d for d in self.store.list_with_ids("decision")
                if d["actor"] == "confirmation_controller" and d["action"] == STOP
                and tuple(d["observation_refs"]) == observation_refs)
            from .scientific_authority import authorize_confirmation
            with authorize_confirmation(actor="confirmation_controller"):
                self.store.claims.confirm(
                    self.manifest["study_id"], confirmation_decision["entity_id"],
                    observations[0]["observation_id"], observations[1]["observation_id"])
            judged = any(j.get("scope") == "confirmation"
                         and j["hypothesis_id"] == selected["hypothesis_id"] for j in judgments)
            current = self.store.get("hypothesis", selected["hypothesis_id"])
            if (not passed and not judged
                    and current["status"] != HypothesisStatus.INCONCLUSIVE.value):
                self.store.set_hypothesis_status(
                    selected["hypothesis_id"], current["version"], HypothesisStatus.INCONCLUSIVE)
            self.store.set_study_status(self.manifest["study_id"], StudyStatus.CONCLUDED)
            return self.status()
        except Exception:
            finish_failed_confirmation()
            raise
        finally:
            ledger.close()

    def status(self):
        core_state = self._verify_inputs()
        context = build_context(self.store, self.manifest["study_id"], self.manifest)
        decisions = context["decisions"]
        external_frozen = (self._external_is_frozen()
                           if context["study"]["status"] == StudyStatus.ACTIVE.value else False)
        phase = research_lifecycle_phase(
            context["study"]["status"], core_state["phase"], decisions,
            external_frozen=external_frozen,
            external_submitted=(self._external_submission_record() is not None
                                if external_frozen else False))
        revisions = []
        if (self.run_dir / "revisions").exists():
            for path in (self.run_dir / "revisions").glob("REV-*/revision.json"):
                if read_json(path).get("identity", {}).get("kind") != "registered_implementation_dev":
                    revisions.append(path)
        execution_gates = []
        for receipt in self.worker.list_receipts():
            if "execution_gate" in receipt:
                gate = receipt["execution_gate"] or {}
                execution_gates.append({"job_id": receipt["job_id"],
                    "revision_id": receipt["revision_id"], "status": receipt["status"],
                    "passed": gate.get("passed", False), "reason": gate.get("reason"),
                    "coverage": gate.get("coverage"),
                    "uncovered_files": gate.get("uncovered_files", []),
                    "trust": "in_process_trace", "scientific_mechanism_verified": False})
        return {"schema_version": "1.0", "phase": phase,
                "study": context["study"], "candidates": context["candidates"],
                "observations": context["observations"],
                "claims": context["claims"],
                "decisions": decisions, "budget": context["budget"],
                "reflections": context["reflections"],
                'judgments': context['judgments'],
                "integrity": self.store.verify(),
                "capability_mode": self.manifest["capability_mode"],
                "evaluation_trust": "separate_process_same_account",
                "code_revisions": len(revisions),
                "execution_gates": execution_gates,
                "generated_code_execution": "sandbox_only",
                "sandbox_tier": sandbox.sandbox_tier()}

    def prepare_external_confirmation(self):
        """Freeze the selected revision and reserve the original family budget."""
        self._require_writable()
        from .confirmation_bundle import export_confirmation_bundle, verify_bundle
        self._verify_inputs()
        self._require_scoring_binding()
        enrollment = self.manifest.get("external_confirmation")
        if enrollment is None:
            raise ProtocolError("独立确认合同必须在研究初始化时登记")
        target = self._external_bundle_dir()
        if target.exists():
            submission, _ = verify_bundle(target, enrollment["pinned_public_key"])
        else:
            ledger = self.store.budget(self.manifest["study_id"])
            try:
                if ledger.balance(self.manifest["family_id"])["available"] < 2:
                    raise ProtocolError("独立确认预算不足，不能冻结提交")
            finally:
                ledger.close()
            submission = export_confirmation_bundle(
                self, enrollment["contract"], enrollment["pinned_public_key"], target)
        identity = submission["identity"]
        if (identity["study_id"] != self.manifest["study_id"]
                or identity["source_manifest_sha256"] != file_hash(self.manifest_path)
                or identity["contract_sha256"] != digest(enrollment["contract"])):
            raise ProtocolError("确认提交与本研究登记合同不一致")
        existing = self._external_submission_record()
        if existing is not None:
            if existing["submission_sha256"] != digest(submission):
                raise ProtocolError("不能替换已冻结确认提交")
            return {"bundle_dir": str(target), "submission": submission, "status": "frozen"}
        ledger = self.store.budget(self.manifest["study_id"])
        try:
            # 该预留跨研究终结存活，直到外部权威回执到达；标记 external 以免启动对账误回收。
            reservation = ledger.reserve(self.manifest["family_id"],
                                         "EXT-" + submission["submission_id"], 2.0,
                                         kind="external")
            record = {"submission_id": submission["submission_id"], "submission_sha256": digest(submission),
                      "reservation_id": reservation["reservation_id"]}
            with self.store.terminal_confirmation_writes():
                self.store.add_decision(Decision(
                    decision_id="DEC-freeze-" + submission["submission_id"],
                    study_id=self.manifest["study_id"],
                    state_version=self.store.get("study", self.manifest["study_id"])["state_version"],
                    action="freeze_external_confirmation", rationale=canonical(record),
                    observation_refs=tuple(identity.get("dev_evidence_refs",
                                                        [identity["dev_observation_id"]])),
                    budget_request=2.0,
                    actor="external_confirmation_controller"))
        finally:
            ledger.close()
        return {"bundle_dir": str(target), "submission": submission, "status": "frozen"}

    def accept_external_confirmation(self, signed_result):
        """Verify the pinned authority and finish only from its frozen receipt."""
        self._require_writable()
        from .confirmation_bundle import verify_bundle
        from .confirmation_contracts import validate_result
        self._verify_inputs()
        self._require_scoring_binding()
        record = self._external_submission_record()
        if record is None:
            raise ProtocolError("尚未冻结独立确认提交")
        enrollment = self.manifest["external_confirmation"]
        submission, contract = verify_bundle(self._external_bundle_dir(), enrollment["pinned_public_key"])
        result = validate_result(signed_result, enrollment["contract"], submission,
                                 enrollment["pinned_public_key"])
        receipt_path = self.run_dir / "external-confirmation" / "result.json"
        try:
            with receipt_path.open("x", encoding="utf-8") as stream:
                stream.write(canonical(signed_result))
        except FileExistsError:
            if read_json(receipt_path) != signed_result:
                raise ProtocolError("不能替换已接受的独立确认回执")
        ledger = self.store.budget(self.manifest["study_id"])
        try:
            ledger.settle(record["reservation_id"], 2.0)
        finally:
            ledger.close()
        posthoc = self.store.get("study", self.manifest["study_id"])["status"] != StudyStatus.ACTIVE.value
        identity = submission["identity"]
        roles = [("control", self.manifest["control_hypothesis_id"]),
                 ("candidate", identity["hypothesis_id"])]
        refs = []
        role_runs = {}
        with self.store.terminal_confirmation_writes():
            for role, hypothesis_id in roles:
                run_id = "RUN-ext-" + digest({"submission": submission["submission_id"], "role": role})[:24]
                design_id = (self._current_design_id(hypothesis_id) if role == "control" else identity["design_id"])
                run = self.store.get("run", run_id)
                if run is None:
                    self.store.runs.register(
                        run_id, design_id,
                        external_source={
                            "kind": "signed_confirmation_bundle",
                            "submission_id": submission["submission_id"],
                            "submission_sha256": digest(submission),
                            "role": role,
                            "files_sha256": digest(identity[role]["files"]),
                        })
                    run = self.store.get("run", run_id)
                if run["status"] == RunStatus.QUEUED.value:
                    self.store.runs.set_status(run_id, RunStatus.RUNNING)
                if self.store.get("run", run_id)["status"] == RunStatus.RUNNING.value:
                    self.store.runs.set_status(run_id, RunStatus.SUCCEEDED if result["status"] == "succeeded"
                                              else RunStatus.INFRA_FAILED)
                if result["status"] == "succeeded":
                    observation_id = "OBS-ext-" + digest({"run_id": run_id, "receipt": digest(signed_result)})[:24]
                    if self.store.get("observation", observation_id) is None:
                        self.store.observations.add(Observation(
                            observation_id, run_id, self.manifest["scorer_id"], result[role]["mean"],
                            unit=self.manifest["metric"]["name"], uncertainty=result[role]["std"],
                            scope="confirmation", artifact_id=str(receipt_path),
                            artifact_sha256=file_hash(receipt_path), selector=f"payload.{role}.mean",
                            evaluator_service_hash=result["service_code_sha256"], trust=result["trust"]))
                    refs.append(observation_id)
                    role_runs[role] = (run_id, hypothesis_id)
            if result["status"] == "succeeded" and result.get("confirmation_kind") == "scope_boundary":
                for index, registered in enumerate(contract["analysis_slices"]):
                    slice_id = registered["slice_id"]
                    for role, _ in roles:
                        run_id, hypothesis_id = role_runs[role]
                        item = result[role]["slices"][index]
                        if item["slice_id"] != slice_id:
                            raise ProtocolError("签名确认切片顺序与冻结合同不一致")
                        observation_id = "OBS-ext-slice-" + digest({
                            "run_id": run_id, "receipt": digest(signed_result),
                            "slice_id": slice_id})[:24]
                        if self.store.get("observation", observation_id) is None:
                            self.store.observations.add(Observation(
                                observation_id, run_id, self.manifest["scorer_id"], item["mean"],
                                unit=self.manifest["metric"]["name"], uncertainty=item["std"],
                                scope=f"confirmation:slice:{slice_id}", artifact_id=str(receipt_path),
                                artifact_sha256=file_hash(receipt_path),
                                selector=f"payload.{role}.slices.{index}.mean",
                                evaluator_service_hash=result["service_code_sha256"],
                                trust=result["trust"]))
                        refs.append(observation_id)
            boundary_passed = (result["status"] == "succeeded" and result["passed"]
                               and result.get("confirmation_kind") == "scope_boundary")
            final_action = CONCLUDE_SCOPE_BOUNDARY if boundary_passed else STOP
            decision_id = "DEC-result-" + submission["submission_id"]
            if self.store.get("decision", decision_id) is None:
                self.store.add_decision(Decision(
                    decision_id, self.manifest["study_id"],
                    self.store.get("study", self.manifest["study_id"])["state_version"],
                    observation_refs=tuple(refs), action=final_action,
                    rationale=canonical({"external_receipt_sha256": digest(signed_result),
                                         "status": result["status"], "passed": result["passed"],
                                         "effect": result["effect"],
                                         "confirmation_kind": result.get("confirmation_kind",
                                                                         "positive_effect"),
                                         "trust": result["trust"]}),
                    actor="external_confirmation_controller"))
            if result["status"] == "succeeded":
                from .scientific_authority import authorize_confirmation
                with authorize_confirmation(actor="external_confirmation_controller"):
                    self.store.claims.confirm_signed(
                        self.manifest["study_id"], decision_id, signed_result,
                        enrollment["contract"], submission,
                        enrollment["pinned_public_key"])
            if (result["status"] == "succeeded"
                    and (not result["passed"] or result.get("confirmation_kind") == "scope_boundary")):
                selected = self.store.get("hypothesis", identity["hypothesis_id"])
                if selected["status"] != HypothesisStatus.INCONCLUSIVE.value:
                    self.store.set_hypothesis_status(identity["hypothesis_id"], identity["hypothesis_version"],
                                                     HypothesisStatus.INCONCLUSIVE)
        if not posthoc:
            self.store.set_study_status(self.manifest["study_id"],
                                        StudyStatus.CONCLUDED if result["status"] == "succeeded"
                                        else StudyStatus.BLOCKED_EXTERNAL)
        return self.status()


def _design_id(hypothesis_id, version=1):
    return "D-" + hypothesis_id.removeprefix("H-") + (f"-v{version}" if version > 1 else "")


def _default_hypothesis(config, metric):
    return {"mechanism": f"预注册干预 {canonical(config)} 可能改变 {metric['name']}",
            "applicability": "当前固定训练与开发划分",
            "predictions": [f"相对基线按 {metric['direction']} 方向改善 {metric['name']}"],
            "falsification": ["方向统一效应未达到预注册最小有意义阈值"],
            "alternatives": ["差异由训练随机性或配置交互解释"]}


def _create_hypothesis_and_design(store, manifest, hypothesis_id, content,
                                  is_control=False):
    predictions = content.get("predictions", [])
    if manifest.get("prediction_contract") and not is_control:
        from .prediction import render_prediction, validate_prediction_text
        for text in predictions:
            validate_prediction_text(text, manifest["scorer_id"])
        predictions = [render_prediction(manifest["prediction_contract"])]
    hypothesis = Hypothesis(
        hypothesis_id, manifest["study_id"], 1, None,
        str(content["mechanism"]), str(content["applicability"]),
        tuple(predictions), tuple(content.get("falsification", [])),
        tuple(content.get("alternatives", [])))
    store.add_hypothesis(hypothesis)
    config = manifest["configs"][hypothesis_id]
    design = ExperimentDesign(
        _design_id(hypothesis_id), hypothesis_id,
        interventions=(canonical(config),), control=canonical(
            manifest["configs"][manifest["control_hypothesis_id"]]),
        baseline=canonical(manifest["configs"][manifest["control_hypothesis_id"]]),
        metric=manifest["metric"]["name"], scorer_id=manifest["scorer_id"],
        metric_direction=manifest["metric"]["direction"],
        analysis_unit=manifest.get("repeat_unit", "train_seed"),
        splits=("dev", "confirmation") if not is_control else ("dev", "confirmation"),
        seeds=tuple(manifest.get("repeat_values", manifest["seeds"])),
        min_meaningful_effect=manifest["min_meaningful_effect"],
        status=DesignStatus.DRAFT, prediction_contract=manifest.get("prediction_contract"))
    store.create_design(design)
    store.freeze_design(design.design_id)
