import { useEffect, useMemo, useState } from 'react'
import type { DrilldownTarget, EvolutionEdge, FailureModeEntry, ResearchRunState } from '../api'

const RELATION_LABELS: Record<string, string> = {
  revised_to: '假设修订 →',
  evolved_to: '假设演化 →',
  mutated_to: '代码变异 →',
  diagnosed_as: '误差归因 →',
  triggered_evolution: '触发演化 →',
  informed_revision: '指导修订 →',
  followup_lineage: '后继谱系 →',
  evaluated_as: '评估产出 →',
  designed_as: '冻结设计 →',
  implemented_by: '实现为 →',
  executed_as: '执行为 →',
  concluded_as: '形成结论 →',
  parent_of: '派生修订 →',
  scheduled_as: '调度为 →',
  informed: '支撑决策 →',
  supports_scope: '支撑范围 →',
  tested_in_scope: '范围内检验 →',
}

const FAILURE_KIND_LABELS: Record<string, string> = {
  execution_failure: '执行失败',
  no_improvement: '未超越基线',
  boundary_violation: '边界越界',
  non_finite: '数值发散 / NaN',
  gate_rejected: '门禁拒绝',
}

export type StudyEvolutionDagProps = {
  run: ResearchRunState
  onDrilldown?: (target: DrilldownTarget) => void
}

function drilldownForNode(kind: string, id: string): DrilldownTarget | null {
  if (kind === 'code_revision' || kind === 'revision' || id.startsWith('REV-')) {
    return { kind: 'revision', id }
  }
  if (kind === 'diagnostic' || id.startsWith('DIAG-')) {
    return { kind: 'diagnostic', id }
  }
  if (kind === 'observation' || id.startsWith('OBS-')) {
    return { kind: 'observation', id }
  }
  if (kind === 'claim' || id.startsWith('clm_')) {
    return { kind: 'claim', id }
  }
  if (kind === 'failure_mode' || id.startsWith('PAT-')) {
    return { kind: 'failure_mode', id }
  }
  return null
}

export function StudyEvolutionDag({ run, onDrilldown }: StudyEvolutionDagProps) {
  const [selectedFailure, setSelectedFailure] = useState<FailureModeEntry | null>(null)
  const [kindFilter, setKindFilter] = useState<string>('all')

  useEffect(() => {
    setSelectedFailure(null)
    setKindFilter('all')
  }, [run.run_dir, run.manifest?.study_id])

  const evolution = run.evolution_graph
  const experimentGraph = run.experiment_graph

  const hypotheses = run.hypotheses ?? []
  const revisions = evolution?.revisions ?? run.revisions ?? []
  const edges: EvolutionEdge[] = evolution?.edges ?? []
  const failureModes: FailureModeEntry[] = evolution?.failure_modes ?? []
  const diagnostics = run.diagnostics ?? evolution?.diagnostics ?? []
  const codeRevisions = useMemo(
    () => (experimentGraph?.nodes ?? []).filter((n) => n.kind === 'code_revision'),
    [experimentGraph],
  )
  const claims = run.claims ?? []
  const observations = run.observations ?? []

  const hasAnyData = Boolean(
    evolution
      || experimentGraph
      || hypotheses.length
      || revisions.length
      || failureModes.length
      || diagnostics.length,
  )

  const filteredEdges = useMemo(() => {
    if (kindFilter === 'all') return edges
    return edges.filter((e) => e.relation === kindFilter)
  }, [edges, kindFilter])

  const distinctRelations = useMemo(
    () => Array.from(new Set(edges.map((e) => e.relation))),
    [edges],
  )

  const triggerDrilldown = (kind: string, id: string) => {
    const target = drilldownForNode(kind, id)
    if (target) onDrilldown?.(target)
  }

  return (
    <section className="section box evolution-dag" aria-label="假设演化图谱与失败谱系">
      <div className="panel-heading" style={{ marginBottom: 10 }}>
        <div>
          <span className="step-kicker">EVOLUTION LINEAGE & DEAD ENDS</span>
          <h2 style={{ fontSize: 16, marginTop: 2 }}>演化图谱与失败谱系</h2>
        </div>
        {evolution && (
          <div className="dag-counts muted" style={{ fontSize: 12 }}>
            <span>假设修订 {evolution.counts.revisions}</span>
            {' · '}
            <span>谱系边 {evolution.counts.edges}</span>
            {' · '}
            <span>诊断 {evolution.counts.diagnostics}</span>
            {' · '}
            <span>死胡同 {evolution.counts.failure_modes}</span>
          </div>
        )}
      </div>

      {!hasAnyData && (
        <div className="muted" style={{ fontSize: 12 }}>
          当前 Study 尚无演化图谱记录。运行多轮假设演化、代码修订或误差归因诊断后将自动呈现谱系图。
        </div>
      )}

      {hasAnyData && (
        <div className="dag-layout">
          {evolution?.followup_lineage && (
            <div className="notice" style={{ margin: '8px 0' }}>
              <strong>后继研究谱系</strong> · 父 Study{' '}
              <code>{String(evolution.followup_lineage.parent_study_id ?? '—')}</code>
            </div>
          )}

          {/* 1. Hypothesis Evolution & Versions */}
          <div className="dag-lane">
            <div className="dag-lane-title">假设与版本演化（{hypotheses.length} 假设 · {revisions.length} 版本）</div>
            {hypotheses.length === 0 && revisions.length === 0 ? (
              <div className="muted" style={{ fontSize: 12 }}>暂无假设演化节点。</div>
            ) : (
              <div className="dag-nodes">
                {hypotheses.map((h) => {
                  const hFailures = failureModes.filter((f) => f.hypothesis_id === h.entity_id)
                  const hVersions = revisions.filter((r) => r.hypothesis_id === h.entity_id)
                  return (
                    <div key={h.entity_id} className="dag-node dag-node-hypothesis">
                      <div className="dag-node-head">
                        <span className="code">{h.entity_id}</span>
                        <span className="dag-pill">v{h.version}</span>
                        <span className="dag-pill">{h.status}</span>
                      </div>
                      <div className="dag-node-desc">{h.mechanism}</div>
                      {hVersions.length > 0 && (
                        <div className="dag-sublist">
                          {hVersions.map((rev) => (
                            <span key={`${rev.hypothesis_id}-v${rev.version}`} className="dag-subchip">
                              v{rev.version}
                              {rev.parent_version != null ? ` ← v${rev.parent_version}` : ''} ({rev.origin})
                            </span>
                          ))}
                        </div>
                      )}
                      {hFailures.length > 0 && (
                        <div className="dag-sublist">
                          {hFailures.map((fm) => (
                            <button
                              key={fm.pattern_id}
                              type="button"
                              className="dag-failure-chip"
                              onClick={() => {
                                setSelectedFailure(fm)
                                onDrilldown?.({ kind: 'failure_mode', id: fm.pattern_id })
                              }}
                            >
                              死胡同 · {fm.pattern_id} ({FAILURE_KIND_LABELS[fm.failure_kind] ?? fm.failure_kind})
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            )}
          </div>

          {/* 2. Code Revisions, Diagnostics, Observations & Claims */}
          <div className="dag-lane">
            <div className="dag-lane-title">代码修订、诊断与证据节点（点击下钻）</div>
            <div className="dag-chip-groups">
              {codeRevisions.map((node) => (
                <button
                  key={node.id}
                  type="button"
                  className="ev-chip dag-chip-rev"
                  onClick={() => triggerDrilldown('code_revision', node.id)}
                >
                  <span>REV</span>
                  <code>{node.id}</code>
                  {node.source_control?.source_files_clean === false && (
                    <span className="dag-dirty-flag">未提交改动</span>
                  )}
                </button>
              ))}
              {diagnostics.map((d) => (
                <button
                  key={d.diag_id}
                  type="button"
                  className="ev-chip dag-chip-diag"
                  onClick={() => triggerDrilldown('diagnostic', d.diag_id)}
                >
                  <span>DIAG</span>
                  <code>{d.diag_id}</code>
                  <span>({d.source_split})</span>
                </button>
              ))}
              {observations.map((o) => (
                <button
                  key={o.entity_id}
                  type="button"
                  className="ev-chip dag-chip-obs"
                  onClick={() => triggerDrilldown('observation', o.entity_id)}
                >
                  <span>OBS</span>
                  <code>{o.entity_id}</code>
                  <span>{o.scope}</span>
                </button>
              ))}
              {claims.map((c) => (
                <button
                  key={c.entity_id}
                  type="button"
                  className="ev-chip dag-chip-claim"
                  onClick={() => triggerDrilldown('claim', c.entity_id)}
                >
                  <span>CLAIM</span>
                  <code>{c.entity_id}</code>
                </button>
              ))}
            </div>
          </div>

          {/* 3. Dead-End Failure Modes */}
          <div className="dag-lane">
            <div className="dag-lane-title">失败模式 / 死胡同台账（{failureModes.length}）</div>
            {failureModes.length === 0 ? (
              <div className="muted" style={{ fontSize: 12 }}>尚无登记的失败模式（死胡同）。</div>
            ) : (
              <div className="dag-failure-list">
                {failureModes.map((fm) => (
                  <div key={fm.pattern_id} className="dag-failure-mode">
                    <div className="dag-node-head">
                      <button
                        type="button"
                        className="resource-inline"
                        style={{ marginLeft: 0 }}
                        onClick={() => {
                          setSelectedFailure(fm)
                          onDrilldown?.({ kind: 'failure_mode', id: fm.pattern_id })
                        }}
                      >
                        {fm.pattern_id}
                      </button>
                      <span className="dag-pill dag-pill-fail">
                        {FAILURE_KIND_LABELS[fm.failure_kind] ?? fm.failure_kind}
                      </span>
                      <span className="dag-pill">{fm.source_split}</span>
                      <span className="muted" style={{ fontSize: 11 }}>
                        {fm.hypothesis_id} v{fm.hypothesis_version}
                        {fm.design_id ? ` · ${fm.design_id}` : ''}
                        {fm.revision_id ? ` · ${fm.revision_id}` : ''}
                      </span>
                    </div>
                    <div style={{ fontSize: 12.5, marginTop: 4 }}>
                      {fm.pattern?.reason ?? fm.pattern?.detail ?? '未记录具体失败原因'}
                    </div>
                    <div className="muted" style={{ fontSize: 11, marginTop: 4 }}>
                      签名 <code>{fm.signature_hash}</code>
                      {fm.diagnostic_refs.length > 0 && (
                        <>
                          {' · 诊断 '}
                          {fm.diagnostic_refs.map((diagId) => (
                            <button
                              key={diagId}
                              type="button"
                              className="resource-inline"
                              onClick={() => triggerDrilldown('diagnostic', diagId)}
                            >
                              {diagId}
                            </button>
                          ))}
                        </>
                      )}
                      {fm.revision_id && (
                        <button
                          type="button"
                          className="resource-inline"
                          onClick={() => triggerDrilldown('code_revision', fm.revision_id!)}
                        >
                          查看 {fm.revision_id} diff ↗
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
            {selectedFailure && (
              <div className="notice" style={{ marginTop: 8 }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                  <strong>失败模式详情 · {selectedFailure.pattern_id}</strong>
                  <button type="button" className="mini" onClick={() => setSelectedFailure(null)}>关闭</button>
                </div>
                <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
                  类型：{selectedFailure.failure_kind} · 划分：{selectedFailure.source_split} · 签名：<code>{selectedFailure.signature_hash}</code>
                </div>
                <pre style={{ marginTop: 6, fontSize: 11 }}>
                  {JSON.stringify(selectedFailure.pattern, null, 2)}
                </pre>
              </div>
            )}
          </div>

          {/* 4. Lineage Edges */}
          {edges.length > 0 && (
            <div className="dag-lane">
              <div className="dag-lane-head">
                <div className="dag-lane-title">谱系演化边（{filteredEdges.length}/{edges.length}）</div>
                {distinctRelations.length > 1 && (
                  <select
                    aria-label="筛选演化关系"
                    value={kindFilter}
                    onChange={(event) => setKindFilter(event.target.value)}
                    style={{ fontSize: 11, padding: '2px 6px' }}
                  >
                    <option value="all">全部关系</option>
                    {distinctRelations.map((rel) => (
                      <option key={rel} value={rel}>{rel}</option>
                    ))}
                  </select>
                )}
              </div>
              <div className="dag-edge-list">
                {filteredEdges.map((edge) => {
                  const srcClickable = drilldownForNode(edge.source_kind, edge.source_id) !== null
                  const tgtClickable = drilldownForNode(edge.target_kind, edge.target_id) !== null
                  return (
                    <div key={edge.edge_id} className="dag-edge-row">
                      {srcClickable ? (
                        <button
                          type="button"
                          className="resource-inline"
                          style={{ marginLeft: 0 }}
                          onClick={() => triggerDrilldown(edge.source_kind, edge.source_id)}
                        >
                          {edge.source_id}
                        </button>
                      ) : (
                        <code>{edge.source_id}</code>
                      )}
                      <span className="dag-edge-rel" title={edge.relation}>
                        {RELATION_LABELS[edge.relation] ?? edge.relation}
                      </span>
                      {tgtClickable ? (
                        <button
                          type="button"
                          className="resource-inline"
                          style={{ marginLeft: 0 }}
                          onClick={() => triggerDrilldown(edge.target_kind, edge.target_id)}
                        >
                          {edge.target_id}
                        </button>
                      ) : (
                        <code>{edge.target_id}</code>
                      )}
                      <span className="muted" style={{ fontSize: 11 }}>
                        ({edge.source_kind} → {edge.target_kind})
                      </span>
                    </div>
                  )
                })}
              </div>
            </div>
          )}

          {/* 5. Experiment Provenance Graph Integrity Summary */}
          {experimentGraph && (
            <div className={`notice ${experimentGraph.integrity.ok ? '' : 'err'}`} style={{ marginTop: 8 }}>
              <strong>实验溯源图完整性：{experimentGraph.integrity.ok ? '完整' : '存在断链 / 篡改'}</strong>
              <span className="muted" style={{ marginLeft: 8, fontSize: 12 }}>
                {experimentGraph.nodes.length} 节点 · {experimentGraph.edges.length} 条绑定边
              </span>
              {!experimentGraph.integrity.ok && experimentGraph.integrity.issues.length > 0 && (
                <div style={{ marginTop: 4, fontSize: 12 }}>
                  {experimentGraph.integrity.issues.slice(0, 4).map((issue) => (
                    <div key={`${issue.code}:${issue.entity_id}:${issue.reference ?? ''}`}>
                      <code>{issue.code}</code> · {issue.entity_id}
                      {issue.reference ? ` → ${issue.reference}` : ''}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  )
}
