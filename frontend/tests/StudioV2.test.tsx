import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type {
  PopperDesktopBridge,
  StudioArtifacts,
  StudioConfig,
  StudioEvent,
  StudioSessionMeta,
} from '../src/apiStudio'
import { StudioWelcome } from '../src/components/StudioWelcome'
import { StudioStream } from '../src/components/StudioStream'
import { StudioArtifactCanvas } from '../src/components/StudioArtifactCanvas'
import { ExperimentCharts } from '../src/components/ExperimentCharts'
import { ModelConfigModal } from '../src/components/ModelConfigModal'
import type { InspectorItem } from '../src/workbench'

function makeSampleArtifacts(): StudioArtifacts {
  return {
    literature: {
      stats: {
        papers_total: 5,
        claims_grounded: 7,
        claims_quarantined: 1,
        contradictions_verified: 2,
      },
      papers: [
        {
          paper_id: 'P-chen-2019',
          title: 'Symplectic Recurrent Neural Networks',
          year: 2019,
          arxiv_id: '1909.13334',
          access_tier: 'fulltext',
          ft_id: 'FT-fe489fc5df94cf52',
          fulltext_sha256: 'aaaa1111bbbb2222',
        },
      ],
      claims: [
        {
          claim_id: 'CLM-chen-symplectic-stability',
          paper_id: 'P-chen-2019',
          claim_type: 'finding',
          statement: 'Symplectic integrators preserve Hamiltonian energy.',
          ft_id: 'FT-fe489fc5df94cf52',
          quote: 'Symplectic integrators respect conserved quantities in Hamiltonian systems.',
          char_start: 2199,
          char_end: 2274,
          span_sha256: '05d993ad0eb91efe15a6ecee77d4b6b42bd42ea37424d115686bcba88bae3439',
          grounded: true,
        },
        {
          claim_id: 'CLM-gruver-not-symplectic',
          paper_id: 'P-gruver-2022',
          claim_type: 'finding',
          statement: 'Acceleration modeling explains generalization.',
          ft_id: 'FT-d7a3829904804153',
          quote: 'Improved generalization is the result of modeling acceleration directly.',
          char_start: 858,
          char_end: 930,
          span_sha256: 'b5eda6152f5db8915015a53b6d4f708916ce9f3159da0d5447a5f06e395be113',
          grounded: true,
        },
      ],
      contradictions: [
        {
          contradiction_id: 'CTR-symplectic-vs-gruver',
          claim_a_id: 'CLM-chen-symplectic-stability',
          claim_b_id: 'CLM-gruver-not-symplectic',
          contradiction_type: 'empirical_conflict',
          summary: 'Chen attributes stability to symplectic structure whereas Gruver challenges it.',
          verified_both_grounded: true,
        },
      ],
    },
    charter: {
      charter_id: 'CHARTER-05565cd6',
      title: 'Hénon–Heiles 辛结构机理预注册章程',
      research_question: '在固定局部截断阶数下，辛分裂积分器是否因果性地抑制长时能量漂移？',
      status: 'proposed_unregistered',
      execution_ready: false,
      hypotheses: [
        {
          hypothesis_id: 'H-charter-1',
          statement: 'Yoshida-4 在混沌轨道上的最大能量漂移显著低于等阶 RK4。',
        },
      ],
      null_control_plan: '加入阻尼非哈密顿负对照臂验证评估器未做能量钳位。',
    },
    experiment: {
      worktree_path: 'C:\\repo\\worktree_evolved',
      tree_sha256: 'e7c9f2a100001111',
      evaluator_sha256: 'b0aafacab5bcf00165e955415754fd7a8f5c53af8aa225d35f89e456a9502591',
      modified_files: ['src/integrators.py'],
      created_files: ['src/symplectic_splitting.py'],
      diff: [
        '--- a/configs/experiment.json',
        '+++ b/configs/experiment.json',
        '@@ -1,2 +1,2 @@',
        '-{"integrator": "rk4"}',
        '+{"integrator": "yoshida4"}',
        '--- a/src/integrators.py',
        '+++ b/src/integrators.py',
        '@@ -10,2 +10,4 @@',
        ' def step_rk4(state, dt):',
        '-    return rk4(state, dt)',
        '+    return yoshida4_symplectic(state, dt)',
        '--- /dev/null',
        '+++ b/src/symplectic_splitting.py',
        '@@ -0,0 +1,2 @@',
        '+def yoshida4_symplectic(state, dt):',
        '+    return state',
      ].join('\n'),
      chart_series: [
        {
          id: 'energy-drift',
          title: '长时能量漂移对比（规则 vs 混沌相区）',
          unit: 'ΔH',
          scale: 'log',
          lower_is_better: true,
          groups: [
            {
              label: '混沌相区 (E=1/8)',
              bars: [
                { label: 'RK4 (4阶非辛)', value: 3.8143e-5, role: 'baseline' },
                { label: 'Yoshida-4 (4阶辛分裂)', value: 3.1062e-6, role: 'candidate' },
              ],
            },
          ],
          callouts: [
            { label: '混沌相区漂移降幅', value: '12.3×' },
            { label: 'Liouville 体积精度提升', value: '>6,000×' },
          ],
        },
        {
          id: 'liouville_and_control',
          title: '相空间体积守恒误差 |det(J)-1|',
          unit: '误差',
          scale: 'log',
          lower_is_better: true,
          groups: [
            {
              label: 'Liouville 体积误差',
              bars: [
                { label: 'RK4 (4阶非辛)', value: 5.3778e-8, role: 'baseline' },
                { label: 'Yoshida-4 (4阶辛分裂)', value: 8.5774e-12, role: 'candidate' },
              ],
            },
          ],
        },
      ],
    },
    mechanism: {
      program: {
        program_id: 'PROG-hh-1',
        title: '辛相空间保体积机制',
        claim_statement: '精确辛分裂通过保持 Liouville 体积从而约束长时能量漂移。',
        nodes: [
          { node_id: 'symplectic_splitting', label: '4th-Order Yoshida Splitting', role: 'intervention' },
          { node_id: 'phase_space_volume', label: 'Liouville det(J)=1', role: 'mediator' },
          { node_id: 'energy_drift', label: 'Bounded Energy Drift', role: 'outcome' },
          { node_id: 'truncation_order', label: 'Local Truncation Order O(dt^5)', role: 'confounder' },
        ],
        edges: [
          { source: 'symplectic_splitting', target: 'phase_space_volume', sign: 'positive', description: 'Exact drift/kick' },
          { source: 'phase_space_volume', target: 'energy_drift', sign: 'positive', description: 'Shadow Hamiltonian' },
          { source: 'truncation_order', target: 'energy_drift', sign: 'nonlinear', description: 'Local order only' },
        ],
      },
      battery: {
        battery_id: 'BAT-01',
        program_id: 'PROG-hh-1',
        battery_sha256: '037708ca7fd44778',
        tests: [
          { test_id: 'IT-NEG-1', kind: 'negative_control', target_nodes: ['energy_drift'], target_edges: [], expected_behavior: 'Damped control decays', required: true },
          { test_id: 'IT-ABL-1', kind: 'targeted_ablation', target_nodes: ['phase_space_volume'], target_edges: [], expected_behavior: 'RK4 degrades', required: true },
          { test_id: 'IT-INV-1', kind: 'invariance_perturbation', target_nodes: ['truncation_order'], target_edges: [], expected_behavior: 'Phase shift invariant', required: true },
          { test_id: 'IT-FRM-1', kind: 'formal_invariant_check', target_nodes: ['energy_drift'], target_edges: [], expected_behavior: '|det(J)-1| <= 1e-6', required: true },
        ],
      },
      results: [
        { test_id: 'IT-NEG-1', kind: 'negative_control', passed: true, metric_delta: 0.1077, notes: '阻尼负对照出现真实耗散' },
        { test_id: 'IT-ABL-1', kind: 'targeted_ablation', passed: true, metric_delta: 12.28, notes: '替换为等阶 RK4 漂移扩大 12.28x' },
        { test_id: 'IT-INV-1', kind: 'invariance_perturbation', passed: true, metric_delta: 3.36e-6, notes: '相移扰动保持不变' },
        { test_id: 'IT-FRM-1', kind: 'formal_invariant_check', passed: true, metric_delta: 8.58e-12, notes: 'Liouville 守恒通过' },
      ],
      verdict: {
        verdict_id: 'MVR-01',
        program_id: 'PROG-hh-1',
        battery_id: 'BAT-01',
        battery_sha256: '037708ca7fd44778',
        mechanism_status: 'mechanistically_corroborated_within_tested_interventions',
        passed_tests: ['IT-NEG-1', 'IT-ABL-1', 'IT-INV-1', 'IT-FRM-1'],
        failed_tests: [],
        missing_tests: [],
        reasons: ['全部四类鉴别性检验通过。'],
        verdict_sha256: 'c09a695bd8bbc6c1e5357b44d0208249',
      },
    },
    paper: {
      paper_dir: 'C:\\repo\\paper_out',
      manuscript_md: [
        '# Symplectic Structure in Chaotic Dynamics',
        '',
        '**Authors:** Popper System · `PAPER-hh-1`',
        '',
        '## Abstract',
        '',
        'Prior debate [[ref:chen2019srnn|FT-fe489fc5df94cf52|05d993ad]] is resolved with ratio [[ev:chaotic_reduction_ratio|obs:OBS-m9-ratio-ch|rcpt:b0aafa]].',
        '',
        '| Integrator | Symplectic | Chaotic Drift | Liouville |det(J)-1| |',
        '| --- | --- | --- | --- |',
        '| Yoshida-4 | Yes | 3.11e-6 [[ev:chaotic_reduction_ratio|obs:OBS-m9-ratio-ch]] | 8.58e-12 |',
      ].join('\n'),
      manuscript_tex: '\\documentclass{article}\n\\begin{document}\nVerified Paper\n\\end{document}',
      verification: {
        ok: true,
        paper_id: 'PAPER-hh-1',
        manifest_sha256: '7d849dd159b70d999e2d63409d74390b',
        issues: [],
        verified_files: ['manuscript.md', 'manuscript.tex', 'paper_ast.json'],
        verified_citations: ['chen2019srnn'],
      },
      peer_review: {
        review_id: 'REVW-01',
        paper_id: 'PAPER-hh-1',
        decision: 'accept_verified',
        critiques: [],
        follow_up_requests: [],
        verification_ok: true,
      },
      manifest: {
        paper_id: 'PAPER-hh-1',
        title: 'Symplectic Structure in Chaotic Dynamics',
        manifest_sha256: '7d849dd159b70d999e2d63409d74390b',
        bound_citations: [
          {
            cite_key: 'chen2019srnn',
            claim_id: 'CLM-chen-symplectic-stability',
            ft_id: 'FT-fe489fc5df94cf52',
            span_sha256: '05d993ad0eb91efe15a6ecee77d4b6b42bd42ea37424d115686bcba88bae3439',
            verbatim_excerpt: 'Symplectic integrators respect conserved quantities in Hamiltonian systems.',
          },
        ],
        bound_metrics: [
          {
            metric_id: 'chaotic_reduction_ratio',
            label: 'Chaotic energy drift reduction ratio',
            value: 12.28,
            unit: 'ratio',
            observation_id: 'OBS-m9-ratio-ch',
            receipt_sha256: 'b0aafacab5bcf001',
          },
        ],
      },
    },
  }
}

describe('Popper Desktop Studio v2', () => {
  afterEach(() => {
    delete window.popperDesktop
    vi.restoreAllMocks()
    cleanup()
  })

  it('StudioWelcome launches 1-click preset and integrates window.popperDesktop native folder picker', async () => {
    const selectDirectory = vi.fn(async () => ({ canceled: false, path: 'C:\\Science\\my-repo' }))
    window.popperDesktop = {
      isDesktop: true,
      selectDirectory,
      openExternal: vi.fn(async () => ({ ok: true as const })),
      revealPath: vi.fn(async () => ({ ok: true })),
      getAppInfo: vi.fn(async () => ({
        isDesktop: true as const,
        version: '0.1.0',
        platform: 'win32',
        backendUrl: 'http://127.0.0.1:8765',
        showcaseAvailable: true,
      })),
      setTitleBarTheme: vi.fn(async () => ({ ok: true })),
    } as PopperDesktopBridge

    const onLaunch = vi.fn()
    const onOpenModelConfig = vi.fn()
    render(
      <StudioWelcome
        config={{ base_url: 'https://api.openai.com/v1', model: 'gpt-4o', api_key_configured: false, mode: 'local_deterministic' }}
        onLaunch={onLaunch}
        onOpenModelConfig={onOpenModelConfig}
      />,
    )

    expect(screen.getByText('你想探索什么科学问题？')).toBeTruthy()

    // 1-click Hénon–Heiles preset launch
    fireEvent.click(screen.getByRole('button', { name: /Hénon.?Heiles/i }))
    expect(onLaunch).toHaveBeenCalledWith(expect.objectContaining({ preset: 'henon_heiles' }))

    // Native Electron folder picker populates repo path
    fireEvent.click(screen.getByRole('button', { name: /选择本地文件夹/i }))
    await waitFor(() => {
      expect(selectDirectory).toHaveBeenCalledTimes(1)
      expect((screen.getByLabelText('本地代码库路径') as HTMLInputElement).value).toBe('C:\\Science\\my-repo')
    })
  })

  it('StudioStream renders SSE progression, 5-role debate feed, and inline Pre-Registration Charter approval', async () => {
    const onApprove = vi.fn()
    const onSendMessage = vi.fn()
    const onOpenCanvasTab = vi.fn()
    const session: StudioSessionMeta = {
      session_id: 'SES-live-1',
      title: 'Hénon–Heiles 机理验证',
      prompt: '验证 Yoshida-4 辛积分器的长时守恒机理',
      preset: 'henon_heiles',
      status: 'awaiting_approval',
      created_at: '2026-12-27T02:00:00Z',
      updated_at: '2026-12-27T02:01:00Z',
    }
    const events: StudioEvent[] = [
      { seq: 1, type: 'step_completed', step: 'literature', title: '索引 5 篇真实论文', summary: '抽取 7 条原文主张' },
      {
        seq: 2,
        type: 'approval_required',
        data: {
          charter: {
            research_question: '辛分裂是否抑制长时漂移？',
            primary_hypothesis: 'Yoshida-4 漂移低于等阶 RK4',
          },
        },
      },
      {
        seq: 3,
        type: 'swarm_envelope',
        data: {
          envelope_id: 'ENV-SKEP-1',
          role: 'skeptic',
          round: 1,
          blocking: true,
          summary: '请确认包含阻尼负对照实验。',
        },
      },
    ]

    render(
      <StudioStream
        session={session}
        events={events}
        artifacts={makeSampleArtifacts()}
        onApprove={onApprove}
        onSendMessage={onSendMessage}
        onOpenCanvasTab={onOpenCanvasTab}
      />,
    )

    expect(screen.getByText('预注册研究章程 · 等待你的批准')).toBeTruthy()
    expect(screen.getByText(/红队质疑 · Skeptic/i)).toBeTruthy()

    fireEvent.change(screen.getByLabelText('预注册审批备注'), { target: { value: '确认加入阻尼负对照' } })
    fireEvent.click(screen.getByRole('button', { name: /批准并锁死评估器，开始实验/i }))
    expect(onApprove).toHaveBeenCalledWith(true, '确认加入阻尼负对照')

    // Quick paper action bar triggers verify_paper
    fireEvent.click(screen.getByRole('button', { name: /离线验真论文/i }))
    expect(onSendMessage).toHaveBeenCalledWith(expect.any(String), 'verify_paper')
  })

  it('StudioArtifactCanvas renders all 4 scientist tabs, SVG charts, Git diff, causal DAG, paper reader, and revealPath', () => {
    const revealPath = vi.fn(async () => ({ ok: true }))
    window.popperDesktop = {
      isDesktop: true,
      selectDirectory: vi.fn(async () => ({ canceled: true, path: null })),
      openExternal: vi.fn(async () => ({ ok: true as const })),
      revealPath,
      getAppInfo: vi.fn(async () => ({
        isDesktop: true as const,
        version: '0.1.0',
        platform: 'win32',
        backendUrl: 'http://127.0.0.1:8765',
        showcaseAvailable: true,
      })),
      setTitleBarTheme: vi.fn(async () => ({ ok: true })),
    } as PopperDesktopBridge

    const artifacts = makeSampleArtifacts()
    const onRunAction = vi.fn()
    const onInspect = vi.fn<(item: InspectorItem) => void>()

    // 1. Literature tab (humanized status, zero raw proposed_unregistered)
    const { rerender } = render(
      <StudioArtifactCanvas
        artifacts={artifacts}
        activeTab="literature"
        onTabChange={vi.fn()}
        onRunAction={onRunAction}
        onInspect={onInspect}
        sessionStatus="completed"
      />,
    )
    expect(screen.getByText('预注册研究章程')).toBeTruthy()
    expect(screen.getByText('待预登记草案')).toBeTruthy()
    expect(screen.queryByText('proposed_unregistered')).toBeNull()
    expect(screen.getByText('Symplectic Recurrent Neural Networks')).toBeTruthy()
    fireEvent.click(screen.getByText(/Symplectic integrators respect conserved quantities/i))
    expect(onInspect).toHaveBeenCalledWith(expect.objectContaining({ kind: 'ft', id: 'FT-fe489fc5df94cf52' }))

    // 2. Experiment tab (2 separated log SVG charts + headline KPI strip + 3-file Git diff cards)
    rerender(
      <StudioArtifactCanvas
        artifacts={artifacts}
        activeTab="experiment"
        onTabChange={vi.fn()}
        onRunAction={onRunAction}
        onInspect={onInspect}
        sessionStatus="completed"
      />,
    )
    expect(screen.getByRole('img', { name: /长时能量漂移对比/i })).toBeTruthy()
    expect(screen.getByRole('img', { name: /相空间体积守恒误差/i })).toBeTruthy()
    expect(screen.getByTestId('experiment-kpi-strip').textContent).toContain('12.3×')
    expect(screen.getByText('8.58×10⁻¹²')).toBeTruthy()
    const diffFileCards = screen.getAllByTestId('diff-file-card')
    expect(diffFileCards.length).toBe(3)
    expect(screen.getByTestId('unified-diff-viewer').textContent).toContain('configs/experiment.json')
    expect(screen.getByTestId('unified-diff-viewer').textContent).toContain('src/symplectic_splitting.py')

    // 3. Mechanism tab (Causal DAG with Unicode math + 2x2 grid + humanized verdict + collapsible credentials)
    rerender(
      <StudioArtifactCanvas
        artifacts={artifacts}
        activeTab="mechanism"
        onTabChange={vi.fn()}
        onRunAction={onRunAction}
        onInspect={onInspect}
        sessionStatus="completed"
      />,
    )
    const dag = screen.getByRole('img', { name: /因果机制图谱/i })
    expect(Array.from(dag.querySelectorAll('text')).some((el) => (el.textContent ?? '').includes('O(Δt⁵)'))).toBe(true)
    expect(screen.getByTestId('battery-2x2-grid').children.length).toBe(4)
    expect(screen.getByTestId('canvas-mechanism-verdict').textContent).toContain('测试干预内机理获实证')
    expect(screen.getByText('加密验真凭证')).toBeTruthy()

    // 4. Paper tab (Rendered markdown + superscript pills + 4-col |det(J)-1| table + syntax-highlighted LaTeX + revealPath)
    rerender(
      <StudioArtifactCanvas
        artifacts={artifacts}
        activeTab="paper"
        onTabChange={vi.fn()}
        onRunAction={onRunAction}
        onInspect={onInspect}
        sessionStatus="completed"
      />,
    )
    const reader = screen.getByLabelText('论文排版预览')
    expect(within(reader).getAllByRole('columnheader').map((c) => c.textContent?.trim())).toEqual([
      'Integrator',
      'Symplectic',
      'Chaotic Drift',
      'Liouville |det(J)-1|',
    ])
    expect(screen.getByText('红队审稿通过')).toBeTruthy()
    expect(screen.queryByText('accept_verified')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '重新离线验真' }))
    expect(onRunAction).toHaveBeenCalledWith('verify_paper', '重新离线验真论文')

    fireEvent.click(screen.getByRole('button', { name: '触发红队审稿' }))
    expect(onRunAction).toHaveBeenCalledWith('peer_review', '触发红队审稿')

    fireEvent.click(screen.getByRole('button', { name: '在资源管理器中显示' }))
    expect(revealPath).toHaveBeenCalledWith('C:\\repo\\paper_out')

    fireEvent.click(screen.getByRole('tab', { name: 'LaTeX 源码' }))
    const latexViewer = screen.getByTestId('latex-syntax-viewer')
    expect(latexViewer.textContent).toContain('\\documentclass{article}')
  })

  it('ExperimentCharts renders graceful placeholder when experiment artifact is null', () => {
    render(<ExperimentCharts experiment={null} />)
    expect(screen.getByText(/批准预注册章程后/i)).toBeTruthy()
  })

  it('ModelConfigModal tests connectivity and saves configuration without echoing secrets', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/session') {
        return new Response(JSON.stringify({ token: 'tok-cfg' }), { status: 200 })
      }
      if (url === '/api/v1/studio/config/test') {
        return new Response(JSON.stringify({
          data: { ok: true, status: 200, message: 'Connected to model endpoint', latency_ms: 84 },
        }), { status: 200 })
      }
      if (url === '/api/v1/studio/config') {
        return new Response(JSON.stringify({
          data: {
            base_url: 'https://api.example.com/v1',
            model: 'deepseek-reasoner',
            api_key_configured: true,
            mode: 'llm_connected',
          },
        }), { status: 200 })
      }
      return new Response(JSON.stringify({ data: {} }), { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)

    const onClose = vi.fn()
    const onSaved = vi.fn<(cfg: StudioConfig) => void>()

    render(
      <ModelConfigModal
        open
        config={{ base_url: 'https://api.openai.com/v1', model: 'gpt-4o', api_key_configured: false, mode: 'local_deterministic' }}
        onClose={onClose}
        onSaved={onSaved}
      />,
    )

    fireEvent.change(screen.getByLabelText('API Base URL'), { target: { value: 'https://api.example.com/v1' } })
    fireEvent.change(screen.getByLabelText('模型名称'), { target: { value: 'deepseek-reasoner' } })
    fireEvent.change(screen.getByLabelText('API Key'), { target: { value: 'sk-test-secret' } })

    fireEvent.click(screen.getByRole('button', { name: '测试连通性' }))
    await waitFor(() => {
      expect(screen.getByText(/连通性测试通过/i)).toBeTruthy()
    })

    fireEvent.click(screen.getByRole('button', { name: '保存配置' }))
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith(expect.objectContaining({
        model: 'deepseek-reasoner',
        api_key_configured: true,
        mode: 'llm_connected',
      }))
      expect(onClose).toHaveBeenCalledTimes(1)
    })
  })
})
