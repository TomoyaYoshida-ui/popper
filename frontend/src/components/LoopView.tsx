import { useEffect, useState } from 'react'
import { fetchArbor, type ArborTree, type ResearchState } from '../api'
import type { DrilldownTarget } from '../types'
import type { WorkbenchResource } from '../workbench'
import { BenchmarkPanel } from './BenchmarkPanel'
import { ClaimCompilerWorkbench } from './ClaimCompilerWorkbench'
import { DiagnosticsPanel } from './DiagnosticsPanel'
import { ProjectPreparation } from './ProjectPreparation'
import { ProofBundlePanel } from './ProofBundlePanel'
import { StudyEvolutionDag } from './StudyEvolutionDag'
import { StudyOverviewCard } from './StudyOverviewCard'

export type StudyProjectSummary = {
  name: string
  description?: string
  phaseLabel?: string
  legacyResult?: { delta: number; threshold?: number; scope?: string }
}

export function LoopView({
  research,
  workspaceKey,
  selectedRunDir,
  onSelectRun,
  onResearchChanged,
  initialSection = 'studies',
  onOpenResource,
  onProjectChanged,
  onRequestProjectChange,
  projectSummary,
  requestedStudyId,
}: {
  initialSection?: 'studies' | 'prepare' | 'advanced'
  onOpenResource?: (resource: WorkbenchResource) => void
  projectSummary?: StudyProjectSummary
  requestedStudyId?: string
  research: ResearchState | null
  workspaceKey: string | null
  selectedRunDir: string | null
  onSelectRun: (runDir: string) => void
  onResearchChanged: () => void
  onProjectChanged?: () => Promise<void>
  onRequestProjectChange?: (action: () => void) => void
}) {
  const [section, setSection] = useState<'studies' | 'prepare' | 'advanced'>(initialSection)
  const [data, setData] = useState<{ trees: ArborTree[]; runs: string[]; node_status_labels: Record<string, string> } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [reloadSeq, setReloadSeq] = useState(0)
  const [activeDrilldown, setActiveDrilldown] = useState<DrilldownTarget | null>(null)

  useEffect(() => {
    if (section !== 'advanced') return
    let alive = true
    setData(null)
    setError(null)
    fetchArbor()
      .then((d) => { if (alive) { setData(d); setError(null) } })
      .catch((e) => { if (alive) setError((e as Error).message) })
    return () => { alive = false }
  }, [workspaceKey, reloadSeq, section])

  const trees = data?.trees ?? []
  const statusLabels = data?.node_status_labels ?? {}
  const researchRuns = research?.runs ?? []
  const activeRun = requestedStudyId
    ? researchRuns.find((run) => run.manifest?.study_id === requestedStudyId)
    : researchRuns.find((run) => run.run_dir === selectedRunDir) ?? researchRuns[researchRuns.length - 1]
  const trustedLocal = research?.trusted_local ?? false

  useEffect(() => {
    setActiveDrilldown(null)
  }, [activeRun?.run_dir, activeRun?.manifest?.study_id])

  return (
    <>
      <p className="eyebrow">RESEARCH WORKSPACE</p>
      <h1>Study 与研究</h1>
      <p className="muted">从预注册项目开始，推进实验、独立确认，再核验证据和撰写稿件。</p>
      <div className="research-tabs" role="tablist" aria-label="研究工作台区域">
        <button
          type="button"
          role="tab"
          aria-selected={section === 'studies'}
          className={section === 'studies' ? 'active' : ''}
          onClick={() => setSection('studies')}
        >
          Study 与执行 <span>{researchRuns.length}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={section === 'prepare'}
          className={section === 'prepare' ? 'active' : ''}
          onClick={() => setSection('prepare')}
        >
          项目与协议
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={section === 'advanced'}
          className={section === 'advanced' ? 'active' : ''}
          onClick={() => setSection('advanced')}
        >
          高级分析
        </button>
      </div>
      {section === 'advanced' && error && <div className="notice err">{error}</div>}

      {section === 'prepare' && (
        <div role="tabpanel">
          <ProjectPreparation
            workspaceKey={workspaceKey}
            trustedLocal={trustedLocal}
            currentProjectName={projectSummary?.name}
            onProjectChanged={onProjectChanged}
            onResearchChanged={onResearchChanged}
            onRequestProjectChange={onRequestProjectChange}
            onStudyCreated={(runDir, studyId) => {
              onSelectRun(runDir)
              if (studyId && onOpenResource) onOpenResource({ kind: 'study', studyId })
              else setSection('studies')
            }}
          />
        </div>
      )}

      {section === 'studies' && (
        <div role="tabpanel">
          <p className="muted">以下 Study 来自当前工作区的研究库；运行和确认均有独立审批与作业记录。</p>
          {!research && <div className="notice">正在读取研究控制器状态…</div>}
          {research && requestedStudyId && !activeRun && (
            <div className="notice study-empty">
              <strong>尚未读取到指定 Study</strong>
              <p>当前项目未找到 {requestedStudyId}。新登记的研究可能仍在刷新；不会用其他 Study 的结果替代。</p>
              <button type="button" className="btn" onClick={onResearchChanged}>刷新研究记录</button>
            </div>
          )}
          {research && researchRuns.length === 0 && !requestedStudyId && (
            <div className="notice study-empty">
              <span className="step-kicker">{projectSummary?.name ?? '当前项目'}</span>
              <h2>尚未登记 Research Study</h2>
              {projectSummary?.description && <p>{projectSummary.description}</p>}
              {projectSummary?.phaseLabel && <p className="muted">项目实验状态：{projectSummary.phaseLabel}</p>}
              {projectSummary?.legacyResult && (
                <div className="notice">
                  <strong>已有项目实验结果</strong>
                  <p>
                    改善量 {projectSummary.legacyResult.delta.toPrecision(4)}
                    {projectSummary.legacyResult.threshold != null ? ` · 预注册阈值 ${projectSummary.legacyResult.threshold}` : ''}
                  </p>
                  {projectSummary.legacyResult.scope && <p className="muted">{projectSummary.legacyResult.scope}</p>}
                  <p>这是项目实验的已有结果，不是 Research Study 的独立确认 Claim。两者保留独立的研究与审批记录。</p>
                </div>
              )}
              <p>默认离线演示先跑 <span className="metric">popper demo smoke</span>，再用 serve 挂上研究目录。已完成的项目实验不能被当成尚未开始的 Study。</p>
              <details open>
                <summary>默认演示与加载命令</summary>
                <p><span className="metric">popper demo smoke</span></p>
                <p className="muted">或逐步：demo init → research init / run / confirm → research status --brief</p>
                <p><span className="metric">popper serve &lt;项目&gt; --research-run &lt;研究目录&gt; --trusted-local</span></p>
              </details>
              {trustedLocal ? (
                <button type="button" className="btn primary" onClick={() => setSection('prepare')}>准备项目与协议</button>
              ) : (
                <p>当前工作台为只读模式；需要在受信任的本地项目中启动写入模式才能新建 Study。</p>
              )}
            </div>
          )}
          {researchRuns.length > 1 && (
            <div className="study-picker" aria-label="选择 Study">
              {researchRuns.map((run) => (
                <button
                  type="button"
                  key={run.run_dir}
                  className={activeRun?.run_dir === run.run_dir ? 'active' : ''}
                  aria-pressed={activeRun?.run_dir === run.run_dir}
                  title={run.run_dir}
                  onClick={() => onSelectRun(run.run_dir)}
                >
                  <strong>{run.run_dir.split(/[\\/]/).pop()}</strong>
                  <span>{run.ok ? (research?.status_labels.study?.[run.study?.status ?? ''] ?? run.study?.status ?? '进行中') : '读取失败'}</span>
                </button>
              ))}
            </div>
          )}
          {activeRun && (
            <>
              <StudyOverviewCard
                key={activeRun.run_dir}
                run={activeRun}
                labels={research?.status_labels ?? {}}
                trustedLocal={trustedLocal}
                projectName={projectSummary?.name}
                projectDescription={projectSummary?.description}
                onResearchChanged={onResearchChanged}
                onOpenResource={onOpenResource}
              />
              {activeRun.ok && (
                <>
                  <ClaimCompilerWorkbench
                    key={`compiler:${activeRun.run_dir}`}
                    run={activeRun}
                    trustedLocal={trustedLocal}
                    activeDrilldown={activeDrilldown}
                    onSelectDrilldown={setActiveDrilldown}
                    onDraftCreated={(draft) => {
                      onOpenResource?.({
                        kind: 'manuscript',
                        ref: draft.draft_id,
                        studyId: activeRun.manifest?.study_id,
                        title: '活声明绑定草稿',
                      })
                    }}
                  />
                  <StudyEvolutionDag
                    key={`dag:${activeRun.run_dir}`}
                    run={activeRun}
                    onDrilldown={setActiveDrilldown}
                  />
                  <DiagnosticsPanel
                    key={`diag:${activeRun.run_dir}`}
                    run={activeRun}
                    selectedDiagId={activeDrilldown?.kind === 'diagnostic' ? activeDrilldown.id : null}
                    onDrilldown={setActiveDrilldown}
                  />
                  <ProofBundlePanel key={`bundle:${activeRun.run_dir}`} run={activeRun} />
                </>
              )}
            </>
          )}
        </div>
      )}

      {section === 'advanced' && (
        <div role="tabpanel">
          <BenchmarkPanel workspaceKey={workspaceKey} trustedLocal={trustedLocal} />
          <button type="button" className="btn" onClick={() => setReloadSeq((value) => value + 1)}>刷新 Arbor 产物</button>
          {!data && !error && <div className="notice">正在读取 Arbor 假设树产物…</div>}

          {data && trees.length === 0 && (
            <div className="notice">
              当前工作区未发现假设树。将 <span className="metric">popper vendor arbor-init</span> 的运行目录放在当前工作区的 <span className="metric">integrations/runs</span> 下后，
              刷新本页可读取真实假设节点（persistent hypothesis tree、frontier、evidence、merge gate）。
            </div>
          )}

          {trees.length > 0 && trees.map((tree) => {
            const nodes = tree.nodes ?? []
            const depthLabel = Math.max(...nodes.map((n) => n.depth ?? 0), 0)
            return (
              <div className="section box" key={tree.run_dir}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }}>
                  <h2 style={{ fontSize: 16 }}>{tree.run_dir}</h2>
                  <span className="muted" style={{ fontSize: 12 }}>深度 {depthLabel} · 节点 {nodes.length}</span>
                </div>
                <p className="muted" style={{ fontSize: 13, margin: '6px 0 4px' }}>目标：{tree.run?.objective}</p>
                <div className="row">
                  <span className="muted">预算轮次</span>
                  <span className="metric">{tree.run?.cycles_used ?? 0} / {tree.run?.budget_cycles ?? '—'}</span>
                </div>
                {nodes.map((n) => (
                  <div className="row" key={n.id}>
                    <div>
                      <div><span className="code">{n.id}</span>{n.parent ? ` ← ${n.parent}` : ''}</div>
                      <div style={{ fontSize: 13 }}>{n.hypothesis}</div>
                    </div>
                    <span className="metric" style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                      <span className={`st ${n.status}`} />
                      {statusLabels[n.status] ?? ''}
                    </span>
                  </div>
                ))}
              </div>
            )
          })}
        </div>
      )}
    </>
  )
}
