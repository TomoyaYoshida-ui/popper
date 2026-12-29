// Typed client for Popper Desktop Studio v2 live research sessions (/api/v1/studio/*)
// and native Electron desktop bridge (window.popperDesktop).
import type { InspectorItem } from './workbench'

export interface PopperDesktopDirectoryResult {
  canceled: boolean
  path: string | null
}

export interface PopperDesktopActionResult {
  ok: boolean
  error?: string
}

export interface PopperDesktopAppInfo {
  isDesktop: true
  version: string
  platform: string
  backendUrl: string
  showcaseAvailable: boolean
}

export interface PopperDesktopTitleBarTheme {
  color: string
  symbolColor: string
  height?: number
}

export interface PopperDesktopBridge {
  readonly isDesktop: true
  selectDirectory: (options?: { title?: string; defaultPath?: string }) => Promise<PopperDesktopDirectoryResult>
  openExternal: (url: string) => Promise<{ ok: true }>
  revealPath: (targetPath: string) => Promise<PopperDesktopActionResult>
  getAppInfo: () => Promise<PopperDesktopAppInfo>
  setTitleBarTheme: (theme: PopperDesktopTitleBarTheme) => Promise<PopperDesktopActionResult>
}

declare global {
  interface Window {
    popperDesktop?: PopperDesktopBridge
  }
}

export type StudioPreset = 'henon_heiles' | 'llm_self_correction' | 'local_repo' | 'custom'

export type StudioSessionStatus =
  | 'running'
  | 'awaiting_approval'
  | 'completed'
  | 'stopped'
  | 'failed'
  | 'rejected'

export type StudioArtifactTab = 'literature' | 'experiment' | 'mechanism' | 'paper'

export type StudioActionKind = 'verify_paper' | 'peer_review' | 'ask'

export type StudioConfig = {
  schema_version?: string
  base_url: string
  model: string
  api_key_configured: boolean
  mode: 'llm_connected' | 'local_deterministic'
}

export type StudioConfigTestResult = {
  ok: boolean
  status?: number | string
  message: string
  latency_ms?: number
}

export type StudioSessionMeta = {
  session_id: string
  title?: string
  prompt: string
  preset: StudioPreset
  repo_path?: string | null
  status: StudioSessionStatus
  current_step?: string | null
  created_at: string
  updated_at: string
  event_count?: number
  authority_boundary?: string
  holdout_sealed?: boolean
  confirmation_unlocked?: boolean
  session_dir?: string | null
  error?: string | null
}

export type StudioSessionSummary = StudioSessionMeta

export const STUDIO_EVENT_TYPES = [
  'step_started',
  'step_completed',
  'literature_ready',
  'approval_required',
  'approval_resolved',
  'swarm_envelope',
  'experiment_ready',
  'mechanism_ready',
  'paper_ready',
  'assistant_message',
  'session_completed',
  'error',
] as const

export type StudioEventType = (typeof STUDIO_EVENT_TYPES)[number]

export type StudioEvent = {
  seq: number
  type: StudioEventType | string
  timestamp?: string
  session_id?: string
  data?: Record<string, unknown>
  event_id?: string
  step?: string
  title?: string
  summary?: string
  payload?: Record<string, unknown>
}

export type StudioChartBar = {
  label: string
  value: number
  role: 'baseline' | 'control' | 'candidate' | string
}

export type StudioChartGroup = {
  label: string
  bars: StudioChartBar[]
}

export type StudioChartSeries = {
  id: string
  title: string
  unit?: string
  scale?: 'log' | 'linear'
  lower_is_better?: boolean
  groups: StudioChartGroup[]
  callouts?: Array<{ label: string; value: string }>
}

export type StudioExperimentArtifact = {
  worktree_path?: string | null
  tree_sha256?: string | null
  diff?: string | null
  diff_sha256?: string | null
  modified_files?: string[]
  created_files?: string[]
  evaluator_sha256?: string | null
  benchmark_receipt?: Record<string, unknown> | null
  conservation_receipt?: Record<string, unknown> | null
  chart_series?: StudioChartSeries[]
  negative_control?: Record<string, unknown> | null
  summary?: string
  [key: string]: unknown
}

export type StudioPaperArtifact = {
  paper_dir?: string | null
  paper_ast?: Record<string, unknown> | null
  verification?: Record<string, unknown> | null
  peer_review?: Record<string, unknown> | null
  manuscript_md?: string | null
  manuscript_tex?: string | null
  manifest?: Record<string, unknown> | null
  [key: string]: unknown
}

export type StudioArtifacts = {
  literature?: Record<string, unknown> | null
  charter?: Record<string, unknown> | null
  swarm?: Record<string, unknown> | null
  experiment?: StudioExperimentArtifact | null
  mechanism?: Record<string, unknown> | null
  paper?: StudioPaperArtifact | null
}

export type StudioSessionSnapshot = {
  schema_version?: string
  session: StudioSessionMeta
  events: StudioEvent[]
  artifacts: StudioArtifacts
}

export type StudioArtifactCanvasProps = {
  artifacts: StudioArtifacts | null | undefined
  activeTab: StudioArtifactTab
  onTabChange: (tab: StudioArtifactTab) => void
  onClose?: () => void
  onRunAction?: (action: StudioActionKind, text?: string) => Promise<void> | void
  onInspect?: (item: InspectorItem) => void
  sessionStatus?: StudioSessionStatus | string
  busyAction?: boolean
}

const SUPERSCRIPT_DIGITS: Record<string, string> = {
  '-': '⁻',
  '+': '',
  '0': '⁰',
  '1': '¹',
  '2': '²',
  '3': '³',
  '4': '⁴',
  '5': '⁵',
  '6': '⁶',
  '7': '⁷',
  '8': '⁸',
  '9': '⁹',
}

/** Format numeric values cleanly in Unicode scientific notation (e.g. 8.58 × 10⁻¹²), never rounding tiny numbers to 0.00. */
export function formatSci(value: number | string | null | undefined, sigDigits = 2): string {
  if (value == null || value === '') return '—'
  const num = typeof value === 'number' ? value : Number(value)
  if (!Number.isFinite(num)) return String(value)
  if (num === 0) return '0'
  const abs = Math.abs(num)
  if (abs < 1e-3 || abs >= 1e5) {
    const expStr = num.toExponential(sigDigits)
    const [mantissa, expRaw] = expStr.split('e')
    const expNum = Number(expRaw)
    const sup = String(expNum)
      .split('')
      .map((ch) => SUPERSCRIPT_DIGITS[ch] ?? ch)
      .join('')
    return `${mantissa} × 10${sup}`
  }
  if (Number.isInteger(num)) return num.toLocaleString()
  return Number(num.toPrecision(Math.max(3, sigDigits + 2))).toString()
}

const STATUS_LABELS: Record<string, string> = {
  mechanistically_corroborated_within_tested_interventions: '测试干预内机理获实证',
  mechanistically_corroborated: '机理获实证',
  corroborated: '机理获实证',
  supported: '获得支持',
  supported_in_scope: '范围内获支持',
  confounded_or_unidentified: '存在混杂 / 未识别',
  confounded: '存在混杂',
  mechanistically_refuted: '机理被反驳',
  refuted: '被反驳',
  insufficient_evidence: '证据尚不足',
  inconclusive: '证据不足',
  not_evaluated: '尚未评估',
  approved_for_dev: '已批准开发实验',
  accept_verified: '红队审稿通过',
  revise_and_resubmit: '需补充验证后重审',
  major_revision: '需重大修订',
  reject_unverified: '未通过核验',
  proposed_unregistered: '待预登记草案',
  registered_independent_confirmation: '预注册独立确认集',
  single_scientific_authority: '单科学权威',
  local_deterministic: '本地确定性模式',
  llm_connected: 'LLM 已连接',
  running: '运行中',
  awaiting_approval: '等待批准',
  completed: '已完成',
  stopped: '已停止',
  failed: '执行失败',
  rejected: '已驳回',
  passed: '通过',
  valid: '已验证有效',
  in_progress_dev: '开发集探索中',
  stale_superseded: '上游版本已更新',
  invalidated_refuted: '已失效（被反驳）',
  invalidated_inconclusive: '已失效（证据不足）',
  integrity_locked: '完整性锁定',
  scout: '文献侦察',
  theorist: '机理理论',
  engineer: '实验工程',
  skeptic: '红队质疑',
  statistician: '统计审计',
  negative_control: '阴性对照',
  targeted_ablation: '定向消融',
  invariance_perturbation: '不变性扰动',
  formal_conservation_check: '形式守恒校验',
  intervention: '干预因子',
  mediator: '中介机制',
  outcome: '目标观测',
  confounder: '混杂因子',
}

/** Map backend snake_case enums cleanly to concise Chinese scientific labels. */
export function humanizeStatus(raw: string | null | undefined, fallback = '—'): string {
  if (!raw || typeof raw !== 'string') return fallback
  const trimmed = raw.trim()
  if (!trimmed) return fallback
  const exact = STATUS_LABELS[trimmed] ?? STATUS_LABELS[trimmed.toLowerCase()]
  if (exact) return exact
  return trimmed.replace(/_/g, ' ')
}

export function isStudioSnapshot(value: unknown): value is StudioSessionSnapshot {
  if (!value || typeof value !== 'object') return false
  const rec = value as Record<string, unknown>
  const session = rec.session
  return Boolean(
    session &&
      typeof session === 'object' &&
      typeof (session as Record<string, unknown>).session_id === 'string',
  )
}

let cachedToken: string | null = null

async function getSessionToken(): Promise<string> {
  if (cachedToken) return cachedToken
  const res = await fetch('/api/session')
  if (!res.ok) throw new Error(`无法获取会话令牌：HTTP ${res.status}`)
  const body = (await res.json()) as { token: string }
  cachedToken = body.token
  return cachedToken
}

async function studioRequest<T>(
  path: string,
  options?: { method?: 'GET' | 'POST'; body?: Record<string, unknown>; signal?: AbortSignal },
): Promise<T> {
  const token = await getSessionToken()
  const method = options?.method ?? 'GET'
  const res = await fetch(path, {
    method,
    signal: options?.signal,
    headers: {
      'X-Popper-Token': token,
      ...(method === 'POST' ? { 'Content-Type': 'application/json' } : {}),
    },
    body: options?.body ? JSON.stringify(options.body) : undefined,
  })
  const payload = (await res.json().catch(() => ({}))) as {
    data?: T
    error?: { message?: string } | string
  }
  if (!res.ok) {
    const msg =
      typeof payload.error === 'string'
        ? payload.error
        : payload.error?.message || `请求失败：HTTP ${res.status}`
    throw new Error(msg)
  }
  return (payload.data !== undefined ? payload.data : (payload as unknown as T))
}

export function fetchStudioConfig(signal?: AbortSignal): Promise<StudioConfig> {
  return studioRequest<StudioConfig>('/api/v1/studio/config', { signal })
}

export function updateStudioConfig(input: {
  base_url?: string
  model?: string
  api_key?: string
  clear_api_key?: boolean
}): Promise<StudioConfig> {
  return studioRequest<StudioConfig>('/api/v1/studio/config', {
    method: 'POST',
    body: input,
  })
}

export function testStudioConfig(input?: {
  base_url?: string
  model?: string
  api_key?: string
}): Promise<StudioConfigTestResult> {
  return studioRequest<StudioConfigTestResult>('/api/v1/studio/config/test', {
    method: 'POST',
    body: input ?? {},
  })
}

export async function fetchStudioSessions(signal?: AbortSignal): Promise<StudioSessionMeta[]> {
  const res = await studioRequest<{ sessions?: StudioSessionMeta[] } | StudioSessionMeta[]>(
    '/api/v1/studio/sessions',
    { signal },
  )
  return Array.isArray(res) ? res : (res.sessions ?? [])
}

export function createStudioSession(input: {
  prompt: string
  preset?: StudioPreset
  repo_path?: string | null
}): Promise<StudioSessionSnapshot> {
  return studioRequest<StudioSessionSnapshot>('/api/v1/studio/sessions', {
    method: 'POST',
    body: input,
  })
}

export function fetchStudioSession(id: string, signal?: AbortSignal): Promise<StudioSessionSnapshot> {
  return studioRequest<StudioSessionSnapshot>(`/api/v1/studio/sessions/${encodeURIComponent(id)}`, {
    signal,
  })
}

export function approveStudioSession(
  id: string,
  input: { approved: boolean; note?: string },
): Promise<Partial<StudioSessionSnapshot> & Record<string, unknown>> {
  return studioRequest<Partial<StudioSessionSnapshot> & Record<string, unknown>>(
    `/api/v1/studio/sessions/${encodeURIComponent(id)}/approve`,
    { method: 'POST', body: input },
  )
}

export function postStudioMessage(
  id: string,
  input: { text?: string; action?: StudioActionKind },
): Promise<Partial<StudioSessionSnapshot> & Record<string, unknown>> {
  return studioRequest<Partial<StudioSessionSnapshot> & Record<string, unknown>>(
    `/api/v1/studio/sessions/${encodeURIComponent(id)}/message`,
    { method: 'POST', body: input },
  )
}

export function subscribeStudioSession(
  id: string,
  onEvent: (event: StudioEvent) => void,
  onError?: () => void,
): () => void {
  let source: EventSource | null = null
  let closed = false

  const handleMessage = (event: MessageEvent<string>, explicitType?: string) => {
    try {
      const parsed = JSON.parse(event.data) as Partial<StudioEvent>
      if (!parsed || typeof parsed !== 'object') return
      const dataObj =
        parsed.data && typeof parsed.data === 'object' && !Array.isArray(parsed.data)
          ? parsed.data
          : parsed.payload && typeof parsed.payload === 'object' && !Array.isArray(parsed.payload)
            ? parsed.payload
            : {}
      const normalized: StudioEvent = {
        seq: typeof parsed.seq === 'number' ? parsed.seq : Date.now(),
        type: explicitType || parsed.type || 'step_completed',
        timestamp: parsed.timestamp,
        session_id: parsed.session_id ?? id,
        data: dataObj,
        step: parsed.step ?? (typeof dataObj.step === 'string' ? dataObj.step : undefined),
        title: parsed.title ?? (typeof dataObj.title === 'string' ? dataObj.title : undefined),
        summary: parsed.summary ?? (typeof dataObj.summary === 'string' ? dataObj.summary : undefined),
      }
      onEvent(normalized)
    } catch {
      /* Ignore malformed SSE frames. */
    }
  }

  void getSessionToken()
    .then((token) => {
      if (closed || typeof EventSource === 'undefined') return
      const url = `/api/v1/studio/sessions/${encodeURIComponent(id)}/stream?token=${encodeURIComponent(token)}`
      source = new EventSource(url)
      source.onmessage = (event) => handleMessage(event)
      for (const type of STUDIO_EVENT_TYPES) {
        source.addEventListener(type, (event) => handleMessage(event as MessageEvent<string>, type))
      }
      source.onerror = () => {
        if (!closed) onError?.()
      }
    })
    .catch(() => {
      if (!closed) onError?.()
    })

  return () => {
    closed = true
    source?.close()
  }
}
