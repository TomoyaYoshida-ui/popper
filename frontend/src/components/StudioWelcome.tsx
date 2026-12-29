import { useRef, useState } from 'react'
import type { StudioConfig, StudioPreset } from '../apiStudio'
import { WorkbenchIcon, type WorkbenchIconKind } from './WorkbenchIcon'

export type StudioWelcomeProps = {
  config: StudioConfig | null
  busy?: boolean
  error?: string | null
  onLaunch: (input: { prompt: string; preset: StudioPreset; repo_path?: string | null }) => void
  onOpenModelConfig: () => void
}

const PRESETS: Array<{
  preset: StudioPreset
  icon: WorkbenchIconKind
  tag: string
  title: string
  description: string
  prompt: string
  meta: string
}> = [
  {
    preset: 'henon_heiles',
    icon: 'mechanism',
    tag: '物理动力学 · 端到端实跑',
    title: 'Hénon–Heiles 辛结构验证',
    description: '索引 5 篇真实 arXiv 论文，预注册后在隔离沙箱对比 RK4 与 Yoshida-4 并编译带证明论文。',
    prompt: '验证辛积分器（Yoshida-4）相比 RK4 与 Euler 在 Hénon–Heiles 哈密顿系统长时能量漂移与相空间保体积上的因果机理，并编译带证明论文。',
    meta: '文献 · 辩论 · 沙箱实验 · 论文',
  },
  {
    preset: 'llm_self_correction',
    icon: 'graph',
    tag: 'AI 推理争议 · 文献与红队',
    title: 'LLM 自我纠错文献争议',
    description: '索引 5 篇真实自我纠错论文，抽取跨论文矛盾、拦截幻觉引用并组织五角色学术辩论。',
    prompt: '梳理 LLM 无需外部反馈的自我纠错（Intrinsic Self-Correction）文献分歧，识别可证伪实验缺口并由红队审视统计阈值。',
    meta: '文献图谱 · 矛盾抽取 · 学术辩论',
  },
  {
    preset: 'local_repo',
    icon: 'files',
    tag: '本地代码库 · 只读接管',
    title: '接管本地科研代码库',
    description: '选择任意本地科研代码目录，只读分析实验入口与评估脚本，起草预注册研究计划。',
    prompt: '分析当前本地科研代码库的基线模型与评估协议，提出一条可证伪改进假说并起草预注册研究章程。',
    meta: '原生目录选择 · 严守保留集',
  },
]

export function StudioWelcome({
  config,
  busy = false,
  error = null,
  onLaunch,
  onOpenModelConfig,
}: StudioWelcomeProps) {
  const [prompt, setPrompt] = useState('')
  const [repoPath, setRepoPath] = useState('')
  const [showRepoInput, setShowRepoInput] = useState(false)
  const composing = useRef(false)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const isDesktop = typeof window !== 'undefined' && Boolean(window.popperDesktop?.isDesktop)

  const pickDirectory = async () => {
    if (typeof window !== 'undefined' && window.popperDesktop?.selectDirectory) {
      try {
        const result = await window.popperDesktop.selectDirectory({
          title: '选择本地科研代码目录',
          defaultPath: repoPath.trim() || undefined,
        })
        if (!result.canceled && result.path) {
          setRepoPath(result.path)
          setShowRepoInput(true)
        }
        return
      } catch {
        /* Fall back to inline text input. */
      }
    }
    setShowRepoInput((prev) => !prev)
  }

  const submitCustom = () => {
    const text = prompt.trim()
    if (!text || busy) return
    const trimmedRepo = repoPath.trim()
    onLaunch({
      prompt: text,
      preset: trimmedRepo ? 'local_repo' : 'custom',
      repo_path: trimmedRepo || null,
    })
  }

  const launchPreset = async (item: (typeof PRESETS)[number]) => {
    if (busy) return
    if (item.preset === 'local_repo' && !repoPath.trim()) {
      if (typeof window !== 'undefined' && window.popperDesktop?.selectDirectory) {
        try {
          const picked = await window.popperDesktop.selectDirectory({ title: '选择要接管的本地科研代码库' })
          if (!picked.canceled && picked.path) {
            setRepoPath(picked.path)
            onLaunch({ prompt: item.prompt, preset: 'local_repo', repo_path: picked.path })
            return
          }
          return
        } catch {
          /* Fall back to inline prompt/path input. */
        }
      }
      setShowRepoInput(true)
      setPrompt(item.prompt)
      textareaRef.current?.focus()
      return
    }
    onLaunch({
      prompt: item.prompt,
      preset: item.preset,
      repo_path: repoPath.trim() || null,
    })
  }

  const connected = config?.mode === 'llm_connected'

  return (
    <section className="studio-welcome" aria-label="开始新研究">
      <div className="studio-welcome-inner">
        <header className="studio-welcome-head">
          <div className="studio-welcome-orbit" aria-hidden="true">
            <WorkbenchIcon kind="orbit" />
          </div>
          <h1>你想探索什么科学问题？</h1>
          <p>
            提出可证伪假说、接管本地实验仓库，或一键运行真实端到端科学验证。评估器与确认集全程密封，每个数字均可回溯至原始观测。
          </p>
        </header>

        <div className="studio-launch-composer">
          <textarea
            ref={textareaRef}
            aria-label="输入研究问题"
            rows={3}
            value={prompt}
            disabled={busy}
            placeholder="描述你想验证的科学假说、待复现论文，或直接点击下方示例实时启动…"
            onChange={(event) => setPrompt(event.target.value)}
            onCompositionStart={() => { composing.current = true }}
            onCompositionEnd={() => { composing.current = false }}
            onKeyDown={(event) => {
              if (
                event.key === 'Enter' &&
                !event.shiftKey &&
                !event.nativeEvent.isComposing &&
                !composing.current
              ) {
                event.preventDefault()
                submitCustom()
              }
            }}
          />

          {(showRepoInput || repoPath) && (
            <div className="studio-repo-bar">
              <WorkbenchIcon kind="files" />
              <input
                aria-label="本地代码库路径"
                value={repoPath}
                disabled={busy}
                placeholder="输入本地科研仓库绝对路径（可选）…"
                onChange={(event) => setRepoPath(event.target.value)}
              />
              {repoPath && (
                <button
                  type="button"
                  className="icon-button"
                  aria-label="清除代码库路径"
                  onClick={() => setRepoPath('')}
                >
                  <WorkbenchIcon kind="close" />
                </button>
              )}
            </div>
          )}

          <div className="studio-composer-bar">
            <button
              type="button"
              className="studio-pill-btn"
              disabled={busy}
              onClick={() => { void pickDirectory() }}
            >
              <WorkbenchIcon kind="files" />
              {repoPath ? '切换代码库' : isDesktop ? '选择本地文件夹' : '关联本地目录'}
            </button>

            <button type="button" className="studio-pill-btn" onClick={onOpenModelConfig}>
              <span className={`studio-model-dot ${connected ? 'connected' : ''}`} aria-hidden="true" />
              {connected ? `${config?.model || 'LLM 已连接'}` : '本地确定性引擎 · 配置模型'}
            </button>

            <button
              type="button"
              className="studio-launch-send"
              disabled={busy || !prompt.trim()}
              onClick={submitCustom}
            >
              <span>{busy ? '正在启动…' : '开始研究'}</span>
              <WorkbenchIcon kind="arrowUp" />
            </button>
          </div>
        </div>

        {error && <div className="notice err" role="alert">{error}</div>}

        <div className="studio-presets-grid" aria-label="一键实时研究示例">
          {PRESETS.map((item) => (
            <button
              key={item.preset}
              type="button"
              className="studio-preset-card"
              disabled={busy}
              onClick={() => { void launchPreset(item) }}
            >
              <div className="studio-preset-head">
                <span className="studio-preset-icon" aria-hidden="true">
                  <WorkbenchIcon kind={item.icon} />
                </span>
                <span className="studio-preset-tag">{item.tag}</span>
              </div>
              <strong>{item.title}</strong>
              <p>{item.description}</p>
              <span className="studio-preset-foot">
                <span>{item.meta}</span>
                <WorkbenchIcon kind="arrowOut" />
              </span>
            </button>
          ))}
        </div>
      </div>
    </section>
  )
}
