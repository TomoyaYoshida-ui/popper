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

function formatNumber(val: number): string {
  if (!Number.isFinite(val)) return '—'
  const abs = Math.abs(val)
  if (abs === 0) return '0'
  if (abs < 1e-3 || abs >= 1e5) return val.toExponential(2)
  if (abs >= 100) return val.toFixed(1)
  if (abs >= 1) return val.toFixed(2)
  return val.toFixed(4)
}

function roleColor(role: string): string {
  if (role === 'candidate') return 'var(--ok)'
  if (role === 'control') return 'var(--accent)'
  return 'var(--muted)'
}

function roleLabel(role: string): string {
  if (role === 'candidate') return '候选改进'
  if (role === 'control') return '等阶对照'
  if (role === 'baseline') return '原始基线'
  return role
}

type DiffFileBlock = {
  filename: string
  added: number
  removed: number
  lines: Array<{ kind: 'meta' | 'hunk' | 'add' | 'del' | 'ctx'; text: string; oldNum?: number; newNum?: number }>
}

function parseUnifiedDiff(diff: string): DiffFileBlock[] {
  const rawLines = diff.split(/\r?\n/)
  const files: DiffFileBlock[] = []
  let current: DiffFileBlock | null = null
  let oldLine = 0
  let newLine = 0

  const ensureCurrent = (name = 'patch.diff') => {
    if (!current) {
      current = { filename: name, added: 0, removed: 0, lines: [] }
      files.push(current)
    }
    return current
  }

  for (const line of rawLines) {
    if (line.startsWith('diff --git ')) {
      const m = line.match(/b\/(.+)$/)
      current = { filename: m?.[1] ?? line.slice(11).trim(), added: 0, removed: 0, lines: [] }
      files.push(current)
      current.lines.push({ kind: 'meta', text: line })
      continue
    }
    if (line.startsWith('+++ ')) {
      const pathPart = line.slice(4).trim().replace(/^b\//, '')
      if (!current) {
        current = { filename: pathPart || 'patch.diff', added: 0, removed: 0, lines: [] }
        files.push(current)
      } else if (pathPart && pathPart !== '/dev/null' && current.filename === 'patch.diff') {
        current.filename = pathPart
      }
      current.lines.push({ kind: 'meta', text: line })
      continue
    }
    if (line.startsWith('--- ') || line.startsWith('index ') || line.startsWith('new file mode')) {
      ensureCurrent().lines.push({ kind: 'meta', text: line })
      continue
    }
    if (line.startsWith('@@')) {
      const m = line.match(/@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/)
      oldLine = m ? Number(m[1]) : 1
      newLine = m ? Number(m[2]) : 1
      ensureCurrent().lines.push({ kind: 'hunk', text: line })
      continue
    }
    if (line.startsWith('+')) {
      const blk = ensureCurrent()
      blk.added += 1
      blk.lines.push({ kind: 'add', text: line, newNum: newLine })
      newLine += 1
      continue
    }
    if (line.startsWith('-')) {
      const blk = ensureCurrent()
      blk.removed += 1
      blk.lines.push({ kind: 'del', text: line, oldNum: oldLine })
      oldLine += 1
      continue
    }
    if (line.length > 0) {
      const blk = ensureCurrent()
      blk.lines.push({ kind: 'ctx', text: line, oldNum: oldLine, newNum: newLine })
      oldLine += 1
      newLine += 1
    }
  }
  return files
}

function SeriesBarChart({ series }: { series: ExperimentChartSeries }) {
  const isLog = series.scale === 'log'
  const allValues = series.groups
    .flatMap((g) => g.bars.map((b) => b.value))
    .filter((v) => Number.isFinite(v) && (isLog ? v > 0 : v >= 0))

  const minLogExp = isLog && allValues.length > 0
    ? Math.floor(Math.log10(Math.min(...allValues))) - 1
    : -12
  const maxLogExp = isLog && allValues.length > 0
    ? Math.ceil(Math.log10(Math.max(...allValues)))
    : 0
  const logSpan = Math.max(1, maxLogExp - minLogExp)
  const maxLinear = !isLog && allValues.length > 0 ? Math.max(...allValues, 1e-9) : 1

  const ratioFor = (val: number): number => {
    if (!Number.isFinite(val)) return 0
    if (isLog) {
      if (val <= 0) return 0.04
      const exp = Math.log10(val)
      return Math.max(0.06, Math.min(1, (exp - minLogExp) / logSpan))
    }
    return Math.max(0.03, Math.min(1, val / maxLinear))
  }

  const rowHeight = 28
  const groupGap = 16
  const labelWidth = 148
  const chartWidth = 260
  const valueWidth = 86
  const totalWidth = labelWidth + chartWidth + valueWidth + 24

  let yCursor = 24
  const layoutGroups = series.groups.map((group) => {
    const groupTop = yCursor
    yCursor += 20
    const bars = group.bars.map((bar) => {
      const barY = yCursor
      yCursor += rowHeight
      return { bar, y: barY, width: Math.max(4, ratioFor(bar.value) * chartWidth) }
    })
    yCursor += groupGap
    return { label: group.label, top: groupTop, bars }
  })
  const totalHeight = Math.max(120, yCursor + 8)

  const gridTicks = [0, 0.25, 0.5, 0.75, 1]

  return (
    <div style={styles.card}>
      <div style={styles.cardHead}>
        <div>
          <h3 style={styles.cardTitle}>{series.title}</h3>
          <span style={styles.metaText}>
            单位：{series.unit} · {isLog ? '对数尺度 (log10)' : '线性尺度'}
            {series.lower_is_better ? ' · 越低越优' : ''}
          </span>
        </div>
        {series.callouts && series.callouts.length > 0 && (
          <div style={styles.calloutRow}>
            {series.callouts.map((c, idx) => (
              <span key={idx} style={styles.calloutPill}>
                <span style={styles.calloutLabel}>{c.label}</span>
                <strong style={styles.calloutVal}>{String(c.value)}</strong>
              </span>
            ))}
          </div>
        )}
      </div>

      <div style={styles.svgWrap}>
        <svg
          role="img"
          aria-label={series.title}
          viewBox={`0 0 ${totalWidth} ${totalHeight}`}
          style={styles.svg}
        >
          {/* Hairline vertical gridlines */}
          {gridTicks.map((t) => {
            const x = labelWidth + t * chartWidth
            return (
              <line
                key={t}
                x1={x}
                y1={16}
                x2={x}
                y2={totalHeight - 10}
                stroke="var(--border)"
                strokeWidth="1"
                strokeDasharray={t === 0 ? undefined : '2 3'}
              />
            )
          })}

          {layoutGroups.map((grp, gIdx) => (
            <g key={gIdx}>
              <text
                x={8}
                y={grp.top + 12}
                fill="var(--faint)"
                fontSize="10.5"
                fontWeight="600"
              >
                {grp.label}
              </text>
              {grp.bars.map(({ bar, y, width }, bIdx) => {
                const fill = roleColor(bar.role)
                return (
                  <g key={bIdx}>
                    <text
                      x={labelWidth - 10}
                      y={y + 15}
                      textAnchor="end"
                      fill="var(--fg)"
                      fontSize="11.5"
                    >
                      {bar.label.length > 20 ? `${bar.label.slice(0, 19)}…` : bar.label}
                    </text>
                    <rect
                      x={labelWidth}
                      y={y + 3}
                      width={width}
                      height={16}
                      rx={3}
                      fill={fill}
                      fillOpacity={bar.role === 'baseline' ? 0.45 : 0.85}
                    >
                      <title>{`${bar.label}: ${formatNumber(bar.value)} ${series.unit}`}</title>
                    </rect>
                    <text
                      x={labelWidth + chartWidth + 10}
                      y={y + 15}
                      fill="var(--fg)"
                      fontSize="11"
                      fontFamily="var(--mono)"
                    >
                      {formatNumber(bar.value)}
                    </text>
                  </g>
                )
              })}
            </g>
          ))}
        </svg>
      </div>

      <div style={styles.legendRow}>
        {(['candidate', 'control', 'baseline'] as const).map((r) => (
          <span key={r} style={styles.legendItem}>
            <span style={{ ...styles.dot, background: roleColor(r) }} />
            {roleLabel(r)}
          </span>
        ))}
      </div>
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
            {createdFiles.length > 0 ? `新增 ${createdFiles.length} 个文件 · ` : ''}
            {modifiedFiles.length > 0 ? `修改 ${modifiedFiles.length} 个文件` : `${fileBlocks.length} 个变更文件`}
          </span>
        </div>
      </div>

      <div style={styles.diffStack}>
        {fileBlocks.map((file, idx) => {
          const isCollapsed = Boolean(collapsed[file.filename])
          return (
            <div key={`${file.filename}-${idx}`} style={styles.diffFile}>
              <button
                type="button"
                aria-expanded={!isCollapsed}
                style={styles.diffFileHeader}
                onClick={() => setCollapsed((prev) => ({ ...prev, [file.filename]: !prev[file.filename] }))}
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
                        <span style={styles.lineNum}>{line.oldNum ?? ''}</span>
                        <span style={styles.lineNum}>{line.newNum ?? ''}</span>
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
    return exp.chart_series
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
        ? [{ label: '改进倍数', value: `${exp.improvement_ratio.toFixed(2)}x` }]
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
          {exp.evaluator_sha256 && (
            <code style={styles.monoMuted} title={exp.evaluator_sha256}>
              评估器摘要 {exp.evaluator_sha256.slice(0, 12)}…
            </code>
          )}
          {exp.tree_sha256 && (
            <code style={styles.monoMuted} title={exp.tree_sha256}>
              工作树 {exp.tree_sha256.slice(0, 10)}…
            </code>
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

      {/* Live Comparison SVG Charts */}
      {seriesList.length > 0 ? (
        seriesList.map((series) => <SeriesBarChart key={series.id} series={series} />)
      ) : (
        <div style={styles.card}>
          <h3 style={styles.cardTitle}>实验指标对比</h3>
          <p style={styles.metaText}>当前实验回执中暂无可绘制的对比指标序列。</p>
        </div>
      )}

      {/* Unified Diff Viewer */}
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
    padding: '10px 12px',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 10,
    flexWrap: 'wrap',
  },
  bannerLeft: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' },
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
  calloutRow: { display: 'flex', flexWrap: 'wrap', gap: 6 },
  calloutPill: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 6,
    border: '1px solid var(--border)',
    background: 'var(--card)',
    borderRadius: 999,
    padding: '3px 9px',
    fontSize: 11,
  },
  calloutLabel: { color: 'var(--muted)' },
  calloutVal: {
    color: 'var(--ok)',
    fontFamily: 'var(--mono)',
    fontWeight: 600,
    fontVariantNumeric: 'tabular-nums',
  },
  svgWrap: {
    width: '100%',
    overflowX: 'auto',
    border: '1px solid var(--border)',
    borderRadius: 8,
    background: 'var(--bg)',
    padding: 8,
  },
  svg: { width: '100%', minWidth: 460, height: 'auto', display: 'block' },
  legendRow: { display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap' },
  legendItem: { display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 11, color: 'var(--muted)' },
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
  diffStack: { display: 'flex', flexDirection: 'column', gap: 8 },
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
    padding: '7px 10px',
    textAlign: 'left',
    cursor: 'pointer',
  },
  diffChevron: { fontSize: 11, color: 'var(--faint)' },
  diffFilename: {
    fontFamily: 'var(--mono)',
    fontSize: 11.5,
    color: 'var(--fg)',
    flex: 1,
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
  },
  diffStatGroup: {
    display: 'inline-flex',
    gap: 6,
    fontFamily: 'var(--mono)',
    fontSize: 11,
    fontVariantNumeric: 'tabular-nums',
  },
  diffAddStat: { color: 'var(--ok)' },
  diffDelStat: { color: 'var(--bad, var(--red))' },
  diffBody: {
    maxHeight: 340,
    overflow: 'auto',
    fontFamily: 'var(--mono)',
    fontSize: 11,
    lineHeight: 1.55,
  },
  diffRowCtx: { display: 'grid', gridTemplateColumns: '34px 34px minmax(0, 1fr)', padding: '0 8px', color: 'var(--muted)' },
  diffRowMeta: { display: 'grid', gridTemplateColumns: '34px 34px minmax(0, 1fr)', padding: '1px 8px', color: 'var(--faint)', background: 'var(--panel)' },
  diffRowHunk: { display: 'grid', gridTemplateColumns: '34px 34px minmax(0, 1fr)', padding: '2px 8px', color: 'var(--accent)', background: 'var(--panel)' },
  diffRowAdd: {
    display: 'grid',
    gridTemplateColumns: '34px 34px minmax(0, 1fr)',
    padding: '0 8px',
    color: 'var(--ok)',
    background: 'color-mix(in srgb, var(--ok) 10%, transparent)',
  },
  diffRowDel: {
    display: 'grid',
    gridTemplateColumns: '34px 34px minmax(0, 1fr)',
    padding: '0 8px',
    color: 'var(--bad, var(--red))',
    background: 'color-mix(in srgb, var(--bad, var(--red)) 10%, transparent)',
  },
  lineNum: {
    color: 'var(--faint)',
    textAlign: 'right',
    paddingRight: 8,
    userSelect: 'none',
    fontVariantNumeric: 'tabular-nums',
  },
  diffCode: { whiteSpace: 'pre-wrap', wordBreak: 'break-all' },
}
