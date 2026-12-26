import { useEffect, useMemo, useRef, useState } from 'react'
import { WorkbenchIcon } from './WorkbenchIcon'

export type CommandItem = {
  id: string
  label: string
  category: 'Mode' | 'Study' | 'Action' | 'Theme' | 'Resource'
  keywords?: string[]
  shortcut?: string
  hint?: string
  run: () => void
}

export type CommandPaletteProps = {
  open: boolean
  onClose: () => void
  items: CommandItem[]
  placeholder?: string
}

const CATEGORY_ORDER: CommandItem['category'][] = ['Mode', 'Study', 'Action', 'Resource', 'Theme']

const CATEGORY_LABELS: Record<CommandItem['category'], string> = {
  Mode: '工作模式',
  Study: '研究 Study',
  Action: '快捷操作',
  Resource: '证据与资源',
  Theme: '外观主题',
}

function fuzzyScore(item: CommandItem, query: string): number {
  const q = query.trim().toLowerCase()
  if (!q) return 1
  const haystack = [item.label, item.category, item.hint ?? '', ...(item.keywords ?? [])]
    .join(' ')
    .toLowerCase()
  if (haystack.includes(q)) return 3
  const tokens = q.split(/\s+/).filter(Boolean)
  if (tokens.every((token) => haystack.includes(token))) return 2
  // Subsequence match on label
  const target = item.label.toLowerCase()
  let ti = 0
  for (let qi = 0; qi < q.length; qi++) {
    ti = target.indexOf(q[qi], ti)
    if (ti === -1) return 0
    ti += 1
  }
  return 1
}

export function CommandPalette({
  open,
  onClose,
  items,
  placeholder = '搜索模式、Study、命令或切换主题…',
}: CommandPaletteProps) {
  const [query, setQuery] = useState('')
  const [activeIndex, setActiveIndex] = useState(0)
  const inputRef = useRef<HTMLInputElement>(null)
  const previousFocus = useRef<HTMLElement | null>(null)

  const filtered = useMemo(() => {
    const scored = items
      .map((item) => ({ item, score: fuzzyScore(item, query) }))
      .filter((entry) => entry.score > 0)
    scored.sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score
      return CATEGORY_ORDER.indexOf(a.item.category) - CATEGORY_ORDER.indexOf(b.item.category)
    })
    return scored.map((entry) => entry.item)
  }, [items, query])

  const grouped = useMemo(() => {
    const groups: Array<{ category: CommandItem['category']; items: Array<{ item: CommandItem; flatIndex: number }> }> = []
    let flatIndex = 0
    for (const category of CATEGORY_ORDER) {
      const members = filtered.filter((item) => item.category === category)
      if (!members.length) continue
      groups.push({
        category,
        items: members.map((item) => ({ item, flatIndex: flatIndex++ })),
      })
    }
    return groups
  }, [filtered])

  const flatOrdered = useMemo(() => grouped.flatMap((group) => group.items.map((entry) => entry.item)), [grouped])

  useEffect(() => {
    if (!open) return
    previousFocus.current = document.activeElement as HTMLElement | null
    setQuery('')
    setActiveIndex(0)
    requestAnimationFrame(() => inputRef.current?.focus())
    return () => {
      if (previousFocus.current?.isConnected) previousFocus.current.focus()
    }
  }, [open])

  useEffect(() => {
    setActiveIndex(0)
  }, [query])

  if (!open) return null

  const execute = (item: CommandItem | undefined) => {
    if (!item) return
    onClose()
    item.run()
  }

  return (
    <div
      className="cmd-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <section
        className="cmd-palette"
        role="dialog"
        aria-modal="true"
        aria-label="命令面板"
        onKeyDown={(event) => {
          if (event.key === 'Escape') {
            event.preventDefault()
            onClose()
            return
          }
          if (event.key === 'ArrowDown') {
            event.preventDefault()
            if (flatOrdered.length) setActiveIndex((idx) => (idx + 1) % flatOrdered.length)
            return
          }
          if (event.key === 'ArrowUp') {
            event.preventDefault()
            if (flatOrdered.length) setActiveIndex((idx) => (idx - 1 + flatOrdered.length) % flatOrdered.length)
            return
          }
          if (event.key === 'Enter') {
            event.preventDefault()
            execute(flatOrdered[activeIndex])
          }
        }}
      >
        <div className="cmd-input-row">
          <WorkbenchIcon kind="search" />
          <input
            ref={inputRef}
            className="cmd-input"
            aria-label="搜索命令"
            placeholder={placeholder}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          <kbd className="cmd-kbd">Esc</kbd>
        </div>

        <div className="cmd-list" role="listbox" aria-label="匹配命令">
          {flatOrdered.length === 0 ? (
            <div className="cmd-empty">没有匹配的命令或资源</div>
          ) : (
            grouped.map((group) => (
              <div key={group.category} className="cmd-group">
                <div className="cmd-group-label">{CATEGORY_LABELS[group.category]}</div>
                {group.items.map(({ item, flatIndex }) => {
                  const selected = flatIndex === activeIndex
                  return (
                    <button
                      key={item.id}
                      type="button"
                      role="option"
                      aria-selected={selected}
                      className={`cmd-item ${selected ? 'active' : ''}`}
                      onMouseEnter={() => setActiveIndex(flatIndex)}
                      onClick={() => execute(item)}
                    >
                      <span className="cmd-item-main">
                        <span className="cmd-item-label">{item.label}</span>
                        {item.hint && <span className="cmd-item-hint">{item.hint}</span>}
                      </span>
                      {item.shortcut && <kbd className="cmd-kbd">{item.shortcut}</kbd>}
                    </button>
                  )
                })}
              </div>
            ))
          )}
        </div>

        <footer className="cmd-footer">
          <span>↑↓ 选择</span>
          <span>↵ 执行</span>
          <span>Esc 关闭</span>
        </footer>
      </section>
    </div>
  )
}
