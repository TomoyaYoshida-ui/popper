import { useMemo, useState } from 'react'
import type { StudioChartSeries, StudioExperimentArtifact } from '../apiStudio'

export type ExperimentChartBar = {
  label: string
  value: number
  role: 'baseline' | 'control' | 'candidate' | string
}

export type ExperimentChartGroup = {
  label: string
  bars: ExperimentChartBar[]
}

export type ExperimentChartSeries = {
  id: string
  title: string
  unit?: string
  scale?: 'log' | 'linear' | string
  lower_is_better?: boolean
  groups: ExperimentChartGroup[]
  callouts?: Array<{ label: string; value: string | number }>
  negative_control?: {
    damped_drift?: number
    euler_diverged?: boolean
    summary?: string
  } | null
}

type FallbackMetricRow = {
  name: string
  label?: string
  regime?: string
  energy_drift?: number | null
  liouville_error?: number | null
  trajectory_error?: number | null
  value?: number | null
  passed?: boolean
  is_baseline?: boolean
}

export type ExperimentArtifactData = {
  worktree_path?: string | null
  repo_path?: string | null
  tree_sha256?: string | null
  diff?: string | null
  unified_diff?: string | null
  diff_sha256?: string | null
  modified_files?: string[]
  created_files?: string[]
  diff_files?: Array<{ path: string; additions?: number; deletions?: number; diff: string }>
  evaluator_name?: string
  evaluator_frozen?: boolean
  evaluator_sha256?: string | null
  benchmark_receipt?: Record<string, unknown> | null
  conservation_receipt?: Record<string, unknown> | null
  chart_series?: Array<ExperimentChartSeries | StudioChartSeries>
  negative_control?: {
    damped_drift?: number
    euler_diverged?: boolean
    summary?: string
  } | null
  rows?: FallbackMetricRow[]
  metric_name?: string
  metric_unit?: string
  log_scale?: boolean
  improvement_ratio?: number | null
}

export type ExperimentChartsProps = {
  experiment: ExperimentArtifactData | StudioExperimentArtifact | null | undefined
  onRevealPath?: (targetPath: string) => void
}

const SUPERSCRIPT_MAP: Record<string, string> = {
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
  '-': '⁻',
  '+': '',
}

function toSuperscript(expStr: string): string {
  return expStr
    .split('')
    .map((ch) => SUPERSCRIPT_MAP[ch] ?? ch)
    .join('')
}

export function formatSciUnicode(val: number): string {
  if (!Number.isFinite(val)) return '—'
  if (val === 0) return '0'
  const abs = Math.abs(val)
  if (abs < 1e-3 || abs >= 1e5) {
    const expStr = val.toExponential(2)
    const [mantissa, rawExp] = expStr.split('e')
    const expNum = Number.parseInt(rawExp, 10)
    return `${mantissa}×10${toSuperscript(String(expNum))}`
  }
  if (abs >= 100) return val.toFixed(1)
  if (abs >= 1) return val.toFixed(2)
  return val.toFixed(4)
}

function roleColor(role: string): string {
  if (role === 'candidate') return '#34d399'
  if (role === 'control') return '#a78bfa'
  return '#f59e0b'
}

function roleLabel(role: string): string {
  if (role === 'candidate') return '候选改进'
  if (role === 'control') return '对照方法'
  if (role === 'baseline') return '基准方法'
  return role
}

function estimateTextPx(text: string): number {
  let px = 0
  for (const ch of text) {
    px += /[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(ch) ? 12.2 : 7.0
  }
  return px
}

type DiffLine = {
  kind: 'meta' | 'hunk' | 'add' | 'del' | 'ctx'
  text: string
  oldNum?: number
  newNum?: number
}

export type DiffFileBlock = {
  filename: string
  added: number
  removed: number
  lines: DiffLine[]
}

function cleanDiffPath(raw: string): string {
  const token = raw.trim().split(/\t/)[0].trim()
  return token.replace(/^[ab]\//, '')
}

export function parseUnifiedDiff(diff: string): DiffFileBlock[] {
  const rawLines = diff.split(/\r?\n/)
  const files: DiffFileBlock[] = []
  let current: DiffFileBlock | null = null
  let oldLine = 0
  let newLine = 0
  let justOpenedViaDiffGit = false
  let pendingMinusPath = ''

  const createBlock = (name: string): DiffFileBlock => {
    const block: DiffFileBlock = { filename: name, added: 0, removed: 0, lines: [] }
    files.push(block)
    return block
  }

  for (let i = 0; i < rawLines.length; i += 1) {
    const line = rawLines[i]

    if (line.startsWith('diff --git ')) {
      const m = line.match(/diff --git a\/(.+?) b\/(.+)$/)
      const fname = m?.[2] ?? line.slice(11).trim()
      current = createBlock(fname)
      current.lines.push({ kind: 'meta', text: line })
      justOpenedViaDiffGit = true
      pendingMinusPath = ''
      continue
    }

    if (line.startsWith('--- ')) {
      const nextLine = rawLines[i + 1] ?? ''
      const isFileHeader = nextLine.startsWith('+++ ')
      if (isFileHeader) {
        const minusPath = cleanDiffPath(line.slice(4))
        pendingMinusPath = minusPath
        if (!current || !justOpenedViaDiffGit) {
          const plusPath = cleanDiffPath(nextLine.slice(4))
          const chosen = plusPath && plusPath !== '/dev/null' ? plusPath : minusPath || 'patch.diff'
          current = createBlock(chosen)
        }
        current.lines.push({ kind: 'meta', text: line })
        justOpenedViaDiffGit = false
        continue
      }
    }

    if (line.startsWith('+++ ')) {
      const plusPath = cleanDiffPath(line.slice(4))
      if (!current) {
        current = createBlock(plusPath && plusPath !== '/dev/null' ? plusPath : pendingMinusPath || 'patch.diff')
      } else if (plusPath && plusPath !== '/dev/null' && (current.filename === 'patch.diff' || !current.filename)) {
        current.filename = plusPath
      }
      current.lines.push({ kind: 'meta', text: line })
      justOpenedViaDiffGit = false
      continue
    }

    if (
      line.startsWith('index ')
      || line.startsWith('new file mode')
      || line.startsWith('deleted file mode')
      || line.startsWith('similarity index')
      || line.startsWith('rename ')
    ) {
      if (!current) current = createBlock('patch.diff')
      current.lines.push({ kind: 'meta', text: line })
      continue
    }

    if (line.startsWith('@@')) {
      justOpenedViaDiffGit = false
      const m = line.match(/@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/)
      oldLine = m ? Number(m[1]) : 1
      newLine = m ? Number(m[2]) : 1
      if (!current) current = createBlock('patch.diff')
      current.lines.push({ kind: 'hunk', text: line })
      continue
    }

    if (line.startsWith('+')) {
      justOpenedViaDiffGit = false
      if (!current) current = createBlock('patch.diff')
      current.added += 1
      current.lines.push({ kind: 'add', text: line, newNum: newLine })
      newLine += 1
      continue
    }

    if (line.startsWith('-')) {
      justOpenedViaDiffGit = false
      if (!current) current = createBlock('patch.diff')
      current.removed += 1
      current.lines.push({ kind: 'del', text: line, oldNum: oldLine })
      oldLine += 1
      continue
    }

    if (line.length > 0) {
      justOpenedViaDiffGit = false
      if (!current) current = createBlock('patch.diff')
      current.lines.push({ kind: 'ctx', text: line, oldNum: oldLine, newNum: newLine })
      oldLine += 1
      newLine += 1
    }
  }
  return files
}

function SeriesBarChart({ series }: { series: ExperimentChartSeries }) {
  const allBars = series.groups.flatMap((g) => g.bars)
  const positiveValues = allBars.map((b) => b.value).filter((v) => Number.isFinite(v) && v > 0)
  const nonNegValues = allBars.map((b) => b.value).filter((v) => Number.isFinite(v) && v >= 0)

  const dynamicRange =
    positiveValues.length >= 2
      ? Math.max(...positiveValues) / Math.max(Math.min(...positiveValues), 1e-30)
      : 1
  const isLog = series.scale === 'log' || (series.scale !== 'linear' && dynamicRange >= 50)

  const minLogExp = isLog && positiveValues.length > 0
    ? Math.floor(Math.log10(Math.min(...positiveValues))) - 1
    : -12
  const maxLogExp = isLog && positiveValues.length > 0
    ? Math.ceil(Math.log10(Math.max(...positiveValues)))
    : 0
  const logSpan = Math.max(1.5, maxLogExp - minLogExp)
  const maxLinear = !isLog && nonNegValues.length > 0 ? Math.max(...nonNegValues, 1e-9) : 1

  const ratioFor = (val: number): number => {
    if (!Number.isFinite(val)) return 0
    if (isLog) {
      if (val <= 0) return 0.08
      const exp = Math.log10(val)
      return Math.max(0.14, Math.min(1, (exp - minLogExp) / logSpan))
    }
    return Math.max(0.05, Math.min(1, val / maxLinear))
  }

  const longestLabelPx = allBars.reduce((acc, b) => Math.max(acc, estimateTextPx(b.label)), 100)
  const labelWidth = Math.max(156, Math.min(228, Math.ceil(longestLabelPx) + 22))
  const chartWidth = 270
  const valueWidth = 96
  const totalWidth = labelWidth + chartWidth + valueWidth + 20

  const rowHeight = 32
  const groupGap = 18

  let yCursor = 16
  const layoutGroups = series.groups.map((group) => {
    const groupTop = yCursor
    yCursor += 22
    const bars = group.bars.map((bar) => {
      const barY = yCursor
      yCursor += rowHeight
      return { bar, y: barY, width: Math.max(16, ratioFor(bar.value) * chartWidth) }
    })
    yCursor += groupGap
    return { label: group.label, top: groupTop, bars }
  })

  const axisY = yCursor - 6
  const totalHeight = Math.max(136, axisY + 26)

  const tickSpecs = useMemo(() => {
    if (!isLog) {
      return [0, 0.25, 0.5, 0.75, 1].map((t) => ({
        t,
        label: formatSciUnicode(t * maxLinear),
      }))
    }
    const ticks: Array<{ t: number; label: string }> = []
    const step = logSpan > 6 ? 2 : 1
    for (let e = Math.ceil(minLogExp); e <= Math.floor(maxLogExp); e += step) {
      const t = (e - minLogExp) / logSpan
      if (t >= 0 && t <= 1) {
        ticks.push({ t, label: `10${toSuperscript(String(e))}` })
      }
    }
    if (ticks.length < 2) {
      return [0, 0.5, 1].map((t) => ({
        t,
        label: `10${toSuperscript(String(Math.round(minLogExp + t * logSpan)))}`,
      }))
    }
    return ticks
  }, [isLog, minLogExp, maxLogExp, logSpan, maxLinear])

  const presentRoles = useMemo(() => {
    const seen: string[] = []
    for (const r of ['baseline', 'control', 'candidate']) {
      if (allBars.some((b) => b.role === r)) seen.push(r)
    }
    return seen.length > 0 ? seen : ['baseline', 'candidate']
  }, [allBars])

  return (
    <div style={styles.card}>
      <div style={styles.cardHead}>
        <div>
          <h3 style={styles.cardTitle}>{series.title}</h3>
          <span style={styles.metaText}>
            单位：{series.unit || 'units'} · {isLog ? '对数坐标 (log₁₀)' : '线性坐标'}
            {series.lower_is_better ? ' · 越低越优' : ''}
          </span>
        </div>
        <div style={styles.legendRow}>
          {presentRoles.map((r) => (
            <span key={r} style={styles.legendItem}>
              <span style={{ ...styles.legendSwatch, background: roleColor(r) }} />
              {roleLabel(r)}
            </span>
          ))}
        </div>
      </div>

      <div style={styles.svgWrap}>
        <svg
          role="img"
          aria-label={series.title}
          viewBox={`0 0 ${totalWidth} ${totalHeight}`}
          style={styles.svg}
        >
          {/* Hairline vertical gridlines + bottom scale ticks */}
          {tickSpecs.map((tick, idx) => {
            const x = labelWidth + tick.t * chartWidth
            return (
              <g key={idx}>
                <line
                  x1={x}
                  y1={12}
                  x2={x}
                  y2={axisY}
                  stroke="var(--border)"
                  strokeWidth="1"
                  strokeDasharray={idx === 0 ? undefined : '2 3'}
                />
                <text
                  x={x}
                  y={axisY + 15}
                  textAnchor="middle"
                  fill="var(--faint)"
                  fontSize="10"
                  fontFamily="var(--mono)"
                >
                  {tick.label}
                </text>
              </g>
            )
          })}

          {/* Baseline horizontal axis */}
          <line
            x1={labelWidth}
            y1={axisY}
            x2={labelWidth + chartWidth}
            y2={axisY}
            stroke="var(--border)"
            strokeWidth="1"
          />

          {layoutGroups.map((grp, gIdx) => (
            <g key={gIdx}>
              <text
                x={8}
                y={grp.top + 13}
                fill="var(--muted)"
                fontSize="11"
                fontWeight="600"
              >
                {grp.label}
              </text>
              {grp.bars.map(({ bar, y, width }, bIdx) => {
                const fill = roleColor(bar.role)
                const formatted = formatSciUnicode(bar.value)
                return (
                  <g key={bIdx}>
                    <text
                      x={labelWidth - 12}
                      y={y + 17}
                      textAnchor="end"
                      fill="var(--fg)"
                      fontSize="11.5"
                    >
                      {bar.label}
                    </text>
                    <rect
                      x={labelWidth}
                      y={y + 3}
                      width={width}
                      height={19}
                      rx={4}
                      fill={fill}
                      fillOpacity={bar.role === 'candidate' ? 0.9 : 0.72}
                    >
                      <title>{`${bar.label}: ${formatted} ${series.unit ?? ''}`}</title>
                    </rect>
                    <text
                      x={labelWidth + chartWidth + 12}
                      y={y + 17}
                      fill={bar.role === 'candidate' ? '#34d399' : 'var(--fg)'}
                      fontSize="11.5"
                      fontWeight={bar.role === 'candidate' ? '600' : '400'}
                      fontFamily="var(--mono)"
                    >
                      {formatted}
                    </text>
                  </g>
                )
              })}
            </g>
          ))}
        </svg>
      </div>

      {series.negative_control && (
        <div style={styles.negCtrlNote}>
          <span style={styles.neutralPill}>阴性对照与发散基线</span>
          <span style={styles.metaText}>
            {series.negative_control.summary
              ?? [
                series.negative_control.damped_drift != null
                  ? `阻尼非哈密顿耗散 ΔH = ${formatSciUnicode(series.negative_control.damped_drift)}`
                  : null,
                series.negative_control.euler_diverged ? 'Explicit Euler (1阶) 已发散（单独隔离）' : null,
              ]
                .filter(Boolean)
                .join(' · ')}
          </span>
        </div>
      )}
    </div>
  )
}

export function UnifiedDiffViewer({
  diff,
  modifiedFiles = [],
  createdFiles = [],
}: {
  diff: string
  modifiedFiles?: string[]
  createdFiles?: string[]
}) {
  const fileBlocks = useMemo(() => parseUnifiedDiff(diff), [diff])
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({})

  if (!diff.trim()) {
    return (
      <div style={styles.card}>
        <h3 style={styles.cardTitle}>代码演进差异</h3>
        <p style={styles.metaText}>当前实验尚未产生代码补丁差异。</p>
      </div>
    )
  }

  return (
    <div style={styles.card} data-testid="unified-diff-viewer">
      <div style={styles.cardHead}>
        <div>
          <h3 style={styles.cardTitle}>隔离工作树代码差异 (Git Diff)</h3>
          <span style={styles.metaText}>
            共 {fileBlocks.length} 个变更文件
            {createdFiles.length > 0 ? ` · 新增 ${createdFiles.length}` : ''}
            {modifiedFiles.length > 0 ? ` · 修改 ${modifiedFiles.length}` : ''}
          </span>
        </div>
      </div>

      <div style={styles.diffStack}>
        {fileBlocks.map((file, idx) => {
          const key = `${file.filename}-${idx}`
          const isCollapsed = Boolean(collapsed[key])
          return (
            <div key={key} style={styles.diffFile} data-testid="diff-file-card">
              <button
                type="button"
                aria-expanded={!isCollapsed}
                style={styles.diffFileHeader}
                onClick={() => setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }))}
              >
                <span style={styles.diffChevron}>{isCollapsed ? '▸' : '▾'}</span>
                <code style={styles.diffFilename}>{file.filename}</code>
                <span style={styles.diffStatGroup}>
                  <span style={styles.diffAddStat}>+{file.added}</span>
                  <span style={styles.diffDelStat}>-{file.removed}</span>
                </span>
              </button>
              {!isCollapsed && (
                <div style={styles.diffBody} role="region" aria-label={`Diff for ${file.filename}`}>
                  {file.lines.map((line, lIdx) => {
                    const rowStyle =
                      line.kind === 'add'
                        ? styles.diffRowAdd
                        : line.kind === 'del'
                          ? styles.diffRowDel
                          : line.kind === 'hunk'
                            ? styles.diffRowHunk
                            : line.kind === 'meta'
                              ? styles.diffRowMeta
                              : styles.diffRowCtx
                    return (
                      <div key={lIdx} style={rowStyle}>
                        <span style={styles.lineNumOld}>{line.oldNum ?? ''}</span>
                        <span style={styles.lineNumNew}>{line.newNum ?? ''}</span>
                        <span style={styles.diffCode}>{line.text}</span>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

function deriveChartSeries(exp: ExperimentArtifactData): ExperimentChartSeries[] {
  if (Array.isArray(exp.chart_series) && exp.chart_series.length > 0) {
    return exp.chart_series as ExperimentChartSeries[]
  }
  const rows = exp.rows ?? []
  if (rows.length === 0) return []
  const byRegime = new Map<string, ExperimentChartBar[]>()
  for (const row of rows) {
    const val = row.energy_drift ?? row.value ?? row.liouville_error ?? row.trajectory_error
    if (typeof val !== 'number' || !Number.isFinite(val)) continue
    const regime = row.regime || '实验对比'
    const bucket = byRegime.get(regime) ?? []
    bucket.push({
      label: row.label || row.name,
      value: val,
      role: row.is_baseline ? 'baseline' : row.passed ? 'candidate' : 'control',
    })
    byRegime.set(regime, bucket)
  }
  const groups: ExperimentChartGroup[] = [...byRegime.entries()].map(([label, bars]) => ({ label, bars }))
  if (groups.length === 0) return []
  return [
    {
      id: 'derived-metrics',
      title: exp.metric_name || '实验指标对比',
      unit: exp.metric_unit || 'units',
      scale: exp.log_scale ? 'log' : 'linear',
      lower_is_better: true,
      groups,
      callouts: exp.improvement_ratio != null
        ? [{ label: '改进倍数', value: `${exp.improvement_ratio.toFixed(2)}×` }]
        : undefined,
    },
  ]
}

export function ExperimentCharts({ experiment, onRevealPath }: ExperimentChartsProps) {
  if (!experiment) {
    return (
      <div style={styles.card}>
        <h3 style={styles.cardTitle}>实验数据与代码演进</h3>
        <p style={styles.metaText}>批准预注册章程后，隔离工作树实验指标对比图表与代码差异将在此实时呈现。</p>
      </div>
    )
  }

  const exp = experiment as ExperimentArtifactData
  const seriesList = deriveChartSeries(exp)
  const modified = exp.modified_files ?? []
  const created = exp.created_files ?? []
  const diffText =
    exp.diff
    ?? exp.unified_diff
    ?? (exp.diff_files && exp.diff_files.length > 0
      ? exp.diff_files.map((f) => f.diff).join('\n')
      : null)
  const revealTarget = exp.worktree_path ?? exp.repo_path ?? null

  const headlineCallouts: Array<{ label: string; value: string }> = []
  const seenLabels = new Set<string>()
  for (const s of seriesList) {
    for (const c of s.callouts ?? []) {
      if (!seenLabels.has(c.label)) {
        seenLabels.add(c.label)
        headlineCallouts.push({ label: c.label, value: String(c.value) })
      }
    }
  }

  return (
    <div style={styles.stack}>
      {/* Frozen Evaluator & Worktree Header */}
      <div style={styles.bannerCard}>
        <div style={styles.bannerLeft}>
          <span style={styles.okPill}>
            <span style={{ ...styles.dot, background: 'var(--ok)' }} />
            冻结评估器已锁定
          </span>
          {exp.evaluator_name && <span style={styles.metaText}>{exp.evaluator_name}</span>}
          {(exp.evaluator_sha256 || exp.tree_sha256) && (
            <details style={styles.inlineDetails}>
              <summary style={styles.inlineSummary}>校验摘要</summary>
              <div style={styles.inlineHashBox}>
                {exp.evaluator_sha256 && <code style={styles.monoMuted}>评估器：{exp.evaluator_sha256.slice(0, 16)}…</code>}
                {exp.tree_sha256 && <code style={styles.monoMuted}>工作树：{exp.tree_sha256.slice(0, 16)}…</code>}
              </div>
            </details>
          )}
        </div>
        {revealTarget && onRevealPath && (
          <button
            type="button"
            style={styles.btn}
            onClick={() => onRevealPath(revealTarget)}
          >
            在资源管理器中显示工作树
          </button>
        )}
      </div>

      {/* Headline KPI Strip */}
      {headlineCallouts.length > 0 && (
        <div style={styles.kpiStrip} data-testid="experiment-kpi-strip">
          {headlineCallouts.map((c, idx) => (
            <div key={idx} style={styles.kpiTile}>
              <span style={styles.kpiLabel}>{c.label}</span>
              <strong style={styles.kpiValue}>{c.value}</strong>
            </div>
          ))}
        </div>
      )}

      {/* Separated Log/Linear Comparison SVG Charts */}
      {seriesList.length > 0 ? (
        seriesList.map((series) => <SeriesBarChart key={series.id} series={series} />)
      ) : (
        <div style={styles.card}>
          <h3 style={styles.cardTitle}>实验指标对比</h3>
          <p style={styles.metaText}>当前实验回执中暂无可绘制的对比指标序列。</p>
        </div>
      )}

      {/* Multi-File Unified Diff Viewer */}
      {diffText && (
        <UnifiedDiffViewer
          diff={diffText}
          modifiedFiles={modified}
          createdFiles={created}
        />
      )}
    </div>
  )
}

const styles: Record<string, React.CSSProperties> = {
  stack: { display: 'flex', flexDirection: 'column', gap: 14 },
  bannerCard: {
    border: '1px solid var(--border)',
    borderRadius: 10,
    background: 'var(--panel)',
    padding: '10px 13px',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 10,
    flexWrap: 'wrap',
  },
  bannerLeft: { display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' },
  inlineDetails: { display: 'inline-block' },
  inlineSummary: { fontSize: 11, color: 'var(--faint)', cursor: 'pointer', userSelect: 'none' },
  inlineHashBox: { display: 'flex', flexDirection: 'column', gap: 2, marginTop: 4 },
  kpiStrip: {
    display: 'grid',
    gridTemplateColumns: 'repeat(auto-fit, minmax(145px, 1fr))',
    gap: 10,
  },
  kpiTile: {
    border: '1px solid var(--border)',
    borderRadius: 10,
    background: 'var(--card)',
    padding: '11px 13px',
    display: 'flex',
    flexDirection: 'column',
    gap: 4,
  },
  kpiLabel: { fontSize: 11, color: 'var(--muted)' },
  kpiValue: {
    fontSize: 19,
    fontWeight: 650,
    color: '#34d399',
    fontFamily: 'var(--mono)',
    fontVariantNumeric: 'tabular-nums',
    letterSpacing: '-0.02em',
  },
  card: {
    border: '1px solid var(--border)',
    borderRadius: 10,
    background: 'var(--panel)',
    padding: 14,
    display: 'flex',
    flexDirection: 'column',
    gap: 10,
  },
  cardHead: {
    display: 'flex',
    alignItems: 'flex-start',
    justifyContent: 'space-between',
    gap: 10,
    flexWrap: 'wrap',
  },
  cardTitle: { fontSize: 13.5, fontWeight: 600, color: 'var(--fg)', margin: 0 },
  metaText: { fontSize: 11.5, color: 'var(--muted)', margin: 0 },
  svgWrap: {
    width: '100%',
    overflowX: 'auto',
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--bg)',
    padding: '10px 8px 6px',
  },
  svg: { width: '100%', minWidth: 460, height: 'auto', display: 'block' },
  legendRow: { display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' },
  legendItem: { display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 11, color: 'var(--muted)' },
  legendSwatch: { width: 8, height: 8, borderRadius: 2, display: 'inline-block', flex: 'none' },
  negCtrlNote: {
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    flexWrap: 'wrap',
    paddingTop: 6,
    borderTop: '1px solid var(--border)',
  },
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
  },
  neutralPill: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 5,
    fontSize: 10.5,
    color: 'var(--muted)',
    border: '1px solid var(--border)',
    borderRadius: 999,
    padding: '1px 7px',
    background: 'var(--card)',
  },
  monoMuted: {
    fontFamily: 'var(--mono)',
    fontSize: 11,
    color: 'var(--muted)',
    fontVariantNumeric: 'tabular-nums',
  },
  btn: {
    border: '1px solid var(--border)',
    background: 'var(--card)',
    color: 'var(--fg)',
    borderRadius: 7,
    padding: '4px 10px',
    fontSize: 11.5,
    cursor: 'pointer',
  },
  diffStack: { display: 'flex', flexDirection: 'column', gap: 10 },
  diffFile: {
    border: '1px solid var(--border)',
    borderRadius: 8,
    overflow: 'hidden',
    background: 'var(--bg)',
  },
  diffFileHeader: {
    width: '100%',
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    border: 0,
    borderBottom: '1px solid var(--border)',
    background: 'var(--card)',
    color: 'var(--fg)',
    padding: '8px 11px',
    textAlign: 'left',
    cursor: 'pointer',
  },
  diffChevron: { fontSize: 11, color: 'var(--faint)', width: 12, textAlign: 'center' },
  diffFilename: {
    fontFamily: 'var(--mono)',
    fontSize: 12,
    color: 'var(--fg)',
    flex: 1,
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
  },
  diffStatGroup: {
    display: 'inline-flex',
    gap: 8,
    fontFamily: 'var(--mono)',
    fontSize: 11,
    fontVariantNumeric: 'tabular-nums',
  },
  diffAddStat: { color: '#34d399', fontWeight: 600 },
  diffDelStat: { color: '#fb7185', fontWeight: 600 },
  diffBody: {
    maxHeight: 340,
    overflow: 'auto',
    fontFamily: 'var(--mono)',
    fontSize: 11,
    lineHeight: 1.6,
  },
  diffRowCtx: {
    display: 'grid',
    gridTemplateColumns: '42px 42px minmax(0, 1fr)',
    columnGap: 6,
    padding: '0 10px 0 4px',
    color: 'var(--muted)',
  },
  diffRowMeta: {
    display: 'grid',
    gridTemplateColumns: '42px 42px minmax(0, 1fr)',
    columnGap: 6,
    padding: '1px 10px 1px 4px',
    color: 'var(--faint)',
    background: 'var(--panel)',
  },
  diffRowHunk: {
    display: 'grid',
    gridTemplateColumns: '42px 42px minmax(0, 1fr)',
    columnGap: 6,
    padding: '2px 10px 2px 4px',
    color: 'var(--accent)',
    background: 'var(--panel)',
  },
  diffRowAdd: {
    display: 'grid',
    gridTemplateColumns: '42px 42px minmax(0, 1fr)',
    columnGap: 6,
    padding: '0 10px 0 4px',
    color: '#34d399',
    background: 'rgba(52, 211, 153, 0.10)',
  },
  diffRowDel: {
    display: 'grid',
    gridTemplateColumns: '42px 42px minmax(0, 1fr)',
    columnGap: 6,
    padding: '0 10px 0 4px',
    color: '#fb7185',
    background: 'rgba(251, 113, 133, 0.10)',
  },
  lineNumOld: {
    color: 'var(--faint)',
    textAlign: 'right',
    paddingRight: 6,
    borderRight: '1px solid var(--border)',
    userSelect: 'none',
    fontVariantNumeric: 'tabular-nums',
  },
  lineNumNew: {
    color: 'var(--faint)',
    textAlign: 'right',
    paddingRight: 8,
    borderRight: '1px solid var(--border)',
    userSelect: 'none',
    fontVariantNumeric: 'tabular-nums',
  },
  diffCode: { whiteSpace: 'pre-wrap', wordBreak: 'break-word', paddingLeft: 4 },
}
