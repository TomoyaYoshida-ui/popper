import { useEffect, useMemo, useRef, useState } from 'react'
import {
  formatSci,
  humanizeStatus,
  type StudioActionKind,
  type StudioArtifacts,
  type StudioArtifactTab,
  type StudioEvent,
  type StudioSessionMeta,
} from '../apiStudio'
import type { InspectorItem } from '../workbench'
import { Markdown } from './Markdown'
import { WorkbenchIcon } from './WorkbenchIcon'

export type StudioStreamProps = {
  session: StudioSessionMeta
  events: StudioEvent[]
  artifacts: StudioArtifacts
  approving?: boolean
  sending?: boolean
  error?: string | null
  onApprove: (approved: boolean, note?: string) => Promise<void> | void
  onSendMessage: (text: string, action?: StudioActionKind) => Promise<void> | void
  onOpenCanvasTab: (tab: StudioArtifactTab) => void
  onInspect?: (item: InspectorItem) => void
}

const ROLE_LABELS: Record<string, { zh: string; en: string; cls: string }> = {
  scout: { zh: '文献侦察', en: 'Scout', cls: 'scout' },
  theorist: { zh: '机理理论', en: 'Theorist', cls: 'theorist' },
  engineer: { zh: '实验工程', en: 'Engineer', cls: 'engineer' },
  skeptic: { zh: '红队质疑', en: 'Skeptic', cls: 'skeptic' },
  statistician: { zh: '统计审计', en: 'Statistician', cls: 'statistician' },
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function eventData(ev: StudioEvent): Record<string, unknown> {
  return asRecord(ev?.data ?? ev?.payload)
}

function str(value: unknown, fallback = ''): string {
  return typeof value === 'string' && value.trim() ? value : fallback
}

function numOr(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

const RAW_ENUM_TOKEN_RE =
  /\b(mechanistically_corroborated_within_tested_interventions|mechanistically_corroborated|confounded_or_unidentified|mechanistically_refuted|insufficient_evidence|approved_for_dev|accept_verified|revise_and_resubmit|reject_unverified|proposed_unregistered|registered_independent_confirmation|single_scientific_authority|local_deterministic|llm_connected)\b/g

function humanizeInline(text: string): string {
  if (!text) return text
  return text.replace(RAW_ENUM_TOKEN_RE, (token) => humanizeStatus(token, token))
}

function formatTime(iso?: string): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

export function StudioStream({
  session,
  events,
  artifacts,
  approving = false,
  sending = false,
  error = null,
  onApprove,
  onSendMessage,
  onOpenCanvasTab,
  onInspect,
}: StudioStreamProps) {
  const [expandedSteps, setExpandedSteps] = useState<Record<number, boolean>>({})
  const [approvalNote, setApprovalNote] = useState('')
  const [draft, setDraft] = useState('')
  const composing = useRef(false)
  const feedRef = useRef<HTMLDivElement>(null)
  const approvalCardRef = useRef<HTMLElement>(null)
  const followRef = useRef(true)

  const safeEvents = Array.isArray(events) ? events : []
  const safeArtifacts = artifacts ?? {}

  useEffect(() => {
    setApprovalNote('')
    setDraft('')
    setExpandedSteps({})
  }, [session?.session_id])

  useEffect(() => {
    if (followRef.current && feedRef.current) {
      feedRef.current.scrollTop = feedRef.current.scrollHeight
    }
  }, [safeEvents.length, session?.status])

  useEffect(() => {
    if (session?.status === 'awaiting_approval') {
      requestAnimationFrame(() => {
        approvalCardRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest' })
      })
    }
  }, [session?.status, safeEvents.length])

  const completedSteps = useMemo(() => {
    const done = new Set<string>()
    for (const ev of safeEvents) {
      if (ev?.type === 'step_completed') {
        const key = ev.step ?? str(eventData(ev).step)
        if (key) done.add(key)
      }
    }
    return done
  }, [safeEvents])

  const approvalResolved = useMemo(
    () => safeEvents.some((ev) => ev?.type === 'approval_resolved') || session?.status !== 'awaiting_approval',
    [safeEvents, session?.status],
  )

  const toggleStep = (seq: number) => {
    setExpandedSteps((prev) => ({ ...prev, [seq]: !prev[seq] }))
  }

  const submitMessage = async () => {
    const text = draft.trim()
    if (!text || sending) return
    setDraft('')
    await onSendMessage(text, 'ask')
  }

  const hasPaper = Boolean(safeArtifacts.paper)

  return (
    <section className="studio-stream-shell" aria-label="实时研究流">
      <div
        className="studio-stream-feed"
        ref={feedRef}
        onScroll={() => {
          const el = feedRef.current
          if (!el) return
          followRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 90
        }}
      >
        <div className="studio-stream-column">
          <article className="studio-user-prompt">
            <div>{session?.prompt ?? ''}</div>
            <div className="studio-user-prompt-meta">
              <span>{session?.title || humanizeStatus(session?.preset)}</span>
              {session?.repo_path && <span>· {session.repo_path}</span>}
              {session?.created_at && <span>· {formatTime(session.created_at)}</span>}
            </div>
          </article>

          {safeEvents.map((ev) => {
            if (!ev) return null
            const payload = eventData(ev)
            const timeText = formatTime(ev.timestamp)

            if (ev.type === 'step_started' || ev.type === 'step_completed') {
              const stepKey = ev.step ?? str(payload.step)
              if (ev.type === 'step_started' && stepKey && completedSteps.has(stepKey)) {
                return null
              }
              const isRunning = ev.type === 'step_started' && session?.status === 'running'
              const isOpen = Boolean(expandedSteps[ev.seq])
              const title = humanizeInline(ev.title || str(payload.title) || str(payload.label) || stepKey || '研究步骤')
              const summary = humanizeInline(ev.summary || str(payload.summary) || str(payload.message))
              const detail = humanizeInline(str(payload.detail))
              return (
                <div key={ev.seq} className={`studio-step-card ${isRunning ? 'running' : ''}`}>
                  <button
                    type="button"
                    className="studio-step-head"
                    aria-expanded={isOpen}
                    onClick={() => toggleStep(ev.seq)}
                  >
                    <span className={`studio-step-dot ${isRunning ? 'running' : ''}`} aria-hidden="true" />
                    <span className="studio-step-title">{title}</span>
                    {summary && <span className="studio-step-summary">{summary}</span>}
                    {timeText && <span className="studio-step-time">{timeText}</span>}
                    <WorkbenchIcon kind="chevron" />
                  </button>
                  {isOpen && (
                    <div className="studio-step-body">
                      {detail ? <p>{detail}</p> : summary ? <p>{summary}</p> : <pre>{JSON.stringify(payload, null, 2)}</pre>}
                    </div>
                  )}
                </div>
              )
            }

            if (ev.type === 'literature_ready') {
              const litArt = asRecord(safeArtifacts.literature)
              const litStats = asRecord(payload.stats ?? litArt.stats)
              const papersArr = Array.isArray(litArt.papers) ? litArt.papers : []
              const contradictionsArr = Array.isArray(litArt.contradictions) ? litArt.contradictions : []
              const gapsArr = Array.isArray(litArt.knowledge_gaps) ? litArt.knowledge_gaps : []
              const paperCount = numOr(
                payload.paper_count ?? litStats.paper_count ?? litStats.papers,
                papersArr.length,
              )
              const contradictionCount = numOr(
                payload.contradiction_count ?? litStats.contradiction_count ?? litStats.contradictions,
                contradictionsArr.length,
              )
              const gapCount = numOr(
                payload.gap_count ?? litStats.gap_count ?? litStats.knowledge_gaps,
                gapsArr.length,
              )
              const quarantined = numOr(
                payload.quarantined_count ?? litStats.quarantined_count ?? litStats.quarantined,
                0,
              )
              return (
                <div key={ev.seq} className="studio-callout-card">
                  <div className="studio-callout-head">
                    <strong>{ev.title || str(payload.title) || '文献图谱与矛盾抽取完成'}</strong>
                    <button type="button" className="mini" onClick={() => onOpenCanvasTab('literature')}>
                      在右侧查看综述与假说 ↗
                    </button>
                  </div>
                  <div className="studio-callout-metrics">
                    <div className="studio-callout-metric"><span>真实索引论文</span><strong>{paperCount}</strong></div>
                    <div className="studio-callout-metric"><span>已验证矛盾</span><strong>{contradictionCount}</strong></div>
                    <div className="studio-callout-metric"><span>研究缺口</span><strong>{gapCount}</strong></div>
                    {quarantined > 0 && (
                      <div className="studio-callout-metric"><span>拦截幻觉引用</span><strong>{quarantined}</strong></div>
                    )}
                  </div>
                </div>
              )
            }

            if (ev.type === 'approval_required') {
              const charter = asRecord(payload.charter ?? safeArtifacts.charter)
              const question = str(
                charter.research_question ?? charter.question ?? payload.research_question,
                session?.prompt ?? '',
              )
              const hypothesis = str(
                charter.primary_hypothesis ?? charter.hypothesis ?? charter.title ?? payload.hypothesis,
                '待锁死预注册假说',
              )
              const falsification = str(
                charter.falsification_criterion ?? charter.falsification ?? payload.falsification,
                '若确认集效应量未跨过预注册阈值或守恒律失效，则判定反驳。',
              )
              const metric = str(charter.primary_metric ?? payload.metric, '冻结评估器主指标')
              const isWaiting = session?.status === 'awaiting_approval' && !approvalResolved
              return (
                <section
                  key={ev.seq}
                  ref={isWaiting ? approvalCardRef : undefined}
                  className={`studio-approval-card ${isWaiting ? '' : 'resolved'}`}
                  aria-label="预注册研究章程审批"
                >
                  <div className="studio-approval-head">
                    <div className="studio-approval-title">
                      <WorkbenchIcon kind="shield" />
                      <span>预注册研究章程 · 等待你的批准</span>
                    </div>
                    <span className={`status-pill ${isWaiting ? 'warn' : 'ok'}`}>
                      {isWaiting ? '等待锁死评估器' : '已完成裁决'}
                    </span>
                  </div>

                  <p className="muted" style={{ fontSize: 12.5, lineHeight: 1.6 }}>
                    批准后将冻结评估器与确认集边界，启动五角色学术辩论、隔离沙箱演化与独立验证；群体讨论无权解锁确认集。
                  </p>

                  <div className="studio-approval-grid">
                    <div className="studio-approval-fact"><span>研究问题</span><strong>{question}</strong></div>
                    <div className="studio-approval-fact"><span>主验证假说</span><strong>{hypothesis}</strong></div>
                    <div className="studio-approval-fact"><span>主评估指标</span><strong>{metric}</strong></div>
                    <div className="studio-approval-fact"><span>证伪条件</span><strong>{falsification}</strong></div>
                  </div>

                  {isWaiting && (
                    <>
                      <input
                        className="studio-approval-note"
                        aria-label="预注册审批备注"
                        placeholder="可选：补充约束条件或修改建议（留痕入研究记录）…"
                        value={approvalNote}
                        disabled={approving}
                        onChange={(event) => setApprovalNote(event.target.value)}
                      />
                      <div className="studio-approval-actions">
                        <button
                          type="button"
                          className="btn primary"
                          disabled={approving}
                          onClick={() => { void onApprove(true, approvalNote.trim() || undefined) }}
                        >
                          {approving ? '正在锁死评估器…' : '批准并锁死评估器，开始实验'}
                        </button>
                        <button
                          type="button"
                          className="btn"
                          disabled={approving}
                          onClick={() => { void onApprove(false, approvalNote.trim() || '需要调整方案') }}
                        >
                          暂不启动 / 调整章程
                        </button>
                        <button type="button" className="btn ghost" onClick={() => onOpenCanvasTab('literature')}>
                          查看完整章程
                        </button>
                      </div>
                    </>
                  )}
                </section>
              )
            }

            if (ev.type === 'approval_resolved') {
              const approved = payload.approved !== false
              return (
                <div key={ev.seq} className="studio-step-card">
                  <div className="studio-step-head">
                    <span className={`studio-step-dot ${approved ? '' : 'bad'}`} aria-hidden="true" />
                    <span className="studio-step-title">
                      {approved ? '已批准预注册章程并锁死评估器' : '已驳回当前研究章程'}
                    </span>
                    {str(payload.note) && <span className="studio-step-summary">{str(payload.note)}</span>}
                    {timeText && <span className="studio-step-time">{timeText}</span>}
                  </div>
                </div>
              )
            }

            if (ev.type === 'swarm_envelope') {
              const env = asRecord(payload.envelope ?? payload)
              const inner = asRecord(env.payload)
              const roleKey = str(env.role ?? payload.role, 'theorist').toLowerCase()
              const roleMeta = ROLE_LABELS[roleKey] ?? { zh: humanizeStatus(roleKey), en: roleKey, cls: 'neutral' }
              const round = env.round != null ? Number(env.round) : payload.round != null ? Number(payload.round) : null
              const content = str(
                env.content ??
                  inner.summary ??
                  inner.statement ??
                  inner.reason ??
                  env.summary ??
                  env.message ??
                  payload.summary ??
                  ev.summary,
              )
              const blocking = Boolean(env.blocking ?? inner.blocking ?? payload.blocking)
              const envelopeId = str(env.envelope_id ?? payload.envelope_id ?? ev.event_id, `ENV-${ev.seq}`)
              return (
                <article
                  key={ev.seq}
                  className={`studio-swarm-card ${blocking ? 'blocking' : ''}`}
                >
                  <div className="studio-swarm-head">
                    <span className={`studio-role-badge ${roleMeta.cls}`}>
                      {roleMeta.zh} · {roleMeta.en}
                    </span>
                    {round != null && <span className="status-pill neutral tabular-nums">第 {round} 轮</span>}
                    {blocking && <span className="status-pill warn">红队阻断项</span>}
                    <button
                      type="button"
                      className="mini"
                      style={{ marginLeft: 'auto' }}
                      onClick={() => onInspect?.({
                        kind: 'swarm_envelope',
                        id: envelopeId,
                        title: `${roleMeta.zh} · 第 ${round ?? 1} 轮`,
                        round,
                        role: roleKey,
                        stance: str(env.stance ?? inner.stance ?? payload.stance) || null,
                        content,
                        envelopeSha256: str(env.envelope_sha256 ?? payload.envelope_sha256) || null,
                        parentSha256: str(env.parent_sha256 ?? payload.parent_sha256) || null,
                        blocking,
                        raw: env,
                      })}
                    >
                      查看信封
                    </button>
                  </div>
                  <div className="studio-swarm-body">{content}</div>
                </article>
              )
            }

            if (ev.type === 'experiment_ready') {
              const exp = safeArtifacts.experiment ?? asRecord(payload.experiment ?? payload)
              const series = Array.isArray(exp.chart_series) ? exp.chart_series : []
              const callouts = series
                .flatMap((s) => (s && Array.isArray(s.callouts) ? s.callouts : []))
                .slice(0, 3)
              const modified = Array.isArray(exp.modified_files) ? exp.modified_files.length : 0
              const created = Array.isArray(exp.created_files) ? exp.created_files.length : 0
              return (
                <div key={ev.seq} className="studio-callout-card">
                  <div className="studio-callout-head">
                    <strong>{ev.title || str(payload.title) || '隔离沙箱实验与冻结评估完成'}</strong>
                    <button type="button" className="mini" onClick={() => onOpenCanvasTab('experiment')}>
                      查看图表与代码差异 ↗
                    </button>
                  </div>
                  {(ev.summary || str(payload.summary)) && (
                    <p className="muted" style={{ fontSize: 12.5 }}>{ev.summary || str(payload.summary)}</p>
                  )}
                  <div className="studio-callout-metrics">
                    {callouts.map((c, idx) => (
                      <div key={idx} className="studio-callout-metric">
                        <span>{c.label}</span>
                        <strong>{typeof c.value === 'number' ? formatSci(c.value) : String(c.value)}</strong>
                      </div>
                    ))}
                    <div className="studio-callout-metric">
                      <span>代码演进</span>
                      <strong>{modified + created} 个文件</strong>
                    </div>
                    <div className="studio-callout-metric">
                      <span>评估器状态</span>
                      <strong>已冻结密封</strong>
                    </div>
                  </div>
                </div>
              )
            }

            if (ev.type === 'mechanism_ready') {
              const mech = asRecord(safeArtifacts.mechanism ?? payload.mechanism ?? payload)
              const verdict = asRecord(mech.verdict)
              const rawStatus = str(verdict.status ?? payload.verdict_status, 'corroborated')
              const tone =
                rawStatus.includes('corroborated') || rawStatus === 'supported'
                  ? 'ok'
                  : rawStatus.includes('refuted')
                    ? 'bad'
                    : 'warn'
              return (
                <div key={ev.seq} className="studio-callout-card">
                  <div className="studio-callout-head">
                    <strong>{ev.title || str(payload.title) || '因果机理图谱与四类鉴别检验完成'}</strong>
                    <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
                      <span className={`status-pill ${tone}`}>
                        {humanizeStatus(rawStatus)}
                      </span>
                      <button type="button" className="mini" onClick={() => onOpenCanvasTab('mechanism')}>
                        查看因果图 ↗
                      </button>
                    </div>
                  </div>
                  {(ev.summary || str(payload.summary)) && (
                    <p className="muted" style={{ fontSize: 12.5 }}>{ev.summary || str(payload.summary)}</p>
                  )}
                </div>
              )
            }

            if (ev.type === 'paper_ready') {
              const paper = asRecord(safeArtifacts.paper ?? payload.paper ?? payload)
              const verification = asRecord(paper.verification)
              const ok = verification.ok !== false
              return (
                <div key={ev.seq} className="studio-callout-card">
                  <div className="studio-callout-head">
                    <strong>{ev.title || str(payload.title) || '带证明论文编译与离线验真完成'}</strong>
                    <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
                      <span className={`status-pill ${ok ? 'ok' : 'bad'}`}>
                        {ok ? '离线验真通过' : '存在未通过项'}
                      </span>
                      <button type="button" className="mini" onClick={() => onOpenCanvasTab('paper')}>
                        阅读论文与证明 ↗
                      </button>
                    </div>
                  </div>
                  {(ev.summary || str(payload.summary)) && (
                    <p className="muted" style={{ fontSize: 12.5 }}>{ev.summary || str(payload.summary)}</p>
                  )}
                </div>
              )
            }

            if (ev.type === 'assistant_message') {
              const text = str(payload.text ?? payload.message ?? ev.summary)
              return (
                <article key={ev.seq} className="studio-assistant-msg">
                  <div className="studio-assistant-label">
                    <span className="agent-dot" aria-hidden="true" />
                    <span>Popper</span>
                    {timeText && <span className="studio-step-time">{timeText}</span>}
                  </div>
                  <div className="studio-assistant-prose">
                    <Markdown text={text} />
                  </div>
                </article>
              )
            }

            if (ev.type === 'error') {
              return (
                <div key={ev.seq} className="notice err" role="alert">
                  {ev.summary || str(payload.message) || str(payload.error) || '执行过程中发生错误'}
                </div>
              )
            }

            if (ev.type === 'session_completed') {
              return (
                <div key={ev.seq} className="studio-step-card">
                  <div className="studio-step-head">
                    <span className="studio-step-dot" aria-hidden="true" />
                    <span className="studio-step-title">本研究阶段已完成</span>
                    <span className="studio-step-summary">{ev.summary || str(payload.summary) || '所有产物均已绑定到右侧证据画布。'}</span>
                    {timeText && <span className="studio-step-time">{timeText}</span>}
                  </div>
                </div>
              )
            }

            return null
          })}

          {session?.status === 'running' && (
            <div className="agent-working" role="status">
              <span className="pulse-dot" />
              <span>{session.current_step ? `正在执行：${session.current_step}…` : '正在实时推进科研流程…'}</span>
            </div>
          )}

          {error && <div className="notice err" role="alert">{error}</div>}
        </div>
      </div>

      <footer className="studio-stream-footer">
        <div className="studio-followup-box">
          {hasPaper && (
            <div className="studio-quick-actions">
              <button
                type="button"
                className="studio-pill-btn"
                disabled={sending}
                onClick={() => { void onSendMessage('重新执行离线论文验真并报告结果', 'verify_paper') }}
              >
                <WorkbenchIcon kind="shield" />
                离线验真论文
              </button>
              <button
                type="button"
                className="studio-pill-btn"
                disabled={sending}
                onClick={() => { void onSendMessage('触发红队对抗审稿并列出潜在漏洞', 'peer_review') }}
              >
                <WorkbenchIcon kind="swarm" />
                触发红队审稿
              </button>
              <button
                type="button"
                className="studio-pill-btn"
                onClick={() => onOpenCanvasTab('paper')}
              >
                <WorkbenchIcon kind="paper" />
                打开论文画布
              </button>
            </div>
          )}

          <div className="studio-followup-row">
            <textarea
              aria-label="继续提问或发出研究指令"
              rows={1}
              value={draft}
              disabled={sending}
              placeholder="针对实验数字、文献矛盾或论文结论继续追问…"
              onChange={(event) => setDraft(event.target.value)}
              onCompositionStart={() => { composing.current = true }}
              onCompositionEnd={() => { composing.current = false }}
              onKeyDown={(event) => {
                if (
                  event.key === 'Enter' &&
                  !event.shiftKey &&
                  !event.nativeEvent.isComposing &&
                  !composing.current
                ) {
                  event.preventDefault()
                  void submitMessage()
                }
              }}
            />
            <button
              type="button"
              className="send-button"
              aria-label="发送追问"
              disabled={sending || !draft.trim()}
              onClick={() => { void submitMessage() }}
            >
              <WorkbenchIcon kind="arrowUp" />
            </button>
          </div>
        </div>
        <div className="studio-followup-note">
          对话回答基于本会话已验证产物生成；任何科学数字均绑定至右侧证据画布中的原始观测与文献定位。
        </div>
      </footer>
    </section>
  )
}
