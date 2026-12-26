import { useEffect, useMemo, useState } from 'react'
import {
  fetchWorkbenchLiterature,
  type LiteratureClaim,
  type LiteratureContradiction,
  type LiteratureKnowledgeGap,
  type LiteraturePaper,
  type M8LiteraturePayload,
} from '../apiWorkbench'
import type { InspectorItem } from '../workbench'

export type LiteratureGraphViewProps = {
  onInspect?: (item: InspectorItem) => void
  initialTopic?: string
  data?: M8LiteraturePayload | null
}

type TierFilter = 'all' | 'fulltext' | 'abstract_only'

function shortHash(hash?: string | null, len = 12): string {
  if (!hash) return '—'
  return hash.length > len ? `${hash.slice(0, len)}…` : hash
}

function paperForClaim(papers: LiteraturePaper[], paperId: string): LiteraturePaper | undefined {
  return papers.find((p) => p.paper_id === paperId)
}

export function LiteratureGraphView({
  onInspect,
  initialTopic = '',
  data,
}: LiteratureGraphViewProps) {
  const [payload, setPayload] = useState<M8LiteraturePayload | null>(data ?? null)
  const [loading, setLoading] = useState<boolean>(data === undefined)
  const [error, setError] = useState<string | null>(null)
  const [topicQuery, setTopicQuery] = useState(initialTopic)
  const [tierFilter, setTierFilter] = useState<TierFilter>('all')
  const [selectedPaperId, setSelectedPaperId] = useState<string | null>(null)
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
    fetchWorkbenchLiterature({ limit: 25, signal: controller.signal })
      .then((res) => {
        if (alive) setPayload(res)
      })
      .catch((err) => {
        if (alive && (err as Error).name !== 'AbortError') {
          setError((err as Error).message || 'Failed to load M8 literature graph.')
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

  const normalizedQuery = topicQuery.trim().toLowerCase()

  const filteredPapers = useMemo(() => {
    const papers = payload?.papers ?? []
    return papers.filter((paper) => {
      if (tierFilter === 'fulltext' && paper.access_tier !== 'fulltext') return false
      if (tierFilter === 'abstract_only' && paper.access_tier === 'fulltext') return false
      if (!normalizedQuery) return true
      const haystack = `${paper.paper_id} ${paper.title} ${paper.arxiv_id ?? ''} ${paper.doi ?? ''} ${paper.ft_id ?? ''}`.toLowerCase()
      return haystack.includes(normalizedQuery)
    })
  }, [payload?.papers, tierFilter, normalizedQuery])

  const filteredClaims = useMemo(() => {
    const claims = payload?.claims ?? []
    return claims.filter((claim) => {
      if (selectedPaperId && claim.paper_id !== selectedPaperId) return false
      if (!normalizedQuery) return true
      const haystack = `${claim.claim_id} ${claim.paper_id} ${claim.statement} ${claim.quote} ${claim.ft_id ?? ''}`.toLowerCase()
      return haystack.includes(normalizedQuery)
    })
  }, [payload?.claims, selectedPaperId, normalizedQuery])

  const filteredContradictions = useMemo(() => {
    const items = payload?.contradictions ?? []
    if (!normalizedQuery) return items
    return items.filter((item) => {
      const haystack = `${item.contradiction_id} ${item.contradiction_type} ${item.summary} ${item.claim_a_id} ${item.claim_b_id}`.toLowerCase()
      return haystack.includes(normalizedQuery)
    })
  }, [payload?.contradictions, normalizedQuery])

  const rankedGaps = useMemo(() => {
    const items = [...(payload?.knowledge_gaps ?? [])]
    items.sort((a, b) => (b.score ?? 0) - (a.score ?? 0))
    if (!normalizedQuery) return items
    return items.filter((gap) => {
      const haystack = `${gap.gap_id} ${gap.gap_kind} ${gap.summary} ${gap.claim_ids.join(' ')} ${gap.ft_ids.join(' ')}`.toLowerCase()
      return haystack.includes(normalizedQuery)
    })
  }, [payload?.knowledge_gaps, normalizedQuery])

  const claimsById = useMemo(() => {
    const map = new Map<string, LiteratureClaim>()
    for (const c of payload?.claims ?? []) map.set(c.claim_id, c)
    return map
  }, [payload?.claims])

  const inspectClaimOrQuote = (claim: LiteratureClaim) => {
    const paper = paperForClaim(payload?.papers ?? [], claim.paper_id)
    onInspect?.({
      kind: 'ft',
      id: claim.ft_id || claim.claim_id,
      title: `${claim.claim_id} · ${paper?.title ?? claim.paper_id}`,
      paperId: claim.paper_id,
      source: paper?.arxiv_id ? `arXiv:${paper.arxiv_id}` : paper?.doi ? `DOI:${paper.doi}` : paper?.access_tier ?? 'literature_graph',
      quote: claim.quote,
      excerpt: claim.statement,
      charStart: claim.char_start ?? null,
      charEnd: claim.char_end ?? null,
      spanSha256: claim.span_sha256,
      verifiedFulltext: claim.grounded,
      raw: claim,
    })
  }

  const inspectPaperFt = (paper: LiteraturePaper) => {
    const paperClaims = (payload?.claims ?? []).filter((c) => c.paper_id === paper.paper_id && c.grounded)
    const primaryQuote = paperClaims[0]?.quote ?? null
    onInspect?.({
      kind: 'ft',
      id: paper.ft_id || paper.paper_id,
      title: paper.title,
      paperId: paper.paper_id,
      source: paper.arxiv_id ? `arXiv:${paper.arxiv_id}` : paper.doi ? `DOI:${paper.doi}` : paper.access_tier,
      quote: primaryQuote,
      excerpt: primaryQuote ?? `Indexed paper (${paper.access_tier}) · ${paperClaims.length} grounded claims.`,
      charStart: paperClaims[0]?.char_start ?? null,
      charEnd: paperClaims[0]?.char_end ?? null,
      spanSha256: paperClaims[0]?.span_sha256 ?? paper.fulltext_sha256 ?? null,
      verifiedFulltext: paper.access_tier === 'fulltext',
      raw: paper,
    })
  }

  const inspectFtId = (ftId: string, fallbackSpan?: string | null, contextSummary?: string) => {
    const matchingClaim = (payload?.claims ?? []).find((c) => c.ft_id === ftId && (!fallbackSpan || c.span_sha256 === fallbackSpan))
      ?? (payload?.claims ?? []).find((c) => c.ft_id === ftId)
    if (matchingClaim) {
      inspectClaimOrQuote(matchingClaim)
      return
    }
    const matchingPaper = (payload?.papers ?? []).find((p) => p.ft_id === ftId)
    if (matchingPaper) {
      inspectPaperFt(matchingPaper)
      return
    }
    onInspect?.({
      kind: 'ft',
      id: ftId,
      title: `Fulltext Span ${ftId}`,
      quote: contextSummary ?? null,
      spanSha256: fallbackSpan ?? null,
      verifiedFulltext: true,
    })
  }

  if (loading) {
    return (
      <section aria-label="Literature Graph (M8)" style={styles.surface}>
        <div style={styles.emptyCard}>
          <div style={styles.eyebrow}>M8 · LITERATURE CITATION & CONTRADICTION GRAPH</div>
          <p style={styles.mutedText}>Loading read-only literature index…</p>
        </div>
      </section>
    )
  }

  if (error) {
    return (
      <section aria-label="Literature Graph (M8)" style={styles.surface}>
        <div style={{ ...styles.emptyCard, borderColor: 'var(--bad, var(--red))' }}>
          <div style={styles.eyebrow}>M8 · LITERATURE GRAPH UNAVAILABLE</div>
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
      <section aria-label="Literature Graph (M8)" style={styles.surface}>
        <div style={styles.emptyCard}>
          <div style={styles.eyebrow}>M8 · LITERATURE CITATION & CONTRADICTION GRAPH</div>
          <h2 style={styles.emptyTitle}>No indexed literature graph in this workspace</h2>
          <p style={styles.mutedText}>
            Run M8 fulltext ingestion to build a read-only <code style={styles.mono}>literature_graph.sqlite</code>{' '}
            sidecar with span-grounded claims, cross-paper contradictions, and a verified Research Charter.
          </p>
          {data === undefined && (
            <button type="button" style={{ ...styles.btn, marginTop: 12 }} onClick={() => setReloadNonce((n) => n + 1)}>
              Refresh index
            </button>
          )}
        </div>
      </section>
    )
  }

  const stats = payload.stats ?? {}
  const papersTotal = stats.papers_total ?? payload.papers.length
  const papersFulltext = stats.papers_fulltext ?? payload.papers.filter((p) => p.access_tier === 'fulltext').length
  const papersAbstract = Math.max(0, papersTotal - papersFulltext)
  const claimsGrounded = stats.claims_grounded ?? payload.claims.filter((c) => c.grounded).length
  const quarantinedCount = (stats.claims_quarantined ?? payload.claims.filter((c) => !c.grounded).length)
    + (stats.citations_quarantined ?? payload.citations.filter((c) => !c.grounded).length)
  const verifiedContradictions = stats.contradictions_verified
    ?? payload.contradictions.filter((c) => c.verified_both_grounded).length

  const charter = payload.charter
  const charterVerif = payload.charter_verification

  const resolveContradictionClaim = (
    edge: LiteratureContradiction,
    side: 'a' | 'b',
  ): LiteratureClaim | undefined => {
    const embedded = side === 'a' ? edge.claim_a : edge.claim_b
    if (embedded) return embedded
    return claimsById.get(side === 'a' ? edge.claim_a_id : edge.claim_b_id)
  }

  return (
    <section aria-label="Literature Graph (M8)" style={styles.surface}>
      {/* Compact Header */}
      <header style={styles.header}>
        <div style={styles.headerLeft}>
          <span style={styles.eyebrow}>M8 · LITERATURE CITATION &amp; CONTRADICTION GRAPH</span>
          <div style={styles.titleRow}>
            <h1 style={styles.title}>Grounded Prior Art &amp; Knowledge Gaps</h1>
            {payload.root_label && <span style={styles.neutralPill}>{payload.root_label}</span>}
            <span style={styles.neutralPill}>SQLite ?mode=ro</span>
          </div>
        </div>
        {data === undefined && (
          <button type="button" style={styles.btn} onClick={() => setReloadNonce((n) => n + 1)}>
            Refresh
          </button>
        )}
      </header>

      {/* Calm Hairline KPI Strip */}
      <div style={styles.kpiGrid}>
        <div style={styles.kpiCard}>
          <span style={styles.kpiLabel}>Indexed Papers</span>
          <strong style={styles.kpiValue}>{papersTotal}</strong>
          <span style={styles.kpiSub}>
            <span style={styles.tabular}>{papersFulltext}</span> fulltext · <span style={styles.tabular}>{papersAbstract}</span> abstract
          </span>
        </div>
        <div style={styles.kpiCard}>
          <span style={styles.kpiLabel}>Grounded Claims</span>
          <strong style={styles.kpiValue}>{claimsGrounded}</strong>
          <span style={styles.kpiSub}>
            of <span style={styles.tabular}>{stats.claims_total ?? payload.claims.length}</span> extracted
          </span>
        </div>
        <div style={styles.kpiCard}>
          <span style={styles.kpiLabel}>Verified Contradictions</span>
          <strong style={styles.kpiValue}>{verifiedContradictions}</strong>
          <span style={styles.kpiSub}>both spans grounded</span>
        </div>
        <div style={styles.kpiCard}>
          <span style={styles.kpiLabel}>Ranked Knowledge Gaps</span>
          <strong style={styles.kpiValue}>{payload.knowledge_gaps.length}</strong>
          <span style={styles.kpiSub}>contradictions &amp; limitations</span>
        </div>
        <div style={styles.kpiCard} data-testid="quarantined-hallucination-counter">
          <span style={styles.kpiLabel}>Quarantined Hallucinations</span>
          <strong
            style={{
              ...styles.kpiValue,
              color: quarantinedCount > 0 ? 'var(--warn)' : 'var(--ok)',
            }}
          >
            {quarantinedCount}
          </strong>
          <span style={styles.kpiSub}>
            {quarantinedCount > 0 ? 'ungrounded spans blocked' : 'zero ungrounded spans'}
          </span>
        </div>
      </div>

      {/* Filter Bar */}
      <div style={styles.filterBar}>
        <input
          type="search"
          aria-label="Filter literature graph"
          placeholder="Filter papers, FT-* IDs, claims, contradictions, or gaps…"
          value={topicQuery}
          onChange={(e) => setTopicQuery(e.target.value)}
          style={styles.searchInput}
        />
        <div style={styles.pillGroup} role="group" aria-label="Paper access tier filter">
          {([
            ['all', `All (${payload.papers.length})`],
            ['fulltext', `Fulltext (${papersFulltext})`],
            ['abstract_only', `Abstract (${papersAbstract})`],
          ] as const).map(([value, label]) => (
            <button
              key={value}
              type="button"
              aria-pressed={tierFilter === value}
              onClick={() => setTierFilter(value)}
              style={tierFilter === value ? styles.filterPillActive : styles.filterPill}
            >
              {label}
            </button>
          ))}
        </div>
        {selectedPaperId && (
          <button
            type="button"
            style={styles.filterPillActive}
            onClick={() => setSelectedPaperId(null)}
          >
            Paper: {selectedPaperId} ×
          </button>
        )}
      </div>

      {/* Main Two-Column Content */}
      <div style={styles.twoCol}>
        {/* Left Column: Indexed Papers + Grounded Claims */}
        <div style={styles.col}>
          <div style={styles.panel}>
            <div style={styles.panelHead}>
              <h2 style={styles.panelTitle}>Indexed Papers</h2>
              <span style={styles.countBadge}>{filteredPapers.length}</span>
            </div>
            {filteredPapers.length === 0 ? (
              <p style={styles.mutedText}>No papers match the current filter.</p>
            ) : (
              <div style={styles.stack}>
                {filteredPapers.map((paper) => {
                  const isFulltext = paper.access_tier === 'fulltext'
                  const isSelected = selectedPaperId === paper.paper_id
                  const paperClaimCount = payload.claims.filter((c) => c.paper_id === paper.paper_id && c.grounded).length
                  return (
                    <article
                      key={paper.paper_id}
                      style={{
                        ...styles.card,
                        borderColor: isSelected ? 'var(--accent)' : 'var(--border)',
                      }}
                    >
                      <div style={styles.cardTopRow}>
                        <button
                          type="button"
                          onClick={() => setSelectedPaperId(isSelected ? null : paper.paper_id)}
                          style={styles.paperTitleBtn}
                        >
                          {paper.title}
                        </button>
                        <span style={isFulltext ? styles.okPill : styles.warnPill}>
                          <span style={{ ...styles.dot, background: isFulltext ? 'var(--ok)' : 'var(--warn)' }} />
                          {isFulltext ? 'Fulltext' : 'Abstract'}
                        </span>
                      </div>
                      <div style={styles.metaRow}>
                        <code style={styles.monoMuted}>{paper.paper_id}</code>
                        {paper.year != null && <span style={styles.metaText}>{paper.year}</span>}
                        {paper.arxiv_id && <code style={styles.monoMuted}>arXiv:{paper.arxiv_id}</code>}
                        {paper.doi && <code style={styles.monoMuted}>DOI:{paper.doi}</code>}
                        <span style={styles.metaText}>
                          {paperClaimCount} grounded {paperClaimCount === 1 ? 'claim' : 'claims'}
                        </span>
                      </div>
                      <div style={styles.chipRow}>
                        {paper.ft_id && (
                          <button
                            type="button"
                            style={styles.inspectChip}
                            onClick={() => inspectPaperFt(paper)}
                          >
                            {paper.ft_id}
                          </button>
                        )}
                        {paper.fulltext_sha256 && (
                          <code style={styles.hashChip} title={paper.fulltext_sha256}>
                            sha256:{shortHash(paper.fulltext_sha256)}
                          </code>
                        )}
                      </div>
                    </article>
                  )
                })}
              </div>
            )}
          </div>

          <div style={styles.panel}>
            <div style={styles.panelHead}>
              <h2 style={styles.panelTitle}>
                Span-Grounded Claims {selectedPaperId ? `· ${selectedPaperId}` : ''}
              </h2>
              <span style={styles.countBadge}>{filteredClaims.length}</span>
            </div>
            {filteredClaims.length === 0 ? (
              <p style={styles.mutedText}>No claims match the current filter.</p>
            ) : (
              <div style={styles.stack}>
                {filteredClaims.map((claim) => (
                  <article key={claim.claim_id} style={styles.card}>
                    <div style={styles.cardTopRow}>
                      <div style={styles.inlineGroup}>
                        <code style={styles.monoAccent}>{claim.claim_id}</code>
                        <span style={styles.neutralPill}>{claim.claim_type}</span>
                      </div>
                      <span style={claim.grounded ? styles.okPill : styles.badPill}>
                        {claim.grounded ? 'Grounded' : `Quarantined${claim.rejection_reason ? ` · ${claim.rejection_reason}` : ''}`}
                      </span>
                    </div>
                    <p style={{ ...styles.prose, opacity: claim.grounded ? 1 : 0.65 }}>
                      {claim.statement}
                    </p>
                    <button
                      type="button"
                      style={styles.quoteBtn}
                      onClick={() => inspectClaimOrQuote(claim)}
                    >
                      <span style={styles.quoteText}>“{claim.quote}”</span>
                      <span style={styles.quoteFooter}>
                        <span>{claim.ft_id ?? claim.paper_id}</span>
                        {claim.char_start != null && (
                          <span style={styles.tabular}>
                            chars {claim.char_start}–{claim.char_end ?? '?'}
                          </span>
                        )}
                        <span style={styles.tabular}>sha256:{shortHash(claim.span_sha256)}</span>
                      </span>
                    </button>
                  </article>
                ))}
              </div>
            )}
          </div>
        </div>

        {/* Right Column: Contradictions, Ranked Gaps, Verified ResearchCharter */}
        <div style={styles.col}>
          {/* Verified Cross-Paper Contradictions */}
          <div style={styles.panel}>
            <div style={styles.panelHead}>
              <h2 style={styles.panelTitle}>Cross-Paper Contradictions</h2>
              <span style={styles.countBadge}>{filteredContradictions.length}</span>
            </div>
            {filteredContradictions.length === 0 ? (
              <p style={styles.mutedText}>No verified cross-paper contradictions detected.</p>
            ) : (
              <div style={styles.stack}>
                {filteredContradictions.map((edge) => {
                  const claimA = resolveContradictionClaim(edge, 'a')
                  const claimB = resolveContradictionClaim(edge, 'b')
                  return (
                    <article key={edge.contradiction_id} style={styles.card}>
                      <div style={styles.cardTopRow}>
                        <div style={styles.inlineGroup}>
                          <code style={styles.monoAccent}>{edge.contradiction_id}</code>
                          <span style={styles.neutralPill}>{edge.contradiction_type}</span>
                        </div>
                        <span style={edge.verified_both_grounded ? styles.okPill : styles.warnPill}>
                          {edge.verified_both_grounded ? 'Both Spans Verified' : 'Unverified Span'}
                        </span>
                      </div>
                      <p style={styles.prose}>{edge.summary}</p>
                      <div style={styles.compareGrid}>
                        {([
                          ['Claim A', edge.claim_a_id, claimA],
                          ['Claim B', edge.claim_b_id, claimB],
                        ] as const).map(([label, cid, claimObj]) => (
                          <button
                            key={cid}
                            type="button"
                            style={styles.claimSideBtn}
                            onClick={() => {
                              if (claimObj) {
                                inspectClaimOrQuote(claimObj)
                              } else {
                                onInspect?.({ kind: 'claim', id: cid, title: cid, compiledSentence: edge.summary })
                              }
                            }}
                          >
                            <div style={styles.claimSideHead}>
                              <span style={styles.eyebrowSmall}>{label}</span>
                              <code style={styles.monoAccent}>{claimObj?.ft_id ?? cid}</code>
                            </div>
                            <div style={styles.claimSideStmt}>
                              {claimObj?.statement ?? cid}
                            </div>
                            {claimObj?.quote && (
                              <div style={styles.claimSideQuote}>“{claimObj.quote}”</div>
                            )}
                            {claimObj?.span_sha256 && (
                              <div style={styles.claimSideHash}>
                                sha256:{shortHash(claimObj.span_sha256)}
                              </div>
                            )}
                          </button>
                        ))}
                      </div>
                    </article>
                  )
                })}
              </div>
            )}
          </div>

          {/* Ranked Knowledge Gaps */}
          <div style={styles.panel}>
            <div style={styles.panelHead}>
              <h2 style={styles.panelTitle}>Ranked Knowledge Gaps</h2>
              <span style={styles.countBadge}>{rankedGaps.length}</span>
            </div>
            {rankedGaps.length === 0 ? (
              <p style={styles.mutedText}>No knowledge gaps ranked.</p>
            ) : (
              <div style={styles.stack}>
                {rankedGaps.map((gap: LiteratureKnowledgeGap, idx: number) => (
                  <article key={gap.gap_id} style={styles.card}>
                    <div style={styles.cardTopRow}>
                      <div style={styles.inlineGroup}>
                        <span style={styles.rankBadge}>#{idx + 1}</span>
                        <code style={styles.monoAccent}>{gap.gap_id}</code>
                        <span style={styles.neutralPill}>{gap.gap_kind}</span>
                      </div>
                      <span style={styles.scorePill}>score {gap.score.toFixed(2)}</span>
                    </div>
                    <p style={styles.prose}>{gap.summary}</p>
                    <div style={styles.chipRow}>
                      {gap.ft_ids.map((ftId, ftIndex) => (
                        <button
                          key={ftId}
                          type="button"
                          style={styles.inspectChip}
                          onClick={() => inspectFtId(ftId, gap.span_sha256s[ftIndex], gap.summary)}
                        >
                          {ftId}
                        </button>
                      ))}
                      {gap.claim_ids.map((cid) => {
                        const c = claimsById.get(cid)
                        return (
                          <button
                            key={cid}
                            type="button"
                            style={styles.subtleChip}
                            onClick={() => {
                              if (c) inspectClaimOrQuote(c)
                              else onInspect?.({ kind: 'claim', id: cid, title: cid, compiledSentence: gap.summary })
                            }}
                          >
                            {cid}
                          </button>
                        )
                      })}
                    </div>
                  </article>
                ))}
              </div>
            )}
          </div>

          {/* Verified ResearchCharter Card */}
          <div style={styles.panel} data-testid="research-charter-card">
            <div style={styles.panelHead}>
              <h2 style={styles.panelTitle}>Research Charter</h2>
              {charter && (
                <div style={styles.inlineGroup}>
                  <span style={styles.warnPill}>{charter.status || 'proposed_unregistered'}</span>
                  <span style={styles.neutralPill}>
                    execution_ready={String(Boolean(charter.execution_ready))}
                  </span>
                  {charterVerif && (
                    <span style={charterVerif.ok ? styles.okPill : styles.badPill}>
                      {charterVerif.ok ? 'Charter Verified' : 'Verification Failed'}
                    </span>
                  )}
                </div>
              )}
            </div>
            {!charter ? (
              <p style={styles.mutedText}>No ResearchCharter artifact found in this workspace.</p>
            ) : (
              <div style={styles.stack}>
                <div style={styles.card}>
                  <div style={styles.metaRow}>
                    <code style={styles.monoAccent}>{charter.charter_id}</code>
                    {charter.source_mode && <span style={styles.neutralPill}>{charter.source_mode}</span>}
                  </div>
                  <h3 style={styles.charterTitle}>{charter.title}</h3>
                  <p style={styles.prose}>{charter.research_question}</p>

                  {charter.hypotheses && charter.hypotheses.length > 0 && (
                    <div style={styles.subSection}>
                      <div style={styles.eyebrowSmall}>FALSIFIABLE HYPOTHESES ({charter.hypotheses.length})</div>
                      <div style={styles.stackTight}>
                        {charter.hypotheses.map((h) => (
                          <div key={h.hypothesis_id} style={styles.subCard}>
                            <code style={styles.monoAccent}>{h.hypothesis_id}</code>
                            <p style={styles.proseSmall}>{h.statement}</p>
                            {h.falsification_criteria && h.falsification_criteria.length > 0 && (
                              <div style={styles.mutedSmall}>
                                Falsification: {h.falsification_criteria.join(' · ')}
                              </div>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {charter.null_control_plan && (
                    <div style={styles.subSection}>
                      <div style={styles.eyebrowSmall}>NULL CONTROL PLAN</div>
                      <p style={styles.mutedSmall}>{charter.null_control_plan}</p>
                    </div>
                  )}

                  {charterVerif?.verified_ft_ids && charterVerif.verified_ft_ids.length > 0 && (
                    <div style={styles.subSection}>
                      <div style={styles.eyebrowSmall}>VERIFIED CHARTER SPANS</div>
                      <div style={styles.chipRow}>
                        {charterVerif.verified_ft_ids.map((ftId) => (
                          <button
                            key={ftId}
                            type="button"
                            style={styles.inspectChip}
                            onClick={() => inspectFtId(ftId)}
                          >
                            {ftId}
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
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
  headerLeft: { display: 'flex', flexDirection: 'column', gap: 4, minWidth: 0 },
  eyebrow: {
    fontSize: 11,
    fontWeight: 600,
    letterSpacing: '0.06em',
    color: 'var(--faint)',
    textTransform: 'uppercase',
  },
  eyebrowSmall: {
    fontSize: 10.5,
    fontWeight: 600,
    letterSpacing: '0.05em',
    color: 'var(--faint)',
    textTransform: 'uppercase',
  },
  titleRow: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' },
  title: { fontSize: 18, fontWeight: 600, color: 'var(--fg)', margin: 0, letterSpacing: '-0.02em' },
  kpiGrid: {
    display: 'grid',
    gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))',
    gap: 10,
  },
  kpiCard: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--panel)',
    padding: '10px 12px',
    display: 'flex',
    flexDirection: 'column',
    gap: 2,
  },
  kpiLabel: { fontSize: 11, color: 'var(--muted)' },
  kpiValue: {
    fontSize: 20,
    fontWeight: 600,
    color: 'var(--fg)',
    fontVariantNumeric: 'tabular-nums',
    lineHeight: 1.25,
  },
  kpiSub: { fontSize: 11, color: 'var(--faint)' },
  tabular: { fontVariantNumeric: 'tabular-nums' },
  filterBar: {
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    flexWrap: 'wrap',
  },
  searchInput: {
    flex: '1 1 240px',
    minWidth: 0,
    background: 'var(--panel)',
    color: 'var(--fg)',
    border: '1px solid var(--border)',
    borderRadius: 7,
    padding: '6px 10px',
    fontSize: 12.5,
  },
  pillGroup: { display: 'flex', gap: 6, flexWrap: 'wrap' },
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
  twoCol: {
    display: 'grid',
    gridTemplateColumns: 'repeat(auto-fit, minmax(340px, 1fr))',
    gap: 16,
    alignItems: 'start',
  },
  col: { display: 'flex', flexDirection: 'column', gap: 16, minWidth: 0 },
  panel: {
    border: '1px solid var(--border)',
    borderRadius: 10,
    background: 'var(--panel)',
    padding: 14,
    display: 'flex',
    flexDirection: 'column',
    gap: 10,
  },
  panelHead: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 8,
    flexWrap: 'wrap',
  },
  panelTitle: { fontSize: 13.5, fontWeight: 600, color: 'var(--fg)', margin: 0 },
  countBadge: {
    fontSize: 11,
    color: 'var(--muted)',
    border: '1px solid var(--border)',
    borderRadius: 999,
    padding: '1px 7px',
    fontVariantNumeric: 'tabular-nums',
  },
  stack: { display: 'flex', flexDirection: 'column', gap: 10 },
  stackTight: { display: 'flex', flexDirection: 'column', gap: 6 },
  card: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--card)',
    padding: '10px 12px',
    display: 'flex',
    flexDirection: 'column',
    gap: 8,
  },
  cardTopRow: {
    display: 'flex',
    alignItems: 'flex-start',
    justifyContent: 'space-between',
    gap: 8,
    flexWrap: 'wrap',
  },
  inlineGroup: { display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' },
  paperTitleBtn: {
    background: 'transparent',
    border: 0,
    padding: 0,
    color: 'var(--fg)',
    fontSize: 13,
    fontWeight: 600,
    textAlign: 'left',
    cursor: 'pointer',
    flex: '1 1 200px',
  },
  metaRow: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' },
  metaText: { fontSize: 11.5, color: 'var(--muted)', fontVariantNumeric: 'tabular-nums' },
  mono: { fontFamily: 'var(--mono)', fontSize: 11.5 },
  monoMuted: { fontFamily: 'var(--mono)', fontSize: 11, color: 'var(--muted)', fontVariantNumeric: 'tabular-nums' },
  monoAccent: { fontFamily: 'var(--mono)', fontSize: 11.5, color: 'var(--accent)', fontVariantNumeric: 'tabular-nums' },
  chipRow: { display: 'flex', flexWrap: 'wrap', gap: 6 },
  inspectChip: {
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--accent)',
    background: 'var(--panel)',
    border: '1px solid var(--border)',
    borderRadius: 6,
    padding: '2px 7px',
    cursor: 'pointer',
    fontVariantNumeric: 'tabular-nums',
  },
  subtleChip: {
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--muted)',
    background: 'var(--panel)',
    border: '1px solid var(--border)',
    borderRadius: 6,
    padding: '2px 7px',
    cursor: 'pointer',
  },
  hashChip: {
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--faint)',
    padding: '2px 4px',
    fontVariantNumeric: 'tabular-nums',
  },
  neutralPill: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 5,
    fontSize: 11,
    color: 'var(--muted)',
    border: '1px solid var(--border)',
    borderRadius: 999,
    padding: '2px 8px',
    background: 'var(--panel)',
    fontVariantNumeric: 'tabular-nums',
  },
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
  dot: { width: 6, height: 6, borderRadius: '50%', display: 'inline-block' },
  prose: { fontSize: 12.5, lineHeight: 1.55, color: 'var(--fg)', margin: 0 },
  proseSmall: { fontSize: 12, lineHeight: 1.5, color: 'var(--fg)', margin: '4px 0 0' },
  mutedText: { fontSize: 12.5, lineHeight: 1.55, color: 'var(--muted)', margin: 0 },
  mutedSmall: { fontSize: 11.5, lineHeight: 1.5, color: 'var(--muted)', margin: '4px 0 0' },
  quoteBtn: {
    display: 'flex',
    flexDirection: 'column',
    gap: 6,
    textAlign: 'left',
    width: '100%',
    border: '1px solid var(--border)',
    borderLeft: '2px solid var(--accent)',
    borderRadius: 6,
    background: 'var(--panel)',
    padding: '8px 10px',
    cursor: 'pointer',
  },
  quoteText: { fontSize: 12, lineHeight: 1.5, color: 'var(--fg)' },
  quoteFooter: {
    display: 'flex',
    flexWrap: 'wrap',
    gap: 10,
    fontFamily: 'var(--mono)',
    fontSize: 10.5,
    color: 'var(--faint)',
    fontVariantNumeric: 'tabular-nums',
  },
  compareGrid: {
    display: 'grid',
    gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))',
    gap: 8,
  },
  claimSideBtn: {
    display: 'flex',
    flexDirection: 'column',
    gap: 5,
    textAlign: 'left',
    border: '1px solid var(--border)',
    borderRadius: 7,
    background: 'var(--panel)',
    padding: '8px 10px',
    cursor: 'pointer',
  },
  claimSideHead: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 },
  claimSideStmt: { fontSize: 12, color: 'var(--fg)', lineHeight: 1.45 },
  claimSideQuote: { fontSize: 11.5, color: 'var(--muted)', lineHeight: 1.45 },
  claimSideHash: { fontFamily: 'var(--mono)', fontSize: 10.5, color: 'var(--faint)', fontVariantNumeric: 'tabular-nums' },
  rankBadge: {
    fontFamily: 'var(--mono)',
    fontSize: 11,
    fontWeight: 600,
    color: 'var(--fg)',
    fontVariantNumeric: 'tabular-nums',
  },
  scorePill: {
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--accent)',
    border: '1px solid var(--border)',
    borderRadius: 999,
    padding: '2px 8px',
    fontVariantNumeric: 'tabular-nums',
  },
  charterTitle: { fontSize: 14, fontWeight: 600, color: 'var(--fg)', margin: 0 },
  subSection: {
    borderTop: '1px solid var(--border)',
    paddingTop: 8,
    display: 'flex',
    flexDirection: 'column',
    gap: 5,
  },
  subCard: {
    border: '1px solid var(--border)',
    borderRadius: 6,
    background: 'var(--panel)',
    padding: '7px 9px',
  },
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
