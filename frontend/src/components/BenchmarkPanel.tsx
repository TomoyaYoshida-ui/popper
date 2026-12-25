import { useEffect, useState } from 'react'
import {
  createBenchmark,
  fetchBenchmarkJob,
  fetchBenchmarkJobs,
  type BenchmarkDetail,
  type BenchmarkJob,
} from '../api'
import { useConfirmation } from './ConfirmProvider'

export function BenchmarkPanel({ workspaceKey, trustedLocal }: { workspaceKey: string | null; trustedLocal: boolean }) {
  const confirmation = useConfirmation()
  const [runName, setRunName] = useState(() => `benchmark-${Date.now()}`)
  const [requestKey, setRequestKey] = useState(() => crypto.randomUUID())
  const [jobs, setJobs] = useState<BenchmarkJob[]>([])
  const [integrityError, setIntegrityError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<BenchmarkDetail | null>(null)
  const reload = async () => {
    const payload = await fetchBenchmarkJobs()
    setJobs(payload.jobs)
    setIntegrityError(payload.integrity.ok ? null : payload.integrity.reason ?? '作业审计链失败')
  }
  useEffect(() => {
    let alive = true
    setJobs([]); setDetail(null); setError(null)
    fetchBenchmarkJobs().then((payload) => {
      if (alive) {
        setJobs(payload.jobs)
        setIntegrityError(payload.integrity.ok ? null : payload.integrity.reason ?? '作业审计链失败')
      }
    }).catch((cause) => { if (alive) setError((cause as Error).message) })
    return () => { alive = false }
  }, [workspaceKey])
  useEffect(() => {
    if (!jobs.some((job) => job.status === 'queued' || job.status === 'running')) return
    const timer = window.setInterval(() => {
      void reload().catch((cause) => setError((cause as Error).message))
    }, 1500)
    return () => window.clearInterval(timer)
  }, [jobs])
  const start = async () => {
    if (!await confirmation({ title: '运行跨领域基准', description: '将在当前工作区执行受信任的内置 ODE 与排序吞吐代码，并创建新的基准目录；不调用模型。', details: [{ label: '运行名称', value: runName.trim() }], confirmLabel: '运行基准' })) return
    setBusy(true); setError(null)
    try {
      const job = await createBenchmark(runName.trim(), requestKey)
      setJobs((rows) => [...rows.filter((row) => row.job_id !== job.job_id), job])
      setRunName(`benchmark-${Date.now()}`)
      setRequestKey(crypto.randomUUID())
    } catch (cause) { setError((cause as Error).message) }
    finally { setBusy(false) }
  }
  const open = async (jobId: string) => {
    setBusy(true); setError(null)
    try { setDetail(await fetchBenchmarkJob(jobId)) }
    catch (cause) { setError((cause as Error).message) }
    finally { setBusy(false) }
  }
  return <div className="section box">
    <h2 style={{ fontSize: 16 }}>跨领域内核基准</h2>
    <p className="muted" style={{ fontSize: 12 }}>
      离线运行 ODE 与排序吞吐；只衡量这台机器上的 Research Kernel 流程，不是模型能力排名。
      否定或零 Claim 也会如实保留。
    </p>
    {trustedLocal && <div className="fld" style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
      <input aria-label="基准运行名称" value={runName} maxLength={64}
             onChange={(event) => { setRunName(event.target.value); setRequestKey(crypto.randomUUID()) }} />
      <button className="mini" type="button" disabled={busy || !runName.trim()}
              onClick={() => void start()}>{busy ? '请稍候…' : '运行基准'}</button>
    </div>}
    {!trustedLocal && <div className="muted" style={{ fontSize: 12 }}>启动工作台时使用 --trusted-local 才能运行；已保存报告仍可查看。</div>}
    {integrityError && <div className="notice err">基准 Job 审计失败：{integrityError}</div>}
    {error && <div className="notice err">{error}</div>}
    {jobs.map((job) => <div className="row" key={job.job_id}>
      <div><span className="code">{job.job_id}</span> · {job.status} · {job.output_dir}
        {job.error && <div className="muted" style={{ fontSize: 12 }}>{job.error}</div>}
      </div>
      <button className="mini" type="button" disabled={busy || !!integrityError}
              onClick={() => void open(job.job_id)}>查看报告</button>
    </div>)}
    {detail && <div className="notice" style={{ marginTop: 8 }}>
      <div>Job {detail.job.job_id} · {detail.job.status} · {detail.verification?.ok ? '原始证据重验通过' : '尚无通过重验的完整报告'}</div>
      {(detail.report?.cases ?? []).map((item) => <div key={item.case} style={{ marginTop: 6 }}>
        {item.case} · {item.status} · {item.wall_seconds}s
        {item.summary && <> · {item.summary.study_status} · {item.summary.metric} ·
          Claim {item.summary.claims.length} 条 · 预算 {item.summary.budget_spent}</>}
        {item.error && <div className="notice err">{item.error}</div>}
      </div>)}
      <div className="muted" style={{ fontSize: 11 }}>耗时仅描述当前宿主；不代表独立科学复核。原始目录：{detail.job.output_dir}</div>
    </div>}
  </div>
}
