import { useEffect, useState } from 'react'
import {
  scientificClaimLabel,
  scientificClaimEffect,
  hypothesisStatusText,
  claimCardSummary,
  isRunIntegrityLocked,
} from '../scientificClaim'
import {
  cancelDesignJob,
  cancelRevisionJob,
  createBoundDraft,
  createFollowup,
  createRevisionWorktree,
  executeInitialRevision,
  executeWorktreeRevision,
  executeDesign,
  fetchBoundDrafts,
  fetchDesignDetail,
  fetchDesignJob,
  fetchDesignJobs,
  fetchFollowupPreview,
  fetchRevision,
  fetchRevisionJob,
  fetchRevisionWorktrees,
  migrateRevisionDiff,
  proposeWorktreeRevision,
  removeRevisionWorktree,
  retryDesignJob,
  submitWorktreeRevision,
  writeResumeCheckpoint,
  type BoundDraftRow,
  type CreatedBoundDraft,
  type CreatedFollowup,
  type DesignDetail,
  type DesignExecutionJob,
  type FollowupPreview,
  type ResearchRunState,
  type ResearchState,
  type RevisionDetail,
  type RevisionExecutionJob,
  type RevisionWorktree,
} from '../api'
import { MetricBars, BudgetBar, LegendDot, type BarPoint } from './charts'
import { StudyLifecyclePanel } from './StudyLifecyclePanel'
import type { WorkbenchResource } from '../workbench'
import { useConfirmation } from './ConfirmProvider'

const lifecycleLabels: Record<string, string> = {
  researching: '开发实验', ready_for_confirmation: '待独立确认', confirming: '独立确认中',
  confirmation_failed: '独立确认失败', concluded: '已形成结论', budget_exhausted: '预算已耗尽',
  blocked_external: '等待外部条件', integrity_failed: '完整性检查失败',
  external_confirmation_pending: '等待外部签名确认', external_preparation_incomplete: '外部确认准备中断', unavailable: '阶段待核对',
}
const judgmentBriefLabels: Record<string, string> = {
  supported: '获得支持', refuted: '被反驳', inconclusive: '证据不足（不是失败）',
  not_evaluated: '尚未评估',
}

export type StudyOverviewCardProps = {
  run: ResearchRunState
  labels: ResearchState['status_labels']
  trustedLocal: boolean
  onResearchChanged: () => void
  onOpenResource?: (resource: WorkbenchResource) => void
  projectName?: string
  projectDescription?: string
}

export function StudyOverviewCard(props: StudyOverviewCardProps) {
  if (!props.run.ok) {
    return (
      <div className="section box">
        <h2>Study 暂时不可读取</h2>
        <p className="muted">{props.run.run_dir}</p>
        <div className="notice err">{props.run.reason}</div>
      </div>
    )
  }
  return <StudyOverviewBody {...props} />
}

function StudyOverviewBody({
  run,
  labels,
  trustedLocal,
  onResearchChanged,
  onOpenResource,
  projectName,
  projectDescription,
}: StudyOverviewCardProps) {
  const [revision, setRevision] = useState<RevisionDetail | null>(null)
  const [revisionError, setRevisionError] = useState<string | null>(null)
  const [revisionLoading, setRevisionLoading] = useState<string | null>(null)
  const [worktrees, setWorktrees] = useState<RevisionWorktree[]>([])
  const [revisionJobs, setRevisionJobs] = useState<RevisionExecutionJob[]>([])
  const [worktreeBusy, setWorktreeBusy] = useState<string | null>(null)
  const [designDetail, setDesignDetail] = useState<DesignDetail | null>(null)
  const [designJobs, setDesignJobs] = useState<DesignExecutionJob[]>([])
  const [designBusy, setDesignBusy] = useState<string | null>(null)
  const [designError, setDesignError] = useState<string | null>(null)
  const [followupPreview, setFollowupPreview] = useState<FollowupPreview | null>(null)
  const [followupProjectName, setFollowupProjectName] = useState('')
  const [followupRunName, setFollowupRunName] = useState('')
  const [followupTestPath, setFollowupTestPath] = useState('')
  const [followupCandidates, setFollowupCandidates] = useState('[]')
  const [followupBudget, setFollowupBudget] = useState('1')
  const [followupObjective, setFollowupObjective] = useState('')
  const [followupBusy, setFollowupBusy] = useState(false)
  const [followupError, setFollowupError] = useState<string | null>(null)
  const [followupCreated, setFollowupCreated] = useState<CreatedFollowup | null>(null)
  const [draftTitle, setDraftTitle] = useState('研究结果草稿')
  const [draftNote, setDraftNote] = useState('')
  const [draftBusy, setDraftBusy] = useState(false)
  const [draftError, setDraftError] = useState<string | null>(null)
  const [createdDraft, setCreatedDraft] = useState<CreatedBoundDraft | null>(null)
  const [draftRows, setDraftRows] = useState<BoundDraftRow[]>([])
  const [copyNotice, setCopyNotice] = useState<string | null>(null)
  const [claimCopyNotice, setClaimCopyNotice] = useState<Record<string, string>>({})
  const [resumeNote, setResumeNote] = useState('')
  const [resumeBusy, setResumeBusy] = useState(false)
  const [resumeError, setResumeError] = useState<string | null>(null)
  const confirmation = useConfirmation()
  const study = run.study
  const projectLabel = projectName ?? run.manifest?.project?.split(/[\\/]/).pop() ?? '当前项目'
  const runLabel = run.run_dir.split(/[\\/]/).pop() ?? 'Study'
  const lifecycle = run.lifecycle_phase ?? (study?.status === 'concluded' ? 'concluded' : 'unavailable')
  const phaseLabel = lifecycleLabels[lifecycle] ?? '阶段待核对'
  const budget = run.budget
  const hypotheses = run.hypotheses ?? []
  const revisions = run.revisions ?? []
  const observations = run.observations ?? []
  const decisions = run.decisions ?? []
  const claims = run.claims ?? []
  const integrityLocked = isRunIntegrityLocked(run)

  const submitBoundDraft = async () => {
    const studyId = run.manifest?.study_id
    if (!studyId || !claims.length || !trustedLocal || integrityLocked) return
    setDraftBusy(true); setDraftError(null); setCreatedDraft(null)
    try {
      const blocks: Array<{ kind: 'claim'; claim_id: string } | { kind: 'author_note'; text: string }> =
        claims.map((claim) => ({ kind: 'claim', claim_id: claim.entity_id }))
      if (draftNote.trim()) blocks.push({ kind: 'author_note', text: draftNote.trim() })
      const created = await createBoundDraft(studyId, {
        schema_version: '1.0', title: draftTitle.trim(),
        sections: [{ heading: '研究结果', blocks }],
      })
      setCreatedDraft(created)
      onOpenResource?.({ kind: 'manuscript', ref: created.draft_id, studyId, title: draftTitle.trim() || '证据绑定稿件' })
      setDraftRows(await fetchBoundDrafts(studyId))
    } catch (error) { setDraftError((error as Error).message) }
    finally { setDraftBusy(false) }
  }
  useEffect(() => {
    const studyId = run.manifest?.study_id
    if (!studyId) return
    let alive = true
    fetchBoundDrafts(studyId).then((rows) => { if (alive) setDraftRows(rows) })
      .catch((error) => { if (alive) setDraftError((error as Error).message) })
    return () => { alive = false }
  }, [run.manifest?.study_id])
  const reflections = run.reflections ?? []
  const graph = run.experiment_graph
  const codeRevisions = graph?.nodes.filter((node) => node.kind === 'code_revision') ?? []
  const gitAnchored = codeRevisions.filter((node) => node.source_control?.kind === 'git')
  const dirtyAnchors = gitAnchored.filter((node) => node.source_control?.source_files_clean === false)
  const externalSources = graph?.nodes.filter((node) => node.kind === 'external_source') ?? []
  const openRevision = async (revisionId: string) => {
    setRevisionLoading(revisionId)
    setRevisionError(null)
    try { setRevision(await fetchRevision(revisionId)) }
    catch (error) { setRevisionError((error as Error).message) }
    finally { setRevisionLoading(null) }
  }
  useEffect(() => {
    let alive = true
    fetchDesignJobs().then((jobs) => { if (alive) setDesignJobs(jobs) })
      .catch((error) => { if (alive) setDesignError((error as Error).message) })
    return () => { alive = false }
  }, [])
  useEffect(() => {
    const active = designJobs.filter((job) => job.status === 'queued' || job.status === 'running')
    if (!active.length) return
    const timer = window.setInterval(() => {
      void Promise.all(active.map((job) => fetchDesignJob(job.job_id)))
        .then((latest) => setDesignJobs((rows) => rows.map((row) =>
          latest.find((job) => job.job_id === row.job_id) ?? row)))
        .catch((error) => setDesignError((error as Error).message))
    }, 1000)
    return () => window.clearInterval(timer)
  }, [designJobs])
  const reviewDesign = async (designId: string) => {
    setDesignBusy(designId); setDesignError(null)
    try { setDesignDetail(await fetchDesignDetail(run.manifest?.study_id ?? '', designId)) }
    catch (error) { setDesignError((error as Error).message) }
    finally { setDesignBusy(null) }
  }
  const submitDesign = async (detail: DesignDetail) => {
    if (!await confirmation({ title: '执行冻结设计', description: '将在沙箱中运行冻结设计，并消耗开发预算；失败也可能消耗资源。', details: [{ label: '设计', value: detail.design_id }, { label: 'Study', value: run.manifest?.study_id ?? run.run_dir }], confirmLabel: '批准并执行' })) return
    setDesignBusy(detail.design_id); setDesignError(null)
    try {
      const job = await executeDesign(detail)
      setDesignJobs((rows) => [...rows.filter((row) => row.job_id !== job.job_id),
        { ...job, research_run: run.run_dir }])
      setDesignDetail(null)
    } catch (error) { setDesignError((error as Error).message) }
    finally { setDesignBusy(null) }
  }
  const stopDesign = async (job: DesignExecutionJob) => {
    if (!await confirmation({ title: '停止设计执行', description: '已启动的实验会停止；已消耗的预算不会自动退回。', details: [{ label: '作业', value: job.job_id }], confirmLabel: '停止执行', danger: true })) return
    setDesignBusy(job.design_id); setDesignError(null)
    try {
      const next = await cancelDesignJob(job.job_id)
      setDesignJobs((rows) => rows.map((row) => row.job_id === next.job_id ?
        { ...next, research_run: run.run_dir } : row))
    } catch (error) { setDesignError((error as Error).message) }
    finally { setDesignBusy(null) }
  }
  const retryDesign = async (job: DesignExecutionJob) => {
    if (!await confirmation({ title: '重新执行设计', description: '这将再次使用开发预算，请核对当前研究状态仍适用。', details: [{ label: '设计', value: job.design_id }], confirmLabel: '重新执行' })) return
    setDesignBusy(job.design_id); setDesignError(null)
    try {
      const next = await retryDesignJob(job)
      setDesignJobs((rows) => rows.map((row) => row.job_id === next.job_id ?
        { ...next, research_run: run.run_dir } : row))
    } catch (error) { setDesignError((error as Error).message) }
    finally { setDesignBusy(null) }
  }
  const openFollowup = async () => {
    const studyId = run.manifest?.study_id
    if (!studyId) return
    setFollowupBusy(true); setFollowupError(null)
    try { setFollowupPreview(await fetchFollowupPreview(studyId)) }
    catch (error) { setFollowupError((error as Error).message) }
    finally { setFollowupBusy(false) }
  }
  const submitFollowup = async () => {
    if (!followupPreview) return
    setFollowupBusy(true); setFollowupError(null)
    try {
      const parsed: unknown = JSON.parse(followupCandidates)
      if (!Array.isArray(parsed) || parsed.length === 0 || parsed.some((item) =>
        !item || typeof item !== 'object' || Array.isArray(item))) {
        throw new Error('新候选必须是非空 JSON 对象数组')
      }
      const budgetVal = Number(followupBudget)
      if (!Number.isInteger(budgetVal) || budgetVal < 1) throw new Error('预算必须为正整数')
      if (!await confirmation({ title: '创建后继研究', description: '新建预注册项目和 Study，必须使用真正独立的新确认数据；原 Study 不会被修改。', details: [{ label: '父 Study', value: followupPreview.parent_study_id }, { label: '新确认数据', value: followupTestPath.trim() }, { label: '预算', value: String(budgetVal) }], confirmLabel: '核对并创建' })) return
      const created = await createFollowup({
        parent_study_id: followupPreview.parent_study_id,
        expected_parent_manifest_sha256: followupPreview.parent_manifest_sha256,
        new_project_name: followupProjectName.trim(), new_run_name: followupRunName.trim(),
        new_test_path: followupTestPath.trim(),
        candidates: parsed as Record<string, unknown>[], budget: budgetVal,
        objective: followupObjective.trim(),
      })
      setFollowupCreated(created); setFollowupPreview(null); onResearchChanged()
    } catch (error) { setFollowupError((error as Error).message) }
    finally { setFollowupBusy(false) }
  }
  useEffect(() => {
    let alive = true
    fetchRevisionWorktrees()
      .then((value) => {
        if (!alive) return
        setWorktrees(value.worktrees)
        setRevisionJobs(value.jobs)
        const broken = value.registries.find((item) => !item.integrity.ok)
        if (broken) setRevisionError(`worktree 审计链损坏：${broken.integrity.reason ?? broken.research_run}`)
        const brokenJob = value.job_registries.find((item) => !item.integrity.ok)
        if (brokenJob) setRevisionError(`revision job 审计链损坏：${brokenJob.integrity.reason ?? brokenJob.research_run}`)
      })
      .catch(() => undefined)
    return () => { alive = false }
  }, [])
  useEffect(() => {
    const active = revisionJobs.filter((job) => job.status === 'queued' || job.status === 'running')
    if (!active.length) return
    const timer = window.setInterval(() => {
      void Promise.all(active.map((job) => fetchRevisionJob(job.job_id)))
        .then(async (latest) => {
          setRevisionJobs((rows) => rows.map((row) => latest.find((job) => job.job_id === row.job_id) ?? row))
          if (latest.some((job) => !['queued', 'running'].includes(job.status))) {
            const value = await fetchRevisionWorktrees()
            setWorktrees(value.worktrees); setRevisionJobs(value.jobs)
            onResearchChanged()
          }
        })
        .catch(() => undefined)
    }, 1000)
    return () => window.clearInterval(timer)
  }, [revisionJobs])
  const createWorktree = async (revisionId: string) => {
    setWorktreeBusy(revisionId); setRevisionError(null)
    try {
      const created = await createRevisionWorktree(revisionId)
      setWorktrees((rows) => [...rows.filter((row) => row.worktree_id !== created.worktree_id), created])
    } catch (error) { setRevisionError((error as Error).message) }
    finally { setWorktreeBusy(null) }
  }
  const removeWorktree = async (row: RevisionWorktree) => {
    if (row.status === 'failed' && !await confirmation({ title: '清理失败的隔离副本', description: '确认后 Git 副本及其中的修改会被删除。请先核对并保留需要的文件。', details: [{ label: '隔离副本', value: row.worktree_id }], confirmLabel: '清理副本', danger: true })) return
    const worktreeId = row.worktree_id
    setWorktreeBusy(worktreeId); setRevisionError(null)
    try {
      const removed = await removeRevisionWorktree(worktreeId)
      setWorktrees((rows) => rows.map((item) => item.worktree_id === removed.worktree_id ? removed : item))
    } catch (error) { setRevisionError((error as Error).message) }
    finally { setWorktreeBusy(null) }
  }
  const advanceWorktree = async (row: RevisionWorktree) => {
    setWorktreeBusy(row.worktree_id); setRevisionError(null)
    try {
      const next = row.status === 'active'
        ? await proposeWorktreeRevision(row.worktree_id)
        : await submitWorktreeRevision(row.worktree_id, row.proposal_sha256 ?? '')
      setWorktrees((rows) => rows.map((item) => item.worktree_id === next.worktree_id ? next : item))
    } catch (error) { setRevisionError((error as Error).message) }
    finally { setWorktreeBusy(null) }
  }
  const executeWorktree = async (row: RevisionWorktree) => {
    setWorktreeBusy(row.worktree_id); setRevisionError(null)
    try {
      const next = await executeWorktreeRevision(row.worktree_id)
      setWorktrees((rows) => rows.map((item) => item.worktree_id === next.worktree.worktree_id ? next.worktree : item))
      setRevisionJobs((rows) => [...rows.filter((job) => job.job_id !== next.job.job_id), next.job])
    } catch (error) { setRevisionError((error as Error).message) }
    finally { setWorktreeBusy(null) }
  }
  const executeInitial = async (detail: RevisionDetail) => {
    if (!await confirmation({ title: '执行代码修订', description: '运行冻结代码并消耗研究预算，执行可能产生新的 Observation。', details: [{ label: '修订', value: detail.revision_id }, { label: '冻结版本', value: detail.manifest_sha256 }], confirmLabel: '批准并执行' })) return
    setRevisionLoading(detail.revision_id); setRevisionError(null)
    try {
      const job = await executeInitialRevision(detail.revision_id, detail.manifest_sha256)
      setRevisionJobs((rows) => [...rows.filter((row) => row.job_id !== job.job_id), job])
    } catch (error) { setRevisionError((error as Error).message) }
    finally { setRevisionLoading(null) }
  }
  const cancelExecution = async (job: RevisionExecutionJob) => {
    setWorktreeBusy(job.worktree_id); setRevisionError(null)
    try {
      const next = await cancelRevisionJob(job.job_id)
      setRevisionJobs((rows) => rows.map((item) => item.job_id === next.job_id ? next : item))
    } catch (error) { setRevisionError((error as Error).message) }
    finally { setWorktreeBusy(null) }
  }
  const copyIdentity = async () => {
    const text = `项目：${projectLabel}\nStudy：${run.manifest?.study_id ?? '未提供'}\n研究目录：${run.run_dir}\n状态版本：${run.state_version ?? '未提供'}\n事件：${run.events_total ?? 0}`
    try { await navigator.clipboard.writeText(text); setCopyNotice('已复制 Study 标识与版本。') }
    catch { setCopyNotice('无法自动复制，请选中下方研究标识手动复制。') }
  }
  const copyClaimIdentity = async (id: string, refs: string[], decisionId: string) => {
    const text = `Study：${run.manifest?.study_id ?? '未提供'}\nClaim：${id}\nObservation：${refs.join('、')}\nDecision：${decisionId}`
    try { await navigator.clipboard.writeText(text); setClaimCopyNotice((current) => ({ ...current, [id]: '已复制 Claim 及证据标识。' })) }
    catch { setClaimCopyNotice((current) => ({ ...current, [id]: '无法自动复制，请选中研究标识手动复制。' })) }
  }
  return (
    <div className="section box">
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }}>
        <div className="study-title"><span className="step-kicker" title={run.manifest?.project}>当前项目 · {projectLabel}</span>
          <h2 title={run.run_dir}>{runLabel}</h2>
        </div>
      </div>
      {projectDescription && projectDescription.trim() !== study?.question?.trim() && <p className="muted">{projectDescription}</p>}
      {study?.question && <p className="study-question"><span className="muted">研究问题：</span>{study.question}</p>}
      <div className="study-summary" aria-label="Study 摘要">
        <div><span>阶段</span><strong>{phaseLabel}</strong></div>
        <div><span>剩余预算</span><strong>{budget ? budget.available.toPrecision(3) : '—'}</strong></div>
        <div><span>观察</span><strong>{observations.length}</strong></div>
        <div><span>范围限定 Claim</span><strong>{claims.length}</strong></div>
        {run.status_brief && <div><span>完整性</span><strong>{run.status_brief.integrity_ok ? '通过' : '需核对'}</strong></div>}
        {run.status_brief?.latest_judgment?.new_judgment && (
          <div><span>最新判断</span><strong>{judgmentBriefLabels[run.status_brief.latest_judgment.new_judgment]
            ?? run.status_brief.latest_judgment.new_judgment}</strong></div>
        )}
      </div>
      {run.status_brief?.read_as && (
        <p className="muted study-brief-read" role="status">{run.status_brief.read_as}</p>
      )}
      {(() => {
        const resume = run.status_brief?.resume
        if (!resume) return null
        const checkpoint = typeof resume.checkpoint === 'string' ? resume.checkpoint.trim() : ''
        const kind = typeof resume.last_action_kind === 'string' ? resume.last_action_kind : ''
        const step = resume.last_runtime_step
        if (!checkpoint && !kind && step == null) return null
        const bits = [
          checkpoint ? `续作意图（未验证笔记）：${checkpoint}` : null,
          kind ? `上次动作 ${kind}` : null,
          step != null ? `步进 ${step}` : null,
        ].filter(Boolean)
        return <p className="muted study-brief-resume" role="note">{bits.join(' · ')}</p>
      })()}
      <form className="study-resume-write" style={{ display: 'grid', gap: 6, marginTop: 8 }}
            onSubmit={(event) => {
              event.preventDefault()
              void (async () => {
                const studyId = run.manifest?.study_id
                const text = resumeNote.trim()
                if (!studyId || !text || resumeBusy) return
                setResumeBusy(true); setResumeError(null)
                try {
                  await writeResumeCheckpoint({ study_id: studyId, text })
                  setResumeNote('')
                  onResearchChanged()
                } catch (error) {
                  setResumeError((error as Error).message || '续作意图保存失败')
                } finally {
                  setResumeBusy(false)
                }
              })()
            }}>
        <label className="muted" style={{ fontSize: 12 }}>记下续作意图
          <input aria-label="续作意图" maxLength={240} value={resumeNote}
                 disabled={!trustedLocal || resumeBusy || !run.manifest?.study_id}
                 placeholder="下一步打算做什么（同 run_dir 覆盖）"
                 onChange={(event) => setResumeNote(event.target.value)}
                 style={{ display: 'block', width: '100%', marginTop: 4 }} />
        </label>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
          <button className="mini" type="submit"
                  disabled={!trustedLocal || resumeBusy || !resumeNote.trim() || !run.manifest?.study_id}>
            {resumeBusy ? '保存中…' : '保存续作意图'}
          </button>
          <span className="muted" style={{ fontSize: 11 }}>未验证笔记，不能当证据</span>
        </div>
        {resumeError && <div className="notice err">{resumeError}</div>}
      </form>
      <details className="section research-records"><summary>后继研究 · 使用新的独立确认资源</summary>
        <button className="mini" type="button" disabled={!trustedLocal || followupBusy}
                onClick={() => void openFollowup()}>创建后继 Study</button>
        {followupCreated && <div className="notice" style={{ marginTop: 6 }}>
          {followupCreated.replayed ? '已恢复/重放' : '已创建'} {followupCreated.study_id} · 项目 {followupCreated.project} · 运行目录 {followupCreated.research_run}
        </div>}
        {followupError && <div className="notice err" style={{ marginTop: 6 }}>{followupError}</div>}
        {followupPreview && <div className="notice" style={{ marginTop: 6 }}>
          <div>父 Study：{followupPreview.parent_study_id}</div>
          <div className="muted" style={{ fontSize: 11 }}>新确认集须位于 {followupPreview.allowed_test_root}，且与父研究 train/dev/test 无样本重叠。</div>
          <div className="muted" style={{ fontSize: 11 }}>父研究已登记候选：{JSON.stringify(followupPreview.existing_candidates)}</div>
          <div className="fld" style={{ display: 'grid', gap: 6, marginTop: 8 }}>
          <input aria-label="新项目目录名" placeholder="新项目目录名" value={followupProjectName}
                 onChange={(event) => setFollowupProjectName(event.target.value)} />
          <input aria-label="新研究运行目录名" placeholder="新研究运行目录名" value={followupRunName}
                 onChange={(event) => setFollowupRunName(event.target.value)} />
          <input aria-label="新确认集绝对路径" placeholder="新确认集绝对路径" value={followupTestPath}
                 onChange={(event) => setFollowupTestPath(event.target.value)} />
          <textarea aria-label="新候选 JSON 数组" placeholder='新候选 JSON 数组，例如 [{"scheme":"heun"}]'
                    value={followupCandidates} onChange={(event) => setFollowupCandidates(event.target.value)} />
          <input aria-label="实验预算" placeholder="实验预算" value={followupBudget}
                 onChange={(event) => setFollowupBudget(event.target.value)} />
          <input aria-label="新研究问题" placeholder="新研究问题" value={followupObjective}
                 onChange={(event) => setFollowupObjective(event.target.value)} />
          </div>
          <div style={{ display: 'flex', gap: 6, marginTop: 6 }}>
            <button className="mini" type="button" disabled={followupBusy}
                    onClick={() => void submitFollowup()}>核对并创建</button>
            <button className="mini" type="button" onClick={() => setFollowupPreview(null)}>关闭</button>
          </div>
        </div>}
      </details>
      {run.manifest && <StudyLifecyclePanel studyId={run.manifest.study_id}
        concluded={study?.status === 'concluded'} trustedLocal={trustedLocal} onChanged={onResearchChanged} onOpenResource={onOpenResource}
        phase={run.lifecycle_phase} phaseReason={run.lifecycle_reason} resourceConsumed={run.confirmation_resource_consumed}
        confirmationMode={run.confirmation_mode} stateVersion={run.state_version} budgetAvailable={run.budget?.available} projectKey={run.manifest.project ?? run.run_dir}
        claimCard={claimCardSummary(run)} />}
      <details className="section research-records"><summary>技术信息、源码与溯源 · {graph?.integrity.ok === false ? '完整性需核对' : '查看冻结记录'}</summary>
      <dl className="resource-facts">
        <div><dt>Study 标识</dt><dd><code>{run.manifest?.study_id ?? '未提供'}</code></dd></div>
        <div><dt>状态版本</dt><dd>v{run.state_version ?? '—'}</dd></div>
        <div><dt>事件记录</dt><dd>{run.events_total ?? 0} 条</dd></div>
        <div><dt>项目目录</dt><dd>{run.manifest?.project ?? '未提供'}</dd></div>
        <div><dt>研究目录</dt><dd>{run.run_dir}</dd></div>
      </dl>
      <button className="mini" type="button" onClick={() => void copyIdentity()}>复制 Study 标识与版本</button>
      {copyNotice && <p className="muted" role="status">{copyNotice}</p>}
      <div className="row">
        <span className="muted">能力模式 / 策略</span>
        <span className="metric">{run.manifest?.capability_mode ?? '—'} · {run.manifest?.policy ?? '—'}</span>
      </div>
      {run.manifest?.followup_lineage && <div className="notice" style={{ marginTop: 6 }}>
        <div>自适应后继研究 · 父 Study <span className="code">{run.manifest.followup_lineage.parent_study_id}</span></div>
        <div className="muted" style={{ fontSize: 11 }}>
          新确认集 SHA-256：{run.manifest.followup_lineage.new_confirmation_sha256}
        </div>
        <div className="muted" style={{ fontSize: 11 }}>
          父研究证据仅作探索背景；当前结论范围仅限本 Study。
        </div>
      </div>}
      <div className="row">
        <span className="muted">重复单位 / 数量</span>
        <span className="metric">{run.manifest?.repeat_unit ?? 'train_seed'} · {run.manifest?.repeat_values?.length ?? 0}</span>
      </div>
      <div className="row">
        <span className="muted">预算（已花费 / 上限）</span>
        <span className="metric">
          {budget ? `${budget.spent.toPrecision(3)} / ${budget.cap}` : '—'}
          {budget ? ` · 可用 ${budget.available.toPrecision(3)}` : ''}
        </span>
      </div>
      {graph && (
        <div className={`notice ${graph.integrity.ok ? '' : 'err'}`} style={{ marginTop: 8 }}>
          <strong>实验溯源图：{graph.integrity.ok ? '完整' : '存在断链'}</strong>
          <span className="muted" style={{ marginLeft: 8 }}>
            {graph.nodes.length} 节点 · {graph.edges.length} 条关系
          </span>
          <div className="muted" style={{ marginTop: 4, fontSize: 12 }}>
            Git 锚点 {gitAnchored.length}/{codeRevisions.length}
            {dirtyAnchors.length ? `（其中 ${dirtyAnchors.length} 个源文件集偏离 HEAD）` : ''}
            {externalSources.length ? ` · 已验签外部源码 ${externalSources.length} 份` : ''}
          </div>
          {!graph.integrity.ok && (
            <div style={{ marginTop: 6, fontSize: 12 }}>
              {graph.integrity.issues.slice(0, 5).map((issue) => (
                <div key={`${issue.code}:${issue.entity_id}:${issue.reference ?? ''}`}>
                  <span className="code">{issue.code}</span> · {issue.entity_id}
                  {issue.reference ? ` → ${issue.reference}` : ''}
                  {issue.detail ? ` · ${issue.detail}` : ''}
                </div>
              ))}
              {graph.integrity.issues.length > 5 && (
                <div>另有 {graph.integrity.issues.length - 5} 项完整性问题</div>
              )}
            </div>
          )}
        </div>
      )}
      {codeRevisions.length > 0 && (
        <div style={{ marginTop: 8 }}>
          <div className="muted" style={{ fontSize: 12, marginBottom: 5 }}>不可变代码修订</div>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
            {codeRevisions.map((node) => (
              <span key={node.id} style={{ display: 'inline-flex', gap: 3 }}>
                <button className="mini" type="button" disabled={revisionLoading === node.id}
                        onClick={() => void openRevision(node.id)}>
                  {revisionLoading === node.id ? '读取中…' : node.id}
                </button>
                {node.source_control?.kind === 'git' && (
                  <button className="mini" type="button"
                          title={trustedLocal ? '创建隔离 detached worktree' : '需要 --trusted-local'}
                          disabled={!trustedLocal || worktreeBusy === node.id}
                          onClick={() => void createWorktree(node.id)}>隔离编辑</button>
                )}
              </span>
            ))}
          </div>
          {worktrees.filter((row) => row.research_run === run.run_dir && row.status !== 'removed').map((row) => (
            <div className="row" key={row.worktree_id} style={{ marginTop: 6 }}>
              <div>
                <span className="code">{row.worktree_id}</span> · {row.status}
                <div className="muted" style={{ fontSize: 11 }}>{row.path}</div>
                {row.error && <div className="err" style={{ fontSize: 11 }}>{row.error}</div>}
                {row.proposal_sha256 && <div className="muted" style={{ fontSize: 11 }}>提案 {row.proposal_sha256.slice(0, 12)}…</div>}
                {row.successor_revision_id && <div className="muted" style={{ fontSize: 11 }}>后继 {row.successor_revision_id}</div>}
                {row.execution_run_id && <div className="muted" style={{ fontSize: 11 }}>Run {row.execution_run_id}</div>}
                {row.execution_error && <div className="err" style={{ fontSize: 11 }}>{row.execution_error}</div>}
                {revisionJobs.filter((job) => job.worktree_id === row.worktree_id).map((job) => (
                  <div key={job.job_id} className="muted" style={{ fontSize: 11 }}>
                    Job {job.job_id} · {job.phase} · {job.progress}%
                    {job.cancel_requested ? ' · 正在请求取消' : ''}
                    {job.error ? ` · ${job.error}` : ''}
                  </div>
                ))}
              </div>
              <div style={{ display: 'flex', gap: 4 }}>
                {(row.status === 'active' || row.status === 'review_required') && (
                  <button className="mini" type="button" disabled={!trustedLocal || worktreeBusy === row.worktree_id}
                          onClick={() => void advanceWorktree(row)}>
                    {row.status === 'active' ? '冻结提案' : '批准为后继 revision'}
                  </button>
                )}
                {(row.status === 'submitted' || row.status === 'executing') && (
                  <button className="mini" type="button" disabled={!trustedLocal || worktreeBusy === row.worktree_id}
                          onClick={() => void executeWorktree(row)}>
                    {row.status === 'executing' ? '恢复执行' : '执行并独立评估'}
                  </button>
                )}
                {revisionJobs.filter((job) => job.worktree_id === row.worktree_id
                  && (job.status === 'queued' || job.status === 'running') && !job.cancel_requested).map((job) => (
                  <button key={job.job_id} className="mini" type="button"
                          disabled={!trustedLocal || worktreeBusy === row.worktree_id}
                          onClick={() => void cancelExecution(job)}>取消执行</button>
                ))}
                {(row.status === 'failed' || row.status === 'active' || row.status === 'review_required' || row.status === 'submitted'
                  || row.status === 'executed' || row.status === 'execution_failed'
                  || row.status === 'execution_cancelled') && (
                  <button className="mini" type="button" disabled={!trustedLocal || worktreeBusy === row.worktree_id}
                          onClick={() => void removeWorktree(row)}>{row.status === 'failed' ? '清理失败副本' : '移除'}</button>
                )}
              </div>
            </div>
          ))}
          {revisionError && <div className="notice err" style={{ marginTop: 6 }}>{revisionError}</div>}
          {revision && (
            <div className="box" style={{ marginTop: 8 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                <strong className="code">{revision.revision_id}</strong>
                <div style={{ display: 'flex', gap: 4 }}>
                  {trustedLocal && revision.diff_source === 'unavailable' && revision.parent_revision_id && (
                    <button className="mini" type="button" onClick={() => {
                      setRevisionLoading(revision.revision_id); setRevisionError(null)
                      void migrateRevisionDiff(revision.revision_id)
                        .then(setRevision).catch((error) => setRevisionError((error as Error).message))
                        .finally(() => setRevisionLoading(null))
                    }}>迁移旧 Diff</button>
                  )}
                  {trustedLocal && !revision.parent_revision_id && revision.diff !== null &&
                    revision.research_runs.includes(run.run_dir) &&
                    !revisionJobs.some((job) => job.revision_id === revision.revision_id) &&
                    !observations.some((observation) => observation.hypothesis_id === revision.hypothesis_id) && (
                    <button className="mini" type="button" disabled={revisionLoading === revision.revision_id}
                      onClick={() => void executeInitial(revision)}>确认并执行</button>
                  )}
                  <button className="mini" type="button" onClick={() => setRevision(null)}>关闭</button>
                </div>
              </div>
              <div className="muted" style={{ fontSize: 12, marginTop: 5 }}>
                manifest {revision.manifest_sha256.slice(0, 12)}… · 文件 {revision.files.length}
                {revision.parent_revision_id ? ` · parent ${revision.parent_revision_id}` : ''}
              </div>
              <div className="muted" style={{ fontSize: 12, marginTop: 3 }}>
                Diff 来源：{revision.diff_source === 'frozen_identity' ? '原始身份冻结'
                  : revision.diff_source === 'migrated_attestation'
                    ? `旧版本旁路证明 ${revision.diff_attestation_id ?? ''}` : '不可证明'}
              </div>
              <pre style={{ overflow: 'auto', maxHeight: 420, whiteSpace: 'pre',
                            lineHeight: 1.45, fontSize: 12, marginTop: 8 }}>
                {revision.diff === null
                  ? '历史 revision 没有可验证 Diff；禁止从当前工作目录推测。'
                  : revision.diff || '该 revision 是已注册源码的零差异快照。'}
              </pre>
              {revisionJobs.filter((job) => job.revision_id === revision.revision_id).map((job) =>
                <div className="notice" key={job.job_id}>
                  执行作业 {job.job_id} · {job.status} · {job.phase} · {job.progress}%
                  {job.error ? ` · ${job.error}` : ''}{job.run_id ? ` · Run ${job.run_id}` : ''}
                  {['queued', 'running'].includes(job.status) && trustedLocal &&
                    <button className="mini" type="button" onClick={() => void cancelExecution(job)}>取消执行</button>}
                </div>)}
            </div>
          )}
        </div>
      )}
      {budget && (
        <>
          <BudgetBar cap={budget.cap} spent={budget.spent} reserved={budget.reserved} available={budget.available} />
          <div style={{ display: 'flex', gap: 12 }}>
            <LegendDot color="var(--accent)">已花费 {budget.spent.toPrecision(3)}</LegendDot>
            <LegendDot color="var(--warn)">预留 {budget.reserved.toPrecision(3)}</LegendDot>
            <LegendDot color="var(--card-2)">可用 {budget.available.toPrecision(3)}</LegendDot>
          </div>
        </>
      )}

      </details>
      <details className="section research-records"><summary>假设、实验设计与修订 · {hypotheses.length} 个假设</summary>
      <h2 style={{ fontSize: 14, marginTop: 10 }}>假设（{hypotheses.length}）</h2>
      {hypotheses.length === 0 && <div className="notice">研究库中还没有假设。</div>}
      {hypotheses.map((h) => (
        <div className="row" key={h.entity_id}>
          <div>
            <div><span className="code">{h.entity_id}</span> · v{h.version} · {hypothesisStatusText(h.status, claims.find((claim) => claim.hypothesis_id === h.entity_id)?.scientific_status, labels.hypothesis?.[h.status] ?? h.status)}</div>
            <div style={{ fontSize: 13 }}>{h.mechanism}</div>
            <div className="muted" style={{ fontSize: 12 }}>
              适用：{h.applicability}｜预测 {h.predictions.length} 条｜证伪判据 {h.falsification.length} 条
            </div>
          </div>
        </div>
      ))}

      <h2 style={{ fontSize: 14, marginTop: 10 }}>实验设计（{run.designs?.length ?? 0}）</h2>
      {(run.designs ?? []).map((design) => {
        const job = designJobs.find((item) => item.design_id === design.entity_id
          && item.research_run === run.run_dir)
        return <div className="row" key={design.entity_id}>
          <div>
            <div><span className="code">{design.entity_id}</span> · {design.status} · {design.hypothesis_id}</div>
            {job && <div className="muted" style={{ fontSize: 11 }}>
              Job {job.job_id} · 第 {job.attempt} 次 · {job.status}{job.cancel_requested && job.status === 'running' ? '（停止中）' : ''}{job.observation_id ? ` · ${job.observation_id}` : ''}
              {job.error ? ` · ${job.error}` : ''}
            </div>}
          </div>
          {job && (job.status === 'queued' || job.status === 'running') && !job.cancel_requested &&
            <button className="mini" type="button" disabled={!trustedLocal || designBusy !== null}
                    onClick={() => void stopDesign(job)}>取消执行</button>}
          {job && job.status === 'cancelled' &&
            <button className="mini" type="button" disabled={!trustedLocal || designBusy !== null}
                    onClick={() => void retryDesign(job)}>重试执行</button>}
          <button className="mini" type="button" disabled={!trustedLocal || designBusy === design.entity_id}
                  title={trustedLocal ? '核对冻结设计和执行条件' : '需要 --trusted-local'}
                  onClick={() => void reviewDesign(design.entity_id)}>
            {designBusy === design.entity_id ? '核对中…' : '审查执行'}
          </button>
        </div>
      })}
      {designDetail && <div className="notice" style={{ marginTop: 8 }}>
        <div><strong>{designDetail.design_id}</strong> · Study v{designDetail.state_version}</div>
        <div className="muted" style={{ fontSize: 11 }}>设计摘要 {designDetail.design_sha256}</div>
        <div className="muted" style={{ fontSize: 12 }}>
          {designDetail.execution_readiness.registered_candidate_match
            ? `匹配预注册候选 ${designDetail.execution_readiness.registered_candidate_match}`
            : '未匹配预注册候选'}
        </div>
        {designDetail.execution_readiness.registered_design_reasons.length > 0 &&
          <div className="muted" style={{ fontSize: 11 }}>
            已注册候选执行入口缺口：{designDetail.execution_readiness.registered_design_reasons.join('、')}
          </div>}
        <div className="muted" style={{ fontSize: 11 }}>最终输入、评分器与沙箱门禁将在后台再次核对；此处不是执行成功保证。</div>
        <div style={{ display: 'flex', gap: 6, marginTop: 6 }}>
          <button className="mini" type="button"
                  disabled={designBusy !== null || designDetail.design.status !== 'frozen'
                    || !designDetail.hypothesis_version_matches
                    || !designDetail.execution_readiness.registered_design_route_ready}
                  onClick={() => void submitDesign(designDetail)}>确认并排队执行</button>
          <button className="mini" type="button" onClick={() => setDesignDetail(null)}>关闭</button>
        </div>
      </div>}
      {designError && <div className="notice err" style={{ marginTop: 6 }}>{designError}</div>}

      <h2 style={{ fontSize: 14, marginTop: 10 }}>修订（{revisions.length}）</h2>
      {revisions.length === 0 && <div className="muted" style={{ fontSize: 12 }}>尚无假设版本事件。</div>}
      {revisions.map((r) => (
        <div className="row" key={`${r.hypothesis_id}-v${r.version}`}>
          <div>
            <span className="code">{r.hypothesis_id}</span> v{r.version}
            {r.parent_version != null ? ` ← v${r.parent_version}` : ''}
          </div>
          <span className="metric" style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
            {labels.origin?.[r.origin] ?? ''} · seq {r.seq}
          </span>
        </div>
      ))}

      </details>
      <details className="section research-records"><summary>实验观察 · {observations.length} 条真实 Observation</summary>
      <h2 style={{ fontSize: 14, marginTop: 10 }}>观察（{observations.length}）</h2>
      {observations.length === 0 && <div className="muted" style={{ fontSize: 12 }}>尚无真实实验观察。推进研究后，执行结果会登记为 Observation。</div>}
      {observations.length > 0 && (
        <div style={{ marginBottom: 6 }}>
          <MetricBars
            points={observations.map((o): BarPoint => ({
              label: `${o.hypothesis_id} · ${o.scope}`,
              mean: o.value,
              std: o.uncertainty,
            }))}
          />
          <div className="muted" style={{ fontSize: 11 }}>条 = 观察值，须线 = ±不确定度（{observations[0]?.unit ?? ''}）。</div>
        </div>
      )}
      {observations.map((o) => (
        <div className="row" key={o.entity_id}>
          <div>
            <div><span className="code">{o.hypothesis_id}</span> · {o.scope}{onOpenResource && <button type="button" className="resource-inline" onClick={() => onOpenResource({ kind: 'observation', ref: o.entity_id, studyId: run.manifest?.study_id, title: o.entity_id })}>查看 Observation ↗</button>}</div>
            <div className="muted" style={{ fontSize: 12 }}>
              {o.value} {o.unit}｜不确定度 {o.uncertainty ?? '—'}｜run {o.run_id}｜{o.trust}
            </div>
          </div>
        </div>
      ))}

      </details>
      <details className="section research-records"><summary>决策记录 · {decisions.length} 条</summary>
      <h2 style={{ fontSize: 14, marginTop: 10 }}>决策（{decisions.length}）</h2>
      {decisions.length === 0 && <div className="muted" style={{ fontSize: 12 }}>尚无决策记录。</div>}
      {decisions.map((d) => (
        <div className="row" key={d.entity_id}>
          <div>
            <div>{labels.action?.[d.action] ?? ''} <span className="muted" style={{ fontSize: 12 }}>（基于状态 v{d.state_version}）</span></div>
            <div style={{ fontSize: 13 }}>{d.rationale}</div>
            <div className="muted" style={{ fontSize: 12 }}>
              证据 {d.observation_refs.length} 条｜{d.actor}{d.model ? ` · ${d.model}` : ''}
            </div>
          </div>
        </div>
      ))}

      </details>
      <h2 style={{ fontSize: 14, marginTop: 10 }}>范围限定结论（{claims.length}）</h2>
      {claims.length > 0 && <div style={{ marginBottom: 8 }}>
        <button className="mini" type="button" disabled={!onOpenResource}
          onClick={() => onOpenResource?.({ kind: 'evidence', studyId: run.manifest?.study_id, title: '研究证据' })}>在证据标签核验 ↗</button>
        {trustedLocal && <div className="fld" style={{ display: 'grid', gap: 6, marginTop: 8 }}>
          <div className="muted" style={{ fontSize: 12 }}>生成证据绑定草稿（自动包含全部 Claim；作者说明不经系统验证）</div>
          <input aria-label="草稿标题" value={draftTitle} maxLength={200}
                 onChange={(event) => setDraftTitle(event.target.value)} />
          <textarea aria-label="作者说明（可选）" placeholder="作者说明（可选；不能包含未绑定的数字结果）"
                    value={draftNote} maxLength={4000}
                    onChange={(event) => setDraftNote(event.target.value)} />
          <button className="mini" type="button" disabled={draftBusy || integrityLocked}
                  title={integrityLocked ? '研究完整性锁定，禁止保存绑定草稿' : undefined}
                  onClick={() => void submitBoundDraft()}>
            {draftBusy ? '正在生成并核验…' : '保存可审校草稿'}
          </button>
          {draftError && <div className="notice err">{draftError}</div>}
          {draftRows.length > 0 && <div className="muted" style={{ fontSize: 12 }}>
            已保存草稿：{draftRows.map((row, index) => <span key={row.draft_id} style={{ marginRight: 8 }}>
              {row.ok ? <button className="mini" type="button" disabled={draftBusy || !onOpenResource} title={row.draft_id}
                                 onClick={() => onOpenResource?.({ kind: 'manuscript', ref: row.draft_id, studyId: run.manifest?.study_id, title: '证据绑定稿件' })}>
                证据绑定稿件 {index + 1}</button>
                : <span title={row.reason}>稿件 {index + 1} 校验失败</span>}
            </span>)}
          </div>}
          {createdDraft && <div className="notice">
            {createdDraft.replayed ? '已核验现有草稿' : '已生成可审校草稿'} · {draftTitle}
            <div className="muted" style={{ fontSize: 11 }}>{createdDraft.flow_state === 'reviewed' ? '已登记人工审校' : '待人工审校'} · 证据绑定快照只读，不代表已投稿或发表。</div>
            {onOpenResource && <button type="button" className="mini" onClick={() => onOpenResource({ kind: 'manuscript', ref: createdDraft.draft_id, studyId: run.manifest?.study_id, title: '证据绑定稿件' })}>在工作标签中阅读 ↗</button>}
          </div>}
        </div>}
      </div>}
      {claims.length === 0 && <div className="muted" style={{ fontSize: 12 }}>
        尚无由独立确认观察和决策共同绑定的 Claim；开发集观察不能单独生成结论。
      </div>}
      {claims.map((claim) => (
        <div className="row" key={claim.entity_id}>
          <div>
            <div>{onOpenResource ? <button type="button" className="resource-inline" onClick={() => onOpenResource({ kind: 'claim', ref: claim.entity_id, studyId: run.manifest?.study_id, title: `${claim.metric} 结论` })} title={claim.entity_id}>{claim.metric} 结论 ↗</button> : <span>{claim.metric} 结论</span>} ·
              {scientificClaimLabel(claim)}</div>
            {claim.measurement_line && !claim.compiled_sentence?.includes(claim.measurement_line) && <div style={{ fontSize: 12 }}>{claim.measurement_line}</div>}
            {claim.conclusion_basis === 'locked_directional_claim'
              ? <div style={{ fontSize: 12 }}>科学状态以投影句为准。开发记录不作为支持依据。</div>
              : <div style={{ fontSize: 12 }}>
                {scientificClaimEffect(claim)} · 登记阈值 {JSON.stringify(claim.threshold ?? null)}
                {claim.ci95 && <> · 95% 区间 {JSON.stringify(claim.ci95)}</>}
              </div>}
            <div className="muted" style={{ fontSize: 12 }}>历史描述性阈值记录：{claim.descriptive_status ?? claim.status}，不作为科学支持判据。</div>
            {claim.slice_effects && claim.slice_effects.length > 0 && (
              <div style={{ fontSize: 12 }}>
                预注册切片：{claim.slice_effects.map((item) =>
                  `${item.slice_id} ${item.oriented_delta.toPrecision(5)}`).join(' · ')}
              </div>
            )}
            <p className="muted" style={{ fontSize: 12 }}>适用范围：{({ registered_independent_confirmation: '预注册独立确认范围', signed_external_confirmation: '外部签名确认范围', signed_external_scope_boundary: '外部签名边界确认范围' } as Record<string, string>)[claim.scope] ?? claim.scope ?? '未提供'}。不证明机制或域外泛化。</p>
            <details className="resource-technical"><summary>证据标识与技术记录</summary>
              <dl className="resource-facts"><div><dt>Claim</dt><dd><code>{claim.entity_id}</code></dd></div><div><dt>Observation</dt><dd><code>{claim.observation_refs.join('、')}</code></dd></div><div><dt>Decision</dt><dd><code>{claim.decision_id}</code></dd></div>{claim.receipt_sha256 && <div><dt>签名回执</dt><dd><code>{claim.receipt_sha256}</code> · 信任级别 {claim.trust}</dd></div>}</dl>
              <p className="muted">仅限本 Study 的预注册确认范围；同账户工程签名不等于机构独立复核。</p>
              <button type="button" className="mini" onClick={() => void copyClaimIdentity(claim.entity_id, claim.observation_refs, claim.decision_id)}>复制 Claim 与证据标识</button>
              {claimCopyNotice[claim.entity_id] && <p className="muted" role="status">{claimCopyNotice[claim.entity_id]}</p>}
            </details>
          </div>
        </div>
      ))}

      <details className="section research-records"><summary>策略反思 · {reflections.length} 条</summary>
      <h2 style={{ fontSize: 14, marginTop: 10 }}>反思（{reflections.length}）</h2>
      {reflections.length === 0 && (
        <div className="muted" style={{ fontSize: 12 }}>
          尚无策略反思记录。候选开发实验完成后，已接入的研究策略可写入反思；没有记录不表示实验失败。
        </div>
      )}
      {reflections.map((r) => (
        <div className="row" key={r.entity_id}>
          <div>
            <div>{labels.action?.[r.action] ?? ''}{r.next_hypothesis_id ? ` → ${r.next_hypothesis_id}` : ''}</div>
            <div style={{ fontSize: 13 }}>{r.rationale}</div>
            <div className="muted" style={{ fontSize: 12 }}>
              替代解释：{r.alternative_explanation}｜证据 {r.evidence_refs.length} 条｜{r.actor}{r.model ? ` · ${r.model}` : ''}
            </div>
          </div>
        </div>
      ))}
      </details>
    </div>
  )
}
