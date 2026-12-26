// Strictly read-only client for M8–M12 workbench projection endpoints (/api/v1/workbench/*).
// Reuses the same /api/session + X-Popper-Token authentication convention as frontend/src/api.ts.

export type WorkbenchOverview = {
  schema_version: string
  authority_boundary: string
  holdout_sealed: boolean
  available: {
    literature: boolean
    swarm: boolean
    mechanism: boolean
    paper: boolean
  }
  active_root_label: string | null
}

// ---- M8: Literature Citation & Contradiction Graph ----

export type LiteratureStats = {
  papers_total?: number
  papers_fulltext?: number
  papers_abstract_only?: number
  claims_total?: number
  claims_grounded?: number
  claims_quarantined?: number
  citations_total?: number
  citations_grounded?: number
  citations_quarantined?: number
  contradictions_total?: number
  contradictions_verified?: number
  [key: string]: number | undefined
}

export type LiteraturePaper = {
  paper_id: string
  title: string
  year?: number | null
  doi?: string | null
  arxiv_id?: string | null
  access_tier: 'fulltext' | 'abstract_only' | string
  fulltext_sha256?: string | null
  ft_id?: string | null
  metadata?: Record<string, unknown>
}

export type LiteratureClaim = {
  claim_id: string
  paper_id: string
  claim_type: string
  statement: string
  ft_id?: string | null
  quote: string
  char_start?: number | null
  char_end?: number | null
  span_sha256: string
  grounded: boolean
  rejection_reason?: string | null
}

export type LiteratureCitation = {
  citing_paper_id: string
  cited_paper_id: string
  relation: string
  quote: string
  char_start?: number | null
  char_end?: number | null
  span_sha256: string
  grounded: boolean
  rejection_reason?: string | null
}

export type LiteratureContradiction = {
  contradiction_id: string
  claim_a_id: string
  claim_b_id: string
  contradiction_type: string
  summary: string
  verified_both_grounded: boolean
  claim_a?: LiteratureClaim | null
  claim_b?: LiteratureClaim | null
}

export type LiteratureKnowledgeGap = {
  gap_id: string
  gap_kind: string
  summary: string
  claim_ids: string[]
  paper_ids: string[]
  contradiction_id?: string | null
  ft_ids: string[]
  span_sha256s: string[]
  score: number
}

export type CharterHypothesis = {
  hypothesis_id: string
  statement: string
  mechanism_sketch?: string
  falsification_criteria?: string[]
}

export type CharterPrediction = {
  prediction_id: string
  hypothesis_id: string
  evaluator_id?: string
  metric?: string
  direction?: string
  operator?: string
  threshold?: number
  scope?: string
  statement: string
}

export type ResearchCharter = {
  charter_id: string
  title: string
  research_question: string
  status: string
  execution_ready: boolean
  source_mode?: string
  schema_version?: string
  hypotheses?: CharterHypothesis[]
  predictions?: CharterPrediction[]
  discriminating_baselines?: string[]
  null_control_plan?: string
  prior_art_gaps?: Array<{
    gap_id: string
    gap_kind: string
    summary: string
    claim_ids?: string[]
    ft_ids?: string[]
    span_sha256s?: string[]
    contradiction_id?: string | null
  }>
}

export type CharterVerification = {
  ok: boolean
  charter_id?: string
  issues?: Array<string | { code?: string; message?: string }>
  verified_claim_ids?: string[]
  verified_contradiction_ids?: string[]
  verified_ft_ids?: string[]
  error?: string
}

export type M8LiteraturePayload = {
  schema_version: string
  available: boolean
  root_label: string | null
  stats: LiteratureStats
  papers: LiteraturePaper[]
  claims: LiteratureClaim[]
  citations: LiteratureCitation[]
  contradictions: LiteratureContradiction[]
  knowledge_gaps: LiteratureKnowledgeGap[]
  charter: ResearchCharter | null
  charter_verification: CharterVerification | null
}

// ---- M10: 5-Role Research Swarm ----

export type SwarmRole = 'scout' | 'theorist' | 'engineer' | 'skeptic' | 'statistician' | 'adjudicator' | string

export type SwarmChainVerification = {
  ok: boolean
  count: number
  reason: string | null
}

export type SwarmDecisionPayload = {
  decision_id: string
  proposal_id?: string
  round_idx: number
  outcome: string
  reasons: string[]
  blocking_skeptic_ids?: string[]
  statistician_envelope_id?: string | null
  authority_boundary: string
  confirmation_unlocked: boolean
  schema_version?: string
}

export type SwarmSummary = {
  schema_version: string
  chain_ok: boolean
  chain_reason: string | null
  total_entries: number
  envelope_count: number
  decision_count: number
  envelopes_by_role: Record<string, number>
  rounds: number[]
  latest_decision: SwarmDecisionPayload | null
  authority_boundary: string
  confirmation_unlocked: boolean
}

export type SwarmDebateEntry<TPayload = Record<string, unknown>> = {
  seq: number
  entry_kind: 'envelope' | 'decision' | string
  entry_id: string
  round_idx: number
  role: SwarmRole
  payload: TPayload
  prev_sha256: string
  entry_sha256: string
  created_at: string
}

export type M10SwarmPayload = {
  schema_version: string
  available: boolean
  root_label: string | null
  summary: SwarmSummary | null
  chain_verification: SwarmChainVerification | null
  envelopes: SwarmDebateEntry[]
  decisions: SwarmDebateEntry<SwarmDecisionPayload>[]
  authority_boundary: string
  confirmation_unlocked: boolean
}

// ---- M11: Causal Mechanism Program & Discriminating Test Battery ----

export type MechanismNodeRole = 'intervention' | 'mediator' | 'outcome' | 'confounder' | string

export type MechanismNode = {
  node_id: string
  label: string
  role: MechanismNodeRole
}

export type MechanismEdge = {
  source: string
  target: string
  sign: 'positive' | 'negative' | 'nonlinear' | string
  description?: string
}

export type MechanismProgram = {
  program_id: string
  title: string
  claim_statement: string
  nodes: MechanismNode[]
  edges: MechanismEdge[]
  invariants?: string[]
  rival_mechanism_id?: string | null
  literature_span_sha256s?: string[]
}

export type InterventionTestKind =
  | 'negative_control'
  | 'targeted_ablation'
  | 'invariance_perturbation'
  | 'formal_invariant_check'
  | string

export type InterventionTestSpec = {
  test_id: string
  kind: InterventionTestKind
  target_nodes: string[]
  target_edges: string[]
  expected_behavior: string
  required: boolean
  evaluator_kind?: string
}

export type DiscriminatingTestBattery = {
  battery_id: string
  program_id: string
  schema_version?: string
  tests: InterventionTestSpec[]
  battery_sha256: string
}

export type InterventionResult = {
  test_id: string
  kind: InterventionTestKind
  passed: boolean
  metric_delta?: number | null
  evaluator_receipt_sha256?: string | null
  notes?: string
}

export type MechanismVerdict = {
  verdict_id: string
  program_id: string
  battery_id: string
  battery_sha256: string
  mechanism_status: string
  passed_tests: string[]
  failed_tests: string[]
  missing_tests: string[]
  reasons: string[]
  verdict_sha256: string
}

export type M11MechanismPayload = {
  schema_version: string
  available: boolean
  root_label: string | null
  program: MechanismProgram | null
  battery: DiscriminatingTestBattery | null
  results: InterventionResult[]
  verdict: MechanismVerdict | null
  evaluator_receipts: Array<Record<string, unknown>>
}

// ---- M12: Proof-Carrying Paper & Adversarial Peer Review ----

export type BoundPaperCitation = {
  cite_key: string
  claim_id: string
  ft_id: string
  span_sha256: string
  verbatim_excerpt: string
}

export type BoundPaperMetric = {
  metric_id: string
  label: string
  value: number
  unit: string
  claim_id?: string
  observation_id: string
  receipt_sha256: string
}

export type PaperManifest = {
  schema_version?: string
  paper_id: string
  title: string
  manifest_sha256: string
  proof_bundle_sha256?: string | null
  files?: Record<string, string>
  bound_citations?: BoundPaperCitation[]
  bound_metrics?: BoundPaperMetric[]
  bound_figures?: Array<Record<string, unknown>>
  mechanism_verdict?: {
    program_id?: string
    battery_id?: string
    mechanism_status?: string
    verdict_sha256?: string
  } | null
}

export type PaperAstSection = {
  section_id: string
  heading: string
  kind: string
  prose: string
  citations?: BoundPaperCitation[]
  metrics?: BoundPaperMetric[]
  tables?: Array<{
    table_id: string
    caption: string
    headers: string[]
    rows: Array<Array<string | BoundPaperMetric>>
  }>
  figures?: Array<Record<string, unknown>>
}

export type PaperAst = {
  schema_version?: string
  paper_id: string
  title: string
  authors?: string[]
  proof_bundle_sha256?: string | null
  mechanism_verdict?: PaperManifest['mechanism_verdict']
  sections: PaperAstSection[]
}

export type PaperVerificationIssue = {
  code: string
  path?: string
  message: string
}

export type PaperVerification = {
  ok: boolean
  paper_id?: string | null
  manifest_sha256?: string | null
  issues: PaperVerificationIssue[]
  verified_files?: string[]
  verified_citations?: string[]
}

export type PeerReviewCritique = {
  critique_id: string
  severity: 'minor' | 'major' | 'blocking' | string
  category: string
  message: string
  suggested_action: string
}

export type FollowUpDesignRequest = {
  request_id: string
  source_critique_id: string
  target_kind: string
  specification: string
  status: 'proposed_unregistered' | string
  execution_ready: boolean
}

export type PeerReviewReport = {
  review_id: string
  paper_id: string
  decision: 'accept_verified' | 'major_revision' | 'reject' | string
  critiques: PeerReviewCritique[]
  follow_up_requests: FollowUpDesignRequest[]
  verification_ok: boolean
}

export type M12PaperPayload = {
  schema_version: string
  available: boolean
  root_label: string | null
  paper_ast: PaperAst | null
  verification: PaperVerification | null
  peer_review: PeerReviewReport | null
  manuscript_md: string | null
  manuscript_tex: string | null
  manifest: PaperManifest | null
}

// ---- Token-Authenticated Read-Only Fetch Transport ----

let cachedToken: string | null = null

export function resetWorkbenchTokenCache(): void {
  cachedToken = null
}

async function workbenchSessionToken(signal?: AbortSignal): Promise<string> {
  if (cachedToken) return cachedToken
  const res = await fetch('/api/session', { signal })
  if (!res.ok) throw new Error(`Unable to fetch session token: HTTP ${res.status}`)
  const body = (await res.json()) as { token?: string }
  if (!body.token) throw new Error('Session token missing from /api/session response')
  cachedToken = body.token
  return cachedToken
}

async function workbenchGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  const token = await workbenchSessionToken(signal)
  const res = await fetch(path, {
    method: 'GET',
    signal,
    headers: { 'X-Popper-Token': token },
  })
  const body = (await res.json().catch(() => ({}))) as {
    data?: T
    error?: { code?: string; message?: string }
  }
  if (!res.ok || body.data === undefined) {
    throw new Error(body.error?.message || `Workbench request failed: HTTP ${res.status}`)
  }
  return body.data
}

export function fetchWorkbenchOverview(signal?: AbortSignal): Promise<WorkbenchOverview> {
  return workbenchGet<WorkbenchOverview>('/api/v1/workbench/overview', signal)
}

export function fetchWorkbenchLiterature(options?: {
  topic?: string
  limit?: number
  signal?: AbortSignal
}): Promise<M8LiteraturePayload> {
  const params = new URLSearchParams()
  if (options?.topic && options.topic.trim()) {
    params.set('topic', options.topic.trim())
  }
  if (options?.limit !== undefined && Number.isFinite(options.limit)) {
    params.set('limit', String(Math.max(1, Math.min(50, Math.floor(options.limit)))))
  }
  const qs = params.toString()
  return workbenchGet<M8LiteraturePayload>(
    qs ? `/api/v1/workbench/m8-literature?${qs}` : '/api/v1/workbench/m8-literature',
    options?.signal,
  )
}

export function fetchWorkbenchSwarm(signal?: AbortSignal): Promise<M10SwarmPayload> {
  return workbenchGet<M10SwarmPayload>('/api/v1/workbench/m10-swarm', signal)
}

export function fetchWorkbenchMechanism(signal?: AbortSignal): Promise<M11MechanismPayload> {
  return workbenchGet<M11MechanismPayload>('/api/v1/workbench/m11-mechanism', signal)
}

export function fetchWorkbenchPaper(signal?: AbortSignal): Promise<M12PaperPayload> {
  return workbenchGet<M12PaperPayload>('/api/v1/workbench/m12-paper', signal)
}
