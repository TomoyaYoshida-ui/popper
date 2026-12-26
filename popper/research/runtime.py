"""Shared planning runtime over the existing authoritative controller/store.

The planner proposes actions and unverified interpretations. The controller owns
execution, the evaluator owns measurements and judgments, and the frozen project
owns selection. JSON reports are projections of durable receipts, never recovery
authority. No model reply is needed to enforce a deterministic experiment limit.
Retrieved literature enters context as bounded identifiers and excerpts.
It is not a reading agent and cannot authorize a review without those hits.
Completed (non-provisional) scoop hits enter the same way for novelty claims;
skipped or provisional scoop is not novelty completion.
Already-downloaded public fulltext enters as bounded ``FT-*`` excerpts only;
page or body claims must cite those ids. No open-web fetch happens here.
Study-scoped session memory (working / short-term notes) also enters context
for planning and reflection. Memory never replaces independent scores or
judgment three-states.
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import inspect
import math
from pathlib import Path
import threading

from .. import sandbox
from ..core import ProtocolError, digest, read_json
from .diagnostics import project_diagnostics_context
from .fulltext_context import (CLAIM_FIELDS as FULLTEXT_CLAIM_FIELDS,
                               FULLTEXT_KINDS, FulltextClaim,
                               claimed_fulltext_ids, citable_fulltext_ids,
                               fulltext_claim_from, fulltext_request_blocked,
                               load_fulltext_excerpts)
from .literature_context import (CLAIM_FIELDS, LITERATURE_KINDS, LiteratureClaim,
                                 claimed_literature_ids, literature_claim_from,
                                 literature_request_blocked, load_literature_hits)
from .memory_context import project_memory_context, record_action_memory
from .knowledge_index import project_study_evolution_context, query_knowledge_priors
from .multisource import summarize_multisource_for_context
from .resume_context import probe_last_action, project_resume_context
from .project_adapter import project_adapter_for
from .runtime_facade import OPEN_PLANNING_PROTOCOL
from .runtime_protocol import (EvolveHypothesis, ExecuteCandidate, ReviseHypothesis, StopPlanning,
                               _protocol_error, decision_instructions,
                               format_repair_feedback, parse_action, parse_assessment)
from .scoop_context import (SCOOP_CLAIM_FIELDS, SCOOP_KINDS, ScoopClaim,
                            claimed_scoop_ids, citable_novelty_ids,
                            load_scoop_hits, scoop_claim_from,
                            scoop_request_blocked)


class ResearchRuntime:
    def __init__(self, controller, *, session_id='default', profile='evidence_driven',
                 max_experiments=None, max_decisions=9,
                 synthesis_reserve_steps: int | None = None,
                 max_engineering_retries: int | None = None,
                 max_repair_attempts: int = 4,
                 allow_diagnostic_free_evolution: bool = False):
        self.controller = controller
        self.store = controller.store
        self.study_id = controller.manifest['study_id']
        self.adapter = project_adapter_for(controller)
        self.adapter.require_execution_support()
        self.session_id = session_id
        if not isinstance(session_id, str) or not session_id.strip():
            raise ProtocolError('Runtime session identity is required')
        if profile not in {'fixed_queue', 'generic_iteration', 'evidence_driven'}:
            raise ProtocolError('Unknown planning profile')
        if type(allow_diagnostic_free_evolution) is not bool:
            raise ProtocolError('allow_diagnostic_free_evolution must be a bool')
        if type(max_repair_attempts) is not int or max_repair_attempts < 1:
            raise ProtocolError('max_repair_attempts must be a positive integer')
        self.allow_diagnostic_free_evolution = allow_diagnostic_free_evolution
        self.max_repair_attempts = max_repair_attempts
        self.profile = profile
        cap = self.adapter.spec['budget']
        self.max_experiments = cap if max_experiments is None else max_experiments
        if (type(self.max_experiments) is not int or not 0 <= self.max_experiments <= cap
                or type(max_decisions) is not int or max_decisions < 1):
            raise ProtocolError('Runtime limits must fit the frozen project budget')
        self.max_decisions = max_decisions
        is_open = controller.uses_open_planning() if hasattr(controller, 'uses_open_planning') else False
        if synthesis_reserve_steps is None:
            self.synthesis_reserve_steps = 1 if is_open else 0
        else:
            if type(synthesis_reserve_steps) is not int:
                raise ProtocolError('synthesis_reserve_steps must be an integer')
            self.synthesis_reserve_steps = max(0, synthesis_reserve_steps)
        if max_engineering_retries is None:
            self.max_engineering_retries = 4 if is_open else 0
        else:
            if type(max_engineering_retries) is not int or max_engineering_retries < 0:
                raise ProtocolError('max_engineering_retries must be a non-negative integer')
            self.max_engineering_retries = max_engineering_retries
        manifest_path = getattr(controller, 'manifest_path', None)
        if manifest_path is not None and Path(manifest_path).is_file():
            manifest_sha = digest(read_json(manifest_path))
        else:
            manifest_sha = digest(controller.manifest)
        binding = {
            'schema': OPEN_PLANNING_PROTOCOL if is_open else 'research-runtime/v1',
            'profile': profile,
            'manifest_sha256': manifest_sha,
            'project_declaration_sha256': digest({'spec': self.adapter.spec, 'protocol': self.adapter.protocol}),
            'max_experiments': self.max_experiments,
            'max_decisions': max_decisions,
        }
        if is_open or self.synthesis_reserve_steps > 0:
            binding['synthesis_reserve_steps'] = self.synthesis_reserve_steps
        if is_open or self.max_engineering_retries > 0:
            binding['max_engineering_retries'] = self.max_engineering_retries
        if self.allow_diagnostic_free_evolution:
            binding['allow_diagnostic_free_evolution'] = True
        old = self._record('session', 'binding')
        if old and old['body'] != binding:
            raise ProtocolError('Runtime session binding changed; cannot resume')
        if not old:
            self._write('session', 'binding', binding)

    @classmethod
    def preview_context(cls, controller, *, profile='evidence_driven',
                        trusted_local=False, sandboxed=True,
                        allow_diagnostic_free_evolution: bool = False):
        """Read the same context without opening a session or writing receipts."""
        if profile not in {'fixed_queue', 'generic_iteration', 'evidence_driven'}:
            raise ProtocolError('Unknown planning profile')
        if type(allow_diagnostic_free_evolution) is not bool:
            raise ProtocolError('allow_diagnostic_free_evolution must be a bool')
        runtime = object.__new__(cls)
        runtime.controller, runtime.store = controller, controller.store
        runtime.study_id, runtime.profile = controller.manifest['study_id'], profile
        runtime.allow_diagnostic_free_evolution = allow_diagnostic_free_evolution
        runtime.adapter = project_adapter_for(controller)
        runtime.adapter.preflight()
        runtime.max_experiments = runtime.adapter.spec['budget']
        is_open = controller.uses_open_planning() if hasattr(controller, 'uses_open_planning') else False
        runtime.synthesis_reserve_steps = 1 if is_open else 0
        runtime.max_engineering_retries = 4 if is_open else 0
        runtime.max_repair_attempts = 4
        return runtime._build_context(trusted_local=trusted_local, sandboxed=sandboxed)

    def _build_context(self, *, trusted_local=False, sandboxed=True):
        try:
            sig = inspect.signature(self.context)
        except (TypeError, ValueError):
            return self.context()
        params = sig.parameters
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return self.context(trusted_local=trusted_local, sandboxed=sandboxed)
        kwargs = {}
        if 'trusted_local' in params:
            kwargs['trusted_local'] = trusted_local
        if 'sandboxed' in params:
            kwargs['sandboxed'] = sandboxed
        return self.context(**kwargs)

    def _id(self, kind, key):
        return 'RT-' + digest({'study_id': self.study_id, 'session': self.session_id,
                              'kind': kind, 'key': key})[:32]

    def _record(self, kind, key):
        return self.store.get('runtime_record', self._id(kind, key))

    def records(self, kind=None):
        return [r for r in self.store.list('runtime_record')
                if r['study_id'] == self.study_id and r['session_id'] == self.session_id
                and (kind is None or r['record_kind'] == kind)]

    def _write(self, kind, key, body):
        rid = self._id(kind, key)
        return self.store.execute_command(
            self.study_id, 'record_runtime',
            {'session_id': self.session_id, 'record_id': rid, 'record_kind': kind, 'body': body},
            idempotency_key='runtime-' + rid[3:],
            expected_version=self.store.get('study', self.study_id)['state_version'],
            actor='research_runtime', trace_id='trc_' + rid[3:])

    def executions(self):
        # All current-version independently evaluated candidates belong to the
        # study, including a worker result committed just before a planner crash.
        scope = self.adapter.primary_scope_id()
        result = []
        for observation in self.store.list('observation'):
            if observation.get('study_id') not in {None, self.study_id}:
                continue
            hid = observation['hypothesis_id']
            if hid not in self.controller.manifest['candidate_hypothesis_ids'] or observation['scope'] != scope:
                continue
            hypothesis = self.store.get('hypothesis', hid)
            run = self.store.get('run', observation['run_id'])
            if hypothesis['version'] == observation['hypothesis_version'] and run['status'] == 'succeeded':
                result.append({'hypothesis_id': hid, 'observation_id': observation['observation_id']})
        return result

    def _dev_run_partition(self):
        """Partition non-control dev designs into scientific runs vs pure engineering failures."""
        control_id = self.controller.manifest.get('control_hypothesis_id')
        designs = {
            d['design_id']: d
            for d in (self.store.list('design') or [])
            if d.get('study_id') in {None, self.study_id} and isinstance(d.get('design_id'), str)
        }
        control_design_ids = {
            did for did, d in designs.items()
            if d.get('hypothesis_id') == control_id
        }
        if control_id:
            control_design_ids.add('D-' + control_id.removeprefix('H-'))
        observed_designs = set()
        observed_runs = set()
        for obs in (self.store.list('observation') or []):
            if obs.get('study_id') not in {None, self.study_id}:
                continue
            if isinstance(obs.get('design_id'), str):
                observed_designs.add(obs['design_id'])
            if isinstance(obs.get('run_id'), str):
                observed_runs.add(obs['run_id'])
        always_scientific_statuses = {
            'queued', 'running', 'succeeded', 'infrastructure_failed', 'cancelled',
        }
        scientific_designs = set()
        pure_eng_failure_designs = []
        pure_eng_seen = set()
        for run in (self.store.list('run') or []):
            if run.get('study_id') not in {None, self.study_id}:
                continue
            run_id = run.get('run_id', '')
            if run_id.startswith('RUN-confirm-') or run_id.startswith('RUN-ext-'):
                continue
            status = run.get('status')
            if status not in always_scientific_statuses and status != 'implementation_failed':
                continue
            did = run.get('design_id')
            if not did or did in control_design_ids:
                continue
            design = designs.get(did)
            if design and design.get('hypothesis_id') == control_id:
                continue
            if status == 'implementation_failed' and did not in observed_designs and run_id not in observed_runs:
                if did not in pure_eng_seen:
                    pure_eng_seen.add(did)
                    pure_eng_failure_designs.append(did)
            else:
                scientific_designs.add(did)
        pure_eng_only = [did for did in pure_eng_failure_designs if did not in scientific_designs]
        return scientific_designs, pure_eng_only

    def _engineering_retries_used(self):
        _, pure_eng_only = self._dev_run_partition()
        return len(pure_eng_only)

    def _remaining_engineering_retries(self):
        limit = getattr(self, 'max_engineering_retries', 0)
        return max(0, limit - self._engineering_retries_used())

    def _dev_runs_consumed(self):
        scientific_designs, pure_eng_only = self._dev_run_partition()
        limit = getattr(self, 'max_engineering_retries', 0)
        consumed = set(scientific_designs)
        if len(pure_eng_only) > limit:
            consumed.update(pure_eng_only[limit:])
        return consumed

    def _is_open_planning(self):
        return (
            hasattr(self, 'controller')
            and hasattr(self.controller, 'uses_open_planning')
            and self.controller.uses_open_planning()
        )

    def _remaining_experiments(self, executions=None):
        if self._is_open_planning():
            return max(0, self.max_experiments - len(self._dev_runs_consumed()))
        execs = executions if executions is not None else self.executions()
        seen = {e['hypothesis_id'] for e in execs}
        return max(0, self.max_experiments - len(seen))

    def _dev_split_active(self):
        getter = getattr(self.adapter, 'dev_split_policy', None)
        if callable(getter):
            return getter() is not None
        return False

    def _fold_diag_metrics(self, folds_resp, scope, *, use_group_mean):
        dev_diag = folds_resp['dev_diag']
        field_name = 'group_mean' if use_group_mean else 'mean'
        if scope == 'dev':
            summary = dev_diag
        elif scope.startswith('dev:slice:'):
            sid = scope.removeprefix('dev:slice:')
            summary = next(
                (s for s in dev_diag.get('slices', []) if s.get('slice_id') == sid),
                None,
            )
            if summary is None:
                raise ProtocolError(f"dev_diag missing slice {sid!r}")
        else:
            raise ProtocolError(f"Unsupported scope for dev_diag projection: {scope!r}")
        if field_name not in summary:
            raise ProtocolError(f"dev_diag missing {field_name}")
        val = summary[field_name]
        if type(val) not in (int, float) or not math.isfinite(val):
            raise ProtocolError("dev_diag value must be finite")
        n_val = summary.get('n')
        if type(n_val) is not int or n_val < 1:
            raise ProtocolError("dev_diag n must be a positive integer")
        return float(val), int(n_val)

    def _diag_relative_improvement(self, cand_val, base_val):
        if base_val is None or abs(base_val) <= 1e-12:
            return None
        direction = self.adapter.spec['metric']['direction']
        if direction == 'min':
            return float((base_val - cand_val) / base_val)
        return float((cand_val - base_val) / abs(base_val))

    def context(self, *, trusted_local=False, sandboxed=True):
        project = self.adapter.describe()
        executions_list = self.executions()
        seen = {e['hypothesis_id'] for e in executions_list}
        is_open = self._is_open_planning()
        failed_designs = set()
        if is_open:
            failed_designs = {
                r.get('design_id')
                for r in (self.store.list('run') or [])
                if r.get('study_id') in {None, self.study_id}
                and r.get('status') in {'implementation_failed', 'infrastructure_failed', 'cancelled'}
            }
        candidates = []
        for item in self.adapter.candidate_space():
            h = self.store.get('hypothesis', item['hypothesis_id'])
            design_id = 'D-' + item['hypothesis_id'].removeprefix('H-') + (
                f"-v{h['version']}" if h['version'] > 1 else ''
            )
            candidates.append({**item, 'executed': item['hypothesis_id'] in seen,
                               'failed_execution': design_id in failed_designs,
                               'mechanism': h['mechanism'], 'applicability': h['applicability'],
                               'predictions': h['predictions']})
        split_info = (
            self.adapter._validate_dev_split()
            if hasattr(self.adapter, '_validate_dev_split')
            else (None, None)
        )
        dev_split_active = split_info[0] is not None
        grouped_schemas = {'paired-unit-ci/v1', 'paired-unit-ci/v2', 'open-unit-ci/v1', 'figs-grouped-ci/v1'}
        use_group_mean = (
            self.adapter.comparison_schema() in grouped_schemas
            if hasattr(self.adapter, 'comparison_schema')
            else False
        )
        raw, structured = [], []
        for judgment in self.store.list('judgment'):
            hid = judgment['hypothesis_id']
            if hid not in self.controller.manifest['candidate_hypothesis_ids'] or not judgment['scope'].startswith('dev'):
                continue
            if judgment['hypothesis_version'] != self.store.get('hypothesis', hid)['version']:
                continue
            evidence = judgment['evidence'] or {}
            if dev_split_active:
                obs_refs = list(judgment.get('observation_refs') or [])
                if not obs_refs:
                    raise ProtocolError('Judgment is missing observation_refs for dev_diag projection')
                control_id = self.controller.manifest.get('control_hypothesis_id')
                obs_list = [self.store.get('observation', ref) for ref in obs_refs]
                if any(obs is None for obs in obs_list):
                    raise ProtocolError('Judgment references missing observation for dev_diag projection')
                cand_obs = next(
                    (obs for obs in obs_list if obs.get('hypothesis_id') != control_id),
                    obs_list[-1],
                )
                base_obs = obs_list[0] if len(obs_list) >= 2 and obs_list[0] is not cand_obs else None
                cand_folds = self.adapter.load_verified_dev_folds(cand_obs, split_info=split_info)
                cand_val, diag_n = self._fold_diag_metrics(
                    cand_folds, judgment['scope'], use_group_mean=use_group_mean
                )
                base_val = None
                if base_obs is not None:
                    base_folds = self.adapter.load_verified_dev_folds(base_obs, split_info=split_info)
                    base_val, _ = self._fold_diag_metrics(
                        base_folds, judgment['scope'], use_group_mean=use_group_mean
                    )
                raw.append({
                    'hypothesis_id': hid,
                    'version': judgment['hypothesis_version'],
                    'evidence_refs': judgment['observation_refs'],
                    'scope': judgment['scope'],
                    'metric': evidence.get('metric'),
                    'unit': evidence.get('unit'),
                    'aggregation': evidence.get('aggregation'),
                    'fold': 'dev_diag',
                    'candidate_diag_value': cand_val,
                    'baseline_diag_value': base_val,
                    'diag_n': diag_n,
                    'diag_relative_improvement': self._diag_relative_improvement(cand_val, base_val),
                })
                structured.append({
                    'hypothesis_id': hid,
                    'hypothesis_version': judgment.get('hypothesis_version'),
                    'scope': judgment.get('scope'),
                    'observation_refs': judgment.get('observation_refs'),
                    'fold': 'dev_diag',
                    'judgment_withheld': 'dev_select_isolation',
                })
            else:
                raw.append({'hypothesis_id': hid, 'version': judgment['hypothesis_version'],
                            'evidence_refs': judgment['observation_refs'], 'scope': judgment['scope'],
                            **{k: evidence.get(k) for k in (
                                'metric', 'unit', 'aggregation', 'mean_effect', 'ci95', 'quality', 'n_units',
                                'baseline_mae', 'candidate_mae', 'baseline_mse', 'candidate_mse')}})
                structured.append({k: judgment.get(k) for k in (
                    'hypothesis_id', 'hypothesis_version', 'old_judgment', 'new_judgment',
                    'scope', 'reason', 'next_action', 'observation_refs')})
        if not self.adapter.protocol:
            control_id = self.controller.manifest.get('control_hypothesis_id')
            for e in self.executions():
                o = self.store.get('observation', e['observation_id'])
                if dev_split_active:
                    cand_folds = self.adapter.load_verified_dev_folds(o, split_info=split_info)
                    cand_val, diag_n = self._fold_diag_metrics(
                        cand_folds, o['scope'], use_group_mean=use_group_mean
                    )
                    base_obs = None
                    if control_id:
                        base_obs = next(
                            (
                                obs for obs in self.store.list('observation')
                                if obs.get('hypothesis_id') == control_id and obs.get('scope') == o['scope']
                            ),
                            None,
                        )
                    base_val = None
                    if base_obs is not None:
                        base_run = self.store.get('run', base_obs['run_id'])
                        if base_run is None or base_run.get('status') == 'succeeded':
                            base_folds = self.adapter.load_verified_dev_folds(
                                base_obs, split_info=split_info
                            )
                            base_val, _ = self._fold_diag_metrics(
                                base_folds, o['scope'], use_group_mean=use_group_mean
                            )
                    raw.append({
                        'hypothesis_id': o['hypothesis_id'],
                        'version': o['hypothesis_version'],
                        'scope': o['scope'],
                        'evidence_refs': [o['observation_id']],
                        'metric': o['unit'],
                        'unit': o['unit'],
                        'aggregation': None,
                        'fold': 'dev_diag',
                        'candidate_diag_value': cand_val,
                        'baseline_diag_value': base_val,
                        'diag_n': diag_n,
                        'diag_relative_improvement': self._diag_relative_improvement(cand_val, base_val),
                    })
                else:
                    raw.append({'hypothesis_id': o['hypothesis_id'], 'version': o['hypothesis_version'],
                                'scope': o['scope'], 'evidence_refs': [o['observation_id']],
                                'metric': o['unit'], 'value': o['value'], 'quality': 'descriptive_only'})
        roots = (self.controller.run_dir, self.controller.project)
        remaining = self._remaining_experiments(executions_list)
        # preview_context() builds a partial runtime without a session binding.
        last_step, last_kind = (None, None)
        if getattr(self, 'session_id', None) is not None and hasattr(self, 'max_decisions'):
            last_step, last_kind = probe_last_action(
                self, max_probe=self.max_decisions)
        study = self.store.get('study', self.study_id)
        integrity = self.store.verify() if hasattr(self.store, 'verify') else {}
        eligible_ids = [
            c['hypothesis_id'] for c in candidates
            if not c['executed'] and not c.get('failed_execution')
        ]
        available_obs_refs = sorted({ref for item in raw for ref in item['evidence_refs']})
        suppress_diag = bool(getattr(self, 'allow_diagnostic_free_evolution', False))
        if suppress_diag:
            diagnostics_ctx = {
                'schema': 'research-diagnostics-context/v1',
                'trust': 'unverified_diagnostic_attribution',
                'cannot_substitute_for_observation_or_claim': True,
                'entries': [],
                'truncated': False,
                'suppressed_by_ablation': True,
            }
            diag_entries = []
            available_diag_refs = []
        else:
            diagnostics_ctx = project_diagnostics_context(getattr(self.controller, 'run_dir', None))
            diag_entries = diagnostics_ctx.get('entries') or []
            available_diag_refs = [
                e['diag_id'] for e in diag_entries
                if isinstance(e, dict) and isinstance(e.get('diag_id'), str)
            ]
        if is_open:
            diag_hids = {
                e.get('hypothesis_id') for e in diag_entries
                if isinstance(e, dict) and isinstance(e.get('hypothesis_id'), str)
            }
            eligible_parent_ids = [
                c['hypothesis_id'] for c in candidates
                if c['executed'] or c['hypothesis_id'] in diag_hids
            ]
            synth_policy = self.adapter.synthesis_policy_summary()
            input_hashes = (self.controller.manifest.get('input_identity') or {}).get('input_hashes', {})
            code_file_hashes = {
                rel: input_hashes[rel]
                for rel in synth_policy['allowed_code_files']
                if rel in input_hashes
            }
            evolved_parent_code_files, evolved_parent_file_hashes = (
                self._evolved_parent_code_context(
                    eligible_parent_ids,
                    synth_policy.get('allowed_code_files') or [],
                )
            )
            action_surface = {
                'execute_candidate': {
                    'allowed': remaining > 0 and bool(eligible_ids),
                    'eligible_candidate_ids': eligible_ids,
                    'required_fields': ['kind', 'candidate_id', 'rationale', 'evidence_refs'],
                    'forbidden_fields': ['hypothesis_id', 'revision'],
                },
                'evolve_hypothesis': {
                    'allowed': bool(
                        remaining > 0
                        and available_obs_refs
                        and eligible_parent_ids
                        and not trusted_local
                        and sandboxed
                    ),
                    'blocked_reason': (
                        'trusted_local_disallowed' if (trusted_local or not sandboxed)
                        else 'experiment_limit' if remaining == 0
                        else 'missing_dev_evidence' if not (available_obs_refs and eligible_parent_ids)
                        else None
                    ),
                    'eligible_parent_hypothesis_ids': eligible_parent_ids,
                    'available_evidence_refs': available_obs_refs,
                    'available_diagnostic_refs': available_diag_refs,
                    'allowed_code_files': synth_policy['allowed_code_files'],
                    'file_hashes': code_file_hashes,
                    **({'evolved_parent_file_hashes': evolved_parent_file_hashes}
                       if evolved_parent_file_hashes else {}),
                    'code_edit_format': {
                        'preferred': 'search_replace',
                        'search_replace_fields': {
                            'path': 'Relative file path from allowed_code_files (each path may appear AT MOST ONCE in code_edits; combine multiple hunks for the same file into one edits list)',
                            'edits': [
                                {
                                    'old_text': 'Exact unique snippet from the parent file to replace',
                                    'new_text': 'Replacement snippet',
                                }
                            ],
                            'original_sha256': 'Optional sha256 matching the selected parent (use evolved_parent_code_files[parent_hypothesis_id] when evolving from H-evo-*, or omit)',
                        },
                        'legacy_whole_file_field': (
                            'replacement (optional whole-file fallback; never combine edits and replacement)'
                        ),
                        'execution_tip': (
                            'Every edited statement must execute during dev evaluation; if you add a new '
                            'mode/branch, pass matching config_overrides or edit the active branch directly.'
                        ),
                    },
                    'required_fields': [
                        'kind', 'parent_hypothesis_id', 'mechanism', 'applicability',
                        'predictions', 'code_edits', 'rationale', 'evidence_refs',
                    ],
                    'optional_fields': ['config_overrides', 'diagnostic_refs'],
                    'forbidden_fields': ['candidate_id', 'hypothesis_id', '_revision_id'],
                },
                'revise_hypothesis': {
                    'allowed': False,
                    'blocked_reason': 'disabled_in_open_planning_use_evolve_hypothesis',
                    'eligible_hypothesis_ids': [],
                    'requires_nonempty_evidence_refs': True,
                    'available_evidence_refs': available_obs_refs,
                    'required_fields': [
                        'kind', 'hypothesis_id', 'mechanism', 'applicability',
                        'predictions', 'rationale', 'evidence_refs',
                    ],
                    'forbidden_fields': ['candidate_id'],
                },
                'stop_planning': {
                    'allowed': True,
                    'required_fields': ['kind', 'rationale', 'evidence_refs'],
                    'forbidden_fields': ['candidate_id', 'hypothesis_id', 'revision'],
                },
            }
        else:
            action_surface = {
                'execute_candidate': {
                    'allowed': remaining > 0 and bool(eligible_ids),
                    'eligible_candidate_ids': eligible_ids,
                    'required_fields': ['kind', 'candidate_id', 'rationale', 'evidence_refs'],
                    'forbidden_fields': ['hypothesis_id', 'revision'],
                },
                'revise_hypothesis': {
                    'allowed': bool(eligible_ids) and bool(available_obs_refs),
                    'eligible_hypothesis_ids': eligible_ids,
                    'requires_nonempty_evidence_refs': True,
                    'available_evidence_refs': available_obs_refs,
                    'required_fields': [
                        'kind', 'hypothesis_id', 'mechanism', 'applicability',
                        'predictions', 'rationale', 'evidence_refs',
                    ],
                    'forbidden_fields': ['candidate_id'],
                    'semantics': (
                        'Appends a new hypothesis version for an unexecuted registered candidate '
                        'based on prior dev OBS-* evidence.'
                    ),
                },
                'stop_planning': {
                    'allowed': True,
                    'required_fields': ['kind', 'rationale', 'evidence_refs'],
                    'forbidden_fields': ['candidate_id', 'hypothesis_id', 'revision'],
                },
            }
        explicit_index = getattr(self.controller, 'knowledge_index_path', None)
        if suppress_diag:
            evolution_lineage = {
                'schema': 'research-evolution-context/v1',
                'trust': 'store_derived_dev_lineage',
                'cannot_substitute_for_observation_or_claim': True,
                'refuted_patterns': [],
                'lineage_edges': [],
                'avoid_repeating_signatures': [],
                'truncated': False,
                'suppressed_by_ablation': True,
            }
            retrieval_priors = {
                'schema': 'research-retrieval-priors/v1',
                'trust': 'unverified_prior_memory',
                'cannot_substitute_for_observation_or_claim': True,
                'index_present': False,
                'excluded_overlapping_studies': [],
                'priors': [],
                'truncated': False,
                'suppressed_by_ablation': True,
            }
        else:
            evolution_lineage = project_study_evolution_context(
                self.store,
                getattr(self.controller, 'run_dir', None),
                self.study_id,
                dev_split_active=dev_split_active,
            )
            retrieval_priors = query_knowledge_priors(
                self.study_id,
                run_dir=getattr(self.controller, 'run_dir', None),
                manifest=getattr(self.controller, 'manifest', None),
                store=self.store,
                index_path=explicit_index,
                objective=project.get('objective'),
                family_id=(getattr(self.controller, 'manifest', None) or {}).get('family_id'),
            )
        result = {'project': project, 'objective': project['objective'],
                  'primary_scope_id': project['primary_scope_id'], 'scopes': project['scopes'],
                  'scope_mapping': project['scope_mapping'],
                  'action_surface': action_surface,
                  'candidates': candidates, 'raw_evidence': raw,
                  'multisource': summarize_multisource_for_context(self.controller.project),
                  'literature': load_literature_hits(*roots),
                  'scoop': load_scoop_hits(*roots),
                  'fulltext': load_fulltext_excerpts(*roots),
                  'diagnostics': diagnostics_ctx,
                  'evolution_lineage': evolution_lineage,
                  'retrieval_priors': retrieval_priors,
                  'memory': project_memory_context(self.controller.run_dir),
                  'resume': project_resume_context(
                      self.controller.run_dir,
                      phase=study.get('status'),
                      integrity_ok=bool(isinstance(integrity, dict) and integrity.get('ok')),
                      last_runtime_step=last_step,
                      last_action_kind=last_kind,
                      remaining_experiments=remaining),
                  'remaining_experiments': remaining}
        if is_open:
            eng_used = self._engineering_retries_used()
            eng_limit = getattr(self, 'max_engineering_retries', 0)
            result['planning_protocol'] = OPEN_PLANNING_PROTOCOL
            result['sandbox_tier'] = sandbox.sandbox_tier()
            result['synthesis_policy'] = synth_policy
            result['multiplicity'] = self.adapter.multiplicity_summary()
            result['engineering_retries'] = {
                'used': eng_used,
                'limit': eng_limit,
                'remaining': max(0, eng_limit - eng_used),
            }
            result['editable_code_files'] = self._editable_code_context(
                synth_policy.get('allowed_code_files') or [],
                code_file_hashes,
            )
            if evolved_parent_code_files:
                result['evolved_parent_code_files'] = evolved_parent_code_files
        if self.profile == 'evidence_driven':
            result['structured_judgments'] = structured
        return result

    def _editable_code_context(self, allowed_files, code_file_hashes):
        """Project bounded read-only source of allowed_code_files for v3 open evolution."""
        max_file_bytes = 65536
        max_total_bytes = 131072
        project_root = Path(self.controller.project).resolve()
        entries = []
        total_bytes = 0
        for rel in allowed_files:
            if not isinstance(rel, str) or not rel or rel.startswith('/') or '..' in Path(rel).parts:
                continue
            target = project_root / rel
            try:
                if target.is_symlink() or not target.is_file():
                    continue
                resolved = target.resolve()
                if not resolved.is_relative_to(project_root):
                    continue
                raw_bytes = resolved.read_bytes()
            except OSError:
                continue
            budget = min(max_file_bytes, max_total_bytes - total_bytes)
            if budget <= 0:
                break
            truncated = len(raw_bytes) > budget
            text = raw_bytes[:budget].decode('utf-8', errors='replace')
            total_bytes += min(len(raw_bytes), budget)
            entries.append({
                'path': rel,
                'sha256': code_file_hashes.get(rel),
                'content': text,
                'truncated': truncated,
            })
        return entries

    def _evolved_parent_code_context(self, eligible_parent_ids, allowed_files):
        """Project bounded current source/hashes for evolved (H-evo-*) parent hypotheses."""
        latest_rev_fn = getattr(self.controller, '_latest_open_revision_for_hypothesis', None)
        revisions = getattr(self.controller, 'revisions', None)
        if not callable(latest_rev_fn) or revisions is None:
            return {}, {}
        max_file_bytes = 65536
        max_total_bytes = 131072
        code_by_parent = {}
        hashes_by_parent = {}
        for hid in eligible_parent_ids:
            try:
                rev_id = latest_rev_fn(hid)
            except Exception:
                continue
            if not rev_id:
                continue
            try:
                code_root = (revisions.path(rev_id) / 'code').resolve()
            except Exception:
                continue
            if not code_root.is_dir():
                continue
            entries = []
            parent_hashes = {}
            total_bytes = 0
            for rel in allowed_files:
                if not isinstance(rel, str) or not rel or rel.startswith('/') or '..' in Path(rel).parts:
                    continue
                target = code_root / rel
                try:
                    if target.is_symlink() or not target.is_file():
                        continue
                    resolved = target.resolve()
                    if not resolved.is_relative_to(code_root):
                        continue
                    raw_bytes = resolved.read_bytes()
                except OSError:
                    continue
                file_sha = hashlib.sha256(raw_bytes).hexdigest()
                parent_hashes[rel] = file_sha
                budget = min(max_file_bytes, max_total_bytes - total_bytes)
                if budget <= 0:
                    continue
                truncated = len(raw_bytes) > budget
                text = raw_bytes[:budget].decode('utf-8', errors='replace')
                total_bytes += min(len(raw_bytes), budget)
                entries.append({
                    'path': rel,
                    'sha256': file_sha,
                    'content': text,
                    'truncated': truncated,
                })
            if entries:
                code_by_parent[hid] = entries
                hashes_by_parent[hid] = parent_hashes
        return code_by_parent, hashes_by_parent

    def _reject(self, message, path, rule):
        error = ProtocolError(message)
        error.details = [{'path': path, 'rule': rule}]
        raise error

    def _validate_refs(self, refs, context):
        known = {ref for item in context['raw_evidence'] for ref in item['evidence_refs']}
        if not set(refs) <= known:
            self._reject('Proposal references unknown or withheld evidence',
                         'action.evidence_refs', 'unknown_evidence')

    def _parse_proposal_action(self, raw, context):
        """Accept a computational action, or a literature/scoop/fulltext claim that cites stored hits."""
        is_open = isinstance(context, dict) and (
            context.get('planning_protocol') == OPEN_PLANNING_PROTOCOL
            or (
                isinstance(context.get('action_surface'), dict)
                and 'evolve_hypothesis' in context['action_surface']
            )
        )
        fulltext_claimed = claimed_fulltext_ids(raw)
        if fulltext_claimed is not None:
            known = citable_fulltext_ids(context)
            if not known:
                self._reject('没有已下载全文摘录，不能引用论文正文或页码',
                             'fulltext', 'no_fulltext_hits')
            if not fulltext_claimed:
                self._reject('声称依据全文时必须引用已下载全文摘录的 id',
                             'action.fulltext_ids', 'fulltext_id_required')
            if not set(fulltext_claimed) <= known:
                self._reject('规划动作引用了本次上下文中不存在的全文摘录 id',
                             'action.fulltext_ids', 'unknown_fulltext')
            if isinstance(raw, dict) and isinstance(raw.get('kind'), str) and raw.get('kind') in FULLTEXT_KINDS:
                return fulltext_claim_from(raw, fulltext_claimed)
            raw = {key: value for key, value in raw.items()
                   if key not in FULLTEXT_CLAIM_FIELDS}
            # Fall through so literature/scoop/compute fields on the same action still parse.
        scoop_claimed = claimed_scoop_ids(raw)
        if scoop_claimed is not None:
            known = citable_novelty_ids(context)
            if not known:
                self._reject('没有合格查新命中，不能生成查新完成或无撞车结论',
                             'scoop', 'no_scoop_hits')
            if not scoop_claimed:
                self._reject('声称依据查新时必须引用已落盘 scoop/文献命中的 id',
                             'action.scoop_ids', 'scoop_id_required')
            if not set(scoop_claimed) <= known:
                self._reject('规划动作引用了本次上下文中不存在的查新/文献 id',
                             'action.scoop_ids', 'unknown_scoop')
            if isinstance(raw, dict) and isinstance(raw.get('kind'), str) and raw.get('kind') in SCOOP_KINDS:
                return scoop_claim_from(raw, scoop_claimed)
            raw = {key: value for key, value in raw.items()
                   if key not in SCOOP_CLAIM_FIELDS and key not in CLAIM_FIELDS}
            return parse_action(raw, allow_evolve=is_open)
        claimed = claimed_literature_ids(raw)
        if claimed is not None:
            known = {item.get('id') for item in context.get('literature') or []
                     if isinstance(item, dict)}
            if not context.get('literature'):
                self._reject('没有检索命中，不能生成文献综述',
                             'literature', 'no_literature_hits')
            if not claimed:
                self._reject('声称依据文献时必须引用已检索文献的 id',
                             'action.literature_ids', 'literature_id_required')
            if not set(claimed) <= known:
                self._reject('规划动作引用了本次检索上下文中不存在的文献 id',
                             'action.literature_ids', 'unknown_literature')
        if isinstance(raw, dict) and isinstance(raw.get('kind'), str) and raw.get('kind') in LITERATURE_KINDS:
            return literature_claim_from(raw, claimed or [])
        if isinstance(raw, dict) and claimed is not None:
            raw = {key: value for key, value in raw.items() if key not in CLAIM_FIELDS}
        if isinstance(raw, dict) and fulltext_claimed is not None:
            raw = {key: value for key, value in raw.items() if key not in FULLTEXT_CLAIM_FIELDS}
        return parse_action(raw, allow_evolve=is_open)

    def _validate_action(self, action, context):
        if isinstance(action, FulltextClaim):
            known = citable_fulltext_ids(context)
            if not known:
                self._reject('没有已下载全文摘录，不能引用论文正文或页码',
                             'fulltext', 'no_fulltext_hits')
            if not set(action.fulltext_ids) <= known:
                self._reject('规划动作引用了本次上下文中不存在的全文摘录 id',
                             'action.fulltext_ids', 'unknown_fulltext')
            self._validate_refs(action.evidence_refs, context)
            return
        if isinstance(action, ScoopClaim):
            known = citable_novelty_ids(context)
            cited = set(action.scoop_ids) | set(action.literature_ids)
            if not known:
                self._reject('没有合格查新命中，不能生成查新完成或无撞车结论',
                             'scoop', 'no_scoop_hits')
            if not cited <= known:
                self._reject('规划动作引用了本次上下文中不存在的查新/文献 id',
                             'action.scoop_ids', 'unknown_scoop')
            self._validate_refs(action.evidence_refs, context)
            return
        if isinstance(action, LiteratureClaim):
            known = {item.get('id') for item in context.get('literature') or []
                     if isinstance(item, dict)}
            if not context.get('literature'):
                self._reject('没有检索命中，不能生成文献综述',
                             'literature', 'no_literature_hits')
            if not set(action.literature_ids) <= known:
                self._reject('规划动作引用了本次检索上下文中不存在的文献 id',
                             'action.literature_ids', 'unknown_literature')
            self._validate_refs(action.evidence_refs, context)
            return
        self._validate_refs(action.evidence_refs, context)
        candidates = {item['hypothesis_id']: item for item in context['candidates']}
        if isinstance(action, StopPlanning):
            return
        is_open = isinstance(context, dict) and (
            context.get('planning_protocol') == OPEN_PLANNING_PROTOCOL
            or (
                isinstance(context.get('action_surface'), dict)
                and 'evolve_hypothesis' in context['action_surface']
            )
        )
        if isinstance(action, EvolveHypothesis):
            if not is_open:
                self._reject('evolve_hypothesis requires research-runtime/v3',
                             'action.kind', 'evolve_not_supported')
            if context['remaining_experiments'] == 0:
                self._reject('Frozen experiment limit reached', 'action', 'experiment_limit')
            if not action.evidence_refs:
                self._reject('Evolution must cite independently verified dev OBS-* evidence',
                             'action.evidence_refs', 'evidence_required')
            diag_entries = (context.get('diagnostics') or {}).get('entries') or []
            known_diags = {
                e['diag_id'] for e in diag_entries
                if isinstance(e, dict) and isinstance(e.get('diag_id'), str)
            }
            parent_hid = action.parent_hypothesis_id
            parent_cand = candidates.get(parent_hid)
            parent_has_diag = any(
                isinstance(e, dict) and e.get('hypothesis_id') == parent_hid
                for e in diag_entries
            )
            if not parent_cand or not (parent_cand.get('executed') or parent_has_diag):
                self._reject(
                    'Evolution requires an executed or diagnosed non-control parent hypothesis',
                    'action.parent_hypothesis_id',
                    'unexecuted_parent_hypothesis',
                )
            if not set(action.diagnostic_refs) <= known_diags:
                self._reject(
                    'Proposal references unknown diagnostic artifact',
                    'action.diagnostic_refs',
                    'unknown_diagnostic',
                )
            parent_judgments = [
                j for j in (context.get('structured_judgments') or [])
                if isinstance(j, dict) and j.get('hypothesis_id') == parent_hid
            ]
            parent_failed = bool(parent_cand.get('failed_execution')) or any(
                j.get('new_judgment') in {'refuted', 'inconclusive'}
                for j in parent_judgments
            )
            store = getattr(self, 'store', None)
            if not parent_failed and store is not None:
                parent_hyp = store.get('hypothesis', parent_hid)
                if parent_hyp and parent_hyp.get('status') in {
                    'inconclusive', 'contradicted_in_scope'
                }:
                    parent_failed = True
            if (
                not getattr(self, 'allow_diagnostic_free_evolution', False)
                and (parent_has_diag or parent_failed)
                and not action.diagnostic_refs
            ):
                self._reject(
                    'Evolution from a diagnosed or failed/inconclusive hypothesis must cite diagnostic_refs',
                    'action.diagnostic_refs',
                    'diagnostic_ref_required',
                )
            controller = getattr(self, 'controller', None)
            adapter = getattr(self, 'adapter', None)
            if controller is not None and hasattr(controller, 'resolve_open_evolution'):
                resolved = controller.resolve_open_evolution(action)
                child_design_id = resolved.get('child_design_id') if isinstance(resolved, dict) else None
                if store is not None and isinstance(child_design_id, str) and child_design_id:
                    prior_runs = [
                        r for r in (store.list('run') or [])
                        if r.get('study_id') in {None, self.study_id}
                        and r.get('design_id') == child_design_id
                        and r.get('status') in {
                            'succeeded', 'implementation_failed',
                            'infrastructure_failed', 'cancelled',
                        }
                    ]
                    if prior_runs:
                        last_status = prior_runs[-1].get('status')
                        if last_status == 'implementation_failed':
                            self._reject(
                                'Identical evolution proposal already failed execution; '
                                'change config_overrides (e.g. select the new mode) or edit the active code path',
                                'action',
                                'duplicate_failed_evolution',
                            )
                        self._reject(
                            'Identical evolution proposal was already evaluated; '
                            'propose a genuinely different code_edits/config_overrides or stop_planning',
                            'action',
                            'duplicate_evolution_proposal',
                        )
            elif adapter is not None and hasattr(adapter, 'validate_evolution_proposal'):
                adapter.validate_evolution_proposal(action, parent_files={}, parent_config={})
            return
        if isinstance(action, ReviseHypothesis) and is_open:
            self._reject(
                'revise_hypothesis is disabled in research-runtime/v3; use evolve_hypothesis',
                'action.kind',
                'revise_disabled_in_v3',
            )
        hid = action.candidate_id if isinstance(action, ExecuteCandidate) else action.hypothesis_id
        if hid not in candidates or candidates[hid]['executed'] or candidates[hid].get('failed_execution'):
            path = 'action.candidate_id' if isinstance(action, ExecuteCandidate) else 'action.hypothesis_id'
            self._reject('Action requires an unexecuted registered candidate',
                         path, 'unexecuted_registered_candidate')
        if isinstance(action, ExecuteCandidate) and context['remaining_experiments'] == 0:
            self._reject('Frozen experiment limit reached', 'action', 'experiment_limit')
        if isinstance(action, ReviseHypothesis) and not action.evidence_refs:
            self._reject('Revision must cite independently verified evidence',
                         'action.evidence_refs', 'evidence_required')

    def _assessment(self, payload, context, step):
        try:
            assessment = parse_assessment(payload)
            if assessment is None:
                return None
            candidates = {item['hypothesis_id']: item for item in context['candidates']}
            subject = candidates.get(assessment.subject_hypothesis_id)
            if not subject or subject['version'] != assessment.hypothesis_version:
                raise ProtocolError('Assessment subject or version is not current')
            self.adapter.scope_for_observation(assessment.scope_id)
            self._validate_refs(assessment.evidence_refs, context)
            applicable = {ref for e in context['raw_evidence']
                          if e['hypothesis_id'] == assessment.subject_hypothesis_id
                          and e['scope'] == assessment.scope_id for ref in e['evidence_refs']}
            if (not set(assessment.evidence_refs) <= applicable
                    or (assessment.judgment != 'not_evaluated' and not assessment.evidence_refs)):
                raise ProtocolError('Assessment is not bound to its subject evidence')
            data = {**assessment.model_dump(), 'trust': 'unverified'}
            self._write('agent_assessment', step, data)
            return data
        except ProtocolError as error:
            self._write('assessment_rejected', step,
                        {'trust': 'unverified', 'error_type': type(error).__name__,
                         'details': getattr(error, 'details', [{'path': 'assessment', 'rule': 'evidence_binding'}])})
            return None

    def close_planner(self, status, reason):
        if status not in {'stopped', 'failed', 'exhausted', 'cancelled', 'recovery_blocked'}:
            raise ProtocolError('Unknown planner terminal status')
        if not self.records('planner_closed'):
            with self.store.transaction():
                executions = self.executions()
                finalist = self.adapter.select_finalist(executions)
                multiplicity_audit = None
                if hasattr(self.adapter, 'compute_multiplicity_audit'):
                    multiplicity_audit = self.adapter.compute_multiplicity_audit(executions)
                if finalist:
                    # This immutable receipt is registered in the immediately
                    # following event. Its version must refer to the committed
                    # terminal planner record, not the state preceding it.
                    receipt = finalist['selection_receipt']
                    receipt['state_version'] += 1
                    receipt['receipt_sha256'] = digest({k: v for k, v in receipt.items()
                                                        if k != 'receipt_sha256'})
                body = {'status': status, 'reason': reason, 'finalist': finalist}
                if multiplicity_audit is not None:
                    body['multiplicity_audit'] = multiplicity_audit
                self._write('planner_closed', 'terminal', body)
        return self.result()

    def apply_proposal(self, payload, *, step, trusted_local=False, sandboxed=False, should_cancel=None):
        """Apply a received action once; assessment rejection never drops an action."""
        previous = self._record('action_completed', step)
        if previous:
            received = self._record('response_received', step)
            if received['body']['payload_sha256'] != digest(payload):
                raise ProtocolError('Decision identity reused with another payload')
            body = previous['body']
            self._persist_action_memory(body, step)
            return body
        if self.records('planner_closed'):
            raise ProtocolError('Planning channel is closed')
        if not isinstance(payload, dict) or set(payload) - {'action', 'assessment'} or 'action' not in payload:
            raise ProtocolError('Decision envelope requires action and optional assessment')
        context = self._build_context(trusted_local=trusted_local, sandboxed=sandboxed)
        received = self._record('response_received', step)
        action = self._parse_proposal_action(payload['action'], context)
        if received and received['body']['payload_sha256'] != digest(payload):
            raise ProtocolError('Decision identity reused with another payload')
        if isinstance(action, EvolveHypothesis) and (trusted_local or not sandboxed):
            raise ProtocolError('模型生成代码修订禁止使用 --trusted-local，必须在沙箱中执行')

        recovered = None
        evo_child_hid = None
        evo_terminal_failed = None
        evo_has_obs = False
        if isinstance(action, EvolveHypothesis):
            if received and isinstance(received['body'].get('child_hypothesis_id'), str):
                evo_child_hid = received['body']['child_hypothesis_id']
            else:
                evo_child_hid = self.controller.resolve_open_evolution(action)['child_hypothesis_id']
            if received:
                parent_hyp = self.store.get('hypothesis', action.parent_hypothesis_id)
                if parent_hyp and parent_hyp['version'] != received['body']['hypothesis_version']:
                    raise ProtocolError('Accepted action hypothesis version changed')
                evo_design_id = 'D-' + evo_child_hid.removeprefix('H-')
                evo_has_obs = self.controller._observation_for_design(evo_design_id, 'dev') is not None
                evo_runs = [r for r in self.store.list('run') if r.get('design_id') == evo_design_id]
                evo_terminal_failed = next(
                    (
                        r for r in reversed(evo_runs)
                        if r.get('status') in {
                            'implementation_failed', 'infrastructure_failed', 'cancelled'
                        }
                    ),
                    None,
                )
                evo_partial = (
                    self.store.get('hypothesis', evo_child_hid) is not None
                    and self.store.get('design', evo_design_id) is not None
                )
                recovered = bool(evo_has_obs or evo_terminal_failed is not None or evo_partial)
            if not recovered:
                self._validate_action(action, context)
        else:
            if received and isinstance(action, ExecuteCandidate):
                if self.store.get('hypothesis', action.candidate_id)['version'] != received['body']['hypothesis_version']:
                    raise ProtocolError('Accepted action hypothesis version changed')
            if received and isinstance(action, ExecuteCandidate):
                recovered = next((e for e in self.executions() if e['hypothesis_id'] == action.candidate_id), None)
            if not recovered:
                if received and isinstance(action, ReviseHypothesis):
                    current = self.store.get('hypothesis', action.hypothesis_id)
                    recovered = (current['version'] == received['body']['hypothesis_version'] + 1
                        and current['mechanism'] == action.mechanism
                        and current['applicability'] == action.applicability
                        and current['predictions'] == action.predictions)
                if not recovered:
                    self._validate_action(action, context)

        if not received:
            started = self._record('request_started', step)
            if started and started['body']['context_sha256'] != digest(context):
                raise ProtocolError('Research context changed while awaiting proposal')
            if isinstance(action, EvolveHypothesis):
                body = {
                    'payload': payload,
                    'payload_sha256': digest(payload),
                    'hypothesis_version': self.store.get('hypothesis', action.parent_hypothesis_id)['version'],
                    'parent_hypothesis_id': action.parent_hypothesis_id,
                    'child_hypothesis_id': evo_child_hid,
                }
            else:
                hid = (action.candidate_id if isinstance(action, ExecuteCandidate)
                       else action.hypothesis_id if isinstance(action, ReviseHypothesis) else None)
                body = {'payload': payload, 'payload_sha256': digest(payload),
                        'hypothesis_version': self.store.get('hypothesis', hid)['version'] if hid else None}
            self._write('response_received', step, body)

        recorded_assessment = self._record('agent_assessment', step)
        assessment = (recorded_assessment['body'] if recorded_assessment else
                      None if self._record('assessment_rejected', step) else
                      self._assessment(payload.get('assessment'), context, step))
        if should_cancel and should_cancel():
            raise ProtocolError('Planning action cancelled before execution')

        executed = None
        extra_result_fields = {}
        if isinstance(action, EvolveHypothesis):
            from .controller import RevisionExecutionError

            if evo_terminal_failed is not None and not evo_has_obs:
                extra_result_fields = {
                    'child_hypothesis_id': evo_child_hid,
                    'revision_id': evo_terminal_failed.get('revision_id'),
                    'execution_status': evo_terminal_failed.get('status'),
                    'error_type': 'RecoveredTerminalFailure',
                }
            else:
                try:
                    evolve_kwargs = {}
                    if getattr(self, 'allow_diagnostic_free_evolution', False):
                        evolve_kwargs['allow_diagnostic_free_evolution'] = True
                    executed = self.controller.evolve_open_hypothesis(
                        action,
                        expected_version=self.store.get('study', self.study_id)['state_version'],
                        sandboxed=True,
                        should_cancel=should_cancel,
                        max_engineering_retries=getattr(self, 'max_engineering_retries', 4),
                        **evolve_kwargs,
                    )
                    extra_result_fields = {
                        'child_hypothesis_id': executed['hypothesis_id'],
                        'revision_id': executed['revision_id'],
                    }
                except RevisionExecutionError as err:
                    extra_result_fields = {
                        'child_hypothesis_id': evo_child_hid,
                        'revision_id': err.revision_id,
                        'execution_status': err.status,
                        'error_type': err.error_type,
                    }
                    if getattr(err, 'detail', None):
                        extra_result_fields['error_detail'] = err.detail
                    gate = getattr(err, 'execution_gate', None)
                    if isinstance(gate, dict) and err.error_type == 'UnexecutedRevision':
                        files_info = gate.get('files') or {}
                        unexecuted_lines = {
                            rel_path: list(row.get('changed_lines') or [])
                            for rel_path, row in sorted(files_info.items())
                            if isinstance(row, dict)
                            and row.get('changed_lines')
                            and not row.get('executed_changed_lines')
                        }
                        if unexecuted_lines:
                            extra_result_fields['unexecuted_lines'] = unexecuted_lines
        elif recovered and isinstance(action, ExecuteCandidate):
            # A saved observation proves execution, not completion of every
            # independent comparison. The public cached path fills missing
            # judgments without rerunning or charging the experiment again.
            executed = self.controller.execute_registered_candidate(
                action.candidate_id,
                expected_version=self.store.get('study', self.study_id)['state_version'],
                trusted_local=trusted_local, sandboxed=sandboxed, should_cancel=should_cancel)
        elif isinstance(action, ExecuteCandidate):
            executed = self.controller.execute_registered_candidate(
                action.candidate_id,
                expected_version=self.store.get('study', self.study_id)['state_version'],
                trusted_local=trusted_local, sandboxed=sandboxed, should_cancel=should_cancel)
        elif isinstance(action, ReviseHypothesis) and not recovered:
            self.controller.revise_registered_hypothesis(action.hypothesis_id,
                mechanism=action.mechanism, applicability=action.applicability,
                predictions=action.predictions, evidence_refs=action.evidence_refs,
                expected_version=self.store.get('study', self.study_id)['state_version'])
        result = {
            'action': action.model_dump(),
            'assessment': assessment,
            'observation_id': executed['observation']['observation_id'] if executed else None,
            **extra_result_fields,
        }
        self._write('action_completed', step, result)
        self._persist_action_memory(result, step)
        if isinstance(action, StopPlanning):
            self.close_planner('stopped', 'agent_stop')
        return result

    def _persist_action_memory(self, body, step):
        """Session notes only; never written into observations or judgments."""
        action = body.get('action') if isinstance(body, dict) else None
        if not isinstance(action, dict):
            return
        rejection = None
        if self._record('assessment_rejected', step) and body.get('assessment') is None:
            rejection = 'assessment rejected: not bound to verified evidence'
        elif body.get('execution_status') == 'implementation_failed':
            err_type = body.get('error_type') or 'implementation_failed'
            err_detail = body.get('error_detail')
            rejection = f'{err_type}: {err_detail}' if err_detail else f'execution failed: {err_type}'
        judgments = None
        observation_id = body.get('observation_id')
        hid = (
            action.get('candidate_id')
            or action.get('hypothesis_id')
            or body.get('child_hypothesis_id')
            or action.get('parent_hypothesis_id')
        )
        if observation_id and hid and not self._dev_split_active():
            judgments = [
                j for j in self.store.list('judgment')
                if j.get('hypothesis_id') == hid]
        record_action_memory(
            self.controller.run_dir, study_id=self.study_id,
            action=action, assessment=body.get('assessment'),
            observation_id=observation_id, judgments=judgments,
            rejection=rejection)

    def _v3_decision_instructions(self):
        return (
            decision_instructions()
            + "\nOpen evolution (research-runtime/v3) guidance: "
            "Prefer compact search_replace patches in code_edits using "
            "{\"path\": \"...\", \"edits\": [{\"old_text\": \"...\", \"new_text\": \"...\"}]} "
            "(each old_text must match verbatim exactly once in the selected parent file; never combine edits and replacement; "
            "each file path may appear at most ONCE in code_edits — put multiple hunks for the same file in one edits array). "
            "When evolving from an H-evo-* parent, read its current code and sha256 from context.evolved_parent_code_files[parent_hypothesis_id] "
            "(or omit original_sha256), NOT from baseline editable_code_files. "
            "All list fields (evidence_refs, predictions, diagnostic_refs, code_edits, edits) must be native JSON arrays [...], never JSON strings. "
            "Every edited statement must execute during dev evaluation: if you add a new mode or branch, "
            "pass matching config_overrides or edit the active branch directly to avoid UnexecutedRevision. "
            "Pure engineering failures before valid metric observation use bounded engineering_retries "
            "without consuming scientific experiment budget."
        )

    def _enrich_repair_feedback(self, feedback, error, context):
        """Attach secret-free actionable repair hints for common contract failures."""
        enriched = dict(feedback)
        rules = {
            item.get('rule')
            for item in (enriched.get('validation_errors') or [])
            if isinstance(item, dict) and isinstance(item.get('rule'), str)
        }
        hints = []
        if 'json_invalid' in rules:
            hints.append(
                'Return strictly valid JSON (no trailing commas, unescaped newlines, or truncated strings). '
                'For code_edits, prefer compact search_replace edits=[{old_text, new_text}] instead of full-file replacement.'
            )
        if 'original_sha256_mismatch' in rules:
            hints.append(
                'original_sha256 did not match the selected parent file; copy the exact sha256 from '
                'context.evolved_parent_code_files[parent_hypothesis_id] (for H-evo-* parents) or '
                'context.editable_code_files (for baseline parents), or omit original_sha256.'
            )
        if 'duplicate_code_path' in rules:
            hints.append(
                'Each file path may appear at most ONCE in code_edits; combine multiple search_replace hunks '
                'for the same file into a single entry with edits=[hunk1, hunk2, ...].'
            )
        if 'prediction_metric_mismatch' in rules:
            hints.append(
                'predictions text referenced a metric name inconsistent with the frozen study metric '
                '(avoid writing "F1"/"f1" when the metric is MAE/MSE; refer to features as feature_0/feature_1).'
            )
        if 'disallowed_config_key' in rules or 'forbidden_config_key' in rules:
            allowed_keys = (
                (context.get('synthesis_policy') or {}).get('allowed_config_keys')
                if isinstance(context, dict) else None
            )
            if isinstance(allowed_keys, list) and allowed_keys:
                hints.append(
                    'config_overrides may only use allowed_config_keys '
                    f'{allowed_keys} and must never use keys starting with "_".'
                )
            else:
                hints.append(
                    'config_overrides contains a disallowed key; only use keys permitted by '
                    'synthesis_policy.allowed_config_keys and never keys starting with "_".'
                )
        if 'unknown_evidence' in rules or 'evidence_required' in rules:
            hints.append(
                'evidence_refs must cite exact verified OBS-* IDs from available_evidence_refs.'
            )
        if 'list_type' in rules:
            hints.append(
                'List fields (e.g. predictions, evidence_refs, diagnostic_refs, code_edits, edits) '
                'must be JSON arrays [...], not a string or scalar.'
            )
        if rules & {'search_replace_not_found', 'search_replace_ambiguous', 'ambiguous_edit_mode'}:
            hints.append(
                'For search_replace edits, each old_text must match verbatim exactly once in the selected parent file '
                '(check evolved_parent_code_files[parent_hypothesis_id] when evolving from H-evo-*), '
                'and never specify both edits and replacement.'
            )
        if 'duplicate_failed_evolution' in rules:
            hints.append(
                'This exact (code_edits, config_overrides) proposal already failed previously (e.g. UnexecutedRevision). '
                'Do NOT resubmit the same edit: pass matching config_overrides (such as {"mode": "<new_mode>"}) '
                'or modify the currently active code path instead.'
            )
        if 'duplicate_evolution_proposal' in rules:
            hints.append(
                'This exact evolution proposal was already evaluated; propose different code_edits/config_overrides or stop_planning.'
            )
        if 'diagnostic_ref_required' in rules or 'unknown_diagnostic' in rules:
            hints.append(
                'diagnostic_refs must cite exact DIAG-* IDs from available_diagnostic_refs.'
            )
        if hints:
            enriched['repair_hints'] = hints
        return enriched

    def run(self, client=None, *, candidate_order=None, trusted_local=False,
            sandboxed=False, should_cancel=None, on_progress=None,
            require_literature=False, require_scoop=False, require_fulltext=False,
            planning_prompt=None):
        if self.records('planner_closed'):
            return self.result()
        self.controller.prepare_registered_baseline(trusted_local=trusted_local,
            sandboxed=sandboxed, should_cancel=should_cancel)
        synthesis_turns_used = 0
        for step in range(self.max_decisions):
            if self._record('action_completed', step):
                continue
            if should_cancel and should_cancel():
                return self.close_planner('cancelled', 'cancelled')
            context = self._build_context(trusted_local=trusted_local, sandboxed=sandboxed)
            started = self._record('request_started', step)
            received = self._record('response_received', step)
            if started and not received:
                return self.close_planner('recovery_blocked', 'request_started_without_durable_response')
            if context['remaining_experiments'] == 0 and received is None:
                if synthesis_turns_used < self.synthesis_reserve_steps and client is not None:
                    synthesis_turns_used += 1
                else:
                    return self.close_planner('stopped', 'experiment_limit')
            try:
                if received is None and fulltext_request_blocked(
                        context.get('fulltext'), require_fulltext=require_fulltext,
                        planning_prompt=planning_prompt):
                    self._reject('没有已下载全文摘录，不能引用论文正文或页码',
                                 'fulltext', 'no_fulltext_hits')
                if received is None and scoop_request_blocked(
                        context.get('scoop'), context.get('literature'),
                        require_scoop=require_scoop, planning_prompt=planning_prompt):
                    self._reject('没有合格查新命中，不能生成查新完成或无撞车结论',
                                 'scoop', 'no_scoop_hits')
                if received is None and literature_request_blocked(
                        context.get('literature'), require_literature=require_literature,
                        planning_prompt=planning_prompt):
                    self._reject('没有检索命中，不能生成文献综述',
                                 'literature', 'no_literature_hits')
                if received:
                    payload = received['body']['payload']
                elif client is None:
                    order = candidate_order or [c['hypothesis_id'] for c in context['candidates']]
                    seen = {e['hypothesis_id'] for e in self.executions()}
                    hid = next((h for h in order if h not in seen), None)
                    action = ({'kind': 'execute_candidate', 'candidate_id': hid,
                               'rationale': 'Registered deterministic queue', 'evidence_refs': []}
                              if hid else {'kind': 'stop_planning', 'rationale': 'No remaining candidate', 'evidence_refs': []})
                    payload = {'action': action, 'assessment': None}
                else:
                    key = self._id('request_started', step)
                    self._write('request_started', step, {'step': step, 'context_sha256': digest(context),
                                                         'logical_request_id': key})
                    cancel = _CallbackCancellation(should_cancel)
                    if getattr(client, 'decide', None) is not None:
                        def persist(event):
                            kind = event.get('kind')
                            if kind not in {'model_response_received', 'model_response_rejected', 'model_output_accepted'}:
                                return
                            self._write(kind, event['event_id'], event)
                        payload = client.decide(
                            context, validate_action=lambda action: self._validate_action(action, context),
                            on_event=persist, logical_request_id=key, on_progress=on_progress,
                            cancel_event=cancel)
                    else:
                        max_attempts = getattr(self, 'max_repair_attempts', 4)
                        has_logical_op = inspect.getattr_static(client, 'logical_operation', None) is not None
                        if has_logical_op:
                            max_attempts = min(max_attempts, 2)
                        operation = (client.logical_operation(key, max_attempts=max_attempts, cancel_event=cancel)
                                     if has_logical_op else nullcontext())
                        with operation:
                            is_open_ctx = context.get('planning_protocol') == OPEN_PLANNING_PROTOCOL
                            prompt = (
                                planning_prompt if isinstance(planning_prompt, str)
                                and planning_prompt.strip()
                                else (self._v3_decision_instructions() if is_open_ctx else decision_instructions())
                            )
                            allowed_kinds = (
                                {'execute_candidate', 'evolve_hypothesis', 'stop_planning'}
                                if is_open_ctx
                                else {'execute_candidate', 'revise_hypothesis', 'stop_planning'}
                            )
                            for repair in range(max_attempts):
                                attempt_index = repair + 1
                                request = context if repair == 0 else {'context': context, 'validation_errors': feedback}
                                payload = client(prompt, request,
                                                 logical_request_id=key, on_progress=on_progress,
                                                 cancel_event=cancel)
                                try:
                                    response_sha256 = digest(payload)
                                except (TypeError, ValueError):
                                    response_sha256 = hashlib.sha256(repr(payload).encode()).hexdigest()
                                raw_action = payload.get('action') if isinstance(payload, dict) else None
                                raw_kind = raw_action.get('kind') if isinstance(raw_action, dict) else None
                                action_kind = (
                                    raw_kind
                                    if isinstance(raw_kind, str) and raw_kind in allowed_kinds
                                    else None
                                )
                                received_id = digest({
                                    'kind': 'model_response_received',
                                    'logical_request_id': key,
                                    'attempt': attempt_index,
                                })
                                self._write('model_response_received', received_id, {
                                    'kind': 'model_response_received',
                                    'event_id': received_id,
                                    'attempt_index': attempt_index,
                                    'logical_request_id': key,
                                    'response_sha256': response_sha256,
                                    'action_kind': action_kind,
                                })
                                try:
                                    if not isinstance(payload, dict):
                                        raise _protocol_error([{'path': '$', 'rule': 'dict_type'}])
                                    if set(payload) - {'action', 'assessment'}:
                                        raise _protocol_error([{'path': '<unknown>', 'rule': 'extra_forbidden'}])
                                    if 'action' not in payload:
                                        raise _protocol_error([{'path': 'action', 'rule': 'missing'}])
                                    action = self._parse_proposal_action(payload.get('action'), context)
                                    self._validate_action(action, context)
                                    accepted_id = digest({
                                        'kind': 'model_output_accepted',
                                        'logical_request_id': key,
                                        'attempt': attempt_index,
                                    })
                                    self._write('model_output_accepted', accepted_id, {
                                        'kind': 'model_output_accepted',
                                        'event_id': accepted_id,
                                        'attempt_index': attempt_index,
                                        'logical_request_id': key,
                                        'action_kind': getattr(action, 'kind', action_kind),
                                    })
                                    break
                                except ProtocolError as error:
                                    details = getattr(error, 'details', None) or []
                                    if any(isinstance(item, dict) and item.get('rule') in {
                                            'no_literature_hits', 'no_scoop_hits',
                                            'no_fulltext_hits'}
                                           for item in details):
                                        raise
                                    feedback = self._enrich_repair_feedback(
                                        format_repair_feedback(
                                            error, action_kind=action_kind, context=context,
                                        ),
                                        error,
                                        context,
                                    )
                                    rejected_id = digest({
                                        'kind': 'model_response_rejected',
                                        'logical_request_id': key,
                                        'attempt': attempt_index,
                                    })
                                    self._write('model_response_rejected', rejected_id, {
                                        'kind': 'model_response_rejected',
                                        'event_id': rejected_id,
                                        'attempt_index': attempt_index,
                                        'logical_request_id': key,
                                        'consumed_send': True,
                                        'correction_attempt': attempt_index > 1,
                                        'action_kind': action_kind,
                                        'details': feedback['validation_errors'],
                                        'response_sha256': response_sha256,
                                    })
                                    if attempt_index >= max_attempts:
                                        error.category = getattr(error, 'category', None) or 'action_contract_rejected'
                                        raise
                self.apply_proposal(payload, step=step, trusted_local=trusted_local,
                    sandboxed=sandboxed, should_cancel=should_cancel)
                if self.records('planner_closed'):
                    return self.result()
                if self._remaining_experiments() == 0:
                    if (
                        synthesis_turns_used >= self.synthesis_reserve_steps
                        or client is None
                        or step + 1 >= self.max_decisions
                    ):
                        return self.close_planner('stopped', 'experiment_limit')
            except Exception as error:
                details = getattr(error, 'details', None) or []
                if any(isinstance(item, dict) and item.get('rule') == 'no_fulltext_hits'
                       for item in details):
                    if on_progress:
                        on_progress({'status': 'failed', 'category': 'no_fulltext_hits'})
                    return self.close_planner('failed', str(error))
                if any(isinstance(item, dict) and item.get('rule') == 'no_scoop_hits'
                       for item in details):
                    if on_progress:
                        on_progress({'status': 'failed', 'category': 'no_scoop_hits'})
                    return self.close_planner('failed', str(error))
                if any(isinstance(item, dict) and item.get('rule') == 'no_literature_hits'
                       for item in details):
                    if on_progress:
                        on_progress({'status': 'failed', 'category': 'no_literature_hits'})
                    return self.close_planner('failed', str(error))
                category = getattr(error, 'category', None) or 'planner_or_execution_failure'
                if on_progress:
                    on_progress({'status': 'failed', 'category': category})
                exhausted = category in {'request_budget_exhausted', 'usage_unresolved', 'attempt_budget_exhausted'}
                status = ('recovery_blocked' if category == 'request_recovery_blocked'
                          else 'cancelled' if category == 'cancelled'
                          else 'exhausted' if exhausted else 'failed')
                return self.close_planner(status, category)
        return self.close_planner('exhausted', 'decision_limit')

    def result(self):
        final = self.records('planner_closed')
        planner = ({k: final[-1]['body'][k] for k in ('status', 'reason')}
                   if final else {'status': 'active', 'reason': None})
        executions = self.executions()
        finalist = self.adapter.select_finalist(executions)
        if final:
            frozen = final[-1]['body']['finalist']
            if (frozen is None) != (finalist is None):
                raise ProtocolError('Frozen planner selection no longer matches registered facts')
            if frozen:
                receipt = finalist['selection_receipt']
                receipt['state_version'] = frozen['selection_receipt']['state_version']
                receipt['receipt_sha256'] = digest({k: v for k, v in receipt.items() if k != 'receipt_sha256'})
                if receipt != frozen['selection_receipt']:
                    raise ProtocolError('Frozen planner evidence identity changed')
            finalist = frozen
        assessments = [r['body'] for r in self.records('agent_assessment')]
        out = {
            'schema': 'research-runtime-result/v1',
            'session_id': self.session_id,
            'planner': planner,
            'development': {
                'status': ('completed' if planner['status'] == 'stopped' else 'partial')
                if executions else 'not_completed',
                'executions': executions,
            },
            'finalist': finalist,
            'agent_assessments': assessments,
            'assessment_rejections': len(self.records('assessment_rejected')),
            'scientific_judgments': self.store.list('judgment'),
            'integrity': self.store.verify(),
        }
        multiplicity_audit = None
        if final and 'multiplicity_audit' in final[-1]['body']:
            multiplicity_audit = final[-1]['body']['multiplicity_audit']
        elif (
            finalist
            and isinstance(finalist.get('selection_receipt'), dict)
            and 'multiplicity_audit' in finalist['selection_receipt']
        ):
            multiplicity_audit = finalist['selection_receipt']['multiplicity_audit']
        elif hasattr(self.adapter, 'compute_multiplicity_audit'):
            multiplicity_audit = self.adapter.compute_multiplicity_audit(executions)
        if multiplicity_audit is not None:
            out['multiplicity_audit'] = multiplicity_audit
        return out


class _CallbackCancellation:
    """Cancellation event interface accepted by the existing network lifecycle."""
    def __init__(self, callback):
        self.callback = callback
        self.event = threading.Event()

    def is_set(self):
        return self.event.is_set() or bool(self.callback and self.callback())

    def wait(self, timeout=None):
        if timeout is None:
            timeout = .1
        import time
        deadline = time.monotonic() + timeout
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.event.wait(min(.05, remaining))
        return True
