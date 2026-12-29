import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  fetchState,
  fetchWorkspace,
  fetchCampaign,
  fetchResearch,
  fetchChat,
  postChat,
  cancelChatTurn,
  retryChatTurn,
  steerChatTurn,
  setSessionTokenBudget,
  setSessionCostBudget,
  createChatSession,
  selectChatSession,
  approveAndExecuteTool,
  executeApprovedTool,
  rejectTool,
  cancelTool,
  continueAfterTools,
  postAction,
  adjudicate,
  subscribeEvents,
  postWorkspaceOp,
  fetchSessionIndex,
  updateSessionMetadata,
  type Campaign,
  type ResearchRunState,
  type ResearchState,
} from './api'
import { fetchWorkbenchOverview, type WorkbenchOverview } from './apiWorkbench'
import type { ChatState, DrilldownTarget, ExperimentState, PopperState, Workspace } from './types'
import { GateView } from './components/GateView'
import { EnvView } from './components/EnvView'
import { ActivityView } from './components/ActivityView'
import { ReviewApprovalView } from './components/ReviewApprovalView'
import { LitView } from './components/LitView'
import { LoopView } from './components/LoopView'
import { CampaignView } from './components/CampaignView'
import { EditorView } from './components/EditorView'
import { CodeEditorView } from './components/CodeEditorView'
import { TaskHistory } from './components/TaskHistory'
import { MaterializeDialog } from './components/MaterializeDialog'
import { MetricBars, type BarPoint } from './components/charts'
import { AgentChatPane, type SlashCommandId } from './components/AgentChatPane'
import { WorkbenchShell } from './components/WorkbenchShell'
import { PanelBoundary } from './components/PanelBoundary'
import { StudioApp } from './components/StudioApp'
import { CommandPalette, type CommandItem } from './components/CommandPalette'
import { LiteratureGraphView } from './components/LiteratureGraphView'
import { SwarmDebateView } from './components/SwarmDebateView'
import { MechanismPaperView } from './components/MechanismPaperView'
import { FileEmptyState } from './components/FileTree'
import {
  BoundManuscriptPanel,
  EntityPanel,
  EvidencePanel,
  JobPanel,
  ManuscriptsBrowser,
  RunLogPanel,
} from './components/ResearchResources'
import { ReproductionView } from './components/ReproductionView'
import { ToolAuditView } from './components/ToolAuditView'
import { ToolDiffPanel } from './components/ToolDiffPanel'
import { useChatRequests } from './useChatRequests'
import {
  researchForProject,
  type InspectorItem,
  type WorkbenchMode,
  type WorkbenchResource,
  type WorkbenchTheme,
} from './workbench'
import { toolCallDiff } from './toolCallDiff'
import type { SessionIndex, SessionSummary } from './sessionNavigation'
import { useConfirmation } from './components/ConfirmProvider'

function isExperiment(state: PopperState['state']): state is ExperimentState {
  return (state as ExperimentState).spec != null
}

function drilldownToInspectorItem(target: DrilldownTarget, run: ResearchRunState): InspectorItem {
  const sources = run.evidence_sources
  if (target.kind === 'observation') {
    const obs = sources?.observations?.[target.id]
    return {
      kind: 'obs',
      id: target.id,
      title: '实验观测回执',
      value: obs?.value ?? null,
      unit: obs?.unit ?? null,
      uncertainty: obs?.uncertainty ?? null,
      scope: obs?.scope ?? null,
      runId: obs?.run_id ?? null,
      artifactSha256: obs?.artifact_sha256 ?? null,
      receiptIntegrityOk: obs?.receipt_integrity_ok,
      receipt: obs?.receipt_preview ?? null,
      raw: obs,
    }
  }
  if (target.kind === 'revision') {
    return {
      kind: 'rev',
      id: target.id,
      title: '不可变代码修订',
    }
  }
  if (target.kind === 'diagnostic') {
    const diags = run.diagnostics ?? run.evolution_graph?.diagnostics ?? []
    const diag = diags.find((d) => d.diag_id === target.id)
    return {
      kind: 'diag',
      id: target.id,
      title: '开发集误差归因诊断',
      sourceSplit: diag?.source_split ?? 'dev_diag',
      hypothesisId: diag?.hypothesis_id ?? null,
      hypothesisVersion: diag?.hypothesis_version ?? null,
      residualQuantiles: diag?.residual_quantiles as Record<string, number | string | undefined> | null | undefined,
      worstSubgroups: diag?.worst_subgroups as Array<Record<string, unknown>> | undefined,
      featureSignals: diag?.feature_error_signals as Array<Record<string, unknown>> | undefined,
      executionFailure: diag?.execution_failure_mode ?? null,
      raw: diag,
    }
  }
  if (target.kind === 'fulltext') {
    const ft = sources?.fulltext?.find((item) => item.id === target.id)
    return {
      kind: 'ft',
      id: target.id,
      title: ft?.title || '原文摘录溯源',
      paperId: ft?.paper_id ?? null,
      quote: ft?.excerpt ?? null,
      charStart: ft?.char_offset ?? null,
      page: ft?.page ?? null,
      spanSha256: ft?.text_sha256 ?? null,
      verifiedFulltext: true,
      identifier: ft?.identifier ?? null,
      raw: ft,
    }
  }
  if (target.kind === 'literature' || target.kind === 'scoop') {
    const lit =
      target.kind === 'literature'
        ? sources?.literature?.find((item) => item.id === target.id)
        : sources?.scoop?.find((item) => item.id === target.id)
    return {
      kind: 'citation',
      id: target.id,
      title: lit?.title || '文献引用溯源',
      source: lit?.source ?? target.kind,
      excerpt: lit?.excerpt ?? null,
      verifiedFulltext: target.kind === 'scoop' ? (lit as { verified_fulltext?: boolean } | undefined)?.verified_fulltext : undefined,
      identifier: lit?.identifier ?? null,
      raw: lit,
    }
  }
  if (target.kind === 'claim') {
    const bindings = [
      ...(run.live_compiler?.concluded_bindings ?? []),
      ...(run.live_compiler?.live_bindings ?? []),
    ]
    const binding = bindings.find((item) => item.claim_id === target.id || item.binding_id === target.id)
    return {
      kind: 'claim',
      id: target.id,
      title: '科学声明绑定',
      liveness: binding?.liveness ?? null,
      compiledSentence: binding?.compiled_sentence ?? null,
      scientificStatus: binding?.scientific_status ?? binding?.status ?? null,
      effectDisplay:
        binding?.oriented_delta != null
          ? `${binding.oriented_delta}${binding.effect_unit ? ` ${binding.effect_unit}` : ''}`
          : binding?.value != null
            ? `${binding.value}${binding.unit ? ` ${binding.unit}` : ''}`
            : null,
      ci95: binding?.ci95 ?? null,
      scope: binding?.scope ?? null,
      observationRefs: binding?.observation_refs ?? (binding?.observation_id ? [binding.observation_id] : []),
      limitations: binding?.liveness_reasons ?? (binding?.liveness_reason ? [binding.liveness_reason] : []),
      raw: binding,
    }
  }
  // failure_mode
  const failure = run.evolution_graph?.failure_modes?.find((item) => item.pattern_id === target.id)
  return {
    kind: 'diag',
    id: target.id,
    title: '失败谱系模式',
    sourceSplit: failure?.source_split ?? 'dev',
    hypothesisId: failure?.hypothesis_id ?? null,
    hypothesisVersion: failure?.hypothesis_version ?? null,
    executionFailure: failure
      ? {
          error_type: failure.failure_kind,
          stage: failure.source_split,
          reason: failure.pattern?.reason ?? failure.pattern?.detail ?? 'Recorded failure pattern',
        }
      : null,
    raw: failure,
  }
}

function toolCallToInspectorItem(call: ChatState['tool_calls'][number]): InspectorItem {
  const diff = toolCallDiff(call)
  if (diff) {
    return {
      kind: 'rev',
      id: call.call_id,
      title: `${call.tool_name} · 源码差异`,
      diff: diff.diff,
      diffSource: diff.source,
      manifestSha256: diff.proposalSha256 ?? null,
      raw: call,
    }
  }
  const receipt =
    call.result && typeof call.result === 'object' && !Array.isArray(call.result)
      ? (call.result as Record<string, unknown>)
      : { tool_name: call.tool_name, status: call.status, arguments: call.arguments, result: call.result }
  return {
    kind: 'obs',
    id: call.call_id,
    title: call.tool_name,
    value: call.status,
    scope: call.risk,
    runId: call.trace_id,
    receiptIntegrityOk: call.status !== 'failed' && call.status !== 'invalid',
    receipt,
    raw: call,
  }
}

export default function App({ initialMode = 'studio' }: { initialMode?: 'studio' | 'legacy' } = {}) {
  const [viewMode, setViewMode] = useState<'studio' | 'legacy'>(initialMode)

  if (viewMode === 'studio') {
    return (
      <PanelBoundary>
        <StudioApp onOpenLegacyAudit={() => setViewMode('legacy')} />
      </PanelBoundary>
    )
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      {initialMode === 'studio' && (
        <div className="legacy-return-bar">
          <span>专业审计台 · 底层 Study 与工具链视图</span>
          <button type="button" className="mini" onClick={() => setViewMode('studio')}>
            ← 返回 Popper Studio
          </button>
        </div>
      )}
      <div style={{ flex: 1, minHeight: 0 }}>
        <LegacyAuditWorkbench />
      </div>
    </div>
  )
}

function LegacyAuditWorkbench() {
  const [data, setData] = useState<PopperState | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const [workspace, setWorkspace] = useState<Workspace | null>(null)
  const [campaign, setCampaign] = useState<Campaign | null>(null)
  const [researchState, setResearch] = useState<ResearchState | null>(null)
  const [chat, setChat] = useState<ChatState | null>(null)
  const [chatPending, setChatPending] = useState(false)
  const [chatError, setChatError] = useState<string | null>(null)
  const [showMaterialize, setShowMaterialize] = useState(false)
  const [connected, setConnected] = useState(false)
  const [sessionIndex, setSessionIndex] = useState<SessionIndex>({ projects: [] })
  const [indexLoading, setIndexLoading] = useState(true)
  const [indexError, setIndexError] = useState<string | null>(null)
  const [transition, setTransition] = useState<string | null>(null)

  const [activeMode, setActiveMode] = useState<WorkbenchMode>('stream')
  const [mechanismPaperSubTab, setMechanismPaperSubTab] = useState<'mechanism' | 'paper'>('mechanism')
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false)
  const [inspectorItem, setInspectorItem] = useState<InspectorItem | null>(null)
  const [workbenchOverview, setWorkbenchOverview] = useState<WorkbenchOverview | null>(null)

  const navigationLock = useRef(false)
  const contextEpoch = useRef(0)
  const appliedNavigation = useRef(0)
  const indexEpoch = useRef(0)
  const openResourceRef = useRef<((resource: WorkbenchResource) => void) | null>(null)
  const confirm = useConfirmation()
  const currentContext = useRef({ root: workspace?.current_root, session: chat?.session_id })
  currentContext.current = { root: workspace?.current_root, session: chat?.session_id }
  const runningTurn = chat?.turns.find((turn) => turn.status === 'running') ?? null
  const effectiveChatPending = !!transition || chatPending || runningTurn !== null
  const requestChatHook = useChatRequests(
    workspace?.current_root,
    chat?.session_id,
    setChat,
    setChatError,
    setChatPending,
  )
  const requestChat: typeof requestChatHook = (operation, selecting, reportError) => {
    if (navigationLock.current) return Promise.resolve(false)
    const epoch = contextEpoch.current
    const origin = { ...currentContext.current }
    return requestChatHook(
      async () => {
        const result = await operation()
        if (
          epoch !== contextEpoch.current ||
          (result.workspace_id && result.workspace_id !== origin.root) ||
          (!selecting && origin.session && result.session_id !== origin.session)
        ) {
          throw new Error('上下文已切换，请重新读取会话')
        }
        return result
      },
      selecting,
      reportError,
    )
  }

  const loadIndex = useCallback(async () => {
    const epoch = ++indexEpoch.current
    try {
      const result = await fetchSessionIndex()
      if (epoch === indexEpoch.current) {
        setSessionIndex(result)
        setIndexError(null)
      }
    } catch (reason) {
      if (epoch === indexEpoch.current) setIndexError((reason as Error).message)
    } finally {
      if (epoch === indexEpoch.current) setIndexLoading(false)
    }
  }, [])

  const loadOverview = useCallback(async () => {
    const epoch = contextEpoch.current
    try {
      const overview = await fetchWorkbenchOverview()
      if (epoch === contextEpoch.current && !navigationLock.current) {
        setWorkbenchOverview(overview)
      }
    } catch {
      // Non-blocking & graceful on 404/offline: overview badges remain optional.
      if (epoch === contextEpoch.current && !navigationLock.current) {
        setWorkbenchOverview(null)
      }
    }
  }, [])

  useEffect(() => {
    setChatPending(false)
    setChatError(null)
  }, [workspace?.current_root, chat?.session_id])

  const loadState = useCallback(async () => {
    const epoch = contextEpoch.current
    try {
      const s = await fetchState()
      if (epoch === contextEpoch.current && !navigationLock.current) {
        setData(s)
        setError(null)
      }
    } catch (e) {
      if (epoch === contextEpoch.current) setError((e as Error).message)
    }
  }, [])

  const loadWorkspace = useCallback(async () => {
    const epoch = contextEpoch.current
    try {
      const value = await fetchWorkspace()
      if (epoch === contextEpoch.current && !navigationLock.current) setWorkspace(value)
    } catch (e) {
      if (epoch === contextEpoch.current && !navigationLock.current) setError((e as Error).message)
    }
  }, [])

  useEffect(() => {
    const refresh = () => {
      const epoch = contextEpoch.current
      const origin = currentContext.current.root
      void fetchChat()
        .then((value) => {
          if (epoch === contextEpoch.current && origin === currentContext.current.root) setChat(value)
        })
        .catch((reason) => {
          if (epoch === contextEpoch.current && origin === currentContext.current.root) {
            setChatError((reason as Error).message)
          }
        })
    }
    window.addEventListener('popper:provider-changed', refresh)
    return () => window.removeEventListener('popper:provider-changed', refresh)
  }, [])

  const loadCampaign = useCallback(async () => {
    const epoch = contextEpoch.current
    try {
      const value = await fetchCampaign()
      if (epoch === contextEpoch.current && !navigationLock.current) setCampaign(value)
    } catch (e) {
      if (epoch === contextEpoch.current && !navigationLock.current) setError((e as Error).message)
    }
  }, [])

  const loadResearch = useCallback(async () => {
    const epoch = contextEpoch.current
    try {
      const value = await fetchResearch()
      if (epoch === contextEpoch.current && !navigationLock.current) setResearch(value)
    } catch (e) {
      if (epoch === contextEpoch.current && !navigationLock.current) setError((e as Error).message)
    }
  }, [])

  const loadChat = useCallback(async () => {
    const epoch = contextEpoch.current
    try {
      const value = await fetchChat()
      if (epoch === contextEpoch.current && !navigationLock.current) {
        appliedNavigation.current = value.navigation_version ?? 0
        setChat(value)
      }
    } catch (e) {
      if (epoch === contextEpoch.current && !navigationLock.current) setError((e as Error).message)
    }
  }, [])

  // 首次拉全量基线；之后由 SSE 推送资源级补丁，不再定时轮询。
  useEffect(() => {
    let alive = true
    void Promise.all([loadState(), loadWorkspace(), loadCampaign(), loadResearch(), loadChat(), loadIndex()])
    void loadOverview()
    const unsubscribe = subscribeEvents(
      (patch) => {
        if (!alive || navigationLock.current) return
        if (
          patch.context &&
          (patch.context.navigation_version < appliedNavigation.current ||
            (currentContext.current.root && patch.context.workspace_id !== currentContext.current.root))
        ) {
          return
        }
        if (patch.chat?.navigation_version != null && patch.chat.navigation_version < appliedNavigation.current) {
          return
        }
        if (patch.chat?.workspace_id && currentContext.current.root && patch.chat.workspace_id !== currentContext.current.root) {
          return
        }
        setConnected(true)
        if (patch.state) setData(patch.state)
        if (patch.workspace) setWorkspace(patch.workspace)
        if (patch.campaign) setCampaign(patch.campaign)
        if (patch.research) setResearch(patch.research)
        if (patch.chat) {
          appliedNavigation.current = patch.chat.navigation_version ?? appliedNavigation.current
          setChat(patch.chat)
        }
      },
      () => {
        if (alive) setConnected(false)
      },
    )
    return () => {
      alive = false
      unsubscribe()
    }
  }, [loadState, loadWorkspace, loadCampaign, loadResearch, loadChat, loadIndex, loadOverview])

  const sessionSignature = chat
    ? `${chat.sessions.map((session) => `${session.session_id}:${session.updated}:${session.status}`).join('|')}:${chat.turns.map((turn) => `${turn.turn_id}:${turn.status}`).join('|')}:${chat.tool_calls.map((call) => `${call.call_id}:${call.status}`).join('|')}`
    : ''
  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadIndex()
    }, 200)
    return () => window.clearTimeout(timer)
  }, [sessionSignature, workspace?.roots.length, loadIndex])

  const run = async (action: string) => {
    setPending(true)
    try {
      await postAction(action)
      setError(null)
      return true
    } catch (e) {
      setError((e as Error).message)
      return false
    } finally {
      setPending(false)
    }
  }

  /** All session writes share the same synchronous lock and context check. */
  const sendChat = async (text: string) => {
    if (!text.trim() || effectiveChatPending) return false
    return requestChat(() => postChat(text.trim(), chat?.session_id ?? null, workspace?.current_root))
  }
  const stopChat = async () => {
    if (runningTurn) await requestChat(() => cancelChatTurn(runningTurn.turn_id))
  }
  const retryChat = async (turnId: string) => {
    if (!effectiveChatPending) await requestChat(() => retryChatTurn(turnId))
  }
  const steerChat = async (turnId: string, text: string) =>
    text.trim() ? requestChat(() => steerChatTurn(turnId, text.trim())) : false
  const newChatSession = async (projectId = workspace?.current_root) => {
    if (projectId) await navigateSession(projectId, undefined, true)
  }
  const switchChatSession = async (sessionId: string, projectId = workspace?.current_root) => {
    if (projectId) await navigateSession(projectId, sessionId)
  }
  const setChatBudget = async (tokenBudget: number | null) => {
    if (chat?.session_id) await requestChat(() => setSessionTokenBudget(chat.session_id!, tokenBudget))
  }
  const setChatCostBudget = async (costBudgetMicros: number | null) => {
    if (chat?.session_id) await requestChat(() => setSessionCostBudget(chat.session_id!, costBudgetMicros))
  }
  const actOnTool = async (callId: string, action: 'approve' | 'execute' | 'reject' | 'cancel') => {
    let failure: string | null = null
    const ok = await requestChat(
      () =>
        action === 'approve'
          ? approveAndExecuteTool(callId)
          : action === 'execute'
            ? executeApprovedTool(callId)
            : action === 'reject'
              ? rejectTool(callId)
              : cancelTool(callId),
      false,
      (message) => {
        failure = message
      },
    )
    if (!ok && failure) throw new Error(failure)
  }
  const resumeToolReasoning = async (turnId: string) => {
    if (!effectiveChatPending) await requestChat(() => continueAfterTools(turnId))
  }

  /** 用户对拒稿风险的裁定（放行/驳回），留痕入事件源 */
  const adjudicateRisk = async (riskId: string, verdict: 'allow' | 'reject', reason: string) => {
    await adjudicate(riskId, verdict, reason)
    await loadState()
  }

  const exp = data && isExperiment(data.state) ? data.state : null
  const reproduction = data?.mode === 'reproduction' ? data : null
  const phase = exp?.phase ?? ''
  // 阶段标签：后端 phases 单一下发；缺省显示空串而非回退到原始 key（不再有运行时回退）。
  const phaseLabel = data?.phases?.[phase] ?? ''
  const eventNames = data?.event_names ?? {}
  const stageStatusLabels = data?.stage_status_labels ?? {}
  const currentWorkspace = workspace?.roots.find((root) => root.wid === workspace.current_root) ?? null
  const research = researchForProject(researchState, currentWorkspace?.root)
  const reloadAll = async () => {
    await Promise.all([loadState(), loadWorkspace(), loadCampaign(), loadResearch(), loadChat()])
    void loadOverview()
  }

  const navigateSession = async (id: string, sessionId?: string, create = false) => {
    if (
      navigationLock.current ||
      (id === currentContext.current.root && !create && (!sessionId || sessionId === currentContext.current.session))
    ) {
      return
    }
    navigationLock.current = true
    const epoch = ++contextEpoch.current
    const crossProject = id !== currentContext.current.root
    setTransition(workspace?.roots.find((root) => root.wid === id)?.name ?? '目标项目')
    let switched = false
    const readTarget = async () => {
      const [nextWorkspace, nextData, nextCampaign, nextResearch, nextChat] = await Promise.all([
        fetchWorkspace(),
        fetchState(),
        fetchCampaign(),
        fetchResearch(),
        fetchChat(),
      ])
      if (
        epoch !== contextEpoch.current ||
        nextWorkspace.current_root !== id ||
        (nextChat.workspace_id && nextChat.workspace_id !== id)
      ) {
        throw new Error('工作区发生变化，请重新读取')
      }
      setWorkspace(nextWorkspace)
      setData(nextData)
      setCampaign(nextCampaign)
      setResearch(nextResearch)
      setChat(nextChat)
      appliedNavigation.current = nextChat.navigation_version ?? 0
    }
    try {
      if (crossProject) {
        await postWorkspaceOp({ op: 'workspace_switch', wid: id })
        switched = true
      }
      const selected = create
        ? await createChatSession('新研究会话', id)
        : sessionId
          ? await selectChatSession(sessionId, id)
          : null
      if (crossProject) {
        await readTarget()
        setInspectorItem(null)
      } else if (selected && epoch === contextEpoch.current) {
        appliedNavigation.current = selected.navigation_version ?? 0
        setChat(selected)
      }
      setChatError(null)
      setError(null)
    } catch (reason) {
      // Creation is never retried: reconcile durable state after timeout or a partial switch.
      if (switched) {
        try {
          await readTarget()
        } catch {
          setError('项目已切换但读取失败，请重新读取工作区。')
        }
      } else if (create) {
        try {
          const actual = await fetchChat()
          if (epoch === contextEpoch.current && (!actual.workspace_id || actual.workspace_id === id)) {
            appliedNavigation.current = actual.navigation_version ?? appliedNavigation.current
            setChat(actual)
          }
        } catch {
          /* Preserve the original failure. */
        }
      }
      setChatError((reason as Error).message)
    } finally {
      navigationLock.current = false
      setTransition(null)
      setChatPending(false)
      void loadIndex()
      if (crossProject) void loadOverview()
    }
  }

  const switchProject = async (id: string) => navigateSession(id)
  const changeSession = async (
    session: SessionSummary,
    change: { title: string } | { status: 'active' | 'archived' },
  ) => {
    if (navigationLock.current) throw new Error('请等待项目切换完成')
    if (
      'status' in change &&
      change.status === 'archived' &&
      !(await confirm({
        title: '归档会话',
        description: `将归档“${session.title}”。记录会保留，可随时恢复；不会停止或改变 Study。`,
        confirmLabel: '归档',
      }))
    ) {
      return
    }
    const epoch = contextEpoch.current
    try {
      await updateSessionMetadata(session, change)
      if (session.workspace_id === currentContext.current.root && epoch === contextEpoch.current) {
        await loadChat()
      }
    } finally {
      await loadIndex()
    }
  }

  const toggleTerminal = useCallback(() => {
    window.dispatchEvent(new KeyboardEvent('keydown', { key: '`', ctrlKey: true }))
  }, [])

  const handleSlashCommand = useCallback(
    (cmd: SlashCommandId, openResource?: (resource: WorkbenchResource) => void) => {
      const open = openResource ?? openResourceRef.current
      switch (cmd) {
        case 'study':
          setActiveMode('stream')
          open?.({ kind: 'study' })
          break
        case 'literature':
          setActiveMode('literature')
          break
        case 'swarm':
          setActiveMode('swarm')
          break
        case 'mechanism':
          setMechanismPaperSubTab('mechanism')
          setActiveMode('mechanism-paper')
          break
        case 'paper':
          setMechanismPaperSubTab('paper')
          setActiveMode('mechanism-paper')
          break
        case 'proof':
          setActiveMode('proof')
          break
        case 'files':
          setActiveMode('stream')
          open?.({ kind: 'files' })
          break
        case 'terminal':
          toggleTerminal()
          break
      }
    },
    [toggleTerminal],
  )

  const inspectDrilldown = useCallback((target: DrilldownTarget, runItem: ResearchRunState) => {
    setInspectorItem(drilldownToInspectorItem(target, runItem))
  }, [])

  const inspectToolCall = useCallback((call: ChatState['tool_calls'][number]) => {
    setInspectorItem(toolCallToInspectorItem(call))
  }, [])

  const applyThemeEvent = useCallback((theme: WorkbenchTheme) => {
    window.dispatchEvent(new CustomEvent('popper:theme-change', { detail: theme }))
  }, [])

  const authorityStatus = useMemo(() => {
    const chatIntact =
      chat?.event_integrity?.ok !== false && chat?.tool_event_integrity?.ok !== false
    const researchIntact = !research?.runs.some(
      (runItem) => runItem.ok && runItem.live_compiler?.integrity_ok === false,
    )
    return {
      singleAuthority:
        workbenchOverview?.authority_boundary
          ? workbenchOverview.authority_boundary === 'single_scientific_authority'
          : true,
      holdoutSealed: workbenchOverview?.holdout_sealed ?? true,
      integrityOk: chatIntact && researchIntact,
      readOnly: data ? !data.trusted_local : research ? !research.trusted_local : false,
    }
  }, [chat, research, workbenchOverview, data])

  const commandItems = useMemo<CommandItem[]>(() => {
    const items: CommandItem[] = [
      {
        id: 'mode-stream',
        label: 'Research Stream · 研究对话流',
        category: 'Mode',
        keywords: ['stream', 'chat', '/study', '对话', '研究流'],
        hint: '/study',
        run: () => setActiveMode('stream'),
      },
      {
        id: 'mode-literature',
        label: 'Literature Graph (M8) · 文献图谱',
        category: 'Mode',
        keywords: ['literature', 'm8', 'citation', 'contradiction', '/literature', '文献'],
        hint: '/literature',
        run: () => setActiveMode('literature'),
      },
      {
        id: 'mode-swarm',
        label: 'Research Swarm (M10) · 群体辩论',
        category: 'Mode',
        keywords: ['swarm', 'debate', 'm10', 'skeptic', '/swarm', '群体'],
        hint: '/swarm',
        run: () => setActiveMode('swarm'),
      },
      {
        id: 'mode-mechanism',
        label: 'Causal Mechanism (M11) · 因果机制',
        category: 'Mode',
        keywords: ['mechanism', 'dag', 'm11', 'intervention', '/mechanism', '因果'],
        hint: '/mechanism',
        run: () => {
          setMechanismPaperSubTab('mechanism')
          setActiveMode('mechanism-paper')
        },
      },
      {
        id: 'mode-paper',
        label: 'Proof-Carrying Paper (M12) · 证明论文',
        category: 'Mode',
        keywords: ['paper', 'latex', 'manuscript', 'm12', '/paper', '论文'],
        hint: '/paper',
        run: () => {
          setMechanismPaperSubTab('paper')
          setActiveMode('mechanism-paper')
        },
      },
      {
        id: 'mode-proof',
        label: 'Proof & Audit (M5–M7) · 活声明与审计',
        category: 'Mode',
        keywords: ['proof', 'audit', 'bundle', 'compiler', '/proof', '证明'],
        hint: '/proof',
        run: () => setActiveMode('proof'),
      },
    ]

    for (const runItem of research?.runs ?? []) {
      const studyId = runItem.manifest?.study_id
      const name = runItem.study?.question || runItem.run_dir.split(/[\\/]/).pop() || 'Study'
      items.push({
        id: `study-${runItem.run_dir}`,
        label: name,
        category: 'Study',
        keywords: [studyId ?? '', runItem.run_dir, 'study'],
        hint: studyId ?? undefined,
        run: () => {
          setActiveMode('stream')
          openResourceRef.current?.({ kind: 'study', studyId, title: name })
        },
      })
    }

    items.push(
      {
        id: 'action-new-session',
        label: '新建研究会话',
        category: 'Action',
        keywords: ['new', 'session', 'chat', '新会话'],
        shortcut: 'Alt N',
        run: () => {
          void newChatSession()
        },
      },
      {
        id: 'action-files',
        label: '打开项目文件目录',
        category: 'Resource',
        keywords: ['files', 'code', '/files', '文件'],
        hint: '/files',
        run: () => {
          setActiveMode('stream')
          openResourceRef.current?.({ kind: 'files' })
        },
      },
      {
        id: 'action-terminal',
        label: '切换交互终端',
        category: 'Action',
        keywords: ['terminal', 'shell', '/terminal', '终端'],
        shortcut: 'Ctrl `',
        run: toggleTerminal,
      },
      {
        id: 'action-materialize',
        label: '导出研究产物 (Materialize)',
        category: 'Action',
        keywords: ['export', 'materialize', '导出'],
        run: () => setShowMaterialize(true),
      },
      {
        id: 'action-reload',
        label: '重新读取工作区状态',
        category: 'Action',
        keywords: ['reload', 'refresh', '刷新'],
        run: () => {
          void reloadAll()
        },
      },
    )

    if (inspectorItem) {
      items.push({
        id: 'action-close-inspector',
        label: '关闭右侧证据溯源抽屉',
        category: 'Action',
        keywords: ['inspector', 'close', 'drawer', '关闭'],
        shortcut: 'Esc',
        run: () => setInspectorItem(null),
      })
    }

    const themeChoices: Array<{ id: WorkbenchTheme; label: string; hint: string }> = [
      { id: 'cool', label: 'Obsidian Slate（深邃冷暗）', hint: 'cool' },
      { id: 'warm', label: 'Carbon Graphite（炭灰暗色）', hint: 'warm' },
      { id: 'bright', label: 'Crisp Porcelain（清爽浅白）', hint: 'bright' },
      { id: 'light', label: 'Warm Paper（暖纸浅色）', hint: 'light' },
    ]
    for (const theme of themeChoices) {
      items.push({
        id: `theme-${theme.id}`,
        label: `主题：${theme.label}`,
        category: 'Theme',
        keywords: ['theme', 'color', 'dark', 'light', theme.id, '主题'],
        hint: theme.hint,
        run: () => applyThemeEvent(theme.id),
      })
    }

    return items
  }, [research?.runs, inspectorItem, toggleTerminal, applyThemeEvent])

  const defaultRun = research?.runs.filter((runItem) => runItem.ok).slice(-1)[0] ?? research?.runs[0]

  return (
    <>
      <WorkbenchShell
        workspace={workspace}
        research={research}
        chat={chat}
        error={error}
        connected={connected}
        sessionIndex={sessionIndex}
        indexLoading={indexLoading}
        indexError={indexError}
        transition={transition}
        onIndexRetry={() => {
          void loadIndex()
        }}
        onSessionChange={changeSession}
        terminalAvailable={data?.terminal_capability?.available ?? false}
        filesAvailable={data?.trusted_local ?? false}
        onRetry={() => {
          void reloadAll()
        }}
        onDismissError={() => setError(null)}
        onNewSession={newChatSession}
        onSelectSession={switchChatSession}
        onSwitchProject={switchProject}
        onMaterialize={() => setShowMaterialize(true)}
        activeMode={activeMode}
        onModeChange={setActiveMode}
        workbenchAvailability={workbenchOverview?.available}
        authorityStatus={authorityStatus}
        onOpenCommandPalette={() => setCommandPaletteOpen((open) => !open)}
        inspectorItem={inspectorItem}
        onCloseInspector={() => setInspectorItem(null)}
        onInspect={setInspectorItem}
        renderModeView={(mode, openResource) => {
          openResourceRef.current = openResource
          if (mode === 'literature') {
            return <LiteratureGraphView onInspect={setInspectorItem} />
          }
          if (mode === 'swarm') {
            return <SwarmDebateView onInspect={setInspectorItem} />
          }
          if (mode === 'mechanism-paper') {
            return (
              <MechanismPaperView
                key={mechanismPaperSubTab}
                initialSubTab={mechanismPaperSubTab}
                onInspect={setInspectorItem}
              />
            )
          }
          return (
            <div className="work-page">
              <LoopView
                research={research}
                projectSummary={{
                  name: currentWorkspace?.name ?? '本地项目',
                  description: exp?.spec.objective,
                  phaseLabel,
                  legacyResult: exp?.claim
                    ? { delta: exp.claim.delta, threshold: exp.claim.threshold, scope: exp.claim.scope }
                    : undefined,
                }}
                workspaceKey={workspace?.current_root ?? null}
                selectedRunDir={defaultRun?.run_dir ?? null}
                defaultExpandedM6="all"
                onOpenResource={openResource}
                onInspectDrilldown={inspectDrilldown}
                onProjectChanged={reloadAll}
                onSelectRun={(runDir) => {
                  const matched = research?.runs.find((item) => item.run_dir === runDir)
                  openResource({ kind: 'study', studyId: matched?.manifest?.study_id })
                }}
                onResearchChanged={() => {
                  void loadResearch()
                  void loadWorkspace()
                }}
              />
              <details className="legacy-experiment" style={{ marginTop: 20 }}>
                <summary>事件流与工具调用审计 (Audit Log)</summary>
                <ActivityView events={data?.events ?? []} eventNames={eventNames} />
                {chat?.session_id && (
                  <div style={{ marginTop: 12 }}>
                    <ToolAuditView
                      key={chat.session_id}
                      sessionId={chat.session_id}
                      integrity={chat.tool_event_integrity}
                    />
                  </div>
                )}
              </details>
            </div>
          )
        }}
        renderChat={(contextKey, onOpenResource, studyLabel) => {
          openResourceRef.current = onOpenResource
          return (
            <AgentChatPane
              key={contextKey}
              contextKey={contextKey}
              projectName={currentWorkspace?.name ?? '本地项目'}
              studyLabel={studyLabel}
              workspaceId={workspace?.current_root}
              researchVersion={research?.runs
                .map((runItem) => `${runItem.manifest?.study_id}:${runItem.state_version}`)
                .join('|')}
              onOpenSession={(id) => {
                void switchChatSession(id)
              }}
              chat={chat}
              chatPending={effectiveChatPending}
              requestError={chatError}
              review={data?.review ?? null}
              onSend={sendChat}
              onToolAction={actOnTool}
              onContinueTools={resumeToolReasoning}
              onCancelTurn={stopChat}
              onRetryTurn={retryChat}
              onSteerTurn={steerChat}
              onSetBudget={setChatBudget}
              onSetCostBudget={setChatCostBudget}
              onAdjudicate={adjudicateRisk}
              onOpenResource={onOpenResource}
              onSlashCommand={(cmd) => handleSlashCommand(cmd, onOpenResource)}
              onInspectToolCall={inspectToolCall}
            />
          )
        }}
        renderTab={(tab, context) => {
          openResourceRef.current = context.openResource
          const selectedRun = tab.studyId
            ? research?.runs.find((runItem) => runItem.manifest?.study_id === tab.studyId)
            : research?.runs.find((runItem) => runItem.run_dir === context.selectedStudy) ??
              research?.runs.filter((runItem) => runItem.ok).slice(-1)[0]
          if (tab.kind === 'file') {
            return (
              <CodeEditorView
                path={tab.ref}
                workspaceId={workspace?.current_root ?? null}
                workspaceRoot={currentWorkspace?.root ?? null}
                research={research}
                trustedLocal={data?.trusted_local ?? false}
                onResearchChanged={() => {
                  void loadResearch()
                }}
                onControllerChange={context.registerEditor}
              />
            )
          }
          if (tab.kind === 'files') return <FileEmptyState />
          if (tab.kind === 'manuscript' && tab.ref) {
            if (tab.studyId) {
              return (
                <BoundManuscriptPanel
                  studyId={tab.studyId}
                  draftId={tab.ref}
                  onOpenResource={context.openResource}
                  workspaceId={workspace?.current_root}
                  studyName={
                    selectedRun
                      ? `${currentWorkspace?.name ?? '本地项目'} / ${selectedRun.run_dir.split(/[\\/]/).pop()}`
                      : undefined
                  }
                  stateVersion={selectedRun?.state_version}
                  trustedLocal={data?.trusted_local}
                  onResearchChanged={() => {
                    void loadResearch()
                  }}
                />
              )
            }
            return (
              <div className="work-page">
                <EditorView
                  itemId={tab.ref}
                  workspaceKey={workspace?.current_root ?? 'local'}
                  deliverables={workspace?.deliverables ?? []}
                  templateLabels={workspace?.template_labels ?? {}}
                  disclosureLabels={workspace?.disclosure_labels ?? {}}
                  onReload={loadWorkspace}
                  onControllerChange={context.registerEditor}
                  onOpenResource={context.openResource}
                />
              </div>
            )
          }
          if (tab.kind === 'claim' || tab.kind === 'observation') {
            return <EntityPanel tab={tab} research={research} onOpenResource={context.openResource} />
          }
          if (tab.kind === 'job') {
            return (
              <JobPanel
                tab={tab}
                chat={chat}
                research={research}
                onOpenResource={context.openResource}
                workspaceId={workspace?.current_root}
                trustedLocal={data?.trusted_local}
              />
            )
          }
          if (tab.kind === 'diff') {
            const call = chat?.tool_calls.find((item) => item.call_id === tab.ref)
            return <ToolDiffPanel call={call} studyId={tab.studyId} />
          }
          return (
            <div className="work-page">
              {(tab.kind === 'study' || tab.kind === 'protocol' || tab.kind === 'overview') && (
                <LoopView
                  research={research}
                  projectSummary={{
                    name: currentWorkspace?.name ?? '本地项目',
                    description: exp?.spec.objective,
                    phaseLabel,
                    legacyResult: exp?.claim
                      ? { delta: exp.claim.delta, threshold: exp.claim.threshold, scope: exp.claim.scope }
                      : undefined,
                  }}
                  workspaceKey={workspace?.current_root ?? null}
                  requestedStudyId={tab.studyId}
                  selectedRunDir={selectedRun?.run_dir ?? null}
                  initialSection={tab.kind === 'protocol' ? 'prepare' : 'studies'}
                  onOpenResource={context.openResource}
                  onInspectDrilldown={inspectDrilldown}
                  onProjectChanged={reloadAll}
                  onRequestProjectChange={context.protectProjectChange}
                  onSelectRun={(runDir) => {
                    context.selectStudy(runDir)
                    if (tab.studyId) {
                      context.openResource({
                        kind: 'study',
                        studyId: research?.runs.find((runItem) => runItem.run_dir === runDir)?.manifest?.study_id,
                      })
                    }
                  }}
                  onResearchChanged={() => {
                    void loadResearch()
                    void loadWorkspace()
                  }}
                />
              )}
              {tab.kind === 'progress' && (
                <CampaignView
                  campaign={campaign}
                  reload={loadCampaign}
                  stageStatusLabels={stageStatusLabels}
                />
              )}
              {tab.kind === 'runs' && (
                <>
                  <RunLogPanel state={data} research={research} onOpenResource={context.openResource} />
                  {(reproduction || exp) && (
                    <details className="legacy-experiment">
                      <summary>旧实验与复现记录（独立于 Study）</summary>
                      {reproduction ? (
                        <ReproductionView data={reproduction} pending={pending} onAction={run} />
                      ) : (
                        <RunsView
                          data={data}
                          exp={exp}
                          phase={phase}
                          pending={pending}
                          onAction={run}
                          onBack={() => context.openResource({ kind: 'study' })}
                        />
                      )}
                    </details>
                  )}
                </>
              )}
              {tab.kind === 'review' && (
                <GateView
                  review={data?.review ?? null}
                  riskNames={data?.risk_names ?? {}}
                  gateStatusLabels={data?.gate_status_labels ?? {}}
                  mode7Names={data?.mode7_names ?? {}}
                />
              )}
              {tab.kind === 'approvals' && data && (
                <ReviewApprovalView
                  data={data}
                  projectName={currentWorkspace?.name}
                  workspaceId={workspace?.current_root}
                />
              )}
              {tab.kind === 'environment' && data && <EnvView data={data} onAction={run} />}
              {tab.kind === 'evidence' && (
                <>
                  <EvidencePanel
                    run={selectedRun}
                    onOpenResource={context.openResource}
                    workspaceId={workspace?.current_root}
                    studyName={
                      selectedRun
                        ? `${currentWorkspace?.name ?? '本地项目'} / ${selectedRun.run_dir.split(/[\\/]/).pop()}`
                        : undefined
                    }
                  />
                  <details className="literature-section">
                    <summary>外部文献与检索产物</summary>
                    <LitView workspaceKey={workspace?.current_root ?? null} />
                  </details>
                </>
              )}
              {tab.kind === 'manuscripts' && (
                <ManuscriptsBrowser
                  workspace={workspace}
                  research={research}
                  onOpenResource={context.openResource}
                  onMaterialize={() => setShowMaterialize(true)}
                />
              )}
              {tab.kind === 'quests' && <TaskHistory workspace={workspace} />}
            </div>
          )
        }}
        renderLogs={(onOpenResource) => (
          <RunLogPanel state={data} research={research} onOpenResource={onOpenResource} />
        )}
        renderAudit={() => (
          <>
            <ActivityView events={data?.events ?? []} eventNames={eventNames} />
            {chat?.session_id && (
              <details className="tool-audit-collapse">
                <summary>当前会话工具审计</summary>
                <ToolAuditView
                  key={chat.session_id}
                  sessionId={chat.session_id}
                  integrity={chat.tool_event_integrity}
                />
              </details>
            )}
          </>
        )}
      />
      <CommandPalette
        open={commandPaletteOpen}
        onClose={() => setCommandPaletteOpen(false)}
        items={commandItems}
      />
      {showMaterialize && (
        <MaterializeDialog
          deliverables={workspace?.deliverables ?? []}
          validTemplates={workspace?.valid_templates ?? []}
          validDisclosures={workspace?.valid_disclosures ?? []}
          disclosureLabels={workspace?.disclosure_labels ?? {}}
          onClose={() => setShowMaterialize(false)}
          onReload={loadWorkspace}
        />
      )}
    </>
  )
}

/* ── 运行明细（真实 runs 表格，从对话进度卡下钻） ── */
function RunsView({
  data,
  exp,
  phase,
  pending,
  onAction,
  onBack,
}: {
  data: PopperState | null
  exp: ExperimentState | null
  phase: string
  pending: boolean
  onAction: (a: string) => void
  onBack: () => void
}) {
  const results = data?.results ?? []
  const can = (a: string) => {
    if (pending || !data?.trusted_local) return false
    if (a === 'search') return phase === 'searching'
    if (a === 'freeze') return phase === 'searching'
    if (a === 'confirm') return phase === 'frozen'
    return false
  }
  return (
    <div className="fv-wrap">
      <button className="back" onClick={onBack}>
        ← 返回研究
      </button>
      <div className="fv-head">
        <div>
          <p className="eyebrow">旧实验 / 运行明细</p>
          <div className="tt">{exp?.spec.name ?? '实验推进'}</div>
        </div>
      </div>
      <div className="actions">
        <button className="btn" disabled={!can('search')} onClick={() => onAction('search')}>
          运行开发集实验
        </button>
        <button className="btn" disabled={!can('freeze')} onClick={() => onAction('freeze')}>
          冻结候选
        </button>
        <button className="btn primary" disabled={!can('confirm')} onClick={() => onAction('confirm')}>
          最终测试
        </button>
      </div>
      <div className="section">
        {results.length === 0 && <div className="notice">协议已登记。运行开发集实验后，这里显示真实运行记录。</div>}
        {/* 开发集指标对比图：mean±std 误差条 + per-seed 散点 + 预注册改善阈值线 */}
        {(() => {
          const spec = exp?.spec
          const dev = results.filter((r) => r.split === 'dev')
          const baselineDev = spec
            ? dev.find((r) => JSON.stringify(r.config) === JSON.stringify(spec.baseline))
            : undefined
          const threshold =
            baselineDev && spec
              ? spec.metric.direction === 'min'
                ? baselineDev.mean - spec.min_improvement
                : baselineDev.mean + spec.min_improvement
              : null
          const points: BarPoint[] = dev.map((r) => ({
            label: JSON.stringify(r.config) === '{}' ? '(基线默认配置)' : JSON.stringify(r.config),
            mean: r.mean,
            std: r.std,
            seeds: r.per_seed,
            highlight: r === baselineDev,
          }))
          if (points.length === 0) return null
          return (
            <div className="box" style={{ padding: '10px 14px', marginBottom: 10 }}>
              <h2 style={{ fontSize: 14, marginBottom: 4 }}>
                开发集指标对比（{spec?.metric.name ?? '—'}）
              </h2>
              <MetricBars
                points={points}
                direction={spec?.metric.direction}
                threshold={threshold}
                thresholdLabel={baselineDev ? '预注册改善阈值' : undefined}
              />
              <div className="muted" style={{ fontSize: 11, marginTop: 4 }}>
                条 = mean，须线 = ±std，蓝点 = 各种子；灰条为基线复跑。
              </div>
            </div>
          )
        })()}
        {results.map((r) => (
          <div className="row" key={r.run_id}>
            <div>
              <div className="metric">
                {r.split === 'dev' ? '开发集' : '最终测试'} · {JSON.stringify(r.config)}
              </div>
              <small className="muted">
                种子 {r.n_seeds} · 标准差 {r.std.toPrecision(4)}
              </small>
            </div>
            <span className="metric" style={{ fontSize: 18 }}>
              {r.mean.toPrecision(6)}
            </span>
          </div>
        ))}
      </div>
    </div>
  )
}
