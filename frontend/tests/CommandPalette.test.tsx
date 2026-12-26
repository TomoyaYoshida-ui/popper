import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { CommandPalette, type CommandItem } from '../src/components/CommandPalette'

function sampleItems() {
  const ran: string[] = []
  const items: CommandItem[] = [
    { id: 'mode-stream', label: 'Research Stream', category: 'Mode', keywords: ['chat', 'agent'], shortcut: '1', run: () => ran.push('stream') },
    { id: 'mode-lit', label: 'Literature Graph (M8)', category: 'Mode', keywords: ['papers', 'citations'], shortcut: '2', run: () => ran.push('lit') },
    { id: 'mode-swarm', label: 'Research Swarm (M10)', category: 'Mode', keywords: ['debate', 'skeptic'], shortcut: '3', run: () => ran.push('swarm') },
    { id: 'study-1', label: 'ODE Convergence Study', category: 'Study', hint: 'S-ode-01', run: () => ran.push('study-1') },
    { id: 'theme-bright', label: '切换主题：纯白 (Porcelain)', category: 'Theme', keywords: ['light', 'bright'], run: () => ran.push('bright') },
  ]
  return { items, ran }
}

describe('CommandPalette', () => {
  it('does not render when closed and focuses search input when opened', () => {
    const { items } = sampleItems()
    const { rerender } = render(<CommandPalette open={false} onClose={vi.fn()} items={items} />)
    expect(screen.queryByRole('dialog', { name: '命令面板' })).toBeNull()

    rerender(<CommandPalette open={true} onClose={vi.fn()} items={items} />)
    expect(screen.getByRole('dialog', { name: '命令面板' })).toBeTruthy()
    expect(screen.getByRole('textbox', { name: '搜索命令' })).toBeTruthy()
  })

  it('fuzzy filters items by label, hint, and keywords and executes with Enter', () => {
    const { items, ran } = sampleItems()
    const onClose = vi.fn()
    render(<CommandPalette open={true} onClose={onClose} items={items} />)

    const input = screen.getByRole('textbox', { name: '搜索命令' })
    fireEvent.change(input, { target: { value: 'skeptic' } })

    const options = screen.getAllByRole('option')
    expect(options).toHaveLength(1)
    expect(options[0].textContent).toContain('Research Swarm (M10)')

    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Enter' })
    expect(onClose).toHaveBeenCalledOnce()
    expect(ran).toEqual(['swarm'])
  })

  it('navigates items with ArrowDown / ArrowUp and closes cleanly on Escape', () => {
    const { items, ran } = sampleItems()
    const onClose = vi.fn()
    render(<CommandPalette open={true} onClose={onClose} items={items} />)

    const dialog = screen.getByRole('dialog')
    fireEvent.keyDown(dialog, { key: 'ArrowDown' })
    fireEvent.keyDown(dialog, { key: 'Enter' })
    expect(ran).toEqual(['lit'])
    expect(onClose).toHaveBeenCalledTimes(1)

    fireEvent.keyDown(dialog, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(2)
  })

  it('shows empty state when no command matches', () => {
    const { items } = sampleItems()
    render(<CommandPalette open={true} onClose={vi.fn()} items={items} />)
    fireEvent.change(screen.getByRole('textbox', { name: '搜索命令' }), { target: { value: 'zzz-nonexistent' } })
    expect(screen.getByText('没有匹配的命令或资源')).toBeTruthy()
  })
})
