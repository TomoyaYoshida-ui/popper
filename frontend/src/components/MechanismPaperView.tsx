import { Fragment, useEffect, useMemo, useState, type ReactNode } from 'react'
import {
  fetchWorkbenchMechanism,
  fetchWorkbenchPaper,
  type BoundPaperCitation,
  type BoundPaperMetric,
  type InterventionResult,
  type M11MechanismPayload,
  type M12PaperPayload,
  type MechanismNode,
} from '../apiWorkbench'
import type { InspectorItem } from '../workbench'

export type MechanismPaperViewProps = {
  onInspect?: (item: InspectorItem) => void
  initialSubTab?: 'mechanism' | 'paper'
  mechanismData?: M11MechanismPayload | null
  paperData?: M12PaperPayload | null
}

const MANDATORY_TEST_CLASSES = [
  { kind: 'negative_control', label: 'Negative Control' },
  { kind: 'targeted_ablation', label: 'Targeted Ablation' },
  { kind: 'invariance_perturbation', label: 'Invariance Perturbation' },
  { kind: 'formal_invariant_check', label: 'Formal Invariant Check' },
] as const

function shortHash(hash?: string | null, len = 14): string {
  if (!hash) return '—'
  return hash.length > len ? `${hash.slice(0, len)}…` : hash
}

function formatMetricDelta(value?: number | null): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  const abs = Math.abs(value)
  if (abs === 0) return '0'
  if (abs < 1e-3 || abs >= 1e5) return value.toExponential(3)
  return value.toFixed(4)
}

function nodeStrokeColor(role: string): string {
  if (role === 'intervention') return 'var(--accent)'
  if (role === 'mediator') return 'var(--ok)'
  if (role === 'confounder') return 'var(--warn)'
  return 'var(--fg)'
}

function edgeSignSymbol(sign: string): string {
  if (sign === 'positive') return '+'
  if (sign === 'negative') return '−'
  if (sign === 'nonlinear') return '~'
  return sign
}

function wrapSvgLabel(label: string, maxChars = 28, maxLines = 3): string[] {
  const words = label.trim().split(/\s+/).filter(Boolean)
  if (words.length === 0) return ['']
  const lines: string[] = []
  let current = ''
  for (const word of words) {
    if (!current) {
      current = word
      continue
    }
    if (`${current} ${word}`.length <= maxChars) {
      current = `${current} ${word}`
    } else {
      lines.push(current)
      current = word
      if (lines.length === maxLines - 1) {
        // Remaining words go on the final line (truncated cleanly if overflow)
        continue
      }
    }
  }
  if (current) lines.push(current)
  if (lines.length <= maxLines) return lines
  const clamped = lines.slice(0, maxLines)
  const overflow = lines.slice(maxLines).join(' ')
  const combinedLast = `${clamped[maxLines - 1]} ${overflow}`
  clamped[maxLines - 1] = combinedLast.length > maxChars
    ? `${combinedLast.slice(0, maxChars - 1)}…`
    : combinedLast
  return clamped
}

function computeDagLayout(nodes: MechanismNode[]) {
  const columns: Record<string, number> = {
    intervention: 0,
    mediator: 1,
    confounder: 1,
    outcome: 2,
  }
  const colBuckets: Record<number, MechanismNode[]> = { 0: [], 1: [], 2: [] }
  for (const n of nodes) {
    const col = columns[n.role] ?? 1
    colBuckets[col].push(n)
  }
  // Place mediators above confounders in middle column
  colBuckets[1].sort((a, b) => (a.role === 'confounder' ? 1 : 0) - (b.role === 'confounder' ? 1 : 0))

  const nodeWidth = 236
  const nodeHeight = 76
  const colX = [20, 294, 568]
  const rowGap = 24
  const maxRows = Math.max(1, colBuckets[0].length, colBuckets[1].length, colBuckets[2].length)
  const svgHeight = Math.max(220, maxRows * (nodeHeight + rowGap) + 36)
  const svgWidth = 824

  const positioned = new Map<string, { node: MechanismNode; x: number; y: number; cx: number; cy: number }>()
  for (const colIdx of [0, 1, 2]) {
    const bucket = colBuckets[colIdx]
    const totalH = bucket.length * nodeHeight + Math.max(0, bucket.length - 1) * rowGap
    const startY = Math.max(18, (svgHeight - totalH) / 2)
    bucket.forEach((node, idx) => {
      const x = colX[colIdx]
      const y = startY + idx * (nodeHeight + rowGap)
      positioned.set(node.node_id, {
        node,
        x,
        y,
        cx: x + nodeWidth / 2,
        cy: y + nodeHeight / 2,
      })
    })
  }
  return { positioned, svgWidth, svgHeight, nodeWidth, nodeHeight }
}

const INLINE_TOKEN_RE = /(\[\[(?:ev|ref):[^\]]+\]\]|\*\*[^*\n]+\*\*|`[^`\n]+`)/g

function splitMarkdownTableCells(row: string, expectedCols?: number): string[] {
  const trimmed = row.trim()
  const inner = trimmed.replace(/^\|/, '').replace(/\|$/, '')

  const splitOutsideTokens = (requireSurroundingSpace: boolean): string[] => {
    const cells: string[] = []
    let buf = ''
    let inBracket = false
    let inCode = false
    for (let i = 0; i < inner.length; i += 1) {
      const ch = inner[i]
      const next = inner[i + 1]
      if (!inCode && ch === '[' && next === '[') {
        inBracket = true
        buf += '[['
        i += 1
        continue
      }
      if (inBracket && ch === ']' && next === ']') {
        inBracket = false
        buf += ']]'
        i += 1
        continue
      }
      if (!inBracket && ch === '`') {
        inCode = !inCode
        buf += ch
        continue
      }
      if (!inBracket && !inCode && ch === '|') {
        const prevCh = i > 0 ? inner[i - 1] : ''
        const nextCh = i + 1 < inner.length ? inner[i + 1] : ''
        const hasSpaces = /\s/.test(prevCh) && /\s/.test(nextCh)
        if (!requireSurroundingSpace || hasSpaces) {
          cells.push(buf.trim())
          buf = ''
          continue
        }
      }
      buf += ch
    }
    cells.push(buf.trim())
    return cells
  }

  const spacedCells = splitOutsideTokens(true)
  if (expectedCols !== undefined && spacedCells.length === expectedCols) {
    return spacedCells
  }
  const rawCells = splitOutsideTokens(false)
  if (expectedCols !== undefined && rawCells.length === expectedCols) {
    return rawCells
  }
  return spacedCells.length >= 2 ? spacedCells : rawCells
}

function renderInlineProofText(
  text: string,
  citationsByKey: Map<string, BoundPaperCitation>,
  metricsById: Map<string, BoundPaperMetric>,
  verificationOk: boolean | undefined,
  onInspect?: (item: InspectorItem) => void,
): ReactNode[] {
  const segments = text.split(INLINE_TOKEN_RE)
  return segments.map((seg, idx) => {
    if (!seg) return null
    if (seg.startsWith('**') && seg.endsWith('**') && seg.length > 4) {
      return (
        <strong key={`b-${idx}`} style={styles.inlineBold}>
          {renderInlineProofText(seg.slice(2, -2), citationsByKey, metricsById, verificationOk, onInspect)}
        </strong>
      )
    }
    if (seg.startsWith('`') && seg.endsWith('`') && seg.length > 2) {
      return (
        <code key={`code-${idx}`} style={styles.inlineCode}>
          {seg.slice(1, -1)}
        </code>
      )
    }
    if (seg.startsWith('[[ref:') && seg.endsWith(']]')) {
      const inner = seg.slice(6, -2)
      const [citeKey, ftId, spanPrefix] = inner.split('|')
      const bound = citationsByKey.get(citeKey)
      return (
        <button
          key={`ref-${idx}`}
          type="button"
          style={styles.refPill}
          title={bound ? `${bound.ft_id} · ${bound.span_sha256}` : inner}
          onClick={() =>
            onInspect?.({
              kind: 'citation',
              id: bound?.ft_id || ftId || citeKey,
              title: citeKey,
              paperId: citeKey,
              source: bound?.claim_id ? `claim:${bound.claim_id}` : 'paper-manifest',
              quote: bound?.verbatim_excerpt ?? null,
              spanSha256: bound?.span_sha256 ?? spanPrefix ?? null,
              verifiedFulltext: true,
              raw: bound ?? { cite_key: citeKey, ft_id: ftId, span_prefix: spanPrefix },
            })
          }
        >
          [{citeKey}{ftId ? ` · ${ftId.slice(0, 10)}` : ''}]
        </button>
      )
    }
    if (seg.startsWith('[[ev:') && seg.endsWith(']]')) {
      const inner = seg.slice(5, -2)
      const parts = inner.split('|')
      const metricId = parts[0]
      const obsPart = parts.find((p) => p.startsWith('obs:'))?.slice(4)
      const rcptPart = parts.find((p) => p.startsWith('rcpt:'))?.slice(5)
      const bound = metricsById.get(metricId)
      const obsId = bound?.observation_id || obsPart || metricId
      return (
        <button
          key={`ev-${idx}`}
          type="button"
          style={styles.evPill}
          title={bound ? `${bound.label} (${bound.observation_id})` : inner}
          onClick={() =>
            onInspect?.({
              kind: 'obs',
              id: obsId,
              title: bound?.label ?? metricId,
              value: bound?.value ?? null,
              unit: bound?.unit ?? null,
              scope: bound?.claim_id ?? 'bound_paper_metric',
              artifactSha256: bound?.receipt_sha256 ?? rcptPart ?? null,
              receiptIntegrityOk: verificationOk,
              raw: bound ?? { metric_id: metricId, observation_id: obsId, receipt_prefix: rcptPart },
            })
          }
        >
          ev:{metricId}
        </button>
      )
    }
    return <Fragment key={`txt-${idx}`}>{seg}</Fragment>
  })
}

function renderProofMarkdown(
  markdown: string,
  citationsByKey: Map<string, BoundPaperCitation>,
  metricsById: Map<string, BoundPaperMetric>,
  verificationOk: boolean | undefined,
  onInspect?: (item: InspectorItem) => void,
): ReactNode[] {
  const lines = markdown.split(/\r?\n/)
  const blocks: ReactNode[] = []
  let i = 0

  while (i < lines.length) {
    const line = lines[i].trimEnd()
    if (!line.trim()) {
      i += 1
      continue
    }

    // Markdown table
    if (line.trim().startsWith('|') && i + 1 < lines.length && lines[i + 1].trim().startsWith('|')) {
      const tableLines: string[] = []
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        tableLines.push(lines[i].trim())
        i += 1
      }
      const expectedCols = tableLines[1]
        .trim()
        .replace(/^\|/, '')
        .replace(/\|$/, '')
        .split('|').length
      const headers = splitMarkdownTableCells(tableLines[0], expectedCols)
      const bodyRows = tableLines.slice(2).map((row) => splitMarkdownTableCells(row, expectedCols))
      blocks.push(
        <div key={`tbl-${i}`} style={styles.tableWrap}>
          <table style={styles.table}>
            <thead>
              <tr>
                {headers.map((h, hIdx) => (
                  <th key={hIdx} style={styles.th}>
                    {renderInlineProofText(h, citationsByKey, metricsById, verificationOk, onInspect)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {bodyRows.map((cells, rIdx) => (
                <tr key={rIdx}>
                  {cells.map((cell, cIdx) => (
                    <td key={cIdx} style={styles.td}>
                      {renderInlineProofText(cell, citationsByKey, metricsById, verificationOk, onInspect)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      )
      continue
    }

    if (line.startsWith('# ')) {
      blocks.push(
        <h1 key={`h1-${i}`} style={styles.paperH1}>
          {renderInlineProofText(line.slice(2), citationsByKey, metricsById, verificationOk, onInspect)}
        </h1>,
      )
      i += 1
      continue
    }
    if (line.startsWith('## ')) {
      blocks.push(
        <h2 key={`h2-${i}`} style={styles.paperH2}>
          {renderInlineProofText(line.slice(3), citationsByKey, metricsById, verificationOk, onInspect)}
        </h2>,
      )
      i += 1
      continue
    }
    if (line.startsWith('### ')) {
      blocks.push(
        <h3 key={`h3-${i}`} style={styles.paperH3}>
          {renderInlineProofText(line.slice(4), citationsByKey, metricsById, verificationOk, onInspect)}
        </h3>,
      )
      i += 1
      continue
    }
    if (line.startsWith('- ')) {
      const listItems: string[] = []
      while (i < lines.length && lines[i].trim().startsWith('- ')) {
        listItems.push(lines[i].trim().slice(2))
        i += 1
      }
      blocks.push(
        <ul key={`ul-${i}`} style={styles.paperUl}>
          {listItems.map((item, idx) => (
            <li key={idx} style={styles.paperLi}>
              {renderInlineProofText(item, citationsByKey, metricsById, verificationOk, onInspect)}
            </li>
          ))}
        </ul>,
      )
      continue
    }

    blocks.push(
      <p key={`p-${i}`} style={styles.paperP}>
        {renderInlineProofText(line, citationsByKey, metricsById, verificationOk, onInspect)}
      </p>,
    )
    i += 1
  }

  return blocks
}

export function MechanismPaperView({
  onInspect,
  initialSubTab = 'mechanism',
  mechanismData,
  paperData,
}: MechanismPaperViewProps) {
  const [activeTab, setActiveTab] = useState<'mechanism' | 'paper'>(initialSubTab)
  const [readerMode, setReaderMode] = useState<'markdown' | 'latex'>('markdown')

  const [mechPayload, setMechPayload] = useState<M11MechanismPayload | null>(mechanismData ?? null)
  const [paperPayload, setPaperPayload] = useState<M12PaperPayload | null>(paperData ?? null)
  const [loading, setLoading] = useState<boolean>(mechanismData === undefined || paperData === undefined)
  const [error, setError] = useState<string | null>(null)
  const [reloadNonce, setReloadNonce] = useState(0)

  useEffect(() => {
    setActiveTab(initialSubTab)
  }, [initialSubTab])

  useEffect(() => {
    if (mechanismData !== undefined && paperData !== undefined) {
      setMechPayload(mechanismData)
      setPaperPayload(paperData)
      setLoading(false)
      setError(null)
      return
    }
    const controller = new AbortController()
    let alive = true
    setLoading(true)
    setError(null)

    const mechPromise = mechanismData !== undefined
      ? Promise.resolve(mechanismData)
      : fetchWorkbenchMechanism(controller.signal)
    const paperPromise = paperData !== undefined
      ? Promise.resolve(paperData)
      : fetchWorkbenchPaper(controller.signal)

    Promise.all([mechPromise, paperPromise])
      .then(([m, p]) => {
        if (alive) {
          setMechPayload(m)
          setPaperPayload(p)
        }
      })
      .catch((err) => {
        if (alive && (err as Error).name !== 'AbortError') {
          setError((err as Error).message || 'Failed to load M11–M12 artifacts.')
        }
      })
      .finally(() => {
        if (alive) setLoading(false)
      })

    return () => {
      alive = false
      controller.abort()
    }
  }, [mechanismData, paperData, reloadNonce])

  const resultsByTestId = useMemo(() => {
    const map = new Map<string, InterventionResult>()
    for (const r of mechPayload?.results ?? []) map.set(r.test_id, r)
    return map
  }, [mechPayload?.results])

  const citationsByKey = useMemo(() => {
    const map = new Map<string, BoundPaperCitation>()
    for (const c of paperPayload?.manifest?.bound_citations ?? []) map.set(c.cite_key, c)
    for (const sec of paperPayload?.paper_ast?.sections ?? []) {
      for (const c of sec.citations ?? []) {
        if (!map.has(c.cite_key)) map.set(c.cite_key, c)
      }
    }
    return map
  }, [paperPayload?.manifest, paperPayload?.paper_ast])

  const metricsById = useMemo(() => {
    const map = new Map<string, BoundPaperMetric>()
    for (const m of paperPayload?.manifest?.bound_metrics ?? []) map.set(m.metric_id, m)
    for (const sec of paperPayload?.paper_ast?.sections ?? []) {
      for (const m of sec.metrics ?? []) {
        if (!map.has(m.metric_id)) map.set(m.metric_id, m)
      }
    }
    return map
  }, [paperPayload?.manifest, paperPayload?.paper_ast])

  const dagLayout = useMemo(() => {
    const nodes = mechPayload?.program?.nodes ?? []
    return computeDagLayout(nodes)
  }, [mechPayload?.program?.nodes])

  const renderMechanismTab = () => {
    if (!mechPayload || !mechPayload.available || !mechPayload.program) {
      return (
        <div style={styles.emptyCard}>
          <div style={styles.eyebrow}>M11 · CAUSAL MECHANISM PROGRAM</div>
          <h2 style={styles.emptyTitle}>No causal mechanism artifacts in this workspace</h2>
          <p style={styles.mutedText}>
            Generate <code style={styles.mono}>mechanism_program.json</code>, <code style={styles.mono}>battery.json</code>,
            and <code style={styles.mono}>mechanism_verdict.json</code> to inspect the Causal DAG and 4-class
            discriminating intervention matrix.
          </p>
        </div>
      )
    }

    const program = mechPayload.program
    const battery = mechPayload.battery
    const verdict = mechPayload.verdict
    const verdictCorroborated = Boolean(
      verdict?.mechanism_status && verdict.mechanism_status.includes('corroborated'),
    )
    const verdictRefuted = Boolean(
      verdict?.mechanism_status && verdict.mechanism_status.includes('refuted'),
    )

    const tests = battery?.tests ?? []

    return (
      <div style={styles.stack}>
        {/* Verdict & Program Header Card */}
        <div style={styles.panel}>
          <div style={styles.cardTopRow}>
            <div style={styles.headerLeft}>
              <div style={styles.inlineGroup}>
                <code style={styles.monoAccent}>{program.program_id}</code>
                {program.rival_mechanism_id && (
                  <span style={styles.neutralPill}>rival: {program.rival_mechanism_id}</span>
                )}
              </div>
              <h2 style={styles.programTitle}>{program.title}</h2>
            </div>
            {verdict && (
              <div style={styles.verdictCluster}>
                <span
                  data-testid="mechanism-verdict-badge"
                  style={verdictCorroborated ? styles.okPill : verdictRefuted ? styles.badPill : styles.warnPill}
                >
                  <span
                    style={{
                      ...styles.dot,
                      background: verdictCorroborated
                        ? 'var(--ok)'
                        : verdictRefuted
                          ? 'var(--bad, var(--red))'
                          : 'var(--warn)',
                    }}
                  />
                  {verdict.mechanism_status}
                </span>
                <button
                  type="button"
                  style={styles.hashBtn}
                  onClick={() =>
                    onInspect?.({
                      kind: 'mechanism',
                      id: verdict.verdict_id,
                      title: program.title,
                      verdictStatus: verdict.mechanism_status,
                      verdictSha256: verdict.verdict_sha256,
                      description: verdict.reasons.join(' '),
                      testResults: mechPayload.results as unknown as Array<Record<string, unknown>>,
                      raw: verdict,
                    })
                  }
                >
                  verdict_sha256: {shortHash(verdict.verdict_sha256, 16)}
                </button>
              </div>
            )}
          </div>
          <p style={styles.prose}>{program.claim_statement}</p>
          {verdict?.reasons && verdict.reasons.length > 0 && (
            <p style={styles.mutedSmall}>{verdict.reasons.join(' ')}</p>
          )}
        </div>

        {/* Inline SVG Causal DAG */}
        <div style={styles.panel}>
          <div style={styles.panelHead}>
            <h3 style={styles.panelTitle}>Causal Mechanism DAG</h3>
            <div style={styles.inlineGroup}>
              {(['intervention', 'mediator', 'outcome', 'confounder'] as const).map((role) => (
                <span key={role} style={styles.legendItem}>
                  <span style={{ ...styles.dot, background: nodeStrokeColor(role) }} />
                  {role}
                </span>
              ))}
            </div>
          </div>

          <div style={styles.svgWrap}>
            <svg
              role="img"
              aria-label={`Causal DAG for ${program.program_id}`}
              viewBox={`0 0 ${dagLayout.svgWidth} ${dagLayout.svgHeight}`}
              style={styles.svg}
            >
              <defs>
                <marker
                  id="mech-arrow"
                  viewBox="0 0 10 10"
                  refX="8"
                  refY="5"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto-start-reverse"
                >
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--muted)" />
                </marker>
              </defs>

              {/* Directed Sign Edges */}
              {program.edges.map((edge, idx) => {
                const src = dagLayout.positioned.get(edge.source)
                const dst = dagLayout.positioned.get(edge.target)
                if (!src || !dst) return null
                const x1 = src.x + dagLayout.nodeWidth
                const y1 = src.cy
                const x2 = dst.x - 4
                const y2 = dst.cy
                const midX = (x1 + x2) / 2
                const midY = (y1 + y2) / 2
                return (
                  <g key={`${edge.source}-${edge.target}-${idx}`}>
                    <line
                      x1={x1}
                      y1={y1}
                      x2={x2}
                      y2={y2}
                      stroke="var(--muted)"
                      strokeWidth="1.25"
                      strokeDasharray={edge.sign === 'nonlinear' ? '4 3' : undefined}
                      markerEnd="url(#mech-arrow)"
                    />
                    <rect
                      x={midX - 14}
                      y={midY - 10}
                      width={28}
                      height={18}
                      rx={9}
                      fill="var(--panel)"
                      stroke="var(--border)"
                      strokeWidth="1"
                    />
                    <text
                      x={midX}
                      y={midY + 3}
                      textAnchor="middle"
                      fill="var(--fg)"
                      fontSize="11"
                      fontFamily="var(--mono)"
                    >
                      {edgeSignSymbol(edge.sign)}
                    </text>
                  </g>
                )
              })}

              {/* Color-Coded Mechanism Nodes */}
              {program.nodes.map((node) => {
                const pos = dagLayout.positioned.get(node.node_id)
                if (!pos) return null
                const stroke = nodeStrokeColor(node.role)
                const labelLines = wrapSvgLabel(node.label, 28, 3)
                const relatedTests = mechPayload.results.filter((r) => {
                  const spec = tests.find((t) => t.test_id === r.test_id)
                  return spec?.target_nodes.includes(node.node_id)
                })
                return (
                  <g
                    key={node.node_id}
                    role="button"
                    tabIndex={0}
                    aria-label={`${node.role}: ${node.label}`}
                    style={{ cursor: 'pointer' }}
                    onClick={() =>
                      onInspect?.({
                        kind: 'mechanism',
                        id: node.node_id,
                        title: node.label,
                        nodeRole: node.role,
                        verdictStatus: verdict?.mechanism_status ?? null,
                        verdictSha256: verdict?.verdict_sha256 ?? null,
                        description: program.edges
                          .filter((e) => e.source === node.node_id || e.target === node.node_id)
                          .map((e) => `${e.source} → ${e.target} (${e.sign}): ${e.description ?? ''}`)
                          .join('\n'),
                        testResults: relatedTests as unknown as Array<Record<string, unknown>>,
                        raw: { node, relatedTests },
                      })
                    }
                    onKeyDown={(ev) => {
                      if (ev.key === 'Enter' || ev.key === ' ') {
                        ev.preventDefault()
                        onInspect?.({
                          kind: 'mechanism',
                          id: node.node_id,
                          title: node.label,
                          nodeRole: node.role,
                          verdictStatus: verdict?.mechanism_status ?? null,
                          verdictSha256: verdict?.verdict_sha256 ?? null,
                          raw: node,
                        })
                      }
                    }}
                  >
                    <rect
                      x={pos.x}
                      y={pos.y}
                      width={dagLayout.nodeWidth}
                      height={dagLayout.nodeHeight}
                      rx={8}
                      fill="var(--card)"
                      stroke={stroke}
                      strokeWidth="1.25"
                    />
                    <text
                      x={pos.x + 14}
                      y={pos.y + 19}
                      fill={stroke}
                      fontSize="10"
                      fontFamily="var(--mono)"
                      fontWeight="600"
                    >
                      {node.role.toUpperCase()}
                    </text>
                    {labelLines.map((line, lIdx) => (
                      <text
                        key={lIdx}
                        x={pos.x + 14}
                        y={pos.y + 37 + lIdx * 15}
                        fill="var(--fg)"
                        fontSize="11.5"
                      >
                        {line}
                      </text>
                    ))}
                  </g>
                )
              })}
            </svg>
          </div>
        </div>

        {/* 4-Class DiscriminatingTestBattery Pass/Fail Matrix */}
        <div style={styles.panel}>
          <div style={styles.panelHead}>
            <h3 style={styles.panelTitle}>4-Class Discriminating Test Battery</h3>
            {battery?.battery_sha256 && (
              <code style={styles.monoMuted}>battery:{shortHash(battery.battery_sha256, 12)}</code>
            )}
          </div>

          <div style={styles.classGrid}>
            {MANDATORY_TEST_CLASSES.map(({ kind, label }) => {
              const classTests = tests.filter((t) => t.kind === kind)
              const passed = classTests.filter((t) => resultsByTestId.get(t.test_id)?.passed === true).length
              const failed = classTests.filter((t) => resultsByTestId.get(t.test_id)?.passed === false).length
              const allPassed = classTests.length > 0 && passed === classTests.length && failed === 0
              return (
                <div key={kind} style={styles.classCard}>
                  <div style={styles.cardTopRow}>
                    <span style={styles.classLabel}>{label}</span>
                    <span style={allPassed ? styles.okPill : failed > 0 ? styles.badPill : styles.warnPill}>
                      {passed}/{classTests.length} PASS
                    </span>
                  </div>
                  <code style={styles.monoMuted}>{kind}</code>
                </div>
              )
            })}
          </div>

          {tests.length > 0 && (
            <div style={styles.tableWrap}>
              <table style={styles.table}>
                <thead>
                  <tr>
                    <th style={styles.th}>Test ID</th>
                    <th style={styles.th}>Class</th>
                    <th style={styles.th}>Status</th>
                    <th style={styles.th}>Metric Delta</th>
                    <th style={styles.th}>Notes / Receipt</th>
                  </tr>
                </thead>
                <tbody>
                  {tests.map((spec) => {
                    const res = resultsByTestId.get(spec.test_id)
                    const status = res === undefined ? 'MISSING' : res.passed ? 'PASS' : 'FAIL'
                    return (
                      <tr
                        key={spec.test_id}
                        style={styles.clickableRow}
                        onClick={() =>
                          onInspect?.({
                            kind: 'mechanism',
                            id: spec.test_id,
                            title: `${spec.kind} · ${spec.test_id}`,
                            nodeRole: spec.kind,
                            verdictStatus: status === 'PASS' ? 'supported' : status === 'FAIL' ? 'refuted' : 'missing',
                            verdictSha256: res?.evaluator_receipt_sha256 ?? verdict?.verdict_sha256 ?? null,
                            description: `${spec.expected_behavior}\n\n${res?.notes ?? ''}`,
                            testResults: res ? [res as unknown as Record<string, unknown>] : [],
                            raw: { spec, result: res ?? null },
                          })
                        }
                      >
                        <td style={styles.tdMono}>{spec.test_id}</td>
                        <td style={styles.td}>{spec.kind}</td>
                        <td style={styles.td}>
                          <span style={status === 'PASS' ? styles.okPill : status === 'FAIL' ? styles.badPill : styles.warnPill}>
                            {status}
                          </span>
                        </td>
                        <td style={styles.tdMono}>{formatMetricDelta(res?.metric_delta)}</td>
                        <td style={styles.td}>
                          <div>{res?.notes ?? spec.expected_behavior}</div>
                          {res?.evaluator_receipt_sha256 && (
                            <code style={styles.monoMuted}>rcpt:{shortHash(res.evaluator_receipt_sha256, 12)}</code>
                          )}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    )
  }

  const renderPaperTab = () => {
    if (!paperPayload || !paperPayload.available) {
      return (
        <div style={styles.emptyCard}>
          <div style={styles.eyebrow}>M12 · PROOF-CARRYING PAPER</div>
          <h2 style={styles.emptyTitle}>No compiled proof-carrying paper in this workspace</h2>
          <p style={styles.mutedText}>
            Compile <code style={styles.mono}>paper_out/manuscript.md</code>, <code style={styles.mono}>manuscript.tex</code>,
            and <code style={styles.mono}>paper-manifest.json</code> to inspect proof-bound citations, metrics,
            and adversarial peer-review reports.
          </p>
        </div>
      )
    }

    const verification = paperPayload.verification
    const peerReview = paperPayload.peer_review
    const manifest = paperPayload.manifest
    const mdText = paperPayload.manuscript_md ?? ''
    const texText = paperPayload.manuscript_tex ?? ''

    const decisionTone = peerReview?.decision === 'accept_verified'
      ? styles.okPill
      : peerReview?.decision === 'reject'
        ? styles.badPill
        : styles.warnPill

    return (
      <div style={styles.paperGrid}>
        {/* Main Typographic Paper Reader */}
        <div style={styles.panel}>
          <div style={styles.panelHead}>
            <div style={styles.inlineGroup}>
              <h2 style={styles.panelTitle}>Manuscript Reader</h2>
              {manifest?.paper_id && <code style={styles.monoMuted}>{manifest.paper_id}</code>}
            </div>
            <div style={styles.segControl} role="tablist" aria-label="Paper source format">
              <button
                type="button"
                role="tab"
                aria-selected={readerMode === 'markdown'}
                onClick={() => setReaderMode('markdown')}
                style={readerMode === 'markdown' ? styles.segBtnActive : styles.segBtn}
              >
                Rendered Markdown
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={readerMode === 'latex'}
                onClick={() => setReaderMode('latex')}
                style={readerMode === 'latex' ? styles.segBtnActive : styles.segBtn}
              >
                Raw LaTeX (manuscript.tex)
              </button>
            </div>
          </div>

          {readerMode === 'markdown' ? (
            <article style={styles.markdownCanvas} aria-label="Rendered proof-carrying manuscript">
              {mdText
                ? renderProofMarkdown(mdText, citationsByKey, metricsById, verification?.ok, onInspect)
                : <p style={styles.mutedText}>manuscript.md is empty.</p>}
            </article>
          ) : (
            <div style={styles.latexWrap}>
              <div style={styles.latexBar}>
                <code style={styles.monoMuted}>manuscript.tex</code>
                <button
                  type="button"
                  style={styles.btn}
                  onClick={() =>
                    onInspect?.({
                      kind: 'paper',
                      id: manifest?.paper_id ?? 'manuscript.tex',
                      title: 'manuscript.tex',
                      format: 'tex',
                      content: texText,
                      manifestSha256: manifest?.manifest_sha256 ?? verification?.manifest_sha256 ?? null,
                      verificationOk: verification?.ok,
                      peerReviewDecision: peerReview?.decision ?? null,
                      raw: manifest,
                    })
                  }
                >
                  Open in Inspector
                </button>
              </div>
              <pre style={styles.latexPre} aria-label="Raw LaTeX manuscript">
                {texText || '% manuscript.tex unavailable'}
              </pre>
            </div>
          )}
        </div>

        {/* Right Sidebar: Offline Verification + Adversarial Peer-Review */}
        <aside style={styles.sidebarCol} aria-label="Offline verification and adversarial peer review">
          <div style={styles.panel}>
            <div style={styles.panelHead}>
              <h3 style={styles.panelTitle}>Offline Verification</h3>
              {verification && (
                <span style={verification.ok ? styles.okPill : styles.badPill}>
                  {verification.ok ? 'Verified Offline' : 'Tamper / Integrity Fail'}
                </span>
              )}
            </div>
            <dl style={styles.factsList}>
              <div style={styles.factRow}>
                <dt style={styles.factKey}>manifest_sha256</dt>
                <dd style={styles.factVal}>
                  <button
                    type="button"
                    style={styles.hashBtn}
                    onClick={() =>
                      onInspect?.({
                        kind: 'paper',
                        id: manifest?.paper_id ?? 'paper-manifest.json',
                        title: 'Paper Verification Receipt',
                        format: 'receipt',
                        manifestSha256: manifest?.manifest_sha256 ?? verification?.manifest_sha256 ?? null,
                        verificationOk: verification?.ok,
                        verificationSummary: verification?.ok
                          ? `Verified ${verification.verified_files?.length ?? 0} files and ${verification.verified_citations?.length ?? 0} citations.`
                          : verification?.issues.map((x) => x.message).join('; ') ?? 'Failed',
                        peerReviewDecision: peerReview?.decision ?? null,
                        raw: { verification, manifest },
                      })
                    }
                  >
                    {shortHash(manifest?.manifest_sha256 ?? verification?.manifest_sha256, 18)}
                  </button>
                </dd>
              </div>
              <div style={styles.factRow}>
                <dt style={styles.factKey}>Verified Files</dt>
                <dd style={styles.factVal}>{verification?.verified_files?.length ?? 0}</dd>
              </div>
              <div style={styles.factRow}>
                <dt style={styles.factKey}>Bound Citations</dt>
                <dd style={styles.factVal}>{verification?.verified_citations?.length ?? citationsByKey.size}</dd>
              </div>
              <div style={styles.factRow}>
                <dt style={styles.factKey}>Bound Metrics</dt>
                <dd style={styles.factVal}>{metricsById.size}</dd>
              </div>
            </dl>
            {verification && verification.issues.length > 0 && (
              <div style={styles.stackTight}>
                {verification.issues.map((issue, idx) => (
                  <div key={idx} style={styles.issueCard}>
                    <code style={{ color: 'var(--bad, var(--red))', fontSize: 11 }}>{issue.code}</code>
                    <p style={styles.mutedSmall}>{issue.message}</p>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div style={styles.panel}>
            <div style={styles.panelHead}>
              <h3 style={styles.panelTitle}>Adversarial Peer Review</h3>
              {peerReview && <span style={decisionTone}>{peerReview.decision}</span>}
            </div>
            {!peerReview ? (
              <p style={styles.mutedText}>No peer-review report available.</p>
            ) : (
              <div style={styles.stackTight}>
                <code style={styles.monoMuted}>{peerReview.review_id}</code>

                {peerReview.critiques.length === 0 ? (
                  <p style={styles.mutedSmall}>Zero adversarial critiques raised across offline checks.</p>
                ) : (
                  <div style={styles.stackTight}>
                    {peerReview.critiques.map((c) => (
                      <div key={c.critique_id} style={styles.subCard}>
                        <div style={styles.cardTopRow}>
                          <code style={styles.monoAccent}>{c.category}</code>
                          <span style={c.severity === 'blocking' ? styles.badPill : styles.warnPill}>
                            {c.severity}
                          </span>
                        </div>
                        <p style={styles.proseSmall}>{c.message}</p>
                        <p style={styles.mutedSmall}>Action: {c.suggested_action}</p>
                      </div>
                    ))}
                  </div>
                )}

                {peerReview.follow_up_requests.length > 0 && (
                  <div style={styles.subSection}>
                    <div style={styles.eyebrowSmall}>
                      FOLLOW-UP DESIGN REQUESTS ({peerReview.follow_up_requests.length})
                    </div>
                    {peerReview.follow_up_requests.map((req) => (
                      <div key={req.request_id} style={styles.subCard}>
                        <div style={styles.cardTopRow}>
                          <code style={styles.monoAccent}>{req.request_id}</code>
                          <span style={styles.warnPill}>{req.status}</span>
                        </div>
                        <p style={styles.proseSmall}>{req.specification}</p>
                        <div style={styles.mutedSmall}>
                          target={req.target_kind} · execution_ready={String(req.execution_ready)}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>
        </aside>
      </div>
    )
  }

  return (
    <section aria-label="Mechanism and Proof-Carrying Paper (M11–M12)" style={styles.surface}>
      <header style={styles.header}>
        <div style={styles.headerLeft}>
          <span style={styles.eyebrow}>M11–M12 · MECHANISM ADJUDICATION &amp; PROOF-CARRYING PAPER</span>
          <h1 style={styles.title}>Causal Verification &amp; Compiled Manuscript</h1>
        </div>
        <div style={styles.inlineGroup}>
          <div style={styles.segControl} role="tablist" aria-label="Mechanism or Paper view">
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'mechanism'}
              onClick={() => setActiveTab('mechanism')}
              style={activeTab === 'mechanism' ? styles.segBtnActive : styles.segBtn}
            >
              Causal Mechanism (M11)
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'paper'}
              onClick={() => setActiveTab('paper')}
              style={activeTab === 'paper' ? styles.segBtnActive : styles.segBtn}
            >
              Proof-Carrying Paper (M12)
            </button>
          </div>
          {(mechanismData === undefined || paperData === undefined) && (
            <button type="button" style={styles.btn} onClick={() => setReloadNonce((n) => n + 1)}>
              Refresh
            </button>
          )}
        </div>
      </header>

      {loading ? (
        <div style={styles.emptyCard}>
          <p style={styles.mutedText}>Loading M11–M12 causal and paper artifacts…</p>
        </div>
      ) : error ? (
        <div style={{ ...styles.emptyCard, borderColor: 'var(--bad, var(--red))' }}>
          <p style={{ color: 'var(--bad, var(--red))', fontSize: 13, margin: '0 0 10px' }}>{error}</p>
          <button type="button" style={styles.btn} onClick={() => setReloadNonce((n) => n + 1)}>
            Retry
          </button>
        </div>
      ) : activeTab === 'mechanism' ? (
        renderMechanismTab()
      ) : (
        renderPaperTab()
      )}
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
  title: { fontSize: 18, fontWeight: 600, color: 'var(--fg)', margin: 0, letterSpacing: '-0.02em' },
  programTitle: { fontSize: 15, fontWeight: 600, color: 'var(--fg)', margin: '4px 0 0' },
  segControl: {
    display: 'inline-flex',
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--panel)',
    padding: 2,
    gap: 2,
  },
  segBtn: {
    border: 0,
    background: 'transparent',
    color: 'var(--muted)',
    borderRadius: 6,
    padding: '5px 11px',
    fontSize: 12,
    cursor: 'pointer',
  },
  segBtnActive: {
    border: 0,
    background: 'var(--card)',
    color: 'var(--fg)',
    borderRadius: 6,
    padding: '5px 11px',
    fontSize: 12,
    fontWeight: 600,
    cursor: 'pointer',
  },
  stack: { display: 'flex', flexDirection: 'column', gap: 14 },
  stackTight: { display: 'flex', flexDirection: 'column', gap: 8 },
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
  cardTopRow: {
    display: 'flex',
    alignItems: 'flex-start',
    justifyContent: 'space-between',
    gap: 10,
    flexWrap: 'wrap',
  },
  inlineGroup: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' },
  verdictCluster: { display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 6 },
  legendItem: { display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 11, color: 'var(--muted)' },
  dot: { width: 6, height: 6, borderRadius: '50%', display: 'inline-block', flex: 'none' },
  svgWrap: {
    width: '100%',
    overflowX: 'auto',
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--bg)',
    padding: 8,
  },
  svg: { width: '100%', minWidth: 680, height: 'auto', display: 'block' },
  classGrid: {
    display: 'grid',
    gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))',
    gap: 8,
  },
  classCard: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--card)',
    padding: '8px 10px',
    display: 'flex',
    flexDirection: 'column',
    gap: 4,
  },
  classLabel: { fontSize: 12, fontWeight: 600, color: 'var(--fg)' },
  tableWrap: { width: '100%', overflowX: 'auto' },
  table: {
    width: '100%',
    borderCollapse: 'collapse',
    fontSize: 12,
    fontVariantNumeric: 'tabular-nums',
  },
  th: {
    textAlign: 'left',
    padding: '7px 8px',
    borderBottom: '1px solid var(--border)',
    color: 'var(--muted)',
    fontWeight: 600,
    fontSize: 11,
  },
  td: {
    padding: '8px',
    borderBottom: '1px solid var(--border)',
    color: 'var(--fg)',
    verticalAlign: 'top',
  },
  tdMono: {
    padding: '8px',
    borderBottom: '1px solid var(--border)',
    color: 'var(--fg)',
    fontFamily: 'var(--mono)',
    fontSize: 11.5,
    verticalAlign: 'top',
    fontVariantNumeric: 'tabular-nums',
  },
  clickableRow: { cursor: 'pointer' },
  paperGrid: {
    display: 'grid',
    gridTemplateColumns: 'minmax(0, 2.2fr) minmax(260px, 1fr)',
    gap: 16,
    alignItems: 'start',
  },
  sidebarCol: { display: 'flex', flexDirection: 'column', gap: 14, minWidth: 0 },
  markdownCanvas: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--card)',
    padding: '20px 24px',
    maxWidth: 780,
    lineHeight: 1.75,
  },
  paperH1: { fontSize: 20, fontWeight: 650, color: 'var(--fg)', margin: '0 0 12px', lineHeight: 1.35 },
  paperH2: {
    fontSize: 15.5,
    fontWeight: 600,
    color: 'var(--fg)',
    margin: '20px 0 8px',
    paddingBottom: 4,
    borderBottom: '1px solid var(--border)',
  },
  paperH3: { fontSize: 13.5, fontWeight: 600, color: 'var(--fg)', margin: '14px 0 6px' },
  paperP: { fontSize: 13.5, color: 'var(--fg)', margin: '0 0 10px', lineHeight: 1.75 },
  paperUl: { margin: '6px 0 12px', paddingLeft: 18 },
  paperLi: { fontSize: 12.5, color: 'var(--muted)', marginBottom: 6, lineHeight: 1.6 },
  inlineBold: { fontWeight: 600, color: 'var(--fg)' },
  inlineCode: {
    fontFamily: 'var(--mono)',
    fontSize: '0.9em',
    color: 'var(--fg)',
    background: 'var(--panel)',
    border: '1px solid var(--border)',
    borderRadius: 4,
    padding: '1px 5px',
    fontVariantNumeric: 'tabular-nums',
  },
  refPill: {
    display: 'inline-flex',
    alignItems: 'center',
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--accent)',
    background: 'var(--panel)',
    border: '1px solid var(--border)',
    borderRadius: 5,
    padding: '1px 6px',
    margin: '0 2px',
    cursor: 'pointer',
    verticalAlign: 'baseline',
  },
  evPill: {
    display: 'inline-flex',
    alignItems: 'center',
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--ok)',
    background: 'var(--panel)',
    border: '1px solid var(--border)',
    borderRadius: 5,
    padding: '1px 6px',
    margin: '0 2px',
    cursor: 'pointer',
    verticalAlign: 'baseline',
    fontVariantNumeric: 'tabular-nums',
  },
  latexWrap: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--bg)',
    overflow: 'hidden',
  },
  latexBar: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    padding: '8px 12px',
    borderBottom: '1px solid var(--border)',
    background: 'var(--card)',
  },
  latexPre: {
    margin: 0,
    padding: '14px 16px',
    fontFamily: 'var(--mono)',
    fontSize: 11.5,
    lineHeight: 1.6,
    color: 'var(--fg)',
    overflowX: 'auto',
    maxHeight: 560,
    whiteSpace: 'pre-wrap',
    wordBreak: 'break-word',
  },
  factsList: { display: 'flex', flexDirection: 'column', gap: 6, margin: 0 },
  factRow: {
    display: 'flex',
    justifyContent: 'space-between',
    alignItems: 'center',
    gap: 8,
    paddingBottom: 6,
    borderBottom: '1px solid var(--border)',
  },
  factKey: { fontSize: 11.5, color: 'var(--muted)' },
  factVal: {
    margin: 0,
    fontSize: 12,
    color: 'var(--fg)',
    fontFamily: 'var(--mono)',
    fontVariantNumeric: 'tabular-nums',
  },
  hashBtn: {
    border: '1px solid var(--border)',
    background: 'var(--card)',
    color: 'var(--accent)',
    borderRadius: 6,
    padding: '2px 7px',
    fontFamily: 'var(--mono)',
    fontSize: 11,
    cursor: 'pointer',
    fontVariantNumeric: 'tabular-nums',
  },
  issueCard: {
    border: '1px solid var(--bad, var(--red))',
    borderRadius: 7,
    background: 'var(--card)',
    padding: '7px 9px',
  },
  subSection: {
    borderTop: '1px solid var(--border)',
    paddingTop: 8,
    display: 'flex',
    flexDirection: 'column',
    gap: 6,
  },
  subCard: {
    border: '1px solid var(--border)',
    borderRadius: 7,
    background: 'var(--card)',
    padding: '8px 10px',
    display: 'flex',
    flexDirection: 'column',
    gap: 4,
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
  mono: { fontFamily: 'var(--mono)', fontSize: 11.5 },
  monoMuted: { fontFamily: 'var(--mono)', fontSize: 11, color: 'var(--muted)', fontVariantNumeric: 'tabular-nums' },
  monoAccent: { fontFamily: 'var(--mono)', fontSize: 11.5, color: 'var(--accent)', fontVariantNumeric: 'tabular-nums' },
  prose: { fontSize: 12.5, lineHeight: 1.55, color: 'var(--fg)', margin: 0 },
  proseSmall: { fontSize: 12, lineHeight: 1.5, color: 'var(--fg)', margin: 0 },
  mutedText: { fontSize: 12.5, lineHeight: 1.55, color: 'var(--muted)', margin: 0 },
  mutedSmall: { fontSize: 11.5, lineHeight: 1.45, color: 'var(--muted)', margin: 0 },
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
