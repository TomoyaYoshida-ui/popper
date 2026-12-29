import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  approveStudioSession,
  createStudioSession,
  fetchStudioConfig,
  fetchStudioSession,
  fetchStudioSessions,
  humanizeStatus,
  isStudioSnapshot,
  postStudioMessage,
  subscribeStudioSession,
  type StudioActionKind,
  type StudioArtifactTab,
  type StudioConfig,
  type StudioEvent,
  type StudioPreset,
  type StudioSessionMeta,
  type StudioSessionSnapshot,
} from '../apiStudio'
import type { InspectorItem, WorkbenchTheme } from '../workbench'
import { CommandPalette, type CommandItem } from './CommandPalette'
import { InspectorDrawer } from './InspectorDrawer'
import { ModelConfigModal } from './ModelConfigModal'
import { PanelBoundary } from './PanelBoundary'
import { SettingsMenu } from './SettingsMenu'
import { StudioArtifactCanvas } from './StudioArtifactCanvas'
import { StudioStream } from './StudioStream'
import { StudioWelcome } from './StudioWelcome'
import { WorkbenchIcon } from './WorkbenchIcon'

export type StudioAppProps = {
  onOpenLegacyAudit?: () => void
}

const TITLEBAR_THEMES: Record<string, { color: string; symbolColor: string; height: number }> = {
  cool: { color: '#0e1117', symbolColor: '#9aa7bc', height: 42 },
  warm: { color: '#151413', symbolColor: '#aba398', height: 42 },
  bright: { color: '#f4f5f7', symbolColor: '#4b5563', height: 42 },
  light: { color: '#f2eee6', symbolColor: '#504941', height: 42 },
}

const TERMINAL_STATUSES = new Set(['completed', 'stopped', 'failed', 'rejected'])

function currentThemeKey(): string {
  if (typeof document === 'undefined') return 'cool'
  return document.documentElement.getAttribute('data-theme') || 'warm'
}

function syncDesktopTitlebar() {
  if (typeof window === 'undefined' || !window.popperDesktop?.setTitleBarTheme) return
  const palette = TITLEBAR_THEMES[currentThemeKey()] ?? TITLEBAR_THEMES.cool
  void window.popperDesktop.setTitleBarTheme(palette).catch(() => undefined)
}

function tabForEvent(type: string): StudioArtifactTab | null {
  if (type === 'literature_ready' || type === 'approval_required') return 'literature'
  if (type === 'experiment_ready') return 'experiment'
  if (type === 'mechanism_ready') return 'mechanism'
  if (type === 'paper_ready') return 'paper'
  return null
}

function defaultTabForArtifacts(artifacts: StudioSessionSnapshot['artifacts'] | undefined): StudioArtifactTab {
  if (!artifacts) return 'literature'
  if (artifacts.paper) return 'paper'
  if (artifacts.mechanism) return 'mechanism'
  if (artifacts.experiment) return 'experiment'
  return 'literature'
}

function mergeEvent(list: StudioEvent[], incoming: StudioEvent): StudioEvent[] {
  const safe = Array.isArray(list) ? list : []
  if (safe.some((item) => item?.seq === incoming.seq && item?.type === incoming.type)) {
    return safe
  }
  return [...safe, incoming].sort((a, b) => a.seq - b.seq)
}

export function StudioApp({ onOpenLegacyAudit }: StudioAppProps) {
  const isDesktop = typeof window !== 'undefined' && Boolean(window.popperDesktop?.isDesktop)
  const [viewportWidth, setViewportWidth] = useState(() =>
    typeof window === 'undefined' ? 1440 : window.innerWidth,
  )
  const [sidebarMode, setSidebarMode] = useState<'expanded' | 'compact' | 'hidden'>(() =>
    typeof window === 'undefined' ? 'expanded' : window.innerWidth > 960 ? 'expanded' : 'hidden',
  )
  const [config, setConfig] = useState<StudioConfig | null>(null)
  const [sessions, setSessions] = useState<StudioSessionMeta[]>([])
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null)
  const [snapshot, setSnapshot] = useState<StudioSessionSnapshot | null>(null)
  const [canvasOpen, setCanvasOpen] = useState(false)
  const [canvasTab, setCanvasTab] = useState<StudioArtifactTab>('literature')
  const [inspectorItem, setInspectorItem] = useState<InspectorItem | null>(null)
  const [modelModalOpen, setModelModalOpen] = useState(false)
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [launching, setLaunching] = useState(false)
  const [approving, setApproving] = useState(false)
  const [sending, setSending] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const activeIdRef = useRef<string | null>(null)
  activeIdRef.current = activeSessionId
  const userPinnedTabRef = useRef(false)
  const seenArtifactTabsRef = useRef<Set<StudioArtifactTab>>(new Set())
  const activeStatusRef = useRef<string>('running')
  activeStatusRef.current = snapshot?.session?.status ?? 'running'

  // Track viewport width to auto-compact left sidebar on < 1480px when Artifact Canvas opens
  useEffect(() => {
    if (typeof window === 'undefined') return
    const onResize = () => setViewportWidth(window.innerWidth)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  useEffect(() => {
    if (canvasOpen && viewportWidth < 1480 && sidebarMode === 'expanded') {
      setSidebarMode('compact')
    }
  }, [canvasOpen, viewportWidth])

  // Sync Electron native Windows titlebar overlay colors whenever theme changes
  useEffect(() => {
    syncDesktopTitlebar()
    if (typeof document === 'undefined' || typeof MutationObserver === 'undefined') return
    const observer = new MutationObserver(() => syncDesktopTitlebar())
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    return () => observer.disconnect()
  }, [])

  // Global keyboard shortcuts (Ctrl/Cmd+K command palette, Ctrl/Cmd+B sidebar, Alt+N new research)
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setPaletteOpen((open) => !open)
        return
      }
      if (
        (event.ctrlKey || event.metaKey) &&
        event.key.toLowerCase() === 'b' &&
        !target?.closest('textarea,input,[contenteditable]')
      ) {
        event.preventDefault()
        setSidebarMode((mode) => (mode === 'expanded' ? 'compact' : 'expanded'))
        return
      }
      if (event.altKey && event.key.toLowerCase() === 'n') {
        event.preventDefault()
        setActiveSessionId(null)
        setSnapshot(null)
        setCanvasOpen(false)
        setInspectorItem(null)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const loadConfig = useCallback(async () => {
    try {
      const next = await fetchStudioConfig()
      setConfig(next)
    } catch {
      /* Studio config endpoint may be unavailable during standalone tests. */
    }
  }, [])

  const loadSessions = useCallback(async () => {
    try {
      const list = await fetchStudioSessions()
      setSessions(Array.isArray(list) ? list : [])
    } catch {
      /* Graceful fallback when studio backend is offline. */
    }
  }, [])

  useEffect(() => {
    void loadConfig()
    void loadSessions()
  }, [loadConfig, loadSessions])

  const applySnapshot = useCallback((next: unknown): next is StudioSessionSnapshot => {
    if (!isStudioSnapshot(next)) return false
    const normalized: StudioSessionSnapshot = {
      schema_version: next.schema_version,
      session: next.session,
      events: Array.isArray(next.events) ? next.events : [],
      artifacts: next.artifacts && typeof next.artifacts === 'object' ? next.artifacts : {},
    }
    setSnapshot(normalized)
    setSessions((prev) => {
      const exists = prev.some((s) => s.session_id === normalized.session.session_id)
      if (!exists) return [normalized.session, ...prev]
      return prev.map((s) => (s.session_id === normalized.session.session_id ? normalized.session : s))
    })
    return true
  }, [])

  const refreshSnapshot = useCallback(async (id: string, selectInitialTab = false) => {
    try {
      const next = await fetchStudioSession(id)
      if (activeIdRef.current !== id) return
      if (applySnapshot(next) && selectInitialTab && !userPinnedTabRef.current) {
        const chosen = defaultTabForArtifacts(next.artifacts)
        if (next.artifacts?.literature) seenArtifactTabsRef.current.add('literature')
        if (next.artifacts?.experiment) seenArtifactTabsRef.current.add('experiment')
        if (next.artifacts?.mechanism) seenArtifactTabsRef.current.add('mechanism')
        if (next.artifacts?.paper) seenArtifactTabsRef.current.add('paper')
        setCanvasTab(chosen)
      }
    } catch (cause) {
      if (activeIdRef.current === id) setError((cause as Error).message)
    }
  }, [applySnapshot])

  const shouldStream = Boolean(
    activeSessionId && (!snapshot?.session || !TERMINAL_STATUSES.has(snapshot.session.status)),
  )

  // Hydrate snapshot when switching sessions
  useEffect(() => {
    if (!activeSessionId) return
    userPinnedTabRef.current = false
    seenArtifactTabsRef.current = new Set()
    void refreshSnapshot(activeSessionId, true)
  }, [activeSessionId, refreshSnapshot])

  // Subscribe to live SSE stream ONLY while the active session is still non-terminal
  useEffect(() => {
    if (!activeSessionId || !shouldStream) return
    let alive = true

    const unsubscribe = subscribeStudioSession(
      activeSessionId,
      (ev) => {
        if (!alive || activeIdRef.current !== activeSessionId) return
        setSnapshot((prev) => {
          if (!prev?.session || prev.session.session_id !== activeSessionId) return prev
          const nextEvents = mergeEvent(prev.events, ev)
          const nextSession = { ...prev.session }
          if (ev.type === 'approval_required') nextSession.status = 'awaiting_approval'
          else if (ev.type === 'approval_resolved') {
            const approved = ev.data?.approved !== false
            nextSession.status = approved ? 'running' : 'stopped'
          } else if (ev.type === 'session_completed') nextSession.status = 'completed'
          else if (ev.type === 'error') nextSession.status = 'failed'
          else if (ev.type === 'step_started') {
            nextSession.status = 'running'
            if (ev.title || ev.step) nextSession.current_step = ev.title || ev.step || null
          }
          return { ...prev, session: nextSession, events: nextEvents }
        })

        // ONLY auto-select a tab if the user has NOT manually clicked a tab
        // AND this artifact tab is arriving for the first time during an active run!
        const autoTab = tabForEvent(ev.type)
        if (
          autoTab &&
          !userPinnedTabRef.current &&
          !seenArtifactTabsRef.current.has(autoTab) &&
          !TERMINAL_STATUSES.has(activeStatusRef.current)
        ) {
          seenArtifactTabsRef.current.add(autoTab)
          setCanvasTab(autoTab)
          setCanvasOpen(true)
        }

        if (
          [
            'literature_ready',
            'approval_required',
            'approval_resolved',
            'experiment_ready',
            'mechanism_ready',
            'paper_ready',
            'assistant_message',
            'session_completed',
            'error',
          ].includes(ev.type)
        ) {
          void refreshSnapshot(activeSessionId, false)
        }
      },
      () => {
        /* SSE closed or reconnecting; keep hydrated snapshot intact. */
      },
    )

    return () => {
      alive = false
      unsubscribe()
    }
  }, [activeSessionId, shouldStream, refreshSnapshot])

  const handleLaunch = async (input: {
    prompt: string
    preset: StudioPreset
    repo_path?: string | null
  }) => {
    if (launching) return
    setLaunching(true)
    setError(null)
    try {
      const created = await createStudioSession(input)
      if (!isStudioSnapshot(created)) {
        throw new Error('创建研究会话响应格式异常，请重试。')
      }
      userPinnedTabRef.current = false
      seenArtifactTabsRef.current = new Set()
      applySnapshot(created)
      setActiveSessionId(created.session.session_id)
      setCanvasOpen(true)
      setCanvasTab('literature')
      setInspectorItem(null)
    } catch (cause) {
      setError((cause as Error).message)
    } finally {
      setLaunching(false)
    }
  }

  const handleSelectSession = (id: string) => {
    setError(null)
    setInspectorItem(null)
    userPinnedTabRef.current = false
    seenArtifactTabsRef.current = new Set()
    setActiveSessionId(id)
    setCanvasOpen(true)
  }

  const handleNewResearch = () => {
    setError(null)
    setActiveSessionId(null)
    setSnapshot(null)
    setCanvasOpen(false)
    setInspectorItem(null)
    userPinnedTabRef.current = false
    seenArtifactTabsRef.current = new Set()
    if (viewportWidth >= 1120) setSidebarMode('expanded')
  }

  const handleUserTabChange = useCallback((tab: StudioArtifactTab) => {
    userPinnedTabRef.current = true
    setCanvasTab(tab)
    setCanvasOpen(true)
  }, [])

  const handleApprove = async (approved: boolean, note?: string) => {
    if (!activeSessionId || approving) return
    setApproving(true)
    setError(null)
    try {
      const res = await approveStudioSession(activeSessionId, { approved, note })
      if (!applySnapshot(res)) {
        // Backend returns { session_id, approved, note }; optimistically advance status & refresh safely!
        setSnapshot((prev) =>
          prev?.session
            ? {
                ...prev,
                session: {
                  ...prev.session,
                  status: approved ? 'running' : 'stopped',
                },
              }
            : prev,
        )
        void refreshSnapshot(activeSessionId, false)
      }
      void loadSessions()
    } catch (cause) {
      setError((cause as Error).message)
    } finally {
      setApproving(false)
    }
  }

  const handleSendMessage = async (text: string, action: StudioActionKind = 'ask') => {
    if (!activeSessionId || sending) return
    setSending(true)
    setError(null)
    try {
      const res = await postStudioMessage(activeSessionId, { text, action })
      if (!applySnapshot(res)) {
        await refreshSnapshot(activeSessionId, false)
      }
      if (action === 'verify_paper' || action === 'peer_review') {
        handleUserTabChange('paper')
      }
    } catch (cause) {
      setError((cause as Error).message)
    } finally {
      setSending(false)
    }
  }

  const handleCanvasAction = async (action: StudioActionKind, customText?: string) => {
    const label =
      customText?.trim() ||
      (action === 'verify_paper'
        ? '重新执行离线论文验真并报告结果'
        : action === 'peer_review'
          ? '触发红队对抗审稿并列出潜在漏洞'
          : '总结当前研究产物与证据链')
    await handleSendMessage(label, action)
  }

  const switchTheme = useCallback((theme: WorkbenchTheme) => {
    window.dispatchEvent(new CustomEvent('popper:theme-change', { detail: theme }))
  }, [])

  const commandItems = useMemo<CommandItem[]>(() => {
    const items: CommandItem[] = [
      {
        id: 'studio-new',
        label: '新建研究会话',
        category: 'Action',
        keywords: ['new', 'research', '新研究'],
        shortcut: 'Alt N',
        run: handleNewResearch,
      },
      {
        id: 'studio-model',
        label: '打开模型与 API 配置',
        category: 'Action',
        keywords: ['model', 'llm', 'api', 'key', '模型'],
        run: () => setModelModalOpen(true),
      },
    ]

    if (activeSessionId) {
      items.push(
        {
          id: 'tab-lit',
          label: '证据画布：综述与假说',
          category: 'Mode',
          keywords: ['literature', 'charter', '文献', '综述'],
          run: () => handleUserTabChange('literature'),
        },
        {
          id: 'tab-exp',
          label: '证据画布：实验与代码',
          category: 'Mode',
          keywords: ['experiment', 'chart', 'diff', '实验', '代码'],
          run: () => handleUserTabChange('experiment'),
        },
        {
          id: 'tab-mech',
          label: '证据画布：机理验证',
          category: 'Mode',
          keywords: ['mechanism', 'dag', 'causal', '机理', '因果'],
          run: () => handleUserTabChange('mechanism'),
        },
        {
          id: 'tab-paper',
          label: '证据画布：论文与证明',
          category: 'Mode',
          keywords: ['paper', 'latex', 'proof', '论文', '证明'],
          run: () => handleUserTabChange('paper'),
        },
      )
    }

    for (const s of sessions) {
      if (!s?.session_id) continue
      items.push({
        id: `session-${s.session_id}`,
        label: s.title || s.prompt?.slice(0, 48) || s.session_id,
        category: 'Study',
        hint: humanizeStatus(s.status),
        keywords: [s.preset ?? '', s.prompt ?? ''],
        run: () => handleSelectSession(s.session_id),
      })
    }

    if (onOpenLegacyAudit) {
      items.push({
        id: 'open-legacy-audit',
        label: '切换到专业审计台（底层研究工作台）',
        category: 'Mode',
        keywords: ['audit', 'legacy', 'workbench', '审计'],
        run: onOpenLegacyAudit,
      })
    }

    items.push(
      { id: 'theme-cool', label: '外观主题：Obsidian 冷黑', category: 'Theme', keywords: ['dark', 'cool'], run: () => switchTheme('cool') },
      { id: 'theme-warm', label: '外观主题：Carbon 暖黑', category: 'Theme', keywords: ['dark', 'warm'], run: () => switchTheme('warm') },
      { id: 'theme-bright', label: '外观主题：Porcelain 纯白', category: 'Theme', keywords: ['light', 'bright'], run: () => switchTheme('bright') },
      { id: 'theme-light', label: '外观主题：Paper 象牙白', category: 'Theme', keywords: ['light', 'paper'], run: () => switchTheme('light') },
    )

    return items
  }, [activeSessionId, sessions, onOpenLegacyAudit, switchTheme, handleUserTabChange])

  const connected = config?.mode === 'llm_connected'
  const activeSession = snapshot?.session ?? null
  const activeTitle = activeSession?.title || activeSession?.prompt?.slice(0, 42)
  const sidebarVisible = sidebarMode !== 'hidden'
  const sidebarCompact = sidebarMode === 'compact'

  const cycleSidebar = () => {
    if (viewportWidth <= 860) {
      setSidebarMode((mode) => (mode === 'hidden' ? 'expanded' : 'hidden'))
    } else {
      setSidebarMode((mode) => (mode === 'expanded' ? 'compact' : 'expanded'))
    }
  }

  return (
    <div className={`studio-shell ${isDesktop ? 'is-desktop' : ''}`}>
      <header className="studio-topbar">
        <button
          type="button"
          className="icon-button"
          title={sidebarMode === 'expanded' ? '折叠研究列表 (Ctrl+B)' : '展开研究列表 (Ctrl+B)'}
          aria-label={sidebarMode === 'expanded' ? '收起研究列表' : '展开研究列表'}
          onClick={cycleSidebar}
        >
          <WorkbenchIcon kind="sidebar" />
        </button>

        <button
          type="button"
          className="studio-brand"
          title="返回 Popper 启动页"
          onClick={handleNewResearch}
        >
          <span className="studio-brand-mark" aria-hidden="true">P</span>
          <span>Popper</span>
        </button>

        {activeTitle && (
          <>
            <span className="studio-topbar-sep" aria-hidden="true">/</span>
            <span className="studio-topbar-title" title={activeSession?.prompt}>{activeTitle}</span>
          </>
        )}

        <div className="studio-topbar-center">
          <div className="studio-shield-pill" aria-label="单科学权威与确认集密封保护">
            <span className="studio-shield-dot" aria-hidden="true" />
            <span>单科学权威 · 确认集密封</span>
          </div>
        </div>

        <div className="studio-topbar-actions">
          <button
            type="button"
            className="studio-top-btn"
            onClick={() => setModelModalOpen(true)}
          >
            <span className={`studio-model-dot ${connected ? 'connected' : ''}`} aria-hidden="true" />
            <span>模型配置</span>
          </button>

          {activeSession && (
            <button
              type="button"
              className={`studio-top-btn ${canvasOpen ? 'active' : ''}`}
              aria-pressed={canvasOpen}
              onClick={() => setCanvasOpen((open) => !open)}
            >
              <WorkbenchIcon kind="inspector" />
              <span>证据画布</span>
            </button>
          )}

          <button
            type="button"
            className="studio-top-btn studio-cmd-btn"
            aria-label="打开命令面板"
            onClick={() => setPaletteOpen(true)}
          >
            <WorkbenchIcon kind="search" />
            <kbd>⌘K</kbd>
          </button>

          {onOpenLegacyAudit && (
            <button
              type="button"
              className="studio-top-btn"
              title="打开完整底层审计工作台"
              onClick={onOpenLegacyAudit}
            >
              <span>专业审计台</span>
            </button>
          )}
        </div>
      </header>

      <div className="studio-body">
        {sidebarVisible && (
          <aside
            className={`studio-sidebar ${sidebarCompact ? 'compact' : ''}`}
            aria-label="研究会话列表"
          >
            <button
              type="button"
              className="studio-new-btn"
              title="新建研究 (Alt N)"
              aria-label="新研究"
              onClick={handleNewResearch}
            >
              <WorkbenchIcon kind="plus" />
              {!sidebarCompact && (
                <>
                  <span>新研究</span>
                  <kbd>Alt N</kbd>
                </>
              )}
            </button>

            <div className="studio-session-list">
              {!sidebarCompact && <div className="studio-sidebar-label">研究记录</div>}
              {sessions.length === 0 ? (
                !sidebarCompact && (
                  <div className="studio-sidebar-empty">
                    还没有研究会话。在右侧输入问题或点击示例，即可实时启动端到端科学验证。
                  </div>
                )
              ) : (
                sessions.map((item) => {
                  if (!item?.session_id) return null
                  const isActive = item.session_id === activeSessionId
                  const label = item.title || item.prompt || item.session_id
                  return (
                    <button
                      key={item.session_id}
                      type="button"
                      className={`studio-session-item ${isActive ? 'active' : ''}`}
                      title={label}
                      aria-current={isActive ? 'page' : undefined}
                      onClick={() => handleSelectSession(item.session_id)}
                    >
                      {sidebarCompact ? (
                        <span className="studio-compact-session">
                          <span className={`studio-state-dot ${item.status}`} aria-hidden="true" />
                          <span className="studio-compact-initial">{label.slice(0, 1).toUpperCase()}</span>
                        </span>
                      ) : (
                        <>
                          <div className="studio-session-row">
                            <span className={`studio-state-dot ${item.status}`} aria-hidden="true" />
                            <span className="studio-session-title">{label}</span>
                          </div>
                          <div className="studio-session-meta">
                            <span>{humanizeStatus(item.status)}</span>
                            {item.event_count != null && <span className="tabular-nums">· {item.event_count} 步</span>}
                          </div>
                        </>
                      )}
                    </button>
                  )
                })
              )}
            </div>

            <footer className="studio-sidebar-foot">
              <SettingsMenu placement="rail" />
              {!sidebarCompact && (
                <span className="muted" style={{ fontSize: 11 }}>
                  {isDesktop ? 'Popper Desktop' : '本地科研引擎'}
                </span>
              )}
            </footer>
          </aside>
        )}

        <main className="studio-center">
          {!activeSession ? (
            <StudioWelcome
              config={config}
              busy={launching}
              error={error}
              onLaunch={(input) => { void handleLaunch(input) }}
              onOpenModelConfig={() => setModelModalOpen(true)}
            />
          ) : (
            <PanelBoundary key={activeSession.session_id}>
              <StudioStream
                session={activeSession}
                events={snapshot?.events ?? []}
                artifacts={snapshot?.artifacts ?? {}}
                approving={approving}
                sending={sending}
                error={error}
                onApprove={handleApprove}
                onSendMessage={handleSendMessage}
                onOpenCanvasTab={handleUserTabChange}
                onInspect={setInspectorItem}
              />
            </PanelBoundary>
          )}
        </main>

        {activeSession && canvasOpen && (
          <section className="studio-canvas-pane" aria-label="实时证据画布">
            <PanelBoundary key={`canvas:${activeSession.session_id}`}>
              <StudioArtifactCanvas
                artifacts={snapshot?.artifacts ?? {}}
                activeTab={canvasTab}
                onTabChange={handleUserTabChange}
                onClose={() => setCanvasOpen(false)}
                onRunAction={handleCanvasAction}
                onInspect={setInspectorItem}
                sessionStatus={activeSession.status}
                busyAction={sending}
              />
            </PanelBoundary>
          </section>
        )}
      </div>

      {inspectorItem && (
        <>
          <div
            className="studio-inspector-backdrop"
            aria-hidden="true"
            onClick={() => setInspectorItem(null)}
          />
          <InspectorDrawer
            item={inspectorItem}
            onClose={() => setInspectorItem(null)}
            onSelectItem={setInspectorItem}
          />
        </>
      )}

      <ModelConfigModal
        open={modelModalOpen}
        config={config}
        onClose={() => setModelModalOpen(false)}
        onSaved={(next) => setConfig(next)}
      />

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        items={commandItems}
      />
    </div>
  )
}
