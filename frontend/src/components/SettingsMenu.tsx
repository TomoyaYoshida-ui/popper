import { useEffect, useRef, useState } from 'react'
import { DEFAULT_THEME } from '../workbench'
import { WorkbenchIcon } from './WorkbenchIcon'

const THEMES = [
  { key: 'cool', label: '冷黑' },
  { key: 'warm', label: '暖黑' },
  { key: 'bright', label: '纯白' },
  { key: 'light', label: '象牙白' },
] as const

const THEME_EXPLICIT_KEY = 'popper-theme-explicit'

export function resolveInitialTheme(): string {
  try {
    const saved = localStorage.getItem('theme')
    if (saved === 'bright' && localStorage.getItem(THEME_EXPLICIT_KEY) !== '1') {
      return DEFAULT_THEME
    }
    if (THEMES.some((item) => item.key === saved)) return saved!
  } catch { /* Use the default theme. */ }
  return DEFAULT_THEME
}

export function applyTheme(key: string, explicit = false) {
  if (key === 'warm') document.documentElement.removeAttribute('data-theme')
  else document.documentElement.setAttribute('data-theme', key)
  try {
    localStorage.setItem('theme', key)
    if (explicit) localStorage.setItem(THEME_EXPLICIT_KEY, '1')
  } catch { /* Theme still works without storage. */ }
}

/** Only expose the theme setting that the workbench actually implements. */
export function SettingsMenu({ placement = 'top' }: { placement?: 'top' | 'rail' }) {
  const [open, setOpen] = useState(false)
  const [theme, setTheme] = useState(() => resolveInitialTheme())
  const explicitRef = useRef(false)
  const boxRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)

  useEffect(() => { applyTheme(theme, explicitRef.current) }, [theme])
  useEffect(() => {
    const sync = (event: Event) => {
      const next = (event as CustomEvent<string>).detail
      if (THEMES.some((item) => item.key === next)) {
        explicitRef.current = true
        setTheme(next)
      }
    }
    window.addEventListener('popper:theme-change', sync)
    return () => window.removeEventListener('popper:theme-change', sync)
  }, [])
  useEffect(() => {
    const onDoc = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    return () => document.removeEventListener('mousedown', onDoc)
  }, [])
  useEffect(() => {
    if (!open) return
    const close = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.preventDefault(); setOpen(false); triggerRef.current?.focus() }
    }
    document.addEventListener('keydown', close)
    return () => document.removeEventListener('keydown', close)
  }, [open])

  const pickTheme = (key: string) => {
    explicitRef.current = true
    setTheme(key)
    setOpen(false)
  }

  return (
    <div ref={boxRef} style={{ position: 'relative' }}>
      <button
        ref={triggerRef}
        className="gear"
        type="button"
        title="设置主题"
        aria-label="设置主题"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <WorkbenchIcon kind="settings" />
      </button>
      {open && (
        <div
          className="ctx-menu popout settings"
          role="group"
          aria-label="主题选择"
          style={placement === 'rail' ? { left: 'calc(100% + 10px)', bottom: 0 } : { right: 0, top: 'calc(100% + 6px)' }}
        >
          <div className="ctx-item" style={{ pointerEvents: 'none', color: 'var(--faint)', fontSize: 11 }}>
            主题 <span style={{ marginLeft: 'auto' }}>{THEMES.find((t) => t.key === theme)?.label}</span>
          </div>
          <button
            type="button"
            className="ctx-item"
            onClick={() => { setOpen(false); window.dispatchEvent(new Event('popper:provider-settings')) }}
          >
            模型与预算
          </button>
          {THEMES.map((t) => (
            <button
              key={t.key}
              type="button"
              className="ctx-item"
              aria-pressed={theme === t.key}
              onClick={() => pickTheme(t.key)}
            >
              <span className={`theme-swatch ${t.key}`} aria-hidden="true" />
              {t.label} {theme === t.key ? <span className="ok" style={{ marginLeft: 'auto' }}>✓</span> : null}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
