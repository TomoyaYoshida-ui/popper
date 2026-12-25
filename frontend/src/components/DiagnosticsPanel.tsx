import { useMemo, useState } from 'react'
import type { DiagnosticArtifact, DrilldownTarget, ResearchRunState } from '../api'

export type DiagnosticsPanelProps = {
  run: ResearchRunState
  selectedDiagId?: string | null
  onDrilldown?: (target: DrilldownTarget) => void
}

function fmtNum(val: number | null | undefined): string {
  if (val == null || !Number.isFinite(val)) return '—'
  if (val === 0) return '0'
  return Math.abs(val) >= 0.001 && Math.abs(val) < 10000
    ? Number(val.toFixed(4)).toString()
    : val.toPrecision(4)
}

export function DiagnosticsPanel({ run, selectedDiagId, onDrilldown }: DiagnosticsPanelProps) {
  const diagnostics: DiagnosticArtifact[] = useMemo(() => {
    const primary = run.diagnostics ?? []
    if (primary.length > 0) return primary
    return run.evolution_graph?.diagnostics ?? []
  }, [run.diagnostics, run.evolution_graph?.diagnostics])

  const [manualSelectedId, setManualSelectedId] = useState<string | null>(null)
  const activeId = selectedDiagId ?? manualSelectedId ?? diagnostics[0]?.diag_id ?? null
  const activeDiag = diagnostics.find((d) => d.diag_id === activeId) ?? diagnostics[0] ?? null

  return (
    <section className="section box diagnostics-panel" aria-label="误差归因与诊断面板">
      <div className="panel-heading" style={{ marginBottom: 8 }}>
        <div>
          <span className="step-kicker">RESIDUAL &amp; ERROR ATTRIBUTION (DIAG-*)</span>
          <h2 style={{ fontSize: 16, marginTop: 2 }}>开发集误差归因诊断</h2>
        </div>
        {diagnostics.length > 0 && (
          <span className="muted" style={{ fontSize: 12 }}>{diagnostics.length} 份 DIAG 制品</span>
        )}
      </div>

      <div className="notice diag-disclaimer" style={{ margin: '8px 0 12px', fontSize: 12 }}>
        <strong>非科学声明约束：</strong>
        DIAG-* 仅用于开发集（<code>dev</code> / <code>dev_diag</code>）残差分布与误差归因，
        <strong>不能替代 Observation (OBS-*) 支撑正向数值科学主张</strong>，也不接触确认集/保留集。
      </div>

      {diagnostics.length === 0 ? (
        <div className="muted" style={{ fontSize: 12 }}>
          当前 Study 尚无误差归因诊断（DIAG-*）制品。
        </div>
      ) : (
        <>
          <div className="diag-selector" style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 12 }}>
            {diagnostics.map((d) => {
              const selected = activeDiag?.diag_id === d.diag_id
              return (
                <button
                  key={d.diag_id}
                  type="button"
                  className={`ev-chip ${selected ? 'active' : ''}`}
                  aria-pressed={selected}
                  onClick={() => {
                    setManualSelectedId(d.diag_id)
                    onDrilldown?.({ kind: 'diagnostic', id: d.diag_id })
                  }}
                >
                  <code>{d.diag_id}</code>
                  <span>{d.source_split}</span>
                  <span>{d.hypothesis_id} v{d.hypothesis_version}</span>
                </button>
              )
            })}
          </div>

          {activeDiag && (
            <div className="diag-detail">
              <div className="diag-meta muted" style={{ fontSize: 12, marginBottom: 10 }}>
                <span>run <code>{activeDiag.run_id}</code></span>
                {' · '}
                <span>design <code>{activeDiag.design_id}</code></span>
                {' · '}
                <span>划分 <code>{activeDiag.source_split}</code></span>
                {activeDiag.n_rows != null && <> · 样本 {activeDiag.n_rows}</>}
                {activeDiag.metric && <> · 指标 {activeDiag.metric.name} ({activeDiag.metric.direction})</>}
                {activeDiag.trust && <> · 信任级别 <code>{activeDiag.trust}</code></>}
              </div>

              {activeDiag.execution_failure_mode && (
                <div className="notice err" style={{ marginBottom: 10 }}>
                  <strong>执行失败模式：</strong>
                  <code>{activeDiag.execution_failure_mode.error_type}</code>
                  {' · '}阶段 {activeDiag.execution_failure_mode.stage}
                  {activeDiag.execution_failure_mode.non_finite_count != null && (
                    <> · 非有限值 {activeDiag.execution_failure_mode.non_finite_count}</>
                  )}
                  <div style={{ marginTop: 4 }}>{activeDiag.execution_failure_mode.reason}</div>
                </div>
              )}

              {activeDiag.residual_quantiles && Object.keys(activeDiag.residual_quantiles).length > 0 && (
                <div className="diag-block">
                  <h3>残差分布分位数（{activeDiag.residual_quantiles.error_definition ?? 'error'}）</h3>
                  <div className="diag-quantiles-grid">
                    <div><span>min</span><strong>{fmtNum(activeDiag.residual_quantiles.min)}</strong></div>
                    <div><span>p10</span><strong>{fmtNum(activeDiag.residual_quantiles.p10)}</strong></div>
                    <div><span>p25</span><strong>{fmtNum(activeDiag.residual_quantiles.p25)}</strong></div>
                    <div><span>p50</span><strong>{fmtNum(activeDiag.residual_quantiles.p50)}</strong></div>
                    <div><span>p75</span><strong>{fmtNum(activeDiag.residual_quantiles.p75)}</strong></div>
                    <div><span>p90</span><strong>{fmtNum(activeDiag.residual_quantiles.p90)}</strong></div>
                    <div><span>p99</span><strong>{fmtNum(activeDiag.residual_quantiles.p99)}</strong></div>
                    <div><span>max</span><strong>{fmtNum(activeDiag.residual_quantiles.max)}</strong></div>
                    <div><span>mean</span><strong>{fmtNum(activeDiag.residual_quantiles.mean)}</strong></div>
                    <div><span>std</span><strong>{fmtNum(activeDiag.residual_quantiles.std)}</strong></div>
                  </div>
                </div>
              )}

              {activeDiag.slice_comparison && activeDiag.slice_comparison.length > 0 && (
                <div className="diag-block">
                  <h3>预注册切片对比（slice_comparison）</h3>
                  <div className="diag-table-wrap">
                    <table className="diag-table">
                      <thead>
                        <tr>
                          <th>切片</th>
                          <th>Scope</th>
                          <th>N</th>
                          <th>候选误差</th>
                          <th>基线误差</th>
                          <th>相对改善</th>
                        </tr>
                      </thead>
                      <tbody>
                        {activeDiag.slice_comparison.map((s) => (
                          <tr key={`${s.slice_id}:${s.scope}`}>
                            <td><code>{s.slice_id}</code></td>
                            <td><code>{s.scope}</code></td>
                            <td>{s.n}</td>
                            <td>{fmtNum(s.candidate_error)}</td>
                            <td>{fmtNum(s.baseline_error)}</td>
                            <td>{s.relative_improvement != null ? `${(s.relative_improvement * 100).toFixed(2)}%` : '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {activeDiag.worst_subgroups && activeDiag.worst_subgroups.length > 0 && (
                <div className="diag-block">
                  <h3>最差子群（worst_subgroups）</h3>
                  <div className="diag-table-wrap">
                    <table className="diag-table">
                      <thead>
                        <tr>
                          <th>子群</th>
                          <th>类型</th>
                          <th>N</th>
                          <th>候选误差</th>
                          <th>P90 误差</th>
                          <th>vs 基线 Δ</th>
                        </tr>
                      </thead>
                      <tbody>
                        {activeDiag.worst_subgroups.map((sg) => (
                          <tr key={`${sg.slice_id}:${sg.scope}`}>
                            <td><code>{sg.slice_id}</code></td>
                            <td>{sg.kind ?? sg.scope}</td>
                            <td>{sg.n}</td>
                            <td>{fmtNum(sg.candidate_error)}</td>
                            <td>{fmtNum(sg.p90_error)}</td>
                            <td>{fmtNum(sg.delta_vs_baseline)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {activeDiag.feature_error_signals && activeDiag.feature_error_signals.length > 0 && (
                <div className="diag-block">
                  <h3>特征误差信号（feature_error_signals）</h3>
                  <div className="diag-table-wrap">
                    <table className="diag-table">
                      <thead>
                        <tr>
                          <th>特征</th>
                          <th>|err| 相关</th>
                          <th>Top-10% 均值</th>
                          <th>总体均值</th>
                          <th>偏移 Z</th>
                        </tr>
                      </thead>
                      <tbody>
                        {activeDiag.feature_error_signals.map((sig) => (
                          <tr key={`${sig.feature_index}:${sig.feature_name}`}>
                            <td><code>{sig.feature_name}</code></td>
                            <td>{fmtNum(sig.abs_error_corr)}</td>
                            <td>{fmtNum(sig.top_decile_err_mean)}</td>
                            <td>{fmtNum(sig.overall_mean)}</td>
                            <td>{fmtNum(sig.slice_shift_z)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {!activeDiag.residual_quantiles && !activeDiag.slice_comparison?.length && !activeDiag.worst_subgroups?.length && !activeDiag.feature_error_signals?.length && activeDiag.summary && (
                <div className="diag-block">
                  <h3>诊断摘要</h3>
                  <pre style={{ fontSize: 11 }}>{JSON.stringify(activeDiag.summary, null, 2)}</pre>
                </div>
              )}
            </div>
          )}
        </>
      )}
    </section>
  )
}
