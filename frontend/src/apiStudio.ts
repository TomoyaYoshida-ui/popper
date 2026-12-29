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
  // Optional compatibility aliases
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
  artifacts: StudioArtifacts
  activeTab: StudioArtifactTab
  onTabChange: (tab: StudioArtifactTab) => void
  onClose?: () => void
  onRunAction?: (action: StudioActionKind) => Promise<void> | void
  onInspect?: (item: InspectorItem) => void
  sessionStatus?: StudioSessionStatus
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
): Promise<StudioSessionSnapshot> {
  return studioRequest<StudioSessionSnapshot>(
    `/api/v1/studio/sessions/${encodeURIComponent(id)}/approve`,
    { method: 'POST', body: input },
  )
}

export function postStudioMessage(
  id: string,
  input: { text?: string; action?: StudioActionKind },
): Promise<StudioSessionSnapshot> {
  return studioRequest<StudioSessionSnapshot>(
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
