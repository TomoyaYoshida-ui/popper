import { useEffect, useMemo, useState } from 'react'
import {
  fetchWorkbenchSwarm,
  type M10SwarmPayload,
  type SwarmDebateEntry,
  type SwarmDecisionPayload,
} from '../apiWorkbench'
import type { InspectorItem } from '../workbench'

export type SwarmDebateViewProps = {
  onInspect?: (item: InspectorItem) => void
  data?: M10SwarmPayload | null
}

const SWARM_ROLES = ['scout', 'theorist', 'engineer', 'skeptic', 'statistician'] as const
type RoleFilter = 'all' | (typeof SWARM_ROLES)[number]

const ROLE_LABELS: Record<string, string> = {
  scout: 'Scout',
  theorist: 'Theorist',
  engineer: 'Engineer',
  skeptic: 'Skeptic',
  statistician: 'Statistician',
  adjudicator: 'Adjudicator',
}

function shortHash(hash?: string | null, len = 12): string {
  if (!hash) return '—'
  return hash.length > len ? `${hash.slice(0, len)}…` : hash
}

function isBlockingSkeptic(entry: SwarmDebateEntry, blockingIds: Set<string>): boolean {
  if (entry.role !== 'skeptic') return false
  if (blockingIds.has(entry.entry_id)) return true
  const verdict = String(entry.payload.verdict ?? '').toLowerCase()
  const severity = String(entry.payload.severity ?? '').toLowerCase()
  return verdict === 'block' || verdict === 'reject' || severity === 'blocking'
}

function roleDotColor(role: string, blocking: boolean): string {
  if (blocking) return 'var(--bad, var(--red))'
  if (role === 'statistician') return 'var(--ok)'
  if (role === 'skeptic') return 'var(--warn)'
  if (role === 'scout' || role === 'theorist') return 'var(--accent)'
  return 'var(--muted)'
}

function summarizeEnvelope(entry: SwarmDebateEntry): { headline: string; stance?: string; body: string } {
  const p = entry.payload
  if (entry.role === 'scout') {
    const gaps = Array.isArray(p.gap_ids) ? p.gap_ids.length : 0
    const contradictions = Array.isArray(p.contradiction_ids) ? p.contradiction_ids.length : 0
    const fts = Array.isArray(p.ft_ids) ? p.ft_ids.length : 0
    return {
      headline: `${gaps} gaps · ${contradictions} contradictions · ${fts} FT spans`,
      stance: 'grounded_scan',
      body: String(p.summary ?? 'Literature scan completed.'),
    }
  }
  if (entry.role === 'theorist') {
    const hypId = String(p.hypothesis_id ?? '')
    return {
      headline: hypId ? `Hypothesis ${hypId}` : 'Hypothesis proposal',
      stance: typeof p.charter_id === 'string' ? p.charter_id : 'proposed',
      body: String(p.statement ?? p.mechanism_sketch ?? ''),
    }
  }
  if (entry.role === 'engineer') {
    const preflight = p.preflight_ok === true ? 'preflight_ok' : p.preflight_ok === false ? 'preflight_failed' : 'proposal_only'
    const files = Array.isArray(p.target_files) ? p.target_files.length : 0
    return {
      headline: `${preflight} · ${files} target files`,
      stance: preflight,
      body: String(p.notes ?? 'Engineering preflight envelope.'),
    }
  }
  if (entry.role === 'skeptic') {
    const verdict = String(p.verdict ?? 'review')
    const severity = String(p.severity ?? 'info')
    const findings = Array.isArray(p.findings) ? p.findings.map(String) : []
    return {
      headline: `${verdict} (${severity}) · ${String(p.check_kind ?? 'audit')}`,
      stance: `${verdict}:${severity}`,
      body: findings.join(' ') || 'Skeptic red-team audit.',
    }
  }
  if (entry.role === 'statistician') {
    const tau = typeof p.tau_eff === 'number' ? p.tau_eff.toFixed(4) : '—'
    const mAfter = p.multiplicity_m_after != null ? String(p.multiplicity_m_after) : '—'
    const approved = p.approved === true ? 'approved' : 'blocked'
    return {
      headline: `tau_eff(${mAfter}) = ${tau} · dev ${String(p.dev_runs_planned ?? '—')}/${String(p.dev_runs_remaining ?? '—')}`,
      stance: approved,
      body: String(p.reason ?? 'Multiplicity & budget audit.'),
    }
  }
  return {
    headline: entry.entry_id,
    body: JSON.stringify(p),
  }
}

export function SwarmDebateView({ onInspect, data }: SwarmDebateViewProps) {
  const [payload, setPayload] = useState<M10SwarmPayload | null>(data ?? null)
  const [loading, setLoading] = useState<boolean>(data === undefined)
  const [error, setError] = useState<string | null>(null)
  const [roleFilter, setRoleFilter] = useState<RoleFilter>('all')
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({})
  const [reloadNonce, setReloadNonce] = useState(0)

  useEffect(() => {
    if (data !== undefined) {
      setPayload(data)
      setLoading(false)
      setError(null)
      return
    }
    const controller = new AbortController()
    let alive = true
    setLoading(true)
    setError(null)
    fetchWorkbenchSwarm(controller.signal)
      .then((res) => {
        if (alive) setPayload(res)
      })
      .catch((err) => {
        if (alive && (err as Error).name !== 'AbortError') {
          setError((err as Error).message || 'Failed to load M10 swarm debate.')
        }
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
      controller.abort()
    }
  }, [data, reloadNonce])

  const blockingIds = useMemo(() => {
    const ids = new Set<string>()
    for (const d of payload?.decisions ?? []) {
      for (const bid of d.payload.blocking_skeptic_ids ?? []) ids.add(bid)
    }
    return ids
  }, [payload?.decisions])

  const latestStatistician = useMemo(() => {
    const stats = (payload?.envelopes ?? []).filter((e) => e.role === 'statistician')
    return stats.length > 0 ? stats[stats.length - 1] : null
  }, [payload?.envelopes])

  const rounds = useMemo(() => {
    const map = new Map<
      number,
      {
        roundIdx: number
        envelopes: SwarmDebateEntry[]
        decisions: SwarmDebateEntry<SwarmDecisionPayload>[]
      }
    >()
    for (const env of payload?.envelopes ?? []) {
      const bucket = map.get(env.round_idx) ?? { roundIdx: env.round_idx, envelopes: [], decisions: [] }
      bucket.envelopes.push(env)
      map.set(env.round_idx, bucket)
    }
    for (const dec of payload?.decisions ?? []) {
      const bucket = map.get(dec.round_idx) ?? { roundIdx: dec.round_idx, envelopes: [], decisions: [] }
      bucket.decisions.push(dec)
      map.set(dec.round_idx, bucket)
    }
    return [...map.values()].sort((a, b) => a.roundIdx - b.roundIdx)
  }, [payload?.envelopes, payload?.decisions])

  const roleCounts = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const r of SWARM_ROLES) counts[r] = 0
    for (const env of payload?.envelopes ?? []) {
      counts[env.role] = (counts[env.role] ?? 0) + 1
    }
    return counts
  }, [payload?.envelopes])

  const inspectEnvelope = (entry: SwarmDebateEntry) => {
    const summary = summarizeEnvelope(entry)
    const blocking = isBlockingSkeptic(entry, blockingIds)
    onInspect?.({
      kind: 'swarm_envelope',
      id: entry.entry_id,
      title: `${ROLE_LABELS[entry.role] ?? entry.role} · Round ${entry.round_idx}`,
      round: entry.round_idx,
      role: entry.role,
      stance: summary.stance ?? null,
      content: summary.body,
      envelopeSha256: entry.entry_sha256,
      parentSha256: entry.prev_sha256,
      blocking,
      raw: entry,
    })
  }

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }))
  }

  if (loading) {
    return (
      <section aria-label="Research Swarm Debate (M10)" style={styles.surface}>
        <div style={styles.emptyCard}>
          <div style={styles.eyebrow}>M10 · 5-ROLE RESEARCH SWARM</div>
          <p style={styles.mutedText}>Loading hash-chained swarm debate transcript…</p>
        </div>
      </section>
    )
  }

  if (error) {
    return (
      <section aria-label="Research Swarm Debate (M10)" style={styles.surface}>
        <div style={{ ...styles.emptyCard, borderColor: 'var(--bad, var(--red))' }}>
          <div style={styles.eyebrow}>M10 · SWARM DEBATE UNAVAILABLE</div>
          <p style={{ color: 'var(--bad, var(--red))', fontSize: 13, margin: '6px 0 12px' }}>{error}</p>
          <button type="button" style={styles.btn} onClick={() => setReloadNonce((n) => n + 1)}>
            Retry
          </button>
        </div>
      </section>
    )
  }

  if (!payload || !payload.available) {
    return (
      <section aria-label="Research Swarm Debate (M10)" style={styles.surface}>
        <div style={styles.emptyCard}>
          <div style={styles.eyebrow}>M10 · 5-ROLE RESEARCH SWARM</div>
          <h2 style={styles.emptyTitle}>No swarm debate transcript in this workspace</h2>
          <p style={styles.mutedText}>
            Run an M10 5-role debate (<code style={styles.mono}>debate.sqlite</code>) to inspect chronological
            Scout, Theorist, Engineer, Skeptic, and Statistician envelopes under Single Scientific Authority.
          </p>
          {data === undefined && (
            <button type="button" style={{ ...styles.btn, marginTop: 12 }} onClick={() => setReloadNonce((n) => n + 1)}>
              Refresh debate
            </button>
          )}
        </div>
      </section>
    )
  }

  const chainOk = payload.chain_verification?.ok ?? payload.summary?.chain_ok ?? false
  const chainCount = payload.chain_verification?.count ?? payload.summary?.total_entries ?? payload.envelopes.length
  const chainReason = payload.chain_verification?.reason ?? payload.summary?.chain_reason ?? null
  const confirmationLocked = payload.confirmation_unlocked === false

  const statPayload = latestStatistician?.payload ?? null
  const tauEff = typeof statPayload?.tau_eff === 'number' ? statPayload.tau_eff : null
  const mAfter = statPayload?.multiplicity_m_after != null ? Number(statPayload.multiplicity_m_after) : null
  const devPlanned = statPayload?.dev_runs_planned != null ? Number(statPayload.dev_runs_planned) : null
  const devRemaining = statPayload?.dev_runs_remaining != null ? Number(statPayload.dev_runs_remaining) : null

  return (
    <section aria-label="Research Swarm Debate (M10)" style={styles.surface}>
      {/* Authority & Integrity Header */}
      <header style={styles.header}>
        <div style={styles.headerLeft}>
          <span style={styles.eyebrow}>M10 · 5-ROLE RESEARCH SWARM DEBATE</span>
          <div style={styles.titleRow}>
            <h1 style={styles.title}>Single Authority · Confirmation Locked</h1>
            <span style={confirmationLocked ? styles.okPill : styles.badPill}>
              <span style={{ ...styles.dot, background: confirmationLocked ? 'var(--ok)' : 'var(--bad, var(--red))' }} />
              {confirmationLocked ? 'Holdout & Confirmation Locked' : 'Authority Boundary Alert'}
            </span>
            <span style={chainOk ? styles.okPill : styles.badPill} title={chainReason ?? undefined}>
              <span style={{ ...styles.dot, background: chainOk ? 'var(--ok)' : 'var(--bad, var(--red))' }} />
              {chainOk ? `SHA-256 Chain Verified · ${chainCount}` : `Chain Broken · ${chainReason ?? 'error'}`}
            </span>
            {tauEff !== null && (
              <span style={styles.accentPill} data-testid="statistician-tau-pill">
                tau_eff({mAfter ?? 'M'}) = {tauEff.toFixed(4)}
                {devPlanned != null && devRemaining != null ? ` · Budget ${devPlanned}/${devRemaining}` : ''}
              </span>
            )}
          </div>
        </div>
        {data === undefined && (
          <button type="button" style={styles.btn} onClick={() => setReloadNonce((n) => n + 1)}>
            Refresh
          </button>
        )}
      </header>

      {/* Role Filter Pills */}
      <div style={styles.filterBar} role="group" aria-label="Filter swarm debate by role">
        <button
          type="button"
          aria-pressed={roleFilter === 'all'}
          onClick={() => setRoleFilter('all')}
          style={roleFilter === 'all' ? styles.filterPillActive : styles.filterPill}
        >
          All ({payload.envelopes.length})
        </button>
        {SWARM_ROLES.map((role) => (
          <button
            key={role}
            type="button"
            aria-pressed={roleFilter === role}
            onClick={() => setRoleFilter(role)}
            style={roleFilter === role ? styles.filterPillActive : styles.filterPill}
          >
            {ROLE_LABELS[role]} ({roleCounts[role] ?? 0})
          </button>
        ))}
      </div>

      {/* Chronological Multi-Round Timeline */}
      <div style={styles.timeline}>
        {rounds.map((round) => {
          const visibleEnvelopes = round.envelopes.filter(
            (e) => roleFilter === 'all' || e.role === roleFilter,
          )
          const blockingEnvelopes = round.envelopes.filter((e) => isBlockingSkeptic(e, blockingIds))

          return (
            <div key={round.roundIdx} style={styles.roundBlock}>
              <div style={styles.roundHeader}>
                <span style={styles.roundBadge}>Round {round.roundIdx}</span>
                <span style={styles.mutedSmall}>
                  {visibleEnvelopes.length} of {round.envelopes.length} envelopes shown
                </span>
              </div>

              {/* Skeptic Blocking Callout Banner(s) */}
              {blockingEnvelopes.map((skepticEnv) => {
                const findings = Array.isArray(skepticEnv.payload.findings)
                  ? skepticEnv.payload.findings.map(String)
                  : []
                const remediations = Array.isArray(skepticEnv.payload.required_remediation)
                  ? skepticEnv.payload.required_remediation.map(String)
                  : []
                return (
                  <div
                    key={`block-${skepticEnv.entry_id}`}
                    role="alert"
                    style={styles.blockingCallout}
                  >
                    <div style={styles.blockingHead}>
                      <span style={styles.badPill}>Blocking Skeptic Callout</span>
                      <code style={styles.monoMuted}>{skepticEnv.entry_id}</code>
                      <button
                        type="button"
                        style={styles.inspectLink}
                        onClick={() => inspectEnvelope(skepticEnv)}
                      >
                        Inspect →
                      </button>
                    </div>
                    {findings.length > 0 && (
                      <p style={styles.prose}>{findings.join(' ')}</p>
                    )}
                    {remediations.length > 0 && (
                      <p style={styles.mutedSmall}>
                        Required remediation: {remediations.join(' · ')}
                      </p>
                    )}
                  </div>
                )
              })}

              {/* Chronological Role Envelopes */}
              {visibleEnvelopes.length === 0 ? (
                <div style={styles.emptyRound}>No {roleFilter} envelopes in Round {round.roundIdx}.</div>
              ) : (
                <div style={styles.envelopeList}>
                  {visibleEnvelopes.map((entry) => {
                    const summary = summarizeEnvelope(entry)
                    const blocking = isBlockingSkeptic(entry, blockingIds)
                    const expanded = Boolean(expandedIds[entry.entry_id])
                    const dotColor = roleDotColor(entry.role, blocking)

                    return (
                      <article
                        key={entry.entry_id}
                        style={{
                          ...styles.envelopeCard,
                          borderColor: blocking ? 'var(--bad, var(--red))' : 'var(--border)',
                        }}
                      >
                        <div style={styles.envelopeRow}>
                          <button
                            type="button"
                            aria-expanded={expanded}
                            onClick={() => toggleExpand(entry.entry_id)}
                            style={styles.envelopeToggle}
                          >
                            <span style={{ ...styles.dot, background: dotColor }} />
                            <span style={styles.roleTag}>{ROLE_LABELS[entry.role] ?? entry.role}</span>
                            <span style={styles.seqTag}>#{entry.seq}</span>
                            <span style={styles.headlineText}>{summary.headline}</span>
                            <span style={styles.chevron}>{expanded ? '▾' : '▸'}</span>
                          </button>

                          <div style={styles.envelopeMetaRight}>
                            <code style={styles.hashMono} title={entry.entry_sha256}>
                              {shortHash(entry.entry_sha256, 10)}
                            </code>
                            <button
                              type="button"
                              style={styles.inspectBtn}
                              onClick={() => inspectEnvelope(entry)}
                            >
                              Inspect
                            </button>
                          </div>
                        </div>

                        {expanded && (
                          <div style={styles.envelopeBody}>
                            <p style={styles.prose}>{summary.body}</p>
                            <dl style={styles.factsGrid}>
                              <div>
                                <dt style={styles.factKey}>Entry ID</dt>
                                <dd style={styles.factVal}><code>{entry.entry_id}</code></dd>
                              </div>
                              <div>
                                <dt style={styles.factKey}>Prev SHA-256</dt>
                                <dd style={styles.factVal}><code>{shortHash(entry.prev_sha256, 16)}</code></dd>
                              </div>
                              <div>
                                <dt style={styles.factKey}>Entry SHA-256</dt>
                                <dd style={styles.factVal}><code>{shortHash(entry.entry_sha256, 16)}</code></dd>
                              </div>
                              <div>
                                <dt style={styles.factKey}>Timestamp</dt>
                                <dd style={styles.factVal}>{entry.created_at}</dd>
                              </div>
                            </dl>
                          </div>
                        )}
                      </article>
                    )
                  })}
                </div>
              )}

              {/* Round Adjudication Decision(s) */}
              {round.decisions.map((dec) => {
                const approved = dec.payload.outcome === 'approved_for_dev'
                return (
                  <div key={dec.entry_id} style={styles.decisionCard}>
                    <div style={styles.decisionHead}>
                      <div style={styles.inlineGroup}>
                        <span style={approved ? styles.okPill : styles.warnPill}>
                          Adjudicator · {dec.payload.outcome}
                        </span>
                        <code style={styles.monoMuted}>{dec.entry_id}</code>
                        {dec.payload.proposal_id && (
                          <code style={styles.monoAccent}>{dec.payload.proposal_id}</code>
                        )}
                      </div>
                      <button
                        type="button"
                        style={styles.inspectBtn}
                        onClick={() =>
                          onInspect?.({
                            kind: 'swarm_envelope',
                            id: dec.entry_id,
                            title: `Adjudicator Decision · Round ${dec.round_idx}`,
                            round: dec.round_idx,
                            role: 'adjudicator',
                            stance: dec.payload.outcome,
                            content: dec.payload.reasons.join(' '),
                            envelopeSha256: dec.entry_sha256,
                            parentSha256: dec.prev_sha256,
                            blocking: (dec.payload.blocking_skeptic_ids?.length ?? 0) > 0,
                            raw: dec,
                          })
                        }
                      >
                        Inspect Decision
                      </button>
                    </div>
                    {dec.payload.reasons.length > 0 && (
                      <p style={styles.prose}>{dec.payload.reasons.join(' ')}</p>
                    )}
                  </div>
                )
              })}
            </div>
          )
        })}
      </div>
    </section>
  )
}

const styles: Record<string, React.CSSProperties> = {
  surface: {
    display: 'flex',
    flexDirection: 'column',
    gap: 16,
    padding: '20px 24px 36px',
    color: 'var(--fg)',
    fontFamily: 'var(--sans, var(--font))',
    background: 'var(--bg)',
    minHeight: '100%',
  },
  header: {
    display: 'flex',
    alignItems: 'flex-end',
    justifyContent: 'space-between',
    gap: 12,
    flexWrap: 'wrap',
    paddingBottom: 12,
    borderBottom: '1px solid var(--border)',
  },
  headerLeft: { display: 'flex', flexDirection: 'column', gap: 5, minWidth: 0 },
  eyebrow: {
    fontSize: 11,
    fontWeight: 600,
    letterSpacing: '0.06em',
    color: 'var(--faint)',
    textTransform: 'uppercase',
  },
  titleRow: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' },
  title: { fontSize: 18, fontWeight: 600, color: 'var(--fg)', margin: 0, letterSpacing: '-0.02em' },
  filterBar: { display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' },
  filterPill: {
    border: '1px solid var(--border)',
    background: 'var(--panel)',
    color: 'var(--muted)',
    borderRadius: 999,
    padding: '4px 10px',
    fontSize: 11.5,
    cursor: 'pointer',
    fontVariantNumeric: 'tabular-nums',
  },
  filterPillActive: {
    border: '1px solid var(--accent)',
    background: 'var(--card)',
    color: 'var(--fg)',
    borderRadius: 999,
    padding: '4px 10px',
    fontSize: 11.5,
    fontWeight: 500,
    cursor: 'pointer',
    fontVariantNumeric: 'tabular-nums',
  },
  timeline: { display: 'flex', flexDirection: 'column', gap: 18, maxWidth: 960 },
  roundBlock: {
    display: 'flex',
    flexDirection: 'column',
    gap: 10,
    borderLeft: '1px solid var(--border)',
    paddingLeft: 14,
  },
  roundHeader: { display: 'flex', alignItems: 'center', gap: 10 },
  roundBadge: {
    fontSize: 11.5,
    fontWeight: 600,
    color: 'var(--fg)',
    border: '1px solid var(--border)',
    background: 'var(--panel)',
    borderRadius: 999,
    padding: '2px 9px',
    fontVariantNumeric: 'tabular-nums',
  },
  blockingCallout: {
    border: '1px solid var(--bad, var(--red))',
    borderRadius: 8,
    background: 'var(--card)',
    padding: '10px 12px',
    display: 'flex',
    flexDirection: 'column',
    gap: 6,
  },
  blockingHead: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' },
  envelopeList: { display: 'flex', flexDirection: 'column', gap: 8 },
  envelopeCard: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--panel)',
    overflow: 'hidden',
  },
  envelopeRow: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 8,
    padding: '8px 10px',
    flexWrap: 'wrap',
  },
  envelopeToggle: {
    flex: '1 1 280px',
    minWidth: 0,
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    background: 'transparent',
    border: 0,
    padding: 0,
    color: 'var(--fg)',
    textAlign: 'left',
    cursor: 'pointer',
  },
  roleTag: {
    fontSize: 11.5,
    fontWeight: 600,
    color: 'var(--fg)',
    minWidth: 78,
  },
  seqTag: {
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--faint)',
    fontVariantNumeric: 'tabular-nums',
  },
  headlineText: {
    fontSize: 12.5,
    color: 'var(--muted)',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
    flex: 1,
    fontVariantNumeric: 'tabular-nums',
  },
  chevron: { fontSize: 11, color: 'var(--faint)', marginLeft: 4 },
  envelopeMetaRight: { display: 'flex', alignItems: 'center', gap: 8, flex: 'none' },
  hashMono: {
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--faint)',
    fontVariantNumeric: 'tabular-nums',
  },
  inspectBtn: {
    border: '1px solid var(--border)',
    background: 'var(--card)',
    color: 'var(--fg)',
    borderRadius: 6,
    padding: '3px 8px',
    fontSize: 11,
    cursor: 'pointer',
  },
  inspectLink: {
    marginLeft: 'auto',
    border: 0,
    background: 'transparent',
    color: 'var(--accent)',
    fontSize: 11.5,
    cursor: 'pointer',
    padding: 0,
  },
  envelopeBody: {
    borderTop: '1px solid var(--border)',
    background: 'var(--card)',
    padding: '10px 12px',
    display: 'flex',
    flexDirection: 'column',
    gap: 10,
  },
  factsGrid: {
    display: 'grid',
    gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))',
    gap: 8,
    margin: 0,
  },
  factKey: { fontSize: 10.5, color: 'var(--faint)', textTransform: 'uppercase', letterSpacing: '0.04em' },
  factVal: {
    margin: '2px 0 0',
    fontSize: 11.5,
    color: 'var(--muted)',
    fontFamily: 'var(--mono)',
    fontVariantNumeric: 'tabular-nums',
  },
  decisionCard: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--card)',
    padding: '10px 12px',
    display: 'flex',
    flexDirection: 'column',
    gap: 6,
  },
  decisionHead: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 8,
    flexWrap: 'wrap',
  },
  inlineGroup: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' },
  emptyRound: { fontSize: 12, color: 'var(--muted)', padding: '6px 2px' },
  dot: { width: 6, height: 6, borderRadius: '50%', display: 'inline-block', flex: 'none' },
  okPill: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 5,
    fontSize: 11,
    color: 'var(--ok)',
    border: '1px solid var(--border)',
    borderRadius: 999,
    padding: '2px 8px',
    background: 'var(--panel)',
    fontVariantNumeric: 'tabular-nums',
  },
  warnPill: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 5,
    fontSize: 11,
    color: 'var(--warn)',
    border: '1px solid var(--border)',
    borderRadius: 999,
    padding: '2px 8px',
    background: 'var(--panel)',
    fontVariantNumeric: 'tabular-nums',
  },
  badPill: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 5,
    fontSize: 11,
    color: 'var(--bad, var(--red))',
    border: '1px solid var(--bad, var(--red))',
    borderRadius: 999,
    padding: '2px 8px',
    background: 'var(--panel)',
    fontVariantNumeric: 'tabular-nums',
  },
  accentPill: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 5,
    fontSize: 11,
    fontFamily: 'var(--mono)',
    color: 'var(--accent)',
    border: '1px solid var(--border)',
    borderRadius: 999,
    padding: '2px 9px',
    background: 'var(--panel)',
    fontVariantNumeric: 'tabular-nums',
  },
  mono: { fontFamily: 'var(--mono)', fontSize: 11.5 },
  monoMuted: { fontFamily: 'var(--mono)', fontSize: 11, color: 'var(--muted)', fontVariantNumeric: 'tabular-nums' },
  monoAccent: { fontFamily: 'var(--mono)', fontSize: 11.5, color: 'var(--accent)', fontVariantNumeric: 'tabular-nums' },
  prose: { fontSize: 12.5, lineHeight: 1.55, color: 'var(--fg)', margin: 0 },
  mutedText: { fontSize: 12.5, lineHeight: 1.55, color: 'var(--muted)', margin: 0 },
  mutedSmall: { fontSize: 11.5, color: 'var(--muted)', margin: 0 },
  emptyCard: {
    border: '1px solid var(--border)',
    borderRadius: 10,
    background: 'var(--panel)',
    padding: 20,
    maxWidth: 640,
  },
  emptyTitle: { fontSize: 16, fontWeight: 600, margin: '6px 0 8px', color: 'var(--fg)' },
  btn: {
    border: '1px solid var(--border)',
    background: 'var(--panel)',
    color: 'var(--fg)',
    borderRadius: 7,
    padding: '5px 11px',
    fontSize: 12,
    cursor: 'pointer',
  },
}
