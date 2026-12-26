"""Research planning through Pydantic AI tool output and one correction.

The agent owns structured tool calls, validation feedback and the single retry.
This module keeps the research budget, cancellation deadline and independent
action check. It does not execute experiments or score evidence.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import threading
from typing import Any, ClassVar
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict

from ..core import ProtocolError, canonical, digest
from ..chat import request_output_limits
from ..request_lifecycle import RequestFailure, RequestLimits
from .logical_operation import DEFAULT_MAX_UNSENT_RETRIES, LogicalOperation
from .pydantic_http import (
    DEFAULT_BACKOFF_BASE_SECONDS,
    DEFAULT_BACKOFF_JITTER_RATIO,
    DEFAULT_BACKOFF_MAX_SECONDS,
    build_openai_client,
)

_TOOLS = ('execute_candidate', 'stop_planning', 'revise_hypothesis')
_TRANSPORT_CATEGORIES = frozenset({
    'connect_timeout', 'read_timeout', 'total_timeout', 'cancelled',
    'authentication_or_permission', 'provider_quota_exhausted', 'temporary_service',
    'output_truncated', 'stream_interrupted', 'connection_failure',
    'incompatible_request', 'response_size_limit', 'request_budget_exhausted',
    'usage_unresolved', 'attempt_budget_exhausted', 'usage_accounting_failure',
    'request_recovery_blocked',
})
class ProposalEnvelope(BaseModel):
    """Loose tool payload. Action rules are applied after the provider text is stored."""

    model_config = ConfigDict(extra='allow')
    action: Any = None
    assessment: Any = None


def _inline_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve local #$defs references so outer TypeAdapter schema generation never hits missing $defs."""
    defs = schema.get('$defs') or {}

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get('$ref')
            if isinstance(ref, str) and ref.startswith('#/$defs/'):
                name = ref[len('#/$defs/'):]
                if name in defs:
                    base = resolve(copy.deepcopy(defs[name]))
                    extra = {k: resolve(v) for k, v in node.items() if k != '$ref'}
                    return {**base, **extra}
            return {k: resolve(v) for k, v in node.items() if k != '$defs'}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    return resolve(copy.deepcopy(schema))


class _ExecuteCandidateTool(ProposalEnvelope):
    _tool_name: ClassVar[str] = 'execute_candidate'

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict[str, Any]:
        from ..research.runtime_protocol import action_tool_schemas
        return _inline_defs(action_tool_schemas()[cls._tool_name])


class _ReviseHypothesisTool(ProposalEnvelope):
    _tool_name: ClassVar[str] = 'revise_hypothesis'

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict[str, Any]:
        from ..research.runtime_protocol import action_tool_schemas
        return _inline_defs(action_tool_schemas()[cls._tool_name])


class _StopPlanningTool(ProposalEnvelope):
    _tool_name: ClassVar[str] = 'stop_planning'

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict[str, Any]:
        from ..research.runtime_protocol import action_tool_schemas
        return _inline_defs(action_tool_schemas()[cls._tool_name])


class _EvolveHypothesisTool(ProposalEnvelope):
    _tool_name: ClassVar[str] = 'evolve_hypothesis'

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict[str, Any]:
        from ..research.runtime_protocol import v3_action_tool_schemas
        return _inline_defs(v3_action_tool_schemas()[cls._tool_name])


_TOOL_MODELS = {
    'execute_candidate': _ExecuteCandidateTool,
    'revise_hypothesis': _ReviseHypothesisTool,
    'stop_planning': _StopPlanningTool,
}
_TOOL_DESCRIPTIONS = {
    'execute_candidate': 'Propose executing one unexecuted registered candidate. Omit hypothesis_id and revision.',
    'revise_hypothesis': 'Propose appending a revised hypothesis version for an unexecuted candidate using prior dev evidence_refs. Omit candidate_id.',
    'stop_planning': 'Stop planning further experiments. Uses only kind, rationale, and evidence_refs; omit candidate_id, hypothesis_id, and revision.',
}
_V3_TOOLS = ('execute_candidate', 'evolve_hypothesis', 'stop_planning')
_V3_TOOL_MODELS = {
    'execute_candidate': _ExecuteCandidateTool,
    'evolve_hypothesis': _EvolveHypothesisTool,
    'stop_planning': _StopPlanningTool,
}
_V3_TOOL_DESCRIPTIONS = {
    'execute_candidate': _TOOL_DESCRIPTIONS['execute_candidate'],
    'evolve_hypothesis': (
        'Propose an evolved hypothesis with substantive Python code edits '
        '(changed_statement_lines > 0), citing verified dev OBS-* and DIAG-* refs.'
    ),
    'stop_planning': _TOOL_DESCRIPTIONS['stop_planning'],
}


def _endpoint(base_url):
    parsed = urlparse(base_url)
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}):
        raise ProtocolError('模型地址必须是 HTTPS，或本机 HTTP')
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ProtocolError('模型地址不能含凭据、查询参数或 fragment')
    return base_url


def _cause_with_category(error):
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        category = getattr(current, 'category', None)
        if category in _TRANSPORT_CATEGORIES and isinstance(current, ProtocolError):
            return current
        current = current.__cause__ or current.__context__
    return None


def _instructions(*, is_v3: bool = False):
    if is_v3:
        from ..research.runtime_protocol import v3_action_tool_schemas
        return (
            'Call exactly one registered tool. Each tool uses its registered action schema and optional assessment. '
            'action.kind must equal the called tool name and must use only the allowed field names in that tool schema '
            '(stop_planning omits candidate_id, hypothesis_id, and revision). '
            'Use only identifiers present in the user context.\n'
            + json.dumps(v3_action_tool_schemas(), ensure_ascii=False, sort_keys=True)
        )
    from ..research.runtime_protocol import decision_schema
    return (
        'Call exactly one registered tool. Each tool uses its registered action schema and optional assessment. '
        'action.kind must equal the called tool name and must use only the allowed field names in that tool schema '
        '(stop_planning omits candidate_id, hypothesis_id, and revision). '
        'Use only identifiers present in the user context.\n'
        + json.dumps(decision_schema(), ensure_ascii=False, sort_keys=True)
    )


def _retry_message(error):
    details = list(getattr(error, 'details', None) or [{'path': 'action', 'rule': 'registered_action_or_evidence'}])
    if any(item.get('rule') == 'union_tag_not_found' for item in details):
        details.append({'path': 'action.kind', 'rule': 'required'})
    return canonical(details)


class _StreamingChatModel:
    """Build after pydantic-ai imports so the offline package check stays local."""

    def __new__(cls, model_name, *, provider, observer, allow_tool_forcing=True, registered_tools=None):
        from pydantic_ai.messages import ToolCallPart
        from pydantic_ai.models.openai import OpenAIChatModel
        allowed_tools = set(_TOOLS if registered_tools is None else registered_tools)

        class StreamingOpenAIChatModel(OpenAIChatModel):
            def __init__(self):
                super().__init__(model_name, provider=provider)
                self._observer = observer
                self._allow_tool_forcing = allow_tool_forcing
                self._registered_tools = allowed_tools

            def _supports_tool_forcing(self, model_settings, model_request_parameters):
                if not self._allow_tool_forcing:
                    return False
                return super()._supports_tool_forcing(model_settings, model_request_parameters)

            async def request(self, messages, model_settings, model_request_parameters):
                async with self.request_stream(messages, model_settings, model_request_parameters) as streamed:
                    async for _event in streamed:
                        pass
                    response = streamed.get()
                names = [part.tool_name for part in response.parts if isinstance(part, ToolCallPart)]
                self._observer(response, names)
                from ..research.runtime_protocol import _payload
                for part in response.parts:
                    if (
                        isinstance(part, ToolCallPart)
                        and isinstance(part.args, str)
                        and part.tool_name in self._registered_tools
                    ):
                        try:
                            parsed = _payload(part.args)
                        except ProtocolError as err:
                            part.args = {
                                '__raw_json_error__': list(
                                    getattr(err, 'details', None) or [{'path': '$', 'rule': 'json_invalid'}]
                                )
                            }
                        else:
                            if not isinstance(parsed, dict):
                                part.args = {'__raw_json_error__': [{'path': '$', 'rule': 'dict_type'}]}
                            elif '__raw_json_error__' in parsed:
                                # The sentinel is reserved for this interceptor; a model that
                                # supplies it is spoofing a parser error and must not get its
                                # own path/rule text echoed back into errors or feedback.
                                part.args = {
                                    '__raw_json_error__': [{'path': '$', 'rule': 'extra_forbidden'}]
                                }
                return response

        return StreamingOpenAIChatModel()


class PydanticPlannerClient:
    """One logical planning request: at most the original call and one correction."""

    tool_names = _TOOLS
    tool_models = _TOOL_MODELS
    tool_descriptions = _TOOL_DESCRIPTIONS
    use_repair_feedback = True

    def __init__(self, base_url, model, *, api_key=None, request_budget=None,
                 diagnostics_dir=None, request_limits=None, inner_transport=None,
                 max_transport_retries: int = DEFAULT_MAX_UNSENT_RETRIES,
                 backoff_base: float = DEFAULT_BACKOFF_BASE_SECONDS,
                 backoff_max: float = DEFAULT_BACKOFF_MAX_SECONDS,
                 backoff_jitter: float = DEFAULT_BACKOFF_JITTER_RATIO):
        self.base_url = _endpoint(base_url)
        self.model = model
        self.api_key = api_key if api_key is not None else os.environ.get('POPPER_API_KEY')
        if not self.api_key:
            raise ProtocolError('请通过 POPPER_API_KEY 环境变量提供 key')
        self.request_budget = request_budget
        self.diagnostics_dir = diagnostics_dir
        self.request_limits = request_limits or RequestLimits()
        self.inner_transport = inner_transport
        self.max_transport_retries = max_transport_retries
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.backoff_jitter = backoff_jitter

    def decide(self, context, *, validate_action, on_event=None, logical_request_id=None,
               cancel_event=None, on_progress=None):
        try:
            from pydantic_ai import Agent, ModelRetry, ToolOutput
        except ImportError as error:
            raise ProtocolError('研究规划需要安装 pydantic-ai-slim[openai]') from error
        return asyncio.run(self._decide(
            context, validate_action=validate_action, on_event=on_event or (lambda _event: None),
            logical_request_id=logical_request_id, cancel_event=cancel_event, on_progress=on_progress,
            agent_type=Agent, retry_type=ModelRetry, tool_output=ToolOutput))

    async def _decide(self, context, *, validate_action, on_event, logical_request_id,
                      cancel_event, on_progress, agent_type, retry_type, tool_output):
        is_v3 = bool(
            isinstance(context, dict)
            and (
                context.get('planning_protocol') == 'research-runtime/v3'
                or (
                    isinstance(context.get('action_surface'), dict)
                    and context['action_surface'].get('evolve_hypothesis')
                )
            )
        )
        is_custom_parser = hasattr(self, 'parse_action')
        has_custom_names = (
            'tool_names' in self.__dict__
            or any('tool_names' in cls.__dict__ for cls in type(self).__mro__ if cls is not PydanticPlannerClient)
        )
        has_custom_models = (
            'tool_models' in self.__dict__
            or any('tool_models' in cls.__dict__ for cls in type(self).__mro__ if cls is not PydanticPlannerClient)
        )
        has_custom_descriptions = (
            'tool_descriptions' in self.__dict__
            or any('tool_descriptions' in cls.__dict__ for cls in type(self).__mro__ if cls is not PydanticPlannerClient)
        )
        if is_v3 and not is_custom_parser:
            tool_names = getattr(self, 'tool_names', _TOOLS) if has_custom_names else _V3_TOOLS
            tool_models = getattr(self, 'tool_models', _TOOL_MODELS) if has_custom_models else _V3_TOOL_MODELS
            tool_descriptions = (
                getattr(self, 'tool_descriptions', _TOOL_DESCRIPTIONS)
                if has_custom_descriptions
                else _V3_TOOL_DESCRIPTIONS
            )
        else:
            tool_names = getattr(self, 'tool_names', _TOOLS)
            tool_models = (
                getattr(self, 'tool_models', _TOOL_MODELS)
                if (not is_custom_parser or has_custom_models)
                else {}
            )
            tool_descriptions = (
                getattr(self, 'tool_descriptions', _TOOL_DESCRIPTIONS)
                if (not is_custom_parser or has_custom_descriptions)
                else {}
            )
        runtime_tools = set(_V3_TOOLS) if (is_v3 and not is_custom_parser) else set(_TOOLS)
        operation = LogicalOperation(logical_request_id, max_attempts=2,
                                     max_unsent_retries=self.max_transport_retries,
                                     limits=self.request_limits,
                                     cancel_event=cancel_event)
        client, transport = build_openai_client(
            api_key=self.api_key, base_url=self.base_url, operation=operation,
            request_budget=self.request_budget, inner_transport=self.inner_transport,
            diagnostics_dir=self.diagnostics_dir,
            on_progress=on_progress, on_event=None,
            backoff_base=self.backoff_base, backoff_max=self.backoff_max,
            backoff_jitter=self.backoff_jitter)
        state = {'error': None, 'payload': None, 'seen': set(), 'pending': []}
        pending_lock = threading.Lock()

        def emit(kind, **extra):
            event_tag = extra.pop('event_tag', None)
            attempt = transport.last_attempt
            attempt_index = attempt.attempt_index if attempt is not None else 0
            event_id = digest({'kind': kind, 'logical_request_id': operation.key, 'attempt': attempt_index})
            if event_tag is not None:
                with pending_lock:
                    collides = (kind, event_id) in state['seen']
                if collides:
                    event_id = digest({
                        'kind': kind,
                        'logical_request_id': operation.key,
                        'attempt': attempt_index,
                        'tag': event_tag,
                    })
            event = {'kind': kind, 'event_id': event_id, 'attempt_index': attempt_index,
                     'logical_request_id': operation.key, **extra}
            if kind == 'model_response_rejected':
                event.setdefault('consumed_send', attempt_index >= 1)
                event.setdefault('correction_attempt', attempt_index > 1)
                action = (state.get('payload') or {}).get('action') or {}
                if isinstance(action, dict) and action.get('kind'):
                    event.setdefault('action_kind', action['kind'])
                for item in list(event.get('details') or []):
                    if isinstance(item, dict) and item.get('action_kind'):
                        event.setdefault('action_kind', item['action_kind'])
                        break
            if kind in {'model_response_received', 'model_response_rejected'} and attempt is not None:
                response = attempt.snapshot(api_key=self.api_key).get('raw_response') or ''
                event.setdefault('response_sha256', digest(response))
                if kind == 'model_response_received':
                    event['response'] = response
            with pending_lock:
                if (kind, event_id) in state['seen']:
                    return
                state['seen'].add((kind, event_id))
                state['pending'].append(event)

        def flush():
            # Tool validation can run off the caller thread. SQLite receipts are written
            # only after control returns to the thread that opened the research store.
            with pending_lock:
                events = list(state['pending'])
                state['pending'].clear()
            for event in events:
                on_event(event)

        def observe(_response, names):
            emit('model_response_received')
            if not names:
                emit('model_response_rejected', details=[{'path': 'action', 'rule': 'parseable_registered_tool'}])
            elif any(name not in tool_names for name in names):
                emit('model_response_rejected', details=[{'path': 'tool', 'rule': 'registered_tool'}])

        from pydantic_ai.providers.openai import OpenAIProvider
        limits = request_output_limits(self.base_url, self.model)
        model = _StreamingChatModel(
            self.model, provider=OpenAIProvider(openai_client=client), observer=observe,
            allow_tool_forcing='thinking_budget' not in limits, registered_tools=tool_names)
        settings = None
        if 'thinking_budget' in limits:
            settings = {
                'max_tokens': limits['max_completion_tokens'],
                'extra_body': {'enable_thinking': limits['enable_thinking'],
                               'thinking_budget': limits['thinking_budget']},
            }
        agent = agent_type(
            model,
            output_type=[
                tool_output(
                    tool_models.get(name, ProposalEnvelope),
                    name=name,
                    strict=False,
                    max_retries=1,
                    description=tool_descriptions.get(name, 'Propose this registered research action.'),
                )
                for name in tool_names
            ],
            retries=1,
            model_settings=settings,
            instructions=self.instructions() if hasattr(self, 'instructions') else _instructions(is_v3=is_v3))

        @agent.output_validator
        async def _validate(ctx, output: ProposalEnvelope) -> ProposalEnvelope:
            # Async validators stay on the caller's event-loop thread. A sync
            # validator is offloaded by Pydantic AI and cannot read its SQLite
            # research session safely.
            state['error'] = None
            tool_name = getattr(ctx, 'tool_name', None) or getattr(type(output), '_tool_name', None)
            extra_fields = dict(output.model_extra or {})
            if output.action is not None:
                raw_args: dict[str, Any] = {'action': output.action, 'assessment': output.assessment, **extra_fields}
            elif extra_fields:
                raw_args = {**extra_fields}
                if output.assessment is not None:
                    raw_args['assessment'] = output.assessment
            elif output.assessment is not None:
                raw_args = {'assessment': output.assessment}
            else:
                raw_args = {}
            raw_kind = (
                raw_args['action'].get('kind')
                if isinstance(raw_args.get('action'), dict)
                else raw_args.get('kind')
            )
            allowed_kinds = set(tool_names) | runtime_tools
            safe_action_kind = (
                raw_kind if isinstance(raw_kind, str) and raw_kind in allowed_kinds
                else (tool_name if isinstance(tool_name, str) and tool_name in allowed_kinds else None)
            )
            effective_tool = tool_name if isinstance(tool_name, str) else (safe_action_kind or '')
            use_runtime_protocol = (effective_tool in runtime_tools) and not is_custom_parser
            try:
                from ..research.runtime_protocol import _protocol_error, normalize_tool_payload, parse_action
                if (
                    '__raw_json_error__' in extra_fields
                    and len(extra_fields) == 1
                    and output.action is None
                    and output.assessment is None
                ):
                    raw_err = extra_fields['__raw_json_error__']
                    details = (
                        [
                            {'path': item['path'], 'rule': item['rule']}
                            for item in raw_err
                            if isinstance(item, dict) and 'path' in item and 'rule' in item
                        ]
                        if isinstance(raw_err, list) else []
                    )
                    raise _protocol_error(details or [{'path': '$', 'rule': 'json_invalid'}])
                if use_runtime_protocol:
                    payload = normalize_tool_payload(
                        effective_tool, raw_args, allowed_tools=runtime_tools
                    )
                    action = parse_action(payload['action'], allow_evolve=is_v3)
                else:
                    if isinstance(output.action, dict):
                        if set(raw_args) - {'action', 'assessment'}:
                            err = ProtocolError('Runtime protocol validation failed')
                            err.details = [{'path': '<unknown>', 'rule': 'extra_forbidden'}]
                            raise err
                        payload = {'action': dict(output.action), 'assessment': output.assessment}
                    elif output.action is not None:
                        err = ProtocolError('Runtime protocol validation failed')
                        err.details = [{'path': 'action', 'rule': 'dict_type'}]
                        raise err
                    elif extra_fields:
                        flat_action = dict(extra_fields)
                        if effective_tool and 'kind' not in flat_action:
                            flat_action['kind'] = effective_tool
                        payload = {'action': flat_action, 'assessment': output.assessment}
                    else:
                        err = ProtocolError('Runtime protocol validation failed')
                        err.details = [{'path': 'action', 'rule': 'missing'}]
                        raise err
                    action = (
                        self.parse_action(payload['action'])
                        if is_custom_parser
                        else parse_action(payload['action'])
                    )
                if action.kind not in tool_names:
                    raise ProtocolError('Runtime protocol validation failed')
                validate_action(action)
            except ProtocolError as error:
                state['error'] = error
                if use_runtime_protocol and getattr(self, 'use_repair_feedback', True):
                    from ..research.runtime_protocol import format_repair_feedback
                    feedback = format_repair_feedback(error, action_kind=safe_action_kind, context=context)
                    details = list(feedback['validation_errors'])
                    emit('model_response_rejected', details=details, action_kind=safe_action_kind)
                    raise retry_type(canonical(feedback)) from None
                retry_text = _retry_message(error)
                details = json.loads(retry_text)
                if isinstance(details, list) and safe_action_kind:
                    for item in details:
                        if isinstance(item, dict):
                            item.setdefault('action_kind', safe_action_kind)
                emit('model_response_rejected', details=details, action_kind=safe_action_kind)
                raise retry_type(retry_text) from None
            state['payload'] = payload
            emit('model_output_accepted', action_kind=action.kind)
            return output

        try:
            await agent.run(canonical(context))
            if state['payload'] is None:
                raise ProtocolError('模型没有返回已接受的研究动作')
            return state['payload']
        except Exception as error:
            transport_error = error if getattr(error, 'category', None) in _TRANSPORT_CATEGORIES else _cause_with_category(error)
            if transport_error is not None and state['payload'] is None:
                raise transport_error from None
            if state['error'] is not None:
                state['error'].category = getattr(state['error'], 'category', None) or 'action_contract_rejected'
                raise state['error'] from None
            # Pydantic AI raises UnexpectedModelBehavior for unparseable tool calls after
            # the stream has already been persisted. Treat that as a contract rejection so
            # the research loop can freeze any completed finalist instead of aborting raw.
            if state['payload'] is None and (
                    type(error).__name__ == 'UnexpectedModelBehavior'
                    or type(error).__module__.startswith('pydantic_ai')):
                mapped = ProtocolError('模型输出无法按已注册动作解析')
                mapped.category = 'action_contract_rejected'
                mapped.details = [{'path': 'action', 'rule': 'parseable_registered_tool'}]
                emit('model_response_rejected', details=mapped.details)
                raise mapped from None
            raise
        finally:
            flush()
            operation.close()
            await client.close()


__all__ = ['PydanticPlannerClient', 'ProposalEnvelope']
