import { useEffect, useMemo, useState } from 'react'
import {
  compileLivePreview,
  createBoundDraft,
  fetchRevision,
  type CreatedBoundDraft,
  type DiagnosticArtifact,
  type LiveCompilePreviewResult,
  type LiveCompilerBinding,
  type ResearchRunState,
  type RevisionDetail,
} from '../api'
import type { DrilldownTarget } from '../types'
import { isLivenessBlocked, isRunIntegrityLocked, livenessBadgeInfo } from '../scientificClaim'

export type ClaimCompilerWorkbenchProps = {
  run: ResearchRunState
  trustedLocal: boolean
  activeDrilldown?: DrilldownTarget | null
  onSelectDrilldown?: (target: DrilldownTarget | null) => void
  onDraftCreated?: (draft: CreatedBoundDraft) => void
}

function fmtValue(val: number | null | undefined, unit?: string | null): string {
  if (val == null || !Number.isFinite(val)) return '—'
  const formatted = Number.isInteger(val) ? String(val) : Number(val.toPrecision(5)).toString()
  return unit ? `${formatted} ${unit}` : formatted
}

export function ClaimCompilerWorkbench({
  run,
  trustedLocal,
  activeDrilldown = null,
  onSelectDrilldown,
  onDraftCreated,
}: ClaimCompilerWorkbenchProps) {
  const studyId = run.manifest?.study_id ?? ''
  const liveCompiler = run.live_compiler
  const evidenceSources = run.evidence_sources
  const diagnostics = run.diagnostics ?? run.evolution_graph?.diagnostics ?? []
  const failureModes = run.evolution_graph?.failure_modes ?? []

  const [internalDrilldown, setInternalDrilldown] = useState<DrilldownTarget | null>(null)
  const currentDrilldown = activeDrilldown ?? internalDrilldown

  const [revisionDetail, setRevisionDetail] = useState<RevisionDetail | null>(null)
  const [revisionLoading, setRevisionLoading] = useState(false)
  const [revisionError, setRevisionError] = useState<string | null>(null)

  const [previewText, setPreviewText] = useState('')
  const [previewBusy, setPreviewBusy] = useState(false)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [previewResult, setPreviewResult] = useState<LiveCompilePreviewResult | null>(null)

  const [draftBusy, setDraftBusy] = useState(false)
  const [draftError, setDraftError] = useState<string | null>(null)
  const [draftCreated, setDraftCreated] = useState<CreatedBoundDraft | null>(null)

  const integrityLocked = isRunIntegrityLocked(run)
  const concludedBindings = liveCompiler?.concluded_bindings ?? []
  const liveBindings = liveCompiler?.live_bindings ?? []

  // Reset preview, drilldown & revision state when switching studies
  useEffect(() => {
    setInternalDrilldown(null)
    setPreviewResult(null)
    setPreviewError(null)
    setDraftCreated(null)
    setDraftError(null)
    setRevisionDetail(null)
    setRevisionError(null)
  }, [studyId, run.run_dir, run.study?.entity_id])

  // Load REV-* diff when a revision drilldown target is selected (never on mount!)
  useEffect(() => {
    if (!currentDrilldown || currentDrilldown.kind !== 'revision') return
    let alive = true
    setRevisionLoading(true)
    setRevisionError(null)
    setRevisionDetail(null)
    fetchRevision(currentDrilldown.id)
      .then((detail) => {
        if (alive) setRevisionDetail(detail)
      })
      .catch((err) => {
        if (alive) setRevisionError((err as Error).message)
      })
      .finally(() => {
        if (alive) setRevisionLoading(false)
      })
    return () => { alive = false }
  }, [currentDrilldown])

  const openDrilldown = (target: DrilldownTarget) => {
    setInternalDrilldown(target)
    onSelectDrilldown?.(target)
  }

  const closeDrilldown = () => {
    setInternalDrilldown(null)
    onSelectDrilldown?.(null)
  }

  const runLiveCompile = async () => {
    if (!studyId || !previewText.trim() || previewBusy) return
    setPreviewBusy(true)
    setPreviewError(null)
    try {
      const res = await compileLivePreview(studyId, { text: previewText })
      setPreviewResult(res)
    } catch (err) {
      setPreviewError((err as Error).message)
    } finally {
      setPreviewBusy(false)
    }
  }

  const persistBoundDraft = async () => {
    if (!trustedLocal || integrityLocked || !studyId || !concludedBindings.length) return
    const validClaims = concludedBindings
      .filter((b) => !isLivenessBlocked(b.liveness) && b.claim_id)
      .map((b) => b.claim_id!)
    if (!validClaims.length) return
    setDraftBusy(true)
    setDraftError(null)
    try {
      const created = await createBoundDraft(studyId, {
        schema_version: '1.0',
        title: '活声明编译器绑定草稿',
        sections: [
          {
            heading: '研究结果',
            blocks: validClaims.map((claim_id) => ({ kind: 'claim' as const, claim_id })),
          },
        ],
      })
      setDraftCreated(created)
      onDraftCreated?.(created)
    } catch (err) {
      setDraftError((err as Error).message)
    } finally {
      setDraftBusy(false)
    }
  }

  const activeObs = useMemo(() => {
    if (!currentDrilldown || currentDrilldown.kind !== 'observation') return null
    const fromSources = evidenceSources?.observations?.[currentDrilldown.id]
    if (fromSources) return fromSources
    const fromObs = (run.observations ?? []).find((o) => o.entity_id === currentDrilldown.id)
    if (!fromObs) return null
    return {
      observation_id: fromObs.entity_id,
      run_id: fromObs.run_id,
      hypothesis_id: fromObs.hypothesis_id,
      scope: fromObs.scope,
      value: fromObs.value,
      unit: fromObs.unit,
      uncertainty: fromObs.uncertainty,
      trust: fromObs.trust,
      receipt_integrity_ok: true,
      receipt_preview: null,
    }
  }, [currentDrilldown, evidenceSources, run.observations])

  const activeDiag: DiagnosticArtifact | null = useMemo(() => {
    if (!currentDrilldown || currentDrilldown.kind !== 'diagnostic') return null
    return diagnostics.find((d) => d.diag_id === currentDrilldown.id) ?? null
  }, [currentDrilldown, diagnostics])

  const activeLit = useMemo(() => {
    if (!currentDrilldown || currentDrilldown.kind !== 'literature') return null
    return evidenceSources?.literature?.find((item) => item.id === currentDrilldown.id) ?? null
  }, [currentDrilldown, evidenceSources])

  const activeScoop = useMemo(() => {
    if (!currentDrilldown || currentDrilldown.kind !== 'scoop') return null
    return evidenceSources?.scoop?.find((item) => item.id === currentDrilldown.id) ?? null
  }, [currentDrilldown, evidenceSources])

  const activeFulltext = useMemo(() => {
    if (!currentDrilldown || currentDrilldown.kind !== 'fulltext') return null
    return evidenceSources?.fulltext?.find((item) => item.id === currentDrilldown.id) ?? null
  }, [currentDrilldown, evidenceSources])

  const activeClaimBinding = useMemo(() => {
    if (!currentDrilldown || currentDrilldown.kind !== 'claim') return null
    return (
      concludedBindings.find((b) => b.claim_id === currentDrilldown.id)
      ?? (run.claims ?? []).find((c) => c.entity_id === currentDrilldown.id)
      ?? null
    )
  }, [currentDrilldown, concludedBindings, run.claims])

  const activeFailureMode = useMemo(() => {
    if (!currentDrilldown || currentDrilldown.kind !== 'failure_mode') return null
    return failureModes.find((f) => f.pattern_id === currentDrilldown.id) ?? null
  }, [currentDrilldown, failureModes])

  const renderBindingCard = (binding: LiveCompilerBinding, kind: 'concluded' | 'live', idx: number) => {
    const effectiveLiveness = integrityLocked ? 'integrity_locked' : binding.liveness
    const badge = livenessBadgeInfo(effectiveLiveness)
    const blocked = badge.isBlocked || integrityLocked
    const primaryId = binding.claim_id ?? binding.observation_id ?? binding.binding_id ?? `binding-${idx}`
    const obsRefs = binding.observation_refs ?? (binding.observation_id ? [binding.observation_id] : [])
    const revIds = Array.from(new Set([...(binding.revision_ids ?? []), ...(binding.revision_id ? [binding.revision_id] : [])]))
    const diagRefs = binding.diagnostic_refs ?? []
    const livenessDetail = binding.liveness_reasons?.length ? binding.liveness_reasons.join('；') : binding.liveness_reason
    const numericDisplay =
      binding.effect_value != null
        ? fmtValue(binding.effect_value, binding.effect_unit ?? binding.metric)
        : binding.oriented_delta != null
          ? fmtValue(binding.oriented_delta, binding.effect_unit ?? binding.metric)
          : binding.value != null
            ? fmtValue(binding.value, binding.unit)
            : '—'

    return (
      <article
        key={`${kind}:${primaryId}`}
        className={`compiler-binding-card tone-${badge.tone}`}
        data-liveness={effectiveLiveness}
      >
        <div className="compiler-binding-head">
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
            <span className={`liveness-badge tone-${badge.tone}`} data-liveness={effectiveLiveness}>
              {badge.label}
            </span>
            <code className="code">{primaryId}</code>
            {binding.hypothesis_id && (
              <span className="muted" style={{ fontSize: 12 }}>
                {binding.hypothesis_id}
                {binding.hypothesis_version != null ? ` v${binding.hypothesis_version}` : ''}
              </span>
            )}
          </div>
          {binding.confirmation_ready === false && (
            <span className="dag-pill">未确认（dev）</span>
          )}
        </div>

        {blocked ? (
          <div className="notice err compiler-refusal-banner" style={{ margin: '8px 0' }}>
            <strong>门禁拦截 / 声明已失效：</strong>
            该条目状态为 <code>{effectiveLiveness}</code>，严禁渲染或采信为有效科学结论。
            {livenessDetail && <span> 原因：{livenessDetail}</span>}
          </div>
        ) : effectiveLiveness === 'stale_superseded' ? (
          <div className="notice warn compiler-stale-banner" style={{ margin: '8px 0' }}>
            <strong>版本过时警告（stale）：</strong>
            上游代码修订、数据集或假设已变更，该声明基于旧版本，需重新核验或确认。
            {livenessDetail && <span> 详情：{livenessDetail}</span>}
          </div>
        ) : null}

        {binding.compiled_sentence && (
          <p className={blocked ? 'compiler-blocked-text' : 'compiler-sentence'}>
            {binding.compiled_sentence}
          </p>
        )}

        <div className="compiler-metrics-row">
          <span>绑定数值：</span>
          <button
            type="button"
            className={`compiler-num-chip ${blocked ? 'blocked' : ''}`}
            title="点击溯源绑定的 Observation 数值"
            onClick={() => {
              if (obsRefs[0]) openDrilldown({ kind: 'observation', id: obsRefs[0] })
              else if (binding.claim_id) openDrilldown({ kind: 'claim', id: binding.claim_id })
            }}
          >
            {binding.effect_type ? `${binding.effect_type}: ` : ''}
            {numericDisplay}
          </button>
          {binding.ci95 && (
            <span className="muted" style={{ fontSize: 12 }}>
              95% CI {JSON.stringify(binding.ci95)}
            </span>
          )}
          {binding.scope && (
            <span className="muted" style={{ fontSize: 12 }}>
              范围：{binding.scope}
            </span>
          )}
        </div>

        <div className="compiler-chips">
          {obsRefs.map((obsId) => (
            <button
              key={obsId}
              type="button"
              className="ev-chip"
              onClick={() => openDrilldown({ kind: 'observation', id: obsId })}
            >
              OBS <code>{obsId}</code>
            </button>
          ))}
          {revIds.map((revId) => (
            <button
              key={revId}
              type="button"
              className="ev-chip"
              onClick={() => openDrilldown({ kind: 'revision', id: revId })}
            >
              REV <code>{revId}</code> diff
            </button>
          ))}
          {diagRefs.map((diagId) => (
            <button
              key={diagId}
              type="button"
              className="ev-chip"
              onClick={() => openDrilldown({ kind: 'diagnostic', id: diagId })}
            >
              DIAG <code>{diagId}</code>
            </button>
          ))}
        </div>
      </article>
    )
  }

  return (
    <section className="section box compiler-workbench" aria-label="活科学声明编译器工作台">
      <div className="panel-heading" style={{ marginBottom: 10 }}>
        <div>
          <span className="step-kicker">LIVE EVIDENCE COMPILER</span>
          <h2 style={{ fontSize: 16, marginTop: 2 }}>活科学声明编译器与数字溯源</h2>
        </div>
        {liveCompiler && (
          <span
            className={`liveness-badge tone-${livenessBadgeInfo(integrityLocked ? 'integrity_locked' : liveCompiler.global_liveness).tone}`}
            data-liveness={integrityLocked ? 'integrity_locked' : liveCompiler.global_liveness}
          >
            {livenessBadgeInfo(integrityLocked ? 'integrity_locked' : liveCompiler.global_liveness).label}
          </span>
        )}
      </div>

      {!trustedLocal && (
        <div className="notice" style={{ margin: '8px 0 12px', fontSize: 12 }}>
          <strong>只读观察者模式（?mode=ro）：</strong>
          允许无副作用实时编译预览与点击溯源下钻；所有持久化草稿写入与分数覆盖路径均已禁用。
        </div>
      )}

      {integrityLocked && (
        <div className="notice err compiler-global-lock" data-liveness="integrity_locked" style={{ margin: '8px 0 12px' }}>
          <strong>完整性锁定（integrity_locked）：</strong>
          {liveCompiler?.integrity_reason ?? '研究库哈希链、输入文件摘要或代码修订校验未通过，禁止将任何声明渲染为有效结论。'}
        </div>
      )}

      {!liveCompiler ? (
        <div className="muted" style={{ fontSize: 12, marginBottom: 12 }}>
          当前 Study 尚无实时编译器投影（<code>live_compiler</code>）。推进实验或刷新后将显示开发期与确认期声明绑定。
        </div>
      ) : (
        <div className="compiler-bindings">
          <div className="compiler-group">
            <h3>独立确认声明绑定（{concludedBindings.length}）</h3>
            {concludedBindings.length === 0 ? (
              <div className="muted" style={{ fontSize: 12 }}>
                尚无独立确认 Claim；以下开发期探索绑定不构成最终科学结论。
              </div>
            ) : (
              <div className="compiler-binding-list">
                {concludedBindings.map((b, i) => renderBindingCard(b, 'concluded', i))}
              </div>
            )}
          </div>

          <div className="compiler-group" style={{ marginTop: 14 }}>
            <h3>开发期实时绑定（{liveBindings.length}）</h3>
            {liveBindings.length === 0 ? (
              <div className="muted" style={{ fontSize: 12 }}>暂无开发期实时绑定记录。</div>
            ) : (
              <div className="compiler-binding-list">
                {liveBindings.map((b, i) => renderBindingCard(b, 'live', i))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Evidence Sources quick chips for LIT- / SCOOP- / FT- drilldown */}
      {evidenceSources && (evidenceSources.literature.length > 0 || evidenceSources.scoop.length > 0 || evidenceSources.fulltext.length > 0) && (
        <div className="compiler-group" style={{ marginTop: 14 }}>
          <h3>文献与全文证据引用（点击查看摘录）</h3>
          <div className="compiler-chips">
            {evidenceSources.literature.map((lit) => (
              <button key={lit.id} type="button" className="ev-chip" onClick={() => openDrilldown({ kind: 'literature', id: lit.id })}>
                LIT <code>{lit.id}</code>
              </button>
            ))}
            {evidenceSources.scoop.map((sc) => (
              <button key={sc.id} type="button" className="ev-chip" onClick={() => openDrilldown({ kind: 'scoop', id: sc.id })}>
                SCOOP <code>{sc.id}</code>
              </button>
            ))}
            {evidenceSources.fulltext.map((ft) => (
              <button key={ft.id} type="button" className="ev-chip" onClick={() => openDrilldown({ kind: 'fulltext', id: ft.id })}>
                FT <code>{ft.id}</code>
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Interactive Live Compile Preview (works in ?mode=ro without disk writes!) */}
      <div className="compiler-preview-box" style={{ marginTop: 16 }}>
        <h3>实时编译与门禁校验预览（只读无写盘）</h3>
        <p className="muted" style={{ fontSize: 12, marginBottom: 8 }}>
          输入带 <code>[[claim:...]]</code> / <code>[[ev:...]]</code> / <code>[[ref:...]]</code> 标记的文本，实时校验数值绑定、失效引用与 <code>DIAG-*</code> 硬闸。
        </p>
        <div className="fld" style={{ marginBottom: 8 }}>
          <textarea
            aria-label="实时编译稿件文本"
            placeholder="例如：[[claim:clm_...]] 在预注册确认范围内提升 0.15 (OBS-1)"
            value={previewText}
            onChange={(event) => setPreviewText(event.target.value)}
            rows={3}
          />
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
          <button
            type="button"
            className="btn primary"
            disabled={!studyId || !previewText.trim() || previewBusy}
            onClick={() => void runLiveCompile()}
          >
            {previewBusy ? '正在编译校验…' : '实时编译校验'}
          </button>
          <button
            type="button"
            className="btn"
            disabled={!trustedLocal || integrityLocked || draftBusy || !concludedBindings.length}
            title={!trustedLocal ? '需要 --trusted-local 才能写入持久化绑定草稿' : integrityLocked ? '完整性锁定，禁止写入草稿' : undefined}
            onClick={() => void persistBoundDraft()}
          >
            {draftBusy ? '正在写入草稿…' : '写入持久化绑定草稿'}
          </button>
        </div>

        {previewError && <div className="notice err" style={{ marginTop: 8 }}>{previewError}</div>}
        {draftError && <div className="notice err" style={{ marginTop: 8 }}>{draftError}</div>}
        {draftCreated && (
          <div className="notice" style={{ marginTop: 8 }}>
            已保存持久化绑定草稿：<code>{draftCreated.draft_id}</code>（{draftCreated.claim_count} 条 Claim）
          </div>
        )}

        {previewResult && (
          <div
            className={`notice ${previewResult.status === 'passed' && previewResult.global_liveness !== 'integrity_locked' ? '' : 'err'}`}
            data-compile-status={previewResult.status}
            style={{ marginTop: 10 }}
          >
            {previewResult.status === 'passed' && previewResult.global_liveness !== 'integrity_locked' ? (
              <div>
                <strong>编译校验通过（只读预览）</strong> · 引用证据 {previewResult.gate_result.cited_context_ids?.join('、') || '无'}
              </div>
            ) : (
              <div>
                <strong>门禁拦截（{previewResult.status}）：禁止将未通过校验或失效声明渲染为有效结论</strong>
                {previewResult.gate_result.problems.length > 0 && (
                  <ul style={{ marginTop: 6, paddingLeft: 18 }}>
                    {previewResult.gate_result.problems.map((prob, index) => (
                      <li key={`${prob.type}:${index}`}>
                        <strong>{prob.type}</strong>：{prob.text}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
            {previewResult.gate_result.stale_warnings && previewResult.gate_result.stale_warnings.length > 0 && (
              <div className="notice warn" style={{ marginTop: 8 }}>
                <strong>过时声明提示（stale）：</strong>
                <ul style={{ marginTop: 4, paddingLeft: 18 }}>
                  {previewResult.gate_result.stale_warnings.map((w, index) => (
                    <li key={`${w.type}:${index}`}>{w.type}：{w.text}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Click-to-Drilldown Evidence Drawer */}
      {currentDrilldown && (
        <aside className="drilldown-drawer" aria-label="证据溯源下钻抽屉">
          <div className="drilldown-head">
            <strong>
              溯源下钻 · {currentDrilldown.kind.toUpperCase()} <code>{currentDrilldown.id}</code>
            </strong>
            <button type="button" className="mini" onClick={closeDrilldown}>关闭下钻</button>
          </div>

          {currentDrilldown.kind === 'observation' && (
            activeObs ? (
              <div className="drilldown-body">
                {!activeObs.receipt_integrity_ok && (
                  <div className="notice err">回执完整性校验失败：制品 SHA-256 不匹配或缺失！</div>
                )}
                <dl className="resource-facts">
                  <div><dt>Observation</dt><dd><code>{activeObs.observation_id}</code></dd></div>
                  <div><dt>数值</dt><dd>{activeObs.value} {activeObs.unit} (不确定度 {activeObs.uncertainty ?? '—'})</dd></div>
                  <div><dt>Scope / Run</dt><dd>{activeObs.scope} · <code>{activeObs.run_id}</code></dd></div>
                  <div><dt>制品 SHA-256</dt><dd><code>{activeObs.artifact_sha256 ?? '—'}</code></dd></div>
                  {activeObs.selector != null && (
                    <div><dt>Selector</dt><dd><code>{JSON.stringify(activeObs.selector)}</code></dd></div>
                  )}
                </dl>
                {activeObs.receipt_preview && (
                  <pre className="drilldown-pre">{JSON.stringify(activeObs.receipt_preview, null, 2)}</pre>
                )}
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 12 }}>未找到 {currentDrilldown.id} 的观测回执详情。</div>
            )
          )}

          {currentDrilldown.kind === 'revision' && (
            <div className="drilldown-body">
              {revisionLoading && <div className="muted" style={{ fontSize: 12 }}>正在读取 {currentDrilldown.id} 代码修订差异…</div>}
              {revisionError && <div className="notice err">{revisionError}</div>}
              {revisionDetail && (
                <>
                  <div className="muted" style={{ fontSize: 12, marginBottom: 6 }}>
                    manifest <code>{revisionDetail.manifest_sha256.slice(0, 16)}…</code> ·
                    Diff 来源 {revisionDetail.diff_source} ·
                    文件 {revisionDetail.files.length} 个
                    {revisionDetail.source_control?.source_files_clean === false && ' · 源码树存在未提交修改'}
                  </div>
                  <pre className="drilldown-pre">
                    {revisionDetail.diff === null
                      ? '该 revision 无可验证 diff。'
                      : revisionDetail.diff || '零差异快照。'}
                  </pre>
                </>
              )}
            </div>
          )}

          {currentDrilldown.kind === 'diagnostic' && (
            activeDiag ? (
              <div className="drilldown-body">
                <div className="notice" style={{ fontSize: 12, marginBottom: 8 }}>
                  DIAG-* 仅用于误差归因，不替代 Observation 支撑数值声明。
                </div>
                <pre className="drilldown-pre">{JSON.stringify(activeDiag, null, 2)}</pre>
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 12 }}>未找到 {currentDrilldown.id} 的诊断详情。</div>
            )
          )}

          {currentDrilldown.kind === 'literature' && (
            activeLit ? (
              <div className="drilldown-body">
                <div><strong>{activeLit.title}</strong></div>
                <div className="muted" style={{ fontSize: 12 }}>来源：{activeLit.source ?? '—'} · 标识：{JSON.stringify(activeLit.identifier ?? {})}</div>
                {activeLit.excerpt && <p style={{ marginTop: 6, fontSize: 12.5 }}>{activeLit.excerpt}</p>}
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 12 }}>未找到文献条目 {currentDrilldown.id}。</div>
            )
          )}

          {currentDrilldown.kind === 'scoop' && (
            activeScoop ? (
              <div className="drilldown-body">
                <div><strong>{activeScoop.title}</strong></div>
                <div className="muted" style={{ fontSize: 12 }}>来源：{activeScoop.source ?? '—'} · 全文核验：{activeScoop.verified_fulltext ? '是' : '否'}</div>
                {activeScoop.excerpt && <p style={{ marginTop: 6, fontSize: 12.5 }}>{activeScoop.excerpt}</p>}
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 12 }}>未找到撞车条目 {currentDrilldown.id}。</div>
            )
          )}

          {currentDrilldown.kind === 'fulltext' && (
            activeFulltext ? (
              <div className="drilldown-body">
                <div><strong>{activeFulltext.title ?? activeFulltext.paper_id ?? activeFulltext.id}</strong></div>
                <div className="muted" style={{ fontSize: 12 }}>
                  页码：{activeFulltext.page ?? '—'} · 字符偏移：{activeFulltext.char_offset ?? '—'}
                </div>
                {activeFulltext.excerpt && <p style={{ marginTop: 6, fontSize: 12.5 }}>{activeFulltext.excerpt}</p>}
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 12 }}>未找到全文摘录 {currentDrilldown.id}。</div>
            )
          )}

          {currentDrilldown.kind === 'claim' && (
            activeClaimBinding ? (
              <div className="drilldown-body">
                <pre className="drilldown-pre">{JSON.stringify(activeClaimBinding, null, 2)}</pre>
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 12 }}>未找到 Claim {currentDrilldown.id}。</div>
            )
          )}

          {currentDrilldown.kind === 'failure_mode' && (
            activeFailureMode ? (
              <div className="drilldown-body">
                <div className="muted" style={{ fontSize: 12 }}>
                  {activeFailureMode.failure_kind} · {activeFailureMode.source_split} · 签名 <code>{activeFailureMode.signature_hash}</code>
                </div>
                <pre className="drilldown-pre">{JSON.stringify(activeFailureMode, null, 2)}</pre>
              </div>
            ) : (
              <div className="muted" style={{ fontSize: 12 }}>未找到失败模式 {currentDrilldown.id}。</div>
            )
          )}
        </aside>
      )}
    </section>
  )
}
