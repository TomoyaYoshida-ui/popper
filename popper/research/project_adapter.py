"""Public project declarations shared by planning and controlled execution.

This adapter does not score predictions or infer environment semantics.  Scope
rules come from the frozen experiment, while judgments remain evaluator facts.
"""
from __future__ import annotations

import copy
import math
import re
from pathlib import Path

from ..core import (
    EVALUATORS,
    ProtocolError,
    canonical,
    dataset,
    digest,
    evaluator_pack,
    file_hash,
    portable_path,
    read_json,
    resolve_evaluator,
)
from ..domains.protocol import ALIGNED_PREDICTION
from .diagnostics import assert_dev_path_safe, extract_dev_split_policy, partition_dev_rows
from .evaluation_service import _validate_dev_folds_response, scoring_code_hash
from .revisions import changed_statement_lines
from .runtime_facade import OPEN_PLANNING_PROTOCOL, REGISTERED_PLANNING_PROTOCOLS


def _public(value):
    """Reject private declarations instead of silently exposing them in prompts."""
    if isinstance(value, dict):
        forbidden = {'api_key', 'password', 'secret', 'oracle', 'oracle_private',
                     'test_labels', 'hidden_truth', 'ground_truth', 'generator'}
        if forbidden.intersection(str(k).lower() for k in value):
            raise ProtocolError('Public project declaration contains a private field')
        return {k: _public(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_public(v) for v in value]
    if isinstance(value, str) and (re.search(r'[A-Za-z]:[\\/]', value)
                                   or value.startswith(('\\\\', '/'))):
        raise ProtocolError('Public project declaration contains a private absolute path')
    return copy.deepcopy(value)


class RegisteredProjectAdapter:
    """Read an existing controller's frozen, public project contract.

    ``scope_schema`` is optional for historical projects.  When present it must
    describe every available scope with scope_id, label, role, split and
    applicability. Historical labels expose registered selectors without
    claiming to know the scientific meaning of those selectors.
    """

    def __init__(self, controller):
        self.controller = controller
        self.project = Path(controller.project)
        self.spec = read_json(self.project / 'experiment.json')
        registered = 'judgment-protocol.json' in self.spec.get('provenance_files', [])
        self.protocol = read_json(self.project / 'judgment-protocol.json') if registered else None
        self._scopes = None

    def comparison_schema(self):
        return self.protocol.get('schema') if self.protocol else None

    def dev_split_policy(self):
        evaluator_id = (
            resolve_evaluator(self.spec)
            if isinstance(self.spec, dict) and ('metric' in self.spec or 'evaluator_id' in self.spec)
            else None
        )
        policy = extract_dev_split_policy(self.spec, self.protocol, evaluator_id=evaluator_id)
        if policy is not None:
            planning_protocol = (self.spec.get('metadata') or {}).get('planning_protocol')
            if planning_protocol not in REGISTERED_PLANNING_PROTOCOLS:
                raise ProtocolError(
                    "dev_split_policy is only permitted with planning_protocol in "
                    "{'research-runtime/v1', 'research-runtime/v3'}"
                )
        return policy

    def _validate_dev_split(self, state=None):
        policy = self.dev_split_policy()
        if policy is None:
            return None, None
        dev_rel = self.spec.get('dev')
        if not isinstance(dev_rel, str) or not dev_rel.strip():
            raise ProtocolError("dev_split_policy requires spec['dev']")
        run_dir = getattr(self.controller, 'run_dir', None)
        dev_path = assert_dev_path_safe(
            self.project / dev_rel,
            project=self.project,
            spec=self.spec,
            run_dir=run_dir,
            split='dev',
        )
        if not dev_path.is_file():
            raise ProtocolError(f"Development dataset is missing: {dev_rel}")
        dev_sha256 = file_hash(dev_path)
        if isinstance(state, dict) and isinstance(state.get('input_hashes'), dict):
            if dev_rel in state['input_hashes'] and state['input_hashes'][dev_rel] != dev_sha256:
                raise ProtocolError("Development dataset differs from preregistered input_hashes")
        evaluator_id = resolve_evaluator(self.spec)
        if isinstance(state, dict) and 'evaluator_id' in state and state['evaluator_id'] != evaluator_id:
            raise ProtocolError("Evaluator identity differs from experiment state")
        dev_rows = dataset(dev_path, evaluator_id)
        groups = self.protocol.get('groups') if self.protocol else None
        partition = partition_dev_rows(
            dev_rows,
            evaluator_id,
            policy,
            groups=groups,
            analysis_slices=self.spec.get('analysis_slices'),
            analysis_slice_splits=self.spec.get('analysis_slice_splits'),
        )
        return policy, {
            'evaluator_id': evaluator_id,
            'dev_path': dev_path,
            'dataset_sha256': dev_sha256,
            'groups': groups,
            'partition': partition,
        }

    def load_verified_dev_folds(self, observation, *, state=None, split_info=None):
        if split_info is None:
            policy, info = self._validate_dev_split(state=state)
        else:
            policy, info = split_info
        if policy is None or info is None:
            raise ProtocolError("dev_split_policy is not active")
        if not isinstance(observation, dict):
            raise ProtocolError("Observation must be a dict")
        artifact_id = observation.get('artifact_id')
        if not isinstance(artifact_id, str) or not artifact_id.strip():
            raise ProtocolError("Observation artifact_id is required when dev_split_policy is active")
        run_dir = getattr(self.controller, 'run_dir', None)
        artifact_path = assert_dev_path_safe(
            artifact_id,
            project=self.project,
            spec=self.spec,
            run_dir=run_dir,
            split='dev',
        )
        if not artifact_path.is_file():
            raise ProtocolError("Evaluation artifact is missing")
        if observation.get('artifact_sha256') is not None and file_hash(artifact_path) != observation['artifact_sha256']:
            raise ProtocolError("Evaluation artifact hash mismatch")
        obs_resp = read_json(artifact_path)
        eval_dir = artifact_path.parent
        req_path = assert_dev_path_safe(
            eval_dir / 'dev_folds.request.json',
            project=self.project,
            spec=self.spec,
            run_dir=run_dir,
            split='dev',
        )
        resp_path = assert_dev_path_safe(
            eval_dir / 'dev_folds.json',
            project=self.project,
            spec=self.spec,
            run_dir=run_dir,
            split='dev',
        )
        if not req_path.is_file() or not resp_path.is_file():
            raise ProtocolError("Missing dev_folds.request.json or dev_folds.json for active dev_split_policy")
        folds_req = read_json(req_path)
        folds_resp = read_json(resp_path)
        _validate_dev_folds_response(folds_resp, folds_req)
        obs_req_raw = eval_dir / 'request.json'
        if (isinstance(obs_resp, dict)
                and isinstance(obs_resp.get('request_sha256'), str)
                and (obs_req_raw.is_file() or obs_req_raw.is_symlink())):
            obs_req_path = assert_dev_path_safe(
                obs_req_raw,
                project=self.project,
                spec=self.spec,
                run_dir=run_dir,
                split='dev',
            )
            if not obs_req_path.is_file():
                raise ProtocolError("Evaluation request is missing")
            obs_req = read_json(obs_req_path)
            if digest(obs_req) != obs_resp['request_sha256']:
                raise ProtocolError("Evaluation request hash mismatch against observation artifact")
            if folds_req.get('predictions') != obs_req.get('predictions'):
                raise ProtocolError("dev_folds predictions differ from bound evaluation request")
        evaluator_id = info['evaluator_id']
        if (folds_req.get('evaluator_id') != evaluator_id
                or folds_req.get('evaluator_hash') != digest(EVALUATORS[evaluator_id])):
            raise ProtocolError("dev_folds evaluator identity mismatch")
        req_dataset = assert_dev_path_safe(
            folds_req.get('dataset'),
            project=self.project,
            spec=self.spec,
            run_dir=run_dir,
            split='dev',
        )
        if req_dataset != info['dev_path'] or folds_req.get('dataset_sha256') != info['dataset_sha256']:
            raise ProtocolError("dev_folds dataset mismatch")
        if folds_req.get('scoring_code_sha256') != scoring_code_hash():
            raise ProtocolError("dev_folds scoring_code_sha256 mismatch")
        if folds_req.get('split_policy') != policy:
            raise ProtocolError("dev_folds split_policy mismatch")
        groups = info['groups']
        if groups is not None:
            if folds_req.get('groups') != groups or folds_req.get('groups_sha256') != digest(groups):
                raise ProtocolError("dev_folds groups alignment mismatch")
        elif 'groups' in folds_req or 'groups_sha256' in folds_req:
            raise ProtocolError("dev_folds contains unexpected groups mapping")
        slice_splits = self.spec.get('analysis_slice_splits', ['dev', 'test'])
        expected_slices = self.spec.get('analysis_slices', []) if 'dev' in slice_splits else []
        if expected_slices:
            if folds_req.get('analysis_slices') != expected_slices:
                raise ProtocolError("dev_folds analysis_slices mismatch")
        elif 'analysis_slices' in folds_req:
            raise ProtocolError("dev_folds contains unexpected analysis_slices")
        partition = info['partition']
        if (folds_req.get('dev_diag_ids') != partition['dev_diag_ids']
                or folds_req.get('dev_select_ids') != partition['dev_select_ids']):
            raise ProtocolError("dev_folds partition IDs differ from deterministic dev_split_policy partition")
        return folds_resp

    def _scope_declarations(self):
        spec, protocol = self.spec, self.protocol or {}
        paired = 'primary_dev_prefix' in protocol
        slices = spec.get('analysis_slices', [])
        if not isinstance(slices, list):
            raise ProtocolError('Project analysis_slices must be a list')
        available = {}
        for item in slices:
            sid, rule = item.get('slice_id'), item.get('rule')
            if not isinstance(sid, str) or not sid or sid in available or not isinstance(rule, dict):
                raise ProtocolError('Duplicate or missing registered scope mapping')
            available[sid] = rule
        prefixes = protocol.get('analysis_scopes', {}) if paired else {}
        if not isinstance(prefixes, dict):
            raise ProtocolError('Comparison analysis_scopes must be a mapping')
        primary = 'dev'
        dev_slices = available if 'dev' in spec.get('analysis_slice_splits', ['dev', 'test']) else {}
        expected = {'dev:slice:' + sid for sid in dev_slices}
        if paired:
            if set(prefixes) != expected:
                raise ProtocolError('Comparison scope mapping differs from registered development slices')
            for sid, rule in dev_slices.items():
                prefix = prefixes['dev:slice:' + sid]
                if (rule.get('kind') != 'id_prefix' or not isinstance(prefix, str)
                        or not prefix or prefix != rule.get('value')):
                    raise ProtocolError('Comparison scope selector contradicts experiment selector')
            if len(set(prefixes.values())) != len(prefixes):
                raise ProtocolError('Duplicate comparison scope selector')
            primary_prefix = protocol.get('primary_dev_prefix')
            if not isinstance(primary_prefix, str):
                raise ProtocolError('Comparison primary_dev_prefix must be explicitly declared')
            if primary_prefix:
                matches = [scope for scope, prefix in prefixes.items() if prefix == primary_prefix]
                if len(matches) != 1:
                    raise ProtocolError('Primary comparison scope does not have a unique registered mapping')
                primary = matches[0]
        self._primary = primary
        self._comparison_scopes = ([primary] if primary == 'dev' else []) + sorted(expected)
        scopes = {
            'dev': {'scope_id': 'dev', 'label': 'registered development split',
                    'role': 'primary' if primary == 'dev' else 'diagnostic', 'split': 'dev',
                    'applicability': 'Frozen development split; no mechanism claim', 'legacy_derived': True},
            'confirmation': {'scope_id': 'confirmation', 'label': 'registered confirmation split',
                    'role': 'primary', 'split': 'confirmation',
                    'applicability': 'Frozen confirmation split; no mechanism claim', 'legacy_derived': True}}
        for sid, rule in dev_slices.items():
            scope = 'dev:slice:' + sid
            label = rule.get('value') if rule.get('kind') == 'id_prefix' else str(rule)
            scopes[scope] = {'scope_id': scope, 'label': label,
                'role': 'primary' if scope == primary else 'diagnostic', 'split': 'dev',
                'applicability': 'Registered selector: ' + str(rule), 'legacy_derived': True}
        declared = protocol.get('scope_schema', spec.get('scope_schema'))
        if declared is not None:
            if not isinstance(declared, list):
                raise ProtocolError('scope_schema must be a list of public scope declarations')
            seen = set()
            for item in declared:
                required = {'scope_id', 'label', 'role', 'split', 'applicability'}
                if (not isinstance(item, dict) or not required <= item.keys()
                        or item['scope_id'] not in scopes or item['scope_id'] in seen
                        or any(not isinstance(item[k], str) or not item[k].strip() for k in required)):
                    raise ProtocolError('Missing, duplicate or unknown scope_schema declaration')
                scope = item['scope_id']; expected_scope = scopes[scope]
                if item['role'] != expected_scope['role'] or item['split'] != expected_scope['split']:
                    raise ProtocolError('Declared primary role or split contradicts frozen scope selector')
                scopes[scope] = {**{k: _public(item[k]) for k in required}, 'legacy_derived': False}
                seen.add(scope)
            if seen != set(scopes):
                raise ProtocolError('scope_schema must describe every registered public scope')
        return scopes

    def preflight(self):
        """Validate binding and declared semantics before any model request."""
        state = self.controller._verify_inputs()
        schema = self.comparison_schema()
        if schema is not None:
            from .comparison_registry import supported_schemas
            if schema not in supported_schemas():
                raise ProtocolError('Unregistered project comparison schema')
            if schema in {'paired-unit-ci/v2', 'open-unit-ci/v1'}:
                from .comparison_registry import engine
                engine(schema).validate_protocol(self.protocol)
        metric = self.spec.get('metric')
        if (not isinstance(metric, dict) or not isinstance(metric.get('name'), str)
                or metric.get('direction') not in {'min', 'max'}
                or metric != self.controller.manifest.get('metric')):
            raise ProtocolError('Project metric differs from frozen research metric')
        if self.protocol and self.protocol.get('metric', metric) != metric:
            raise ProtocolError('Comparison metric contradicts registered project metric')
        if schema is not None:
            from .comparison_registry import supported_metrics
            if metric not in supported_metrics(schema):
                raise ProtocolError('Registered comparison does not support this project metric')
        self._validate_dev_split(state=state)
        if self._multiplicity_config() is not None and self.dev_split_policy() is None:
            raise ProtocolError('multiplicity_penalty requires dev_split_policy to be active')
        seeds = self.spec.get('seeds', [])
        if self.protocol:
            if 'model_seeds' in self.protocol:
                if seeds != self.protocol['model_seeds']:
                    raise ProtocolError('Comparison training seeds differ from registered project seeds')
            elif 'model_seed' in self.protocol:
                if schema == 'open-unit-ci/v1' and len(seeds) > 1:
                    if self.protocol['model_seed'] not in seeds:
                        raise ProtocolError('Comparison training seed differs from registered project seeds')
                elif seeds != [self.protocol['model_seed']]:
                    raise ProtocolError('Comparison training seed differs from registered project seed')
        scopes = self._scope_declarations()
        features = self._feature_declarations()
        if not isinstance(self._selection_metric(), str) or not self._selection_metric().strip():
            raise ProtocolError('Independent selection metric must be a public evidence field name')
        if self.protocol and 'analysis_unit' in self.protocol:
            unit = self.protocol['analysis_unit']
            if (not isinstance(unit, dict) or not isinstance(unit.get('kind'), str)
                    or not isinstance(unit.get('definition'), str) or not unit['definition'].strip()
                    or unit.get('kind') == 'train_seed'):
                raise ProtocolError('Comparison requires a declared independent analysis unit, not training seed')
            _public(unit)
        policy = (self.protocol or {}).get('confirmation_policy')
        if policy is not None:
            if (not isinstance(policy, dict) or policy.get('schema') != 'selected_by_registered_dev_metric/v1'
                    or policy.get('direction') != metric['direction']
                    or policy.get('tie_break') != 'hypothesis_id'
                    or not isinstance(policy.get('selection_metric'), str)):
                raise ProtocolError('Confirmation selection policy contradicts project declarations')
            if policy['selection_metric'] != self._selection_metric():
                raise ProtocolError('Confirmation selection metric contradicts independent evidence field')
        _public(self.spec['objective']); _public(self.spec['baseline'])
        for candidate in self.candidate_space():
            _public(candidate)
        self._scopes, self._features = scopes, features
        return {'ok': True, 'comparison_schema': schema,
                'legacy_derived': any(s['legacy_derived'] for s in self._scopes.values())}

    def require_execution_support(self):
        """Check execution dependencies before spending an experiment or request."""
        self.preflight()
        schema = self.comparison_schema()
        if schema:
            from ..capabilities import extra_available, install_hint
            from .comparison_registry import engine
            extra = 'analysis' if schema in {'paired-unit-ci/v2', 'open-unit-ci/v1'} else 'figs'
            if not extra_available(extra):
                raise ProtocolError('Registered comparison requires ' + extra + ': ' + install_hint(extra))
            validate = getattr(engine(schema), 'validate_protocol', None)
            if validate:
                validate(self.protocol)

    def _feature_declarations(self):
        declared = (self.protocol or {}).get('feature_schema', self.spec.get('feature_schema'))
        if declared is None:
            return []
        if not isinstance(declared, list):
            raise ProtocolError('feature_schema must be a list of public feature names')
        seen = set(); result = []
        for feature in declared:
            if (not isinstance(feature, dict) or type(feature.get('index')) is not int
                    or feature['index'] < 0 or feature['index'] in seen
                    or not isinstance(feature.get('name'), str) or not feature['name'].strip()):
                raise ProtocolError('Duplicate or invalid public feature declaration')
            seen.add(feature['index'])
            result.append({'index': feature['index'], 'name': _public(feature['name'])})
        used = set()
        for config in [self.spec['baseline'], *self.spec['candidates']]:
            features = config.get('features', [])
            if (not isinstance(features, list) or any(type(i) is not int or i < 0 for i in features)
                    or len(features) != len(set(features))):
                raise ProtocolError('Candidate feature indices must be unique nonnegative integers')
            used.update(features)
        if not used <= seen:
            raise ProtocolError('Public feature_schema does not cover registered candidate features')
        return sorted(result, key=lambda f: f['index'])

    def _ensure(self):
        if self._scopes is None:
            self.preflight()

    def primary_scope_id(self, split='dev'):
        self._ensure()
        primary = [s['scope_id'] for s in self._scopes.values() if s['split'] == split and s['role'] == 'primary']
        if len(primary) != 1:
            raise ProtocolError('Split does not have exactly one declared primary scope')
        return primary[0]

    def comparison_scope_ids(self, split='dev'):
        self._ensure()
        return list(self._comparison_scopes) if split == 'dev' else [self.primary_scope_id(split)]

    def scope_for_observation(self, observation):
        self._ensure()
        scope = observation.get('scope') if isinstance(observation, dict) else observation
        if scope not in self._scopes:
            raise ProtocolError('Observation scope is not registered by this project')
        return copy.deepcopy(self._scopes[scope])

    def candidate_space(self):
        candidates = []
        for hid in self.controller.manifest['candidate_hypothesis_ids']:
            hypothesis = self.controller.store.get('hypothesis', hid)
            candidates.append({'hypothesis_id': hid, 'version': hypothesis['version'],
                               'config': _public(self.controller.manifest['configs'][hid])})
        return candidates

    def describe(self):
        self._ensure(); protocol = self.protocol or {}; metric = self.spec['metric']
        analysis_unit = protocol.get('analysis_unit')
        if analysis_unit is None:
            analysis_unit = ({'kind': 'group', 'definition': 'Frozen grouping map',
                              'training_seeds_are_analysis_units': False, 'legacy_derived': True}
                             if self.protocol else {'kind': self.controller.manifest.get('repeat_unit', 'train_seed'),
                                'definition': 'Registered evaluator repeat unit', 'legacy_derived': True})
        effect = protocol.get('effect', 'relative_mae_improvement' if self.comparison_schema() == 'figs-grouped-ci/v1'
                              else 'direction_normalized_absolute_metric_difference')
        analysis_scopes = protocol.get('analysis_scopes') or {}
        scope_mapping = {
            'primary_dev_scope_id': self.primary_scope_id('dev'),
            'primary_confirmation_scope_id': self.primary_scope_id('confirmation'),
            'scopes': [
                {
                    'scope_id': s['scope_id'],
                    'split': s['split'],
                    'role': s['role'],
                    'label': s['label'],
                    'applicability': s['applicability'],
                    'selector_prefix': analysis_scopes.get(s['scope_id']),
                }
                for s in self._scopes.values()
            ],
        }
        result = {'schema': 'registered-project-adapter/v1', 'objective': self.spec['objective'],
            'comparison_schema': self.comparison_schema(), 'artifact_validator': protocol.get('artifact_validator'),
            'metric': metric, 'effect_definition': effect, 'analysis_unit': analysis_unit,
            'training_seeds': self.spec.get('seeds', []), 'baseline': self.spec['baseline'],
            'scopes': list(self._scopes.values()), 'primary_scope_id': self.primary_scope_id(),
            'scope_mapping': scope_mapping,
            'selection_metric': self._selection_metric(),
            'statistical_rule': {k: protocol[k] for k in ('confidence', 'bootstrap_samples', 'minimum_units', 'minimum_groups') if k in protocol},
            'candidate_space': self.candidate_space(), 'feature_schema': self._features,
            'prediction_regions': protocol.get('hypothesis_predictions', {}),
            'stopping_conditions': {'max_candidate_executions': self.spec['budget'],
                'research_budget_cap': self.controller.manifest.get('budget_cap'),
                'timeout_seconds': self.spec.get('timeout_seconds'),
                'confirmation_policy': 'Freeze selection before one protected confirmation',
                'meaningful_effect_threshold': self.spec['min_improvement']}}
        return _public(result)

    def _selection_metric(self):
        metric = self.spec['metric']; protocol = self.protocol or {}
        return protocol.get('selection_metric',
            'candidate_group_mae' if self.comparison_schema() == 'figs-grouped-ci/v1'
            else 'candidate_' + metric['name'] if self.protocol else metric['name'])

    def _registered_executions(self):
        scope = self.primary_scope_id()
        return [{'hypothesis_id': observation['hypothesis_id'], 'observation_id': observation['observation_id']}
                for observation in self.controller.store.list('observation')
                if observation['hypothesis_id'] in self.controller.manifest['candidate_hypothesis_ids']
                and observation['scope'] == scope]

    def confirmation_selection_receipt(self):
        """Recompute the selection from all independently validated registered facts."""
        selected = self.select_finalist()
        return selected['selection_receipt'] if selected else None

    def _multiplicity_config(self):
        meta = self.spec.get('metadata') if isinstance(self.spec, dict) else None
        planning_protocol = meta.get('planning_protocol') if isinstance(meta, dict) else None
        synth = meta.get('synthesis_policy') if isinstance(meta, dict) else None
        raw = None
        if isinstance(synth, dict) and 'multiplicity_penalty' in synth:
            raw = synth['multiplicity_penalty']
        elif isinstance(self.spec, dict) and 'multiplicity_penalty' in self.spec:
            raw = self.spec['multiplicity_penalty']
        elif isinstance(self.protocol, dict) and 'multiplicity_penalty' in self.protocol:
            raw = self.protocol['multiplicity_penalty']
        if raw is None and planning_protocol != OPEN_PLANNING_PROTOCOL:
            return None
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ProtocolError('multiplicity_penalty must be a dict')
        min_imp = float(self.spec['min_improvement'])
        c = raw.get('c', 1.0)
        tau_0 = raw.get('tau_0', min_imp)
        if type(c) not in (int, float) or not math.isfinite(c) or c <= 0:
            raise ProtocolError('multiplicity_penalty.c must be a finite number > 0')
        if type(tau_0) not in (int, float) or not math.isfinite(tau_0) or tau_0 < 0 or tau_0 < min_imp:
            raise ProtocolError('multiplicity_penalty.tau_0 must be finite, >= 0, and >= min_improvement')
        return {'c': float(c), 'tau_0': float(tau_0)}

    def _fold_value_and_unit_se(self, folds_resp, fold_key, scope, use_group_mean):
        fold = folds_resp[fold_key]
        field_name = 'group_mean' if use_group_mean else 'mean'
        if scope == 'dev':
            entry = fold
        elif scope.startswith('dev:slice:'):
            sid = scope.removeprefix('dev:slice:')
            entry = next(
                (s for s in fold.get('slices', []) if s.get('slice_id') == sid),
                None,
            )
            if entry is None:
                raise ProtocolError(f"{fold_key} missing slice {sid}")
        else:
            raise ProtocolError(f"Unsupported scope for {fold_key}: {scope!r}")
        if field_name not in entry:
            raise ProtocolError(f"{fold_key} missing required {field_name}")
        val = entry[field_name]
        if type(val) not in (int, float) or not math.isfinite(val):
            raise ProtocolError(f"{fold_key} {field_name} must be finite")
        unit_se = entry.get('unit_se', 0.0)
        if type(unit_se) not in (int, float) or not math.isfinite(unit_se) or unit_se < 0:
            raise ProtocolError(f"{fold_key} unit_se must be finite and >= 0")
        return float(val), float(unit_se)

    def _study_lineage_and_run_stats(self):
        study_id = self.controller.manifest['study_id']
        control_id = self.controller.manifest.get('control_hypothesis_id')
        designs = [
            d for d in (self.controller.store.list('design') or [])
            if d.get('study_id') in {None, study_id}
        ]
        designs_by_id = {d['design_id']: d for d in designs if isinstance(d.get('design_id'), str)}
        control_design_ids = {
            d['design_id'] for d in designs
            if d.get('hypothesis_id') == control_id and isinstance(d.get('design_id'), str)
        }
        if control_id:
            control_design_ids.add('D-' + control_id.removeprefix('H-'))

        executed_dev_designs = set()
        code_revisions_tested = set()
        run_dir = getattr(self.controller, 'run_dir', None)
        for run in (self.controller.store.list('run') or []):
            if run.get('study_id') not in {None, study_id}:
                continue
            run_id = run.get('run_id', '')
            if run_id.startswith('RUN-confirm-') or run_id.startswith('RUN-ext-'):
                continue
            did = run.get('design_id')
            if not did or did in control_design_ids:
                continue
            design = designs_by_id.get(did)
            if design and design.get('hypothesis_id') == control_id:
                continue
            executed_dev_designs.add(did)
            rev_id = run.get('revision_id')
            if isinstance(rev_id, str) and rev_id:
                is_registered_impl = False
                if run_dir is not None:
                    rev_manifest_path = Path(run_dir) / 'revisions' / rev_id / 'revision.json'
                    if rev_manifest_path.is_file():
                        try:
                            rev_manifest = read_json(rev_manifest_path)
                            is_registered_impl = (
                                (rev_manifest.get('identity') or {}).get('kind')
                                == 'registered_implementation_dev'
                            )
                        except Exception:
                            pass
                elif design and not (isinstance(design.get('proposal'), dict) and 'revision_id' in design['proposal']):
                    is_registered_impl = True
                if not is_registered_impl:
                    code_revisions_tested.add(rev_id)

        total_dev_observations = sum(
            1 for obs in (self.controller.store.list('observation') or [])
            if obs.get('study_id') in {None, study_id}
            and str(obs.get('scope', '')).startswith('dev')
            and obs.get('hypothesis_id') != control_id
        )

        parent_map = {}
        for d in designs:
            hid = d.get('hypothesis_id')
            proposal = d.get('proposal')
            if isinstance(hid, str) and isinstance(proposal, dict):
                parent_hid = proposal.get('parent_hypothesis_id')
                if isinstance(parent_hid, str) and parent_hid:
                    parent_map[hid] = parent_hid
        max_depth = 0
        for hid in parent_map:
            depth = 0
            cur = hid
            seen = set()
            while cur in parent_map and cur not in seen:
                seen.add(cur)
                cur = parent_map[cur]
                depth += 1
            if depth > max_depth:
                max_depth = depth

        return {
            'total_dev_designs_tested': len(executed_dev_designs),
            'M': max(1, len(executed_dev_designs)),
            'total_dev_observations': total_dev_observations,
            'code_revisions_tested': len(code_revisions_tested),
            'max_lineage_depth': max_depth,
        }

    def _collect_select_candidates(self, executions, split_info, use_group_mean):
        split_policy = split_info[0]
        scope = self.primary_scope_id()
        metric_key = self._selection_metric()
        annotations = {e.get('observation_id'): e for e in (executions or [])}
        resolved_executions = [
            {**annotations.get(e['observation_id'], {}), **e}
            for e in self._registered_executions()
        ]
        candidates = []
        folds_by_obs = {}
        for execution in resolved_executions:
            hid = execution.get('hypothesis_id')
            if hid not in self.controller.manifest['candidate_hypothesis_ids']:
                continue
            hypothesis = self.controller.store.get('hypothesis', hid)
            observation = self.controller.store.get('observation', execution.get('observation_id', ''))
            if (not observation or observation['hypothesis_id'] != hid or observation['scope'] != scope
                    or observation['hypothesis_version'] != hypothesis['version']):
                continue
            run = self.controller.store.get('run', observation['run_id'])
            if not run or run['status'] != 'succeeded':
                continue
            value = observation['value']
            judgment_ids = []
            if self.protocol:
                judgments = [
                    j for j in self.controller.store.list('judgment')
                    if j['hypothesis_id'] == hid and j['hypothesis_version'] == hypothesis['version']
                    and j['scope'] == scope and observation['observation_id'] in j['observation_refs']
                    and j.get('comparison_artifact') and j.get('evidence')
                ]
                if not judgments:
                    continue
                if split_policy is None:
                    values = [j['evidence'].get(metric_key) for j in judgments]
                    if any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
                        raise ProtocolError('Independent primary selection metric is not finite')
                    if len(set(values)) != 1:
                        raise ProtocolError('Independent primary evidence has contradictory selection metrics')
                    value = values[0]
                judgment_ids = [j['judgment_id'] for j in judgments]
            if split_policy is not None:
                folds_resp = self.load_verified_dev_folds(observation, split_info=split_info)
                folds_by_obs[observation['observation_id']] = folds_resp
                value, _ = self._fold_value_and_unit_se(
                    folds_resp, 'dev_select', scope, use_group_mean
                )
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ProtocolError('Independent primary selection metric is not finite')
            candidates.append({
                **execution,
                'dev_value': value,
                'scope': scope,
                'selection_metric': metric_key,
                'judgment_ids': judgment_ids,
                'hypothesis_version': hypothesis['version'],
                'config': copy.deepcopy(self.controller.manifest['configs'][hid]),
            })
        direction = 1 if self.spec['metric']['direction'] == 'min' else -1
        candidates.sort(key=lambda c: (direction * c['dev_value'], c['hypothesis_id'], c['observation_id']))
        return candidates, folds_by_obs

    def compute_multiplicity_audit(
        self, executions=None, *, _candidates=None, _folds_by_obs=None, _split_info=None
    ):
        """Compute deterministic multiplicity penalty audit on dev_select."""
        mult_cfg = self._multiplicity_config()
        if mult_cfg is None:
            return None
        self.preflight()
        split_info = _split_info if _split_info is not None else self._validate_dev_split()
        if split_info[0] is None:
            raise ProtocolError('multiplicity_penalty requires dev_split_policy to be active')
        grouped_schemas = {'paired-unit-ci/v1', 'paired-unit-ci/v2', 'open-unit-ci/v1', 'figs-grouped-ci/v1'}
        use_group_mean = self.comparison_schema() in grouped_schemas
        scope = self.primary_scope_id()
        stats = self._study_lineage_and_run_stats()
        M = stats['M']
        tau_0 = mult_cfg['tau_0']
        penalty_c = mult_cfg['c']

        if _candidates is None:
            candidates, folds_by_obs = self._collect_select_candidates(
                executions, split_info, use_group_mean
            )
        else:
            candidates = _candidates
            folds_by_obs = _folds_by_obs or {}

        best = candidates[0] if candidates else None
        control_id = self.controller.manifest.get('control_hypothesis_id')
        control_hyp = self.controller.store.get('hypothesis', control_id) if control_id else None
        control_ver = control_hyp['version'] if control_hyp else 1
        baseline_obs = None
        if control_id:
            for obs in (self.controller.store.list('observation') or []):
                if (obs.get('hypothesis_id') == control_id
                        and obs.get('scope') == scope
                        and obs.get('hypothesis_version', 1) == control_ver):
                    run = self.controller.store.get('run', obs.get('run_id', ''))
                    if run and run.get('status') == 'succeeded':
                        baseline_obs = obs
                        break

        if baseline_obs is None:
            return {
                'schema': 'multiplicity-audit/v1',
                **stats,
                'tau_0': tau_0,
                'penalty_c': penalty_c,
                'se_dev': 0.0,
                'tau_eff': tau_0,
                'best_hypothesis_id': best['hypothesis_id'] if best else None,
                'best_improvement': None,
                'abstained': True,
                'reason': 'missing_baseline_dev_select',
            }

        base_folds = self.load_verified_dev_folds(baseline_obs, split_info=split_info)
        base_val, base_unit_se = self._fold_value_and_unit_se(
            base_folds, 'dev_select', scope, use_group_mean
        )

        if best is None:
            return {
                'schema': 'multiplicity-audit/v1',
                **stats,
                'tau_0': tau_0,
                'penalty_c': penalty_c,
                'se_dev': 0.0,
                'tau_eff': tau_0,
                'best_hypothesis_id': None,
                'best_improvement': None,
                'abstained': True,
                'reason': 'no_valid_dev_select_candidates',
            }

        best_obs_id = best['observation_id']
        if best_obs_id in folds_by_obs:
            cand_folds = folds_by_obs[best_obs_id]
        else:
            cand_obs = self.controller.store.get('observation', best_obs_id)
            cand_folds = self.load_verified_dev_folds(cand_obs, split_info=split_info)
        cand_val, cand_unit_se = self._fold_value_and_unit_se(
            cand_folds, 'dev_select', scope, use_group_mean
        )

        direction = 1 if self.spec['metric']['direction'] == 'min' else -1
        effect = (self.protocol or {}).get(
            'effect',
            'relative_' + self.spec['metric']['name'] + '_improvement'
            if self.comparison_schema() in grouped_schemas
            else 'direction_normalized_absolute_metric_difference',
        )
        if isinstance(effect, str) and effect.startswith('relative_'):
            if abs(base_val) <= 1e-12:
                return {
                    'schema': 'multiplicity-audit/v1',
                    **stats,
                    'tau_0': tau_0,
                    'penalty_c': penalty_c,
                    'se_dev': 0.0,
                    'tau_eff': tau_0,
                    'best_hypothesis_id': best['hypothesis_id'],
                    'best_improvement': None,
                    'abstained': True,
                    'reason': 'zero_baseline_denominator',
                }
            best_improvement = (
                (base_val - cand_val) / abs(base_val)
                if direction == 1
                else (cand_val - base_val) / abs(base_val)
            )
            se_dev = math.sqrt(cand_unit_se**2 + base_unit_se**2) / abs(base_val)
        else:
            best_improvement = (base_val - cand_val) if direction == 1 else (cand_val - base_val)
            se_dev = math.sqrt(cand_unit_se**2 + base_unit_se**2)

        tau_eff = tau_0 + penalty_c * se_dev * math.sqrt(math.log(max(M, 1)))
        abstained = bool(best_improvement < tau_eff)
        return {
            'schema': 'multiplicity-audit/v1',
            **stats,
            'tau_0': float(tau_0),
            'penalty_c': float(penalty_c),
            'se_dev': float(se_dev),
            'tau_eff': float(tau_eff),
            'best_hypothesis_id': best['hypothesis_id'],
            'best_improvement': float(best_improvement),
            'abstained': abstained,
            'reason': 'below_multiplicity_threshold' if abstained else 'passed_multiplicity_gate',
        }

    def select_finalist(self, executions=None):
        """Select using replay-verified primary evidence, never model annotations."""
        self.preflight()
        split_info = self._validate_dev_split()
        split_policy = split_info[0]
        grouped_schemas = {'paired-unit-ci/v1', 'paired-unit-ci/v2', 'open-unit-ci/v1', 'figs-grouped-ci/v1'}
        use_group_mean = self.comparison_schema() in grouped_schemas
        scope = self.primary_scope_id()
        metric_key = self._selection_metric()
        candidates, folds_by_obs = self._collect_select_candidates(
            executions, split_info, use_group_mean
        )
        if not candidates:
            return None
        mult_cfg = self._multiplicity_config()
        multiplicity_audit = None
        if mult_cfg is not None:
            multiplicity_audit = self.compute_multiplicity_audit(
                executions, _candidates=candidates, _folds_by_obs=folds_by_obs, _split_info=split_info
            )
            if multiplicity_audit['abstained']:
                return None
        best = candidates[0]
        study_id = self.controller.manifest['study_id']
        receipt = {
            'schema': 'registered-dev-selection/v1',
            'study_id': study_id,
            'protocol_sha256': file_hash(self.project / 'judgment-protocol.json') if self.protocol else None,
            'state_version': self.controller.store.get('study', study_id)['state_version'],
            'hypothesis_id': best['hypothesis_id'],
            'hypothesis_version': best['hypothesis_version'],
            'observation_id': best['observation_id'],
            'scope': scope,
            'selection_metric': metric_key,
            'value': best['dev_value'],
            'candidate_evidence': [
                {
                    'hypothesis_id': candidate['hypothesis_id'],
                    'hypothesis_version': candidate['hypothesis_version'],
                    'observation_id': candidate['observation_id'],
                    'value': candidate['dev_value'],
                }
                for candidate in candidates
            ],
        }
        if split_policy is not None:
            receipt['selection_split'] = 'dev_select'
            receipt['dev_select_value'] = best['dev_value']
        if multiplicity_audit is not None:
            receipt['multiplicity_audit'] = multiplicity_audit
        receipt['receipt_sha256'] = digest(receipt)
        return {**best, 'selection_receipt': receipt}


class OpenRegisteredProjectAdapter(RegisteredProjectAdapter):
    """Project adapter for research-runtime/v3 open code-level hypothesis evolution."""

    def synthesis_policy(self):
        meta = self.spec.get('metadata') if isinstance(self.spec, dict) else None
        if not isinstance(meta, dict) or meta.get('planning_protocol') != OPEN_PLANNING_PROTOCOL:
            raise ProtocolError(f"OpenRegisteredProjectAdapter requires {OPEN_PLANNING_PROTOCOL}")
        raw = meta.get('synthesis_policy')
        if not isinstance(raw, dict):
            raise ProtocolError("research-runtime/v3 requires metadata.synthesis_policy dict")

        registered_code = []
        for entry in self.spec.get('code_files', []):
            norm = portable_path(entry)
            if norm is None:
                raise ProtocolError(f"Invalid code_files path in spec: {entry!r}")
            registered_code.append(norm)
        registered_set = set(registered_code)

        allow_new_files = raw.get('allow_new_files', False)
        if type(allow_new_files) is not bool:
            raise ProtocolError("synthesis_policy.allow_new_files must be a bool")
        max_added_files = raw.get('max_added_files', 0)
        if type(max_added_files) is not int or max_added_files < 0:
            raise ProtocolError("synthesis_policy.max_added_files must be an int >= 0")

        if 'allowed_code_files' in raw:
            raw_allowed = raw['allowed_code_files']
            if not isinstance(raw_allowed, list) or not raw_allowed:
                raise ProtocolError("synthesis_policy.allowed_code_files must be a non-empty list")
            allowed_code_files = []
            for item in raw_allowed:
                norm = portable_path(item)
                if norm is None or not norm.endswith('.py') or norm not in registered_set:
                    raise ProtocolError(
                        f"synthesis_policy.allowed_code_files entry {item!r} must be a normalized relative .py subset of spec['code_files']"
                    )
                if norm not in allowed_code_files:
                    allowed_code_files.append(norm)
        else:
            allowed_code_files = list(dict.fromkeys(registered_code))
        if not allowed_code_files:
            raise ProtocolError("synthesis_policy.allowed_code_files cannot be empty")

        max_patch_bytes = raw.get('max_patch_bytes', 65_536)
        if type(max_patch_bytes) is not int or not (256 <= max_patch_bytes <= 300_000):
            raise ProtocolError("synthesis_policy.max_patch_bytes must be an int in [256, 300000]")

        allow_config_edits = raw.get('allow_config_edits', True)
        if type(allow_config_edits) is not bool:
            raise ProtocolError("synthesis_policy.allow_config_edits must be a bool")

        allowed_config_keys = raw.get('allowed_config_keys', None)
        if allowed_config_keys is not None:
            if (
                not isinstance(allowed_config_keys, list)
                or any(not isinstance(k, str) or not k.strip() for k in allowed_config_keys)
            ):
                raise ProtocolError("synthesis_policy.allowed_config_keys must be a list of non-empty strings or None")
            if '_revision_id' in allowed_config_keys or any(k.startswith('_') for k in allowed_config_keys):
                raise ProtocolError("synthesis_policy.allowed_config_keys forbids '_revision_id' and private keys")
            allowed_config_keys = list(dict.fromkeys(allowed_config_keys))

        evaluator_id = resolve_evaluator(self.spec)
        pack = evaluator_pack(evaluator_id)
        default_req_split = (
            getattr(pack, 'task_shape', None) == ALIGNED_PREDICTION
            and not getattr(pack, 'units_from_data', False)
        )
        require_dev_split = raw.get('require_dev_split', default_req_split)
        if type(require_dev_split) is not bool:
            raise ProtocolError("synthesis_policy.require_dev_split must be a bool")

        mult = self._multiplicity_config()
        return {
            'allowed_code_files': allowed_code_files,
            'allow_new_files': allow_new_files,
            'max_added_files': max_added_files,
            'max_patch_bytes': max_patch_bytes,
            'allow_config_edits': allow_config_edits,
            'allowed_config_keys': allowed_config_keys,
            'require_dev_split': require_dev_split,
            'multiplicity_penalty': mult,
        }

    def preflight(self):
        policy = self.synthesis_policy()
        if policy['require_dev_split'] and self.dev_split_policy() is None:
            raise ProtocolError("research-runtime/v3 requires dev_split_policy when require_dev_split is True")
        return super().preflight()

    def synthesis_policy_summary(self):
        return _public(self.synthesis_policy())

    def multiplicity_summary(self):
        self.preflight()
        audit = self.compute_multiplicity_audit()
        if audit is not None:
            return _public(audit)
        mult = self._multiplicity_config()
        stats = self._study_lineage_and_run_stats()
        return _public({
            'schema': 'multiplicity-audit/v1',
            **stats,
            'tau_0': mult['tau_0'],
            'penalty_c': mult['c'],
        })

    def candidate_space(self):
        candidates = []
        for hid in self.controller.manifest['candidate_hypothesis_ids']:
            hypothesis = self.controller.store.get('hypothesis', hid)
            raw_cfg = self.controller.manifest['configs'][hid]
            clean_cfg = {k: v for k, v in raw_cfg.items() if k != '_revision_id'}
            ver = hypothesis['version']
            design_id = 'D-' + hid.removeprefix('H-') + (f'-v{ver}' if ver > 1 else '')
            design = self.controller.store.get('design', design_id)
            proposal = (design or {}).get('proposal') if isinstance(design, dict) else None
            revision_id = proposal.get('revision_id') if isinstance(proposal, dict) else None
            parent_hid = proposal.get('parent_hypothesis_id') if isinstance(proposal, dict) else None
            candidates.append({
                'hypothesis_id': hid,
                'version': ver,
                'config': _public(clean_cfg),
                'revision_id': revision_id,
                'parent_hypothesis_id': parent_hid,
            })
        return candidates

    def describe(self):
        result = super().describe()
        result['synthesis_policy'] = self.synthesis_policy_summary()
        return _public(result)

    def validate_evolution_proposal(self, proposal, *, parent_files: dict[str, dict], parent_config: dict) -> dict:
        policy = self.synthesis_policy()
        code_edits = proposal.code_edits if hasattr(proposal, 'code_edits') else proposal.get('code_edits')
        if not isinstance(code_edits, (list, tuple)) or not code_edits:
            err = ProtocolError("evolve_hypothesis requires non-empty code_edits")
            err.details = [{'path': 'action.code_edits', 'rule': 'too_short'}]
            raise err

        allowed_set = set(policy['allowed_code_files'])
        registered_set = {portable_path(p) for p in self.spec.get('code_files', [])}
        seen_paths = set()
        added_count = 0
        total_bytes = 0
        parent_changed = False
        resulting = {name: item['content'] for name, item in parent_files.items()}

        for edit in code_edits:
            raw_path = edit.path if hasattr(edit, 'path') else edit.get('path')
            replacement = edit.replacement if hasattr(edit, 'replacement') else edit.get('replacement')
            orig_sha = edit.original_sha256 if hasattr(edit, 'original_sha256') else edit.get('original_sha256')
            norm = portable_path(raw_path)
            if norm is None or not norm.endswith('.py'):
                err = ProtocolError(f"Invalid code edit path: {raw_path!r}")
                err.details = [{'path': 'action.code_edits', 'rule': 'invalid_code_path'}]
                raise err
            if norm in seen_paths:
                err = ProtocolError(f"Duplicate code edit path: {norm!r}")
                err.details = [{'path': 'action.code_edits', 'rule': 'duplicate_code_path'}]
                raise err
            seen_paths.add(norm)
            if not isinstance(replacement, str) or not replacement.strip():
                err = ProtocolError(f"CodeEdit replacement cannot be empty: {norm!r}")
                err.details = [{'path': 'action.code_edits', 'rule': 'empty_code_change'}]
                raise err
            try:
                compile(replacement, norm, 'exec')
            except SyntaxError as exc:
                err = ProtocolError(f"CodeEdit Python syntax error: {norm}:{exc.lineno}")
                err.details = [{'path': 'action.code_edits', 'rule': 'python_syntax_error'}]
                raise err from None

            if norm in parent_files:
                if norm not in allowed_set:
                    err = ProtocolError(f"CodeEdit path {norm!r} is not in synthesis_policy.allowed_code_files")
                    err.details = [{'path': 'action.code_edits', 'rule': 'disallowed_code_file'}]
                    raise err
                if orig_sha is not None and orig_sha != parent_files[norm]['sha256']:
                    err = ProtocolError(f"CodeEdit original_sha256 mismatch for {norm!r}")
                    err.details = [{'path': 'action.code_edits', 'rule': 'original_sha256_mismatch'}]
                    raise err
                before_parent = parent_files[norm]['content']
            else:
                if not policy['allow_new_files']:
                    err = ProtocolError(f"New code file {norm!r} is disallowed by synthesis_policy")
                    err.details = [{'path': 'action.code_edits', 'rule': 'disallowed_code_file'}]
                    raise err
                added_count += 1
                if added_count > policy['max_added_files']:
                    err = ProtocolError("Added code files exceed synthesis_policy.max_added_files")
                    err.details = [{'path': 'action.code_edits', 'rule': 'max_added_files_exceeded'}]
                    raise err
                if orig_sha is not None:
                    err = ProtocolError("New file original_sha256 must be null")
                    err.details = [{'path': 'action.code_edits', 'rule': 'new_file_sha256_must_be_null'}]
                    raise err
                before_parent = ''

            total_bytes += len(replacement.encode('utf-8'))
            if changed_statement_lines(before_parent, replacement):
                parent_changed = True
            resulting[norm] = replacement

        if total_bytes > policy['max_patch_bytes']:
            err = ProtocolError("Total code patch bytes exceed synthesis_policy.max_patch_bytes")
            err.details = [{'path': 'action.code_edits', 'rule': 'max_patch_bytes_exceeded'}]
            raise err

        baseline_changed = False
        for name, content in resulting.items():
            baseline_content = (
                (self.project / name).read_text(encoding='utf-8')
                if name in registered_set
                else ''
            )
            if changed_statement_lines(baseline_content, content):
                baseline_changed = True
                break

        if not parent_changed or not baseline_changed:
            err = ProtocolError("CodeRevision 必须包含至少一行可执行语句改动 (changed_statement_lines > 0)")
            err.details = [{'path': 'action.code_edits', 'rule': 'empty_code_change'}]
            raise err

        clean_parent_config = {
            k: v for k, v in (parent_config or {}).items() if k != '_revision_id'
        }
        overrides = (
            proposal.config_overrides
            if hasattr(proposal, 'config_overrides')
            else proposal.get('config_overrides')
        )
        if overrides is not None:
            if not policy['allow_config_edits']:
                err = ProtocolError("config_overrides is disabled by synthesis_policy")
                err.details = [{'path': 'action.config_overrides', 'rule': 'config_edits_disabled'}]
                raise err
            if not isinstance(overrides, dict) or not overrides:
                err = ProtocolError("config_overrides must be a non-empty dict when provided")
                err.details = [{'path': 'action.config_overrides', 'rule': 'invalid_config_overrides'}]
                raise err

            def _check_override_keys(value):
                if isinstance(value, dict):
                    for k, v in value.items():
                        if not isinstance(k, str) or not k.strip() or k == '_revision_id' or k.startswith('_'):
                            err = ProtocolError("config_overrides contains forbidden or private key")
                            err.details = [{'path': 'action.config_overrides', 'rule': 'forbidden_config_key'}]
                            raise err
                        _check_override_keys(v)
                elif isinstance(value, (list, tuple)):
                    for item in value:
                        _check_override_keys(item)

            _check_override_keys(overrides)
            try:
                _public(overrides)
            except ProtocolError:
                err = ProtocolError("config_overrides contains private field or absolute path")
                err.details = [{'path': 'action.config_overrides', 'rule': 'forbidden_config_key'}]
                raise
            if policy['allowed_config_keys'] is not None:
                allowed_cfg_keys = set(policy['allowed_config_keys'])
            else:
                allowed_cfg_keys = {
                    k
                    for cfg in [self.spec.get('baseline', {}), *self.spec.get('candidates', [])]
                    if isinstance(cfg, dict)
                    for k in cfg.keys()
                }
            if not set(overrides.keys()) <= allowed_cfg_keys:
                err = ProtocolError("config_overrides contains key not in allowed_config_keys")
                err.details = [{'path': 'action.config_overrides', 'rule': 'disallowed_config_key'}]
                raise err
            merged_config = {**clean_parent_config, **copy.deepcopy(overrides)}
        else:
            merged_config = copy.deepcopy(clean_parent_config)

        if not isinstance(merged_config, dict) or not merged_config:
            err = ProtocolError("Merged candidate config must be a non-empty JSON dict")
            err.details = [{'path': 'action.config_overrides', 'rule': 'invalid_config_overrides'}]
            raise err
        try:
            encoded_cfg = canonical(merged_config).encode('utf-8')
        except (TypeError, ValueError) as exc:
            err = ProtocolError(f"Merged candidate config is not canonical JSON: {exc}")
            err.details = [{'path': 'action.config_overrides', 'rule': 'invalid_config_overrides'}]
            raise err from None
        if len(encoded_cfg) > 16_000:
            err = ProtocolError("Merged candidate config exceeds 16000 byte cap")
            err.details = [{'path': 'action.config_overrides', 'rule': 'config_too_large'}]
            raise err

        return {
            'merged_config': merged_config,
            'total_patch_bytes': total_bytes,
            'added_files': added_count,
        }


def project_adapter_for(controller):
    """Instantiate RegisteredProjectAdapter or OpenRegisteredProjectAdapter per planning_protocol."""
    project = Path(controller.project)
    spec = read_json(project / 'experiment.json')
    planning_protocol = (spec.get('metadata') or {}).get('planning_protocol')
    if planning_protocol == OPEN_PLANNING_PROTOCOL:
        return OpenRegisteredProjectAdapter(controller)
    return RegisteredProjectAdapter(controller)
