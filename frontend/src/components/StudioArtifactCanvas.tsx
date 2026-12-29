import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import type {
  StudioActionKind,
  StudioArtifacts,
  StudioArtifactTab,
  StudioSessionStatus,
} from '../apiStudio'
import type {
  BoundPaperCitation,
  BoundPaperMetric,
  CharterVerification,
  DiscriminatingTestBattery,
  InterventionResult,
  LiteratureClaim,
  LiteratureContradiction,
  LiteraturePaper,
  LiteratureStats,
  MechanismNode,
  MechanismProgram,
  MechanismVerdict,
  PaperAst,
  PaperManifest,
  PaperVerification,
  PeerReviewReport,
  ResearchCharter,
} from '../apiWorkbench'
import type { InspectorItem } from '../workbench'
import { ExperimentCharts, formatSciUnicode } from './ExperimentCharts'

export type StudioArtifactCanvasProps = {
  artifacts: StudioArtifacts | null | undefined
  activeTab: StudioArtifactTab
  onTabChange: (tab: StudioArtifactTab) => void
  onClose?: () => void
  onRunAction?: (action: StudioActionKind, text?: string) => void | Promise<void>
  onInspect?: (item: InspectorItem) => void
  sessionStatus?: StudioSessionStatus | string
  busyAction?: boolean
}

type LiteratureBundle = {
  stats?: LiteratureStats
  papers?: LiteraturePaper[]
  claims?: LiteratureClaim[]
  contradictions?: LiteratureContradiction[]
  charter?: ResearchCharter | null
  charter_verification?: CharterVerification | null
}

type MechanismBundle = {
  program?: MechanismProgram | null
  battery?: DiscriminatingTestBattery | null
  results?: InterventionResult[]
  verdict?: MechanismVerdict | null
}

type PaperBundle = {
  paper_dir?: string | null
  paper_ast?: PaperAst | null
  verification?: PaperVerification | null
  peer_review?: PeerReviewReport | null
  manuscript_md?: string | null
  manuscript_tex?: string | null
  manifest?: PaperManifest | null
}

const SCIENTIST_TABS: Array<{ id: StudioArtifactTab; label: string }> = [
  { id: 'literature', label: '综述与假说' },
  { id: 'experiment', label: '实验与代码' },
  { id: 'mechanism', label: '机理验证' },
  { id: 'paper', label: '论文与证明' },
]

const TEST_CLASSES = [
  { kind: 'negative_control', label: '阴性对照' },
  { kind: 'targeted_ablation', label: '定向消融' },
  { kind: 'invariance_perturbation', label: '不变性扰动' },
  { kind: 'formal_invariant_check', label: '形式守恒校验' },
] as const

const STATUS_LABELS_ZH: Record<string, string> = {
  proposed_unregistered: '待预登记草案',
  approved_for_dev: '已批准开发实验',
  accept_verified: '红队审稿通过',
  major_revision: '需重大修订',
  reject: '红队拒稿',
  mechanistically_corroborated_within_tested_interventions: '测试干预内机理获实证',
  corroborated: '测试干预内机理获实证',
  supported: '实验支持',
  refuted: '已证伪',
  confounded: '受混杂因子影响',
  inconclusive: '结论未定',
  empirical_conflict: '实证分歧',
  scope_mismatch: '适用范围分歧',
  unresolved_contradiction: '未决矛盾',
  unchallenged_limitation: '未验证局限',
  negative_control: '阴性对照',
  targeted_ablation: '定向消融',
  invariance_perturbation: '不变性扰动',
  formal_invariant_check: '形式守恒校验',
  ablation: '定向消融补充',
  citation_grounding: '引文溯源核验',
  scope_revision: '边界表述修订',
  blocking: '阻断项',
  major: '重要意见',
  minor: '次要建议',
}

function humanizeStatus(raw?: string | null, fallback = '—'): string {
  if (!raw) return fallback
  return STATUS_LABELS_ZH[raw] ?? STATUS_LABELS_ZH[raw.toLowerCase()] ?? raw
}

function formatMathLabel(text: string): string {
  return text
    .replace(/\|Delta H\(t\)\|\s*<=\s*1e-3/g, '|ΔH(t)| ≤ 10⁻³')
    .replace(/\|Delta H\|\s*<=\s*1e-3/g, '|ΔH| ≤ 10⁻³')
    .replace(/Delta H/g, 'ΔH')
    .replace(/O\(dt\^5\)/g, 'O(Δt⁵)')
    .replace(/det\(J\)=1/g, 'det(J) = 1')
    .replace(/\|det\(J\)\s*-\s*1\|\s*<=\s*1e-6/g, '|det(J) − 1| ≤ 10⁻⁶')
    .replace(/<=\s*/g, '≤ ')
    .replace(/>=\s*/g, '≥ ')
}

const INLINE_TOKEN_RE = /(\[\[(?:ev|ref):[^\]]+\]\]|\*\*[^*\n]+\*\*|`[^`\n]+`)/g
const REF_ITEM_RE = /^`([^`]+)`:\s*`ft_id=([^`]+)`(?:,\s*`claim_id=([^`]+)`)?(?:,\s*`span_sha256=([^`]+)`)?\s*[—-]\s*"?(.+?)"?$/
const LATEX_TOKEN_RE = /(%.*$|\\[a-zA-Z@]+\*?|(?<!\\)\{[^{}\n]*\}|(?<!\\)\[[^[\]\n]*\]|\$[^$\n]+\$)/g

function wrapSvgLabel(label: string, maxChars = 24, maxLines = 3): string[] {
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
    }
  }
  if (current) lines.push(current)
  if (lines.length <= maxLines) return lines
  const clamped = lines.slice(0, maxLines)
  const combinedLast = `${clamped[maxLines - 1]} ${lines.slice(maxLines).join(' ')}`
  clamped[maxLines - 1] = combinedLast.length > maxChars
    ? `${combinedLast.slice(0, maxChars - 1)}…`
    : combinedLast
  return clamped
}

function nodeStrokeColor(role: string): string {
  if (role === 'intervention') return '#60a5fa'
  if (role === 'mediator') return '#34d399'
  if (role === 'confounder') return '#f59e0b'
  return '#e2e8f0'
}

function roleLabelZh(role: string): string {
  if (role === 'intervention') return '干预变量'
  if (role === 'mediator') return '中介机制'
  if (role === 'outcome') return '结果指标'
  if (role === 'confounder') return '混杂因子'
  return role
}

function edgeSignSymbol(sign: string): string {
  if (sign === 'positive') return '+'
  if (sign === 'negative') return '−'
  if (sign === 'nonlinear') return '~'
  return sign
}

function verdictMeta(status?: string | null): { label: string; tone: 'ok' | 'warn' | 'bad' } {
  const s = (status ?? '').toLowerCase()
  if (s.includes('corroborated') || s === 'supported') {
    return { label: humanizeStatus(status, '测试干预内机理获实证'), tone: 'ok' }
  }
  if (s.includes('refuted')) {
    return { label: humanizeStatus(status, '机理已证伪'), tone: 'bad' }
  }
  if (s.includes('confound')) {
    return { label: humanizeStatus(status, '受混杂因子影响'), tone: 'warn' }
  }
  return { label: humanizeStatus(status, '待判定'), tone: 'warn' }
}

function peerDecisionMeta(decision?: string | null): { label: string; tone: 'ok' | 'warn' | 'bad' } {
  if (decision === 'accept_verified') return { label: '红队审稿通过', tone: 'ok' }
  if (decision === 'reject') return { label: '红队拒稿', tone: 'bad' }
  if (decision === 'major_revision') return { label: '需重大修订', tone: 'warn' }
  return { label: humanizeStatus(decision, '待审稿'), tone: 'warn' }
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
  colBuckets[1].sort((a, b) => (a.role === 'confounder' ? 1 : 0) - (b.role === 'confounder' ? 1 : 0))

  const nodeWidth = 232
  const nodeHeight = 82
  const colX = [24, 304, 584]
  const rowGap = 28
  const maxRows = Math.max(1, colBuckets[0].length, colBuckets[1].length, colBuckets[2].length)
  const svgHeight = Math.max(248, maxRows * (nodeHeight + rowGap) + 32)
  const svgWidth = 840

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

function splitMarkdownTableCells(row: string, expectedCols?: number): string[] {
  const inner = row.trim().replace(/^\|/, '').replace(/\|$/, '')
  const splitOutside = (requireSpaces: boolean): string[] => {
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
        const spaced = /\s/.test(prevCh) && /\s/.test(nextCh)
        if (!requireSpaces || spaced) {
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
  const spaced = splitOutside(true)
  if (expectedCols !== undefined && spaced.length === expectedCols) return spaced
  const raw = splitOutside(false)
  if (expectedCols !== undefined && raw.length === expectedCols) return raw
  return spaced.length >= 2 ? spaced : raw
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
      const innerCode = seg.slice(1, -1)
      return (
        <code key={`c-${idx}`} style={styles.inlineCode}>
          {STATUS_LABELS_ZH[innerCode] ?? innerCode}
        </code>
      )
    }
    if (seg.startsWith('[[ref:') && seg.endsWith(']]')) {
      const inner = seg.slice(6, -2)
      const [citeKey, ftId, spanPrefix] = inner.split('|')
      const bound = citationsByKey.get(citeKey)
      const shortKey = citeKey.replace(/[a-z]+$/, '').length >= 4 ? citeKey : citeKey
      return (
        <button
          key={`ref-${idx}`}
          type="button"
          style={styles.refSuperPill}
          aria-label={`引文 ${citeKey}`}
          title={bound ? `${citeKey} · ${bound.verbatim_excerpt}` : citeKey}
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
              raw: bound ?? { cite_key: citeKey, ft_id: ftId },
            })
          }
        >
          引文·{shortKey}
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
          style={styles.evSuperPill}
          aria-label={`数据溯源 ${metricId}`}
          title={bound ? `${bound.label} (${formatSciUnicode(bound.value)} ${bound.unit})` : metricId}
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
              raw: bound ?? { metric_id: metricId, observation_id: obsId },
            })
          }
        >
          数据
        </button>
      )
    }
    return <Fragment key={`t-${idx}`}>{seg}</Fragment>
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
    if (line.trim().startsWith('|') && i + 1 < lines.length && lines[i + 1].trim().startsWith('|')) {
      const tableLines: string[] = []
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        tableLines.push(lines[i].trim())
        i += 1
      }
      const expectedCols = tableLines[1].replace(/^\|/, '').replace(/\|$/, '').split('|').length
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
      const items: string[] = []
      while (i < lines.length && lines[i].trim().startsWith('- ')) {
        items.push(lines[i].trim().slice(2))
        i += 1
      }
      const isStructuredRefList = items.every((item) => REF_ITEM_RE.test(item))
      if (isStructuredRefList) {
        blocks.push(
          <div key={`refs-${i}`} style={styles.refCardList}>
            {items.map((item, idx) => {
              const m = item.match(REF_ITEM_RE)!
              const [, citeKey, ftId, claimId, spanSha, excerpt] = m
              const bound = citationsByKey.get(citeKey)
              return (
                <div key={idx} style={styles.refCard}>
                  <div style={styles.refCardHead}>
                    <strong style={styles.refKey}>{citeKey}</strong>
                    <button
                      type="button"
                      style={styles.refSuperPill}
                      title={`${ftId}${spanSha ? ` · ${spanSha}` : ''}`}
                      onClick={() =>
                        onInspect?.({
                          kind: 'citation',
                          id: bound?.ft_id || ftId,
                          title: citeKey,
                          paperId: citeKey,
                          source: claimId ? `claim:${claimId}` : 'paper-manifest',
                          quote: bound?.verbatim_excerpt ?? excerpt,
                          spanSha256: bound?.span_sha256 ?? spanSha ?? null,
                          verifiedFulltext: true,
                          raw: bound ?? { cite_key: citeKey, ft_id: ftId, span_sha256: spanSha },
                        })
                      }
                    >
                      原文定位
                    </button>
                  </div>
                  <p style={styles.refExcerpt}>“{excerpt}”</p>
                </div>
              )
            })}
          </div>,
        )
      } else {
        blocks.push(
          <ul key={`ul-${i}`} style={styles.paperUl}>
            {items.map((item, idx) => (
              <li key={idx} style={styles.paperLi}>
                {renderInlineProofText(item, citationsByKey, metricsById, verificationOk, onInspect)}
              </li>
            ))}
          </ul>,
        )
      }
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

function highlightLatexLine(line: string): ReactNode[] {
  const parts = line.split(LATEX_TOKEN_RE)
  return parts.map((part, idx) => {
    if (!part) return null
    if (part.startsWith('%')) {
      return <span key={idx} style={styles.texComment}>{part}</span>
    }
    if (part.startsWith('\\')) {
      return <span key={idx} style={styles.texCommand}>{part}</span>
    }
    if (part.startsWith('{') && part.endsWith('}')) {
      return <span key={idx} style={styles.texArg}>{part}</span>
    }
    if (part.startsWith('[') && part.endsWith(']')) {
      return <span key={idx} style={styles.texOpt}>{part}</span>
    }
    if (part.startsWith('$') && part.endsWith('$')) {
      return <span key={idx} style={styles.texMath}>{part}</span>
    }
    return <Fragment key={idx}>{part}</Fragment>
  })
}

function HighlightedLatexViewer({ source }: { source: string }) {
  const lines = source.split(/\r?\n/)
  return (
    <div style={styles.latexWrap} role="region" aria-label="LaTeX 源码预览" data-testid="latex-syntax-viewer">
      {lines.map((line, idx) => (
        <div key={idx} style={styles.latexRow}>
          <span style={styles.latexLineNum}>{idx + 1}</span>
          <code style={styles.latexLineCode}>{line ? highlightLatexLine(line) : ' '}</code>
        </div>
      ))}
    </div>
  )
}

export function StudioArtifactCanvas({
  artifacts,
  activeTab,
  onTabChange,
  onClose,
  onRunAction,
  onInspect,
  sessionStatus,
  busyAction = false,
}: StudioArtifactCanvasProps) {
  const [paperFormat, setPaperFormat] = useState<'markdown' | 'latex'>('markdown')
  const bodyRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (bodyRef.current) {
      bodyRef.current.scrollTop = 0
    }
  }, [activeTab])

  const lit = (artifacts?.literature ?? null) as LiteratureBundle | null
  const charter = (artifacts?.charter ?? lit?.charter ?? null) as ResearchCharter | null
  const mech = (artifacts?.mechanism ?? null) as MechanismBundle | null
  const paper = (artifacts?.paper ?? null) as PaperBundle | null
  const experiment = artifacts?.experiment ?? null

  const isDesktop = Boolean(typeof window !== 'undefined' && window.popperDesktop?.isDesktop)

  const handleRevealPath = (targetPath: string) => {
    if (typeof window !== 'undefined' && window.popperDesktop?.revealPath) {
      void window.popperDesktop.revealPath(targetPath)
    }
  }

  const tabHasData: Record<StudioArtifactTab, boolean> = {
    literature: Boolean(lit || charter),
    experiment: Boolean(experiment),
    mechanism: Boolean(mech?.program || mech?.verdict),
    paper: Boolean(paper?.manuscript_md || paper?.manifest),
  }

  const claimsById = useMemo(() => {
    const map = new Map<string, LiteratureClaim>()
    for (const c of lit?.claims ?? []) map.set(c.claim_id, c)
    return map
  }, [lit?.claims])

  const citationsByKey = useMemo(() => {
    const map = new Map<string, BoundPaperCitation>()
    for (const c of paper?.manifest?.bound_citations ?? []) map.set(c.cite_key, c)
    for (const sec of paper?.paper_ast?.sections ?? []) {
      for (const c of sec.citations ?? []) {
        if (!map.has(c.cite_key)) map.set(c.cite_key, c)
      }
    }
    return map
  }, [paper?.manifest, paper?.paper_ast])

  const metricsById = useMemo(() => {
    const map = new Map<string, BoundPaperMetric>()
    for (const m of paper?.manifest?.bound_metrics ?? []) map.set(m.metric_id, m)
    for (const sec of paper?.paper_ast?.sections ?? []) {
      for (const m of sec.metrics ?? []) {
        if (!map.has(m.metric_id)) map.set(m.metric_id, m)
      }
    }
    return map
  }, [paper?.manifest, paper?.paper_ast])

  const dagLayout = useMemo(() => computeDagLayout(mech?.program?.nodes ?? []), [mech?.program?.nodes])

  const resultsByTestId = useMemo(() => {
    const map = new Map<string, InterventionResult>()
    for (const r of mech?.results ?? []) map.set(r.test_id, r)
    return map
  }, [mech?.results])

  const inspectClaim = (claim: LiteratureClaim) => {
    onInspect?.({
      kind: 'ft',
      id: claim.ft_id || claim.claim_id,
      title: `${claim.claim_id} · ${claim.paper_id}`,
      paperId: claim.paper_id,
      quote: claim.quote,
      excerpt: claim.statement,
      charStart: claim.char_start ?? null,
      charEnd: claim.char_end ?? null,
      spanSha256: claim.span_sha256,
      verifiedFulltext: claim.grounded,
      raw: claim,
    })
  }

  const renderLiteratureTab = () => {
    if (!lit && !charter) {
      return (
        <div style={styles.emptyCard}>
          <h3 style={styles.cardTitle}>等待文献索引与研究假说</h3>
          <p style={styles.mutedText}>
            当研究会话完成原文检索、跨论文争议抽取与章程生成后，所有可溯源文献与假说将实时显示在此。
          </p>
        </div>
      )
    }

    const papers = lit?.papers ?? []
    const claims = lit?.claims ?? []
    const contradictions = lit?.contradictions ?? []
    const stats = lit?.stats ?? {}
    const quarantined = (stats.claims_quarantined ?? claims.filter((c) => !c.grounded).length)
      + (stats.citations_quarantined ?? 0)

    return (
      <div style={styles.stack}>
        <div style={styles.kpiRow}>
          <div style={styles.kpiTile}>
            <span style={styles.kpiLabel}>原文论文</span>
            <strong style={styles.kpiVal}>{stats.papers_total ?? papers.length}</strong>
          </div>
          <div style={styles.kpiTile}>
            <span style={styles.kpiLabel}>可溯源主张</span>
            <strong style={styles.kpiVal}>{stats.claims_grounded ?? claims.filter((c) => c.grounded).length}</strong>
          </div>
          <div style={styles.kpiTile}>
            <span style={styles.kpiLabel}>跨论文争议</span>
            <strong style={styles.kpiVal}>{stats.contradictions_verified ?? contradictions.length}</strong>
          </div>
          <div style={styles.kpiTile}>
            <span style={styles.kpiLabel}>已拦截幻觉</span>
            <strong style={{ ...styles.kpiVal, color: quarantined > 0 ? 'var(--warn)' : 'var(--ok)' }}>
              {quarantined}
            </strong>
          </div>
        </div>

        {/* Research Charter */}
        {charter && (
          <div style={styles.card}>
            <div style={styles.cardHead}>
              <h3 style={styles.cardTitle}>预注册研究章程</h3>
              <div style={styles.inlineGroup}>
                <span style={styles.warnPill}>{humanizeStatus(charter.status, '待预登记草案')}</span>
                <span style={styles.neutralPill}>
                  {charter.execution_ready ? '已就绪' : '待批准后执行'}
                </span>
              </div>
            </div>
            <div style={styles.charterName}>{charter.title || '未命名研究章程'}</div>
            <p style={styles.prose}>{charter.research_question}</p>
            {charter.hypotheses && charter.hypotheses.length > 0 && (
              <div style={styles.stackTight}>
                {charter.hypotheses.map((h) => (
                  <div key={h.hypothesis_id} style={styles.subCard}>
                    <code style={styles.monoAccent}>{h.hypothesis_id}</code>
                    <p style={styles.proseSmall}>{h.statement}</p>
                  </div>
                ))}
              </div>
            )}
            {charter.null_control_plan && (
              <p style={styles.mutedSmall}>负对照计划：{charter.null_control_plan}</p>
            )}
          </div>
        )}

        {/* Verified Cross-Paper Contradictions */}
        {contradictions.length > 0 && (
          <div style={styles.card}>
            <div style={styles.cardHead}>
              <h3 style={styles.cardTitle}>跨论文核心争议</h3>
              <span style={styles.neutralPill}>{contradictions.length}</span>
            </div>
            <div style={styles.stackTight}>
              {contradictions.map((edge) => {
                const claimA = edge.claim_a ?? claimsById.get(edge.claim_a_id)
                const claimB = edge.claim_b ?? claimsById.get(edge.claim_b_id)
                return (
                  <div key={edge.contradiction_id} style={styles.subCard}>
                    <div style={styles.cardHead}>
                      <span style={styles.neutralPill}>{humanizeStatus(edge.contradiction_type)}</span>
                      <span style={edge.verified_both_grounded ? styles.okPill : styles.warnPill}>
                        {edge.verified_both_grounded ? '双方原文已核验' : '待核验'}
                      </span>
                    </div>
                    <p style={styles.proseSmall}>{edge.summary}</p>
                    <div style={styles.quotePair}>
                      {[claimA, claimB].map((c, idx) =>
                        c ? (
                          <button
                            key={c.claim_id}
                            type="button"
                            style={styles.quoteBtn}
                            onClick={() => inspectClaim(c)}
                          >
                            <span style={styles.quoteMeta}>
                              观点 {idx === 0 ? 'A' : 'B'} · {c.paper_id}
                            </span>
                            <span style={styles.quoteSnippet}>“{c.quote}”</span>
                          </button>
                        ) : null,
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
        )}

        {/* Indexed Papers */}
        {papers.length > 0 && (
          <div style={styles.card}>
            <div style={styles.cardHead}>
              <h3 style={styles.cardTitle}>已索引真实文献</h3>
              <span style={styles.neutralPill}>{papers.length}</span>
            </div>
            <div style={styles.stackTight}>
              {papers.map((p) => {
                const count = claims.filter((c) => c.paper_id === p.paper_id && c.grounded).length
                const fulltext = p.access_tier === 'fulltext'
                return (
                  <div key={p.paper_id} style={styles.subCard}>
                    <div style={styles.cardHead}>
                      <strong style={styles.paperItemTitle}>{p.title}</strong>
                      <span style={fulltext ? styles.okPill : styles.warnPill}>
                        {fulltext ? '全文已定位' : '仅摘要'}
                      </span>
                    </div>
                    <div style={styles.inlineGroup}>
                      {p.year != null && <span style={styles.mutedSmall}>{p.year}</span>}
                      {p.arxiv_id && <code style={styles.monoMuted}>arXiv:{p.arxiv_id}</code>}
                      <span style={styles.mutedSmall}>{count} 条可验证主张</span>
                      {p.ft_id && (
                        <button
                          type="button"
                          style={styles.refSuperPill}
                          onClick={() => {
                            const firstClaim = claims.find((c) => c.paper_id === p.paper_id && c.grounded)
                            if (firstClaim) inspectClaim(firstClaim)
                            else {
                              onInspect?.({
                                kind: 'ft',
                                id: p.ft_id!,
                                title: p.title,
                                paperId: p.paper_id,
                                spanSha256: p.fulltext_sha256 ?? null,
                                verifiedFulltext: fulltext,
                                raw: p,
                              })
                            }
                          }}
                        >
                          查看原文摘录
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
        )}
      </div>
    )
  }

  const renderMechanismTab = () => {
    if (!mech?.program) {
      return (
        <div style={styles.emptyCard}>
          <h3 style={styles.cardTitle}>等待因果机理验证</h3>
          <p style={styles.mutedText}>
            隔离实验完成后，因果有向无环图（Causal DAG）与四类鉴别性干预测试矩阵将在此自动构建。
          </p>
        </div>
      )
    }

    const program = mech.program
    const battery = mech.battery
    const verdict = mech.verdict
    const vMeta = verdictMeta(verdict?.mechanism_status)
    const tests = battery?.tests ?? []

    return (
      <div style={styles.stack}>
        {/* Verdict Summary */}
        <div style={styles.card}>
          <div style={styles.cardHead}>
            <h3 style={styles.cardTitle}>{formatMathLabel(program.title || '因果机理检验程序')}</h3>
            <span
              data-testid="canvas-mechanism-verdict"
              style={vMeta.tone === 'ok' ? styles.okPill : vMeta.tone === 'bad' ? styles.badPill : styles.warnPill}
            >
              <span
                style={{
                  ...styles.dot,
                  background: vMeta.tone === 'ok' ? 'var(--ok)' : vMeta.tone === 'bad' ? 'var(--bad, var(--red))' : 'var(--warn)',
                }}
              />
              {vMeta.label}
            </span>
          </div>
          <p style={styles.prose}>{formatMathLabel(program.claim_statement || '')}</p>
          {verdict?.reasons && verdict.reasons.length > 0 && (
            <p style={styles.mutedSmall}>{verdict.reasons.join(' ')}</p>
          )}

          {(verdict?.verdict_sha256 || battery?.battery_sha256) && (
            <details style={styles.cryptoDetails}>
              <summary style={styles.cryptoSummary}>加密验真凭证</summary>
              <div style={styles.cryptoBody}>
                {verdict?.verdict_sha256 && (
                  <div>
                    <span style={styles.mutedSmall}>判定摘要：</span>
                    <code style={styles.monoMuted}>{verdict.verdict_sha256}</code>
                  </div>
                )}
                {battery?.battery_sha256 && (
                  <div>
                    <span style={styles.mutedSmall}>测试集摘要：</span>
                    <code style={styles.monoMuted}>{battery.battery_sha256}</code>
                  </div>
                )}
              </div>
            </details>
          )}
        </div>

        {/* Causal DAG SVG */}
        <div style={styles.card}>
          <div style={styles.cardHead}>
            <h3 style={styles.cardTitle}>因果机制图谱 (Causal DAG)</h3>
            <div style={styles.inlineGroup}>
              {(['intervention', 'mediator', 'outcome', 'confounder'] as const).map((r) => (
                <span key={r} style={styles.legendItem}>
                  <span style={{ ...styles.dot, background: nodeStrokeColor(r) }} />
                  {roleLabelZh(r)}
                </span>
              ))}
            </div>
          </div>

          <div style={styles.svgWrap}>
            <svg
              role="img"
              aria-label={`因果机制图谱 ${program.title || ''}`}
              viewBox={`0 0 ${dagLayout.svgWidth} ${dagLayout.svgHeight}`}
              style={styles.dagSvg}
            >
              <defs>
                <marker
                  id="studio-dag-arrow"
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

              {(program.edges ?? []).map((edge, idx) => {
                const src = dagLayout.positioned.get(edge.source)
                const dst = dagLayout.positioned.get(edge.target)
                if (!src || !dst) return null
                const x1 = src.x + dagLayout.nodeWidth
                const y1 = src.cy
                const x2 = dst.x - 5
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
                      strokeWidth="1.4"
                      strokeDasharray={edge.sign === 'nonlinear' ? '4 3' : undefined}
                      markerEnd="url(#studio-dag-arrow)"
                    />
                    <rect
                      x={midX - 13}
                      y={midY - 9}
                      width={26}
                      height={18}
                      rx={9}
                      fill="var(--panel)"
                      stroke="var(--border)"
                      strokeWidth="1"
                    />
                    <text
                      x={midX}
                      y={midY + 4}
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

              {(program.nodes ?? []).map((node) => {
                const pos = dagLayout.positioned.get(node.node_id)
                if (!pos) return null
                const stroke = nodeStrokeColor(node.role)
                const prettyLabel = formatMathLabel(node.label)
                const lines = wrapSvgLabel(prettyLabel, 24, 3)
                return (
                  <g
                    key={node.node_id}
                    role="button"
                    tabIndex={0}
                    aria-label={`${roleLabelZh(node.role)}: ${prettyLabel}`}
                    style={{ cursor: 'pointer' }}
                    onClick={() =>
                      onInspect?.({
                        kind: 'mechanism',
                        id: node.node_id,
                        title: prettyLabel,
                        nodeRole: roleLabelZh(node.role),
                        verdictStatus: vMeta.label,
                        verdictSha256: verdict?.verdict_sha256 ?? null,
                        description: (program.edges ?? [])
                          .filter((e) => e.source === node.node_id || e.target === node.node_id)
                          .map((e) => `${e.source} → ${e.target}: ${e.description ?? e.sign}`)
                          .join('\n'),
                        raw: node,
                      })
                    }
                  >
                    <rect
                      x={pos.x}
                      y={pos.y}
                      width={dagLayout.nodeWidth}
                      height={dagLayout.nodeHeight}
                      rx={9}
                      fill="var(--card)"
                      stroke={stroke}
                      strokeWidth="1.4"
                    />
                    <text x={pos.x + 14} y={pos.y + 19} fill={stroke} fontSize="10.5" fontWeight="600">
                      {roleLabelZh(node.role)}
                    </text>
                    {lines.map((line, lIdx) => (
                      <text key={lIdx} x={pos.x + 14} y={pos.y + 39 + lIdx * 16} fill="var(--fg)" fontSize="12">
                        {line}
                      </text>
                    ))}
                  </g>
                )
              })}
            </svg>
          </div>
        </div>

        {/* 2×2 Symmetric 4-Class Discriminating Test Matrix */}
        <div style={styles.card}>
          <h3 style={styles.cardTitle}>四类鉴别性干预测试矩阵</h3>
          <div style={styles.classGrid2x2} data-testid="battery-2x2-grid">
            {TEST_CLASSES.map(({ kind, label }) => {
              const clsTests = tests.filter((t) => t.kind === kind)
              const passed = clsTests.filter((t) => resultsByTestId.get(t.test_id)?.passed === true).length
              const failed = clsTests.filter((t) => resultsByTestId.get(t.test_id)?.passed === false).length
              const ok = clsTests.length > 0 && passed === clsTests.length && failed === 0
              return (
                <div key={kind} style={styles.subCard}>
                  <div style={styles.cardHead}>
                    <span style={styles.proseSmall}>{label}</span>
                    <span style={ok ? styles.okPill : failed > 0 ? styles.badPill : styles.warnPill}>
                      {passed}/{clsTests.length} 通过
                    </span>
                  </div>
                </div>
              )
            })}
          </div>

          {tests.length > 0 && (
            <div style={styles.tableWrap}>
              <table style={styles.table}>
                <thead>
                  <tr>
                    <th style={styles.th}>测试类别</th>
                    <th style={styles.th}>状态</th>
                    <th style={styles.th}>效应变化</th>
                    <th style={styles.th}>观测说明</th>
                  </tr>
                </thead>
                <tbody>
                  {tests.map((spec) => {
                    const res = resultsByTestId.get(spec.test_id)
                    const status = res === undefined ? '缺失' : res.passed ? '通过' : '失败'
                    const clsLabel = humanizeStatus(spec.kind)
                    return (
                      <tr key={spec.test_id}>
                        <td style={{ ...styles.td, whiteSpace: 'nowrap' }}>
                          <span style={styles.neutralPill}>{clsLabel}</span>
                        </td>
                        <td style={{ ...styles.td, whiteSpace: 'nowrap' }}>
                          <span style={status === '通过' ? styles.okPill : status === '失败' ? styles.badPill : styles.warnPill}>
                            {status}
                          </span>
                        </td>
                        <td style={styles.tdMono}>
                          {res?.metric_delta != null ? formatSciUnicode(res.metric_delta) : '—'}
                        </td>
                        <td style={styles.td}>
                          {formatMathLabel(res?.notes || spec.expected_behavior)}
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
    if (!paper || (!paper.manuscript_md && !paper.manifest)) {
      return (
        <div style={styles.emptyCard}>
          <h3 style={styles.cardTitle}>等待编译可验证论文</h3>
          <p style={styles.mutedText}>
            机理验证通过后，所有数值与文献均与底层证据回执绑定的 Markdown / LaTeX 论文将在此生成。
          </p>
        </div>
      )
    }

    const verification = paper.verification
    const peerReview = paper.peer_review
    const manifest = paper.manifest
    const decision = peerDecisionMeta(peerReview?.decision)

    return (
      <div style={styles.stack}>
        {/* Action & Verification Bar */}
        <div style={styles.card}>
          <div style={styles.cardHead}>
            <div style={styles.inlineGroup}>
              <span style={verification?.ok ? styles.okPill : styles.badPill}>
                <span
                  style={{
                    ...styles.dot,
                    background: verification?.ok ? 'var(--ok)' : 'var(--bad, var(--red))',
                  }}
                />
                {verification?.ok ? '离线验真通过' : '离线验真存在问题'}
              </span>
              {peerReview && (
                <span
                  style={
                    decision.tone === 'ok'
                      ? styles.okPill
                      : decision.tone === 'bad'
                        ? styles.badPill
                        : styles.warnPill
                  }
                >
                  {decision.label}
                </span>
              )}
            </div>

            <div style={styles.inlineGroup}>
              <button
                type="button"
                style={styles.actionBtn}
                disabled={busyAction}
                onClick={() => onRunAction?.('verify_paper', '重新离线验真论文')}
              >
                重新离线验真
              </button>
              <button
                type="button"
                style={styles.actionBtn}
                disabled={busyAction}
                onClick={() => onRunAction?.('peer_review', '触发红队审稿')}
              >
                触发红队审稿
              </button>
              {isDesktop && paper.paper_dir && (
                <button
                  type="button"
                  style={styles.actionBtn}
                  onClick={() => handleRevealPath(paper.paper_dir!)}
                >
                  在资源管理器中显示
                </button>
              )}
            </div>
          </div>

          <details style={styles.cryptoDetails}>
            <summary style={styles.cryptoSummary}>加密验真凭证</summary>
            <div style={styles.cryptoBody}>
              <div>
                <span style={styles.mutedSmall}>Manifest SHA-256：</span>
                <code style={styles.monoMuted}>
                  {manifest?.manifest_sha256 ?? verification?.manifest_sha256 ?? '—'}
                </code>
              </div>
              <div style={styles.mutedSmall}>
                已验真文件：{verification?.verified_files?.join(', ') || '—'} · 绑定引用 {citationsByKey.size} 条 · 绑定指标 {metricsById.size} 项
              </div>
            </div>
          </details>
        </div>

        {/* Paper Reader (Markdown / Syntax-Highlighted LaTeX) */}
        <div style={styles.card}>
          <div style={styles.cardHead}>
            <h3 style={styles.cardTitle}>可验证学术论文</h3>
            <div style={styles.segControl} role="tablist" aria-label="论文视图切换">
              <button
                type="button"
                role="tab"
                aria-selected={paperFormat === 'markdown'}
                onClick={() => setPaperFormat('markdown')}
                style={paperFormat === 'markdown' ? styles.segBtnActive : styles.segBtn}
              >
                排版预览
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={paperFormat === 'latex'}
                onClick={() => setPaperFormat('latex')}
                style={paperFormat === 'latex' ? styles.segBtnActive : styles.segBtn}
              >
                LaTeX 源码
              </button>
            </div>
          </div>

          {paperFormat === 'markdown' ? (
            <article style={styles.markdownCanvas} aria-label="论文排版预览">
              {paper.manuscript_md
                ? renderProofMarkdown(paper.manuscript_md, citationsByKey, metricsById, verification?.ok, onInspect)
                : <p style={styles.mutedText}>暂未生成 Markdown 稿件。</p>}
            </article>
          ) : (
            <HighlightedLatexViewer source={paper.manuscript_tex || '% 暂未生成 manuscript.tex'} />
          )}
        </div>

        {/* Peer Review Critiques / Follow-ups */}
        {peerReview && (peerReview.critiques.length > 0 || peerReview.follow_up_requests.length > 0) && (
          <div style={styles.card}>
            <h3 style={styles.cardTitle}>红队审稿意见与后续实验建议</h3>
            <div style={styles.stackTight}>
              {peerReview.critiques.map((c) => (
                <div key={c.critique_id} style={styles.subCard}>
                  <div style={styles.cardHead}>
                    <span style={styles.neutralPill}>{humanizeStatus(c.category)}</span>
                    <span style={c.severity === 'blocking' ? styles.badPill : styles.warnPill}>
                      {humanizeStatus(c.severity)}
                    </span>
                  </div>
                  <p style={styles.proseSmall}>{c.message}</p>
                  <p style={styles.mutedSmall}>建议：{c.suggested_action}</p>
                </div>
              ))}
              {peerReview.follow_up_requests.map((req) => (
                <div key={req.request_id} style={styles.subCard}>
                  <div style={styles.cardHead}>
                    <code style={styles.monoAccent}>{req.request_id}</code>
                    <span style={styles.warnPill}>{humanizeStatus(req.status, '待预登记草案')}</span>
                  </div>
                  <p style={styles.proseSmall}>{req.specification}</p>
                  <p style={styles.mutedSmall}>
                    目标：{humanizeStatus(req.target_kind)} · {req.execution_ready ? '可执行' : '仅提案（未登记）'}
                  </p>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    )
  }

  return (
    <aside aria-label="实时科研证据画布" style={styles.canvas}>
      <header style={styles.header}>
        <div style={styles.headerTop}>
          <div style={styles.inlineGroup}>
            <span
              style={{
                ...styles.dot,
                background:
                  sessionStatus === 'running'
                    ? 'var(--accent)'
                    : sessionStatus === 'awaiting_approval'
                      ? 'var(--warn)'
                      : sessionStatus === 'failed'
                        ? 'var(--bad, var(--red))'
                        : 'var(--ok)',
              }}
            />
            <strong style={styles.headerTitle}>实时科研画布</strong>
          </div>
          {onClose && (
            <button type="button" aria-label="收起画布" style={styles.closeBtn} onClick={onClose}>
              ×
            </button>
          )}
        </div>

        <nav style={styles.tabBar} role="tablist" aria-label="科研产物标签页">
          {SCIENTIST_TABS.map((tab) => {
            const active = activeTab === tab.id
            const ready = tabHasData[tab.id]
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => onTabChange(tab.id)}
                style={active ? styles.tabActive : styles.tab}
              >
                <span>{tab.label}</span>
                {ready && <span style={{ ...styles.readyDot, background: active ? 'var(--accent)' : 'var(--ok)' }} />}
              </button>
            )
          })}
        </nav>
      </header>

      <div ref={bodyRef} style={styles.body}>
        {activeTab === 'literature' && renderLiteratureTab()}
        {activeTab === 'experiment' && (
          <ExperimentCharts
            experiment={experiment}
            onRevealPath={isDesktop ? handleRevealPath : undefined}
          />
        )}
        {activeTab === 'mechanism' && renderMechanismTab()}
        {activeTab === 'paper' && renderPaperTab()}
      </div>
    </aside>
  )
}

const styles: Record<string, React.CSSProperties> = {
  canvas: {
    display: 'flex',
    flexDirection: 'column',
    height: '100%',
    minHeight: 0,
    background: 'var(--bg)',
    color: 'var(--fg)',
    borderLeft: '1px solid var(--border)',
    fontFamily: 'var(--sans, var(--font))',
  },
  header: {
    flex: 'none',
    background: 'var(--panel)',
    borderBottom: '1px solid var(--border)',
    padding: '10px 14px 0',
    display: 'flex',
    flexDirection: 'column',
    gap: 10,
  },
  headerTop: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 },
  headerTitle: { fontSize: 13, fontWeight: 600, color: 'var(--fg)' },
  closeBtn: {
    border: '1px solid var(--border)',
    background: 'transparent',
    color: 'var(--muted)',
    borderRadius: 6,
    width: 24,
    height: 24,
    fontSize: 15,
    lineHeight: 1,
    cursor: 'pointer',
  },
  tabBar: { display: 'flex', gap: 4, overflowX: 'auto' },
  tab: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 6,
    border: 0,
    borderBottom: '2px solid transparent',
    background: 'transparent',
    color: 'var(--muted)',
    padding: '7px 10px',
    fontSize: 12,
    cursor: 'pointer',
    whiteSpace: 'nowrap',
  },
  tabActive: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 6,
    border: 0,
    borderBottom: '2px solid var(--accent)',
    background: 'transparent',
    color: 'var(--fg)',
    fontWeight: 600,
    padding: '7px 10px',
    fontSize: 12,
    cursor: 'pointer',
    whiteSpace: 'nowrap',
  },
  readyDot: { width: 5, height: 5, borderRadius: '50%', display: 'inline-block' },
  body: { flex: 1, minHeight: 0, overflowY: 'auto', padding: 14 },
  stack: { display: 'flex', flexDirection: 'column', gap: 12 },
  stackTight: { display: 'flex', flexDirection: 'column', gap: 8 },
  kpiRow: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(110px, 1fr))', gap: 8 },
  kpiTile: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--panel)',
    padding: '8px 10px',
    display: 'flex',
    flexDirection: 'column',
    gap: 2,
  },
  kpiLabel: { fontSize: 11, color: 'var(--muted)' },
  kpiVal: { fontSize: 18, fontWeight: 600, color: 'var(--fg)', fontVariantNumeric: 'tabular-nums' },
  card: {
    border: '1px solid var(--border)',
    borderRadius: 10,
    background: 'var(--panel)',
    padding: 13,
    display: 'flex',
    flexDirection: 'column',
    gap: 9,
  },
  emptyCard: {
    border: '1px solid var(--border)',
    borderRadius: 10,
    background: 'var(--panel)',
    padding: 18,
    display: 'flex',
    flexDirection: 'column',
    gap: 6,
  },
  subCard: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--card)',
    padding: '9px 11px',
    display: 'flex',
    flexDirection: 'column',
    gap: 5,
  },
  cardHead: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 8,
    flexWrap: 'wrap',
  },
  cardTitle: { fontSize: 13, fontWeight: 600, color: 'var(--fg)', margin: 0 },
  charterName: { fontSize: 14, fontWeight: 600, color: 'var(--fg)' },
  paperItemTitle: { fontSize: 12.5, fontWeight: 600, color: 'var(--fg)' },
  inlineGroup: { display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' },
  prose: { fontSize: 12.5, lineHeight: 1.6, color: 'var(--fg)', margin: 0 },
  proseSmall: { fontSize: 12, lineHeight: 1.5, color: 'var(--fg)', margin: 0 },
  mutedText: { fontSize: 12.5, lineHeight: 1.6, color: 'var(--muted)', margin: 0 },
  mutedSmall: { fontSize: 11.5, lineHeight: 1.5, color: 'var(--muted)', margin: 0 },
  quotePair: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: 8 },
  quoteBtn: {
    display: 'flex',
    flexDirection: 'column',
    gap: 4,
    textAlign: 'left',
    border: '1px solid var(--border)',
    borderLeft: '2px solid var(--accent)',
    borderRadius: 6,
    background: 'var(--panel)',
    padding: '7px 9px',
    cursor: 'pointer',
  },
  quoteMeta: { fontFamily: 'var(--mono)', fontSize: 10.5, color: 'var(--accent)' },
  quoteSnippet: { fontSize: 11.5, color: 'var(--muted)', lineHeight: 1.45 },
  cryptoDetails: { borderTop: '1px solid var(--border)', paddingTop: 8 },
  cryptoSummary: { fontSize: 11.5, color: 'var(--faint)', cursor: 'pointer', userSelect: 'none' },
  cryptoBody: { marginTop: 6, display: 'flex', flexDirection: 'column', gap: 4, wordBreak: 'break-all' },
  svgWrap: {
    width: '100%',
    overflowX: 'auto',
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--bg)',
    padding: '10px 8px',
  },
  dagSvg: { width: '100%', minWidth: 520, minHeight: 230, height: 'auto', display: 'block' },
  legendItem: { display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 11, color: 'var(--muted)' },
  classGrid2x2: { display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: 8 },
  tableWrap: { width: '100%', overflowX: 'auto', margin: '8px 0' },
  table: {
    width: '100%',
    borderCollapse: 'collapse',
    fontSize: 12,
    fontVariantNumeric: 'tabular-nums',
  },
  th: {
    textAlign: 'left',
    padding: '7px 9px',
    borderBottom: '1px solid var(--border)',
    color: 'var(--muted)',
    fontWeight: 600,
    fontSize: 11,
    whiteSpace: 'nowrap',
  },
  td: {
    padding: '7px 9px',
    borderBottom: '1px solid var(--border)',
    color: 'var(--fg)',
    verticalAlign: 'top',
  },
  tdMono: {
    padding: '7px 9px',
    borderBottom: '1px solid var(--border)',
    color: 'var(--fg)',
    fontFamily: 'var(--mono)',
    fontSize: 11.5,
    fontVariantNumeric: 'tabular-nums',
    verticalAlign: 'top',
    whiteSpace: 'nowrap',
  },
  actionBtn: {
    border: '1px solid var(--border)',
    background: 'var(--card)',
    color: 'var(--fg)',
    borderRadius: 7,
    padding: '4px 10px',
    fontSize: 11.5,
    cursor: 'pointer',
  },
  segControl: {
    display: 'inline-flex',
    border: '1px solid var(--border)',
    borderRadius: 7,
    background: 'var(--bg)',
    padding: 2,
    gap: 2,
  },
  segBtn: {
    border: 0,
    background: 'transparent',
    color: 'var(--muted)',
    borderRadius: 5,
    padding: '4px 9px',
    fontSize: 11.5,
    cursor: 'pointer',
  },
  segBtnActive: {
    border: 0,
    background: 'var(--card)',
    color: 'var(--fg)',
    borderRadius: 5,
    padding: '4px 9px',
    fontSize: 11.5,
    fontWeight: 600,
    cursor: 'pointer',
  },
  markdownCanvas: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--card)',
    padding: '18px 20px',
    lineHeight: 1.8,
  },
  paperH1: { fontSize: 18, fontWeight: 650, color: 'var(--fg)', margin: '0 0 12px', lineHeight: 1.38 },
  paperH2: {
    fontSize: 14.5,
    fontWeight: 600,
    color: 'var(--fg)',
    margin: '18px 0 8px',
    paddingBottom: 5,
    borderBottom: '1px solid var(--border)',
  },
  paperH3: { fontSize: 13, fontWeight: 600, color: 'var(--fg)', margin: '12px 0 6px' },
  paperP: { fontSize: 13.2, color: 'var(--fg)', margin: '0 0 11px', lineHeight: 1.8 },
  paperUl: { margin: '6px 0 10px', paddingLeft: 18 },
  paperLi: { fontSize: 12.2, color: 'var(--muted)', marginBottom: 6, lineHeight: 1.6 },
  refCardList: { display: 'flex', flexDirection: 'column', gap: 8, marginTop: 8 },
  refCard: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--panel)',
    padding: '8px 11px',
    display: 'flex',
    flexDirection: 'column',
    gap: 4,
  },
  refCardHead: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 },
  refKey: { fontFamily: 'var(--mono)', fontSize: 11.5, color: 'var(--fg)' },
  refExcerpt: { fontSize: 12, color: 'var(--muted)', margin: 0, lineHeight: 1.55 },
  inlineBold: { fontWeight: 600, color: 'var(--fg)' },
  inlineCode: {
    fontFamily: 'var(--mono)',
    fontSize: '0.88em',
    color: 'var(--fg)',
    background: 'var(--panel)',
    border: '1px solid var(--border)',
    borderRadius: 4,
    padding: '1px 5px',
  },
  refSuperPill: {
    display: 'inline-flex',
    alignItems: 'center',
    fontFamily: 'var(--mono)',
    fontSize: 10.5,
    color: '#7cb3ff',
    background: 'rgba(124, 179, 255, 0.10)',
    border: '1px solid rgba(124, 179, 255, 0.28)',
    borderRadius: 999,
    padding: '0px 6px',
    margin: '0 2px',
    cursor: 'pointer',
    verticalAlign: 'super',
    lineHeight: 1.5,
  },
  evSuperPill: {
    display: 'inline-flex',
    alignItems: 'center',
    fontFamily: 'var(--mono)',
    fontSize: 10.5,
    color: '#34d399',
    background: 'rgba(52, 211, 153, 0.10)',
    border: '1px solid rgba(52, 211, 153, 0.28)',
    borderRadius: 999,
    padding: '0px 6px',
    margin: '0 2px',
    cursor: 'pointer',
    verticalAlign: 'super',
    lineHeight: 1.5,
  },
  latexWrap: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--bg)',
    maxHeight: 500,
    overflow: 'auto',
    fontFamily: 'var(--mono)',
    fontSize: 11.5,
    lineHeight: 1.65,
    padding: '8px 0',
  },
  latexRow: {
    display: 'grid',
    gridTemplateColumns: '40px minmax(0, 1fr)',
    columnGap: 10,
    padding: '0 12px 0 6px',
  },
  latexLineNum: {
    color: 'var(--faint)',
    textAlign: 'right',
    paddingRight: 8,
    borderRight: '1px solid var(--border)',
    userSelect: 'none',
    fontVariantNumeric: 'tabular-nums',
  },
  latexLineCode: {
    whiteSpace: 'pre-wrap',
    wordBreak: 'break-word',
    color: 'var(--fg)',
  },
  texComment: { color: '#64748b', fontStyle: 'italic' },
  texCommand: { color: '#7cb3ff' },
  texArg: { color: '#34d399' },
  texOpt: { color: '#f59e0b' },
  texMath: { color: '#c4b5fd' },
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
    background: 'var(--card)',
    fontVariantNumeric: 'tabular-nums',
    whiteSpace: 'nowrap',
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
    background: 'var(--card)',
    fontVariantNumeric: 'tabular-nums',
    whiteSpace: 'nowrap',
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
    background: 'var(--card)',
    fontVariantNumeric: 'tabular-nums',
    whiteSpace: 'nowrap',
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
    background: 'var(--card)',
    fontVariantNumeric: 'tabular-nums',
    whiteSpace: 'nowrap',
  },
  monoMuted: { fontFamily: 'var(--mono)', fontSize: 11, color: 'var(--muted)', fontVariantNumeric: 'tabular-nums' },
  monoAccent: { fontFamily: 'var(--mono)', fontSize: 11.5, color: 'var(--accent)', fontVariantNumeric: 'tabular-nums' },
}
