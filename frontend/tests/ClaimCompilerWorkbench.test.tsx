import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as api from '../src/api'
import type { ResearchRunState } from '../src/api'
import { ClaimCompilerWorkbench } from '../src/components/ClaimCompilerWorkbench'

vi.mock('../src/api', async (original) => ({
  ...(await original<typeof api>()),
  compileLivePreview: vi.fn(),
  createBoundDraft: vi.fn(),
  fetchRevision: vi.fn(),
}))

function makeLiveRun(overrides: Partial<ResearchRunState> = {}): ResearchRunState {
  return {
    ok: true,
    run_dir: 'C:/synthetic/study-live',
    state_version: 4,
    manifest: {
      study_id: 'S-live',
      project: 'C:/synthetic',
      study_ref: { kind: 'study', id: 'S-live' },
    },
    study: {
      entity_id: 'S-live',
      entity_ref: { kind: 'study', id: 'S-live' },
      status: 'active',
      family_id: 'fam-1',
      question: 'Live compiler test',
    },
    diagnostics: [
      {
        diag_id: 'DIAG-abcdef0123456789',
        run_id: 'RUN-dev-1',
        design_id: 'D-1',
        hypothesis_id: 'H-1',
        hypothesis_version: 1,
        source_split: 'dev_diag',
        residual_quantiles: { p50: 0.04, p90: 0.12, max: 0.35 },
      },
    ],
    evidence_sources: {
      observations: {
        'OBS-confirm-1': {
          observation_id: 'OBS-confirm-1',
          run_id: 'RUN-confirm-1',
          scope: 'registered_independent_confirmation',
          value: 0.18,
          unit: 'accuracy',
          uncertainty: 0.01,
          artifact_sha256: 'sha256-obs-1',
          selector: { metric: 'accuracy' },
          receipt_integrity_ok: true,
          receipt_preview: { metric: 'accuracy', selected_value: 0.18 },
        },
        'OBS-dev-1': {
          observation_id: 'OBS-dev-1',
          run_id: 'RUN-dev-1',
          scope: 'dev',
          value: 0.21,
          unit: 'accuracy',
          uncertainty: 0.02,
          artifact_sha256: 'sha256-dev-1',
          receipt_integrity_ok: false,
          receipt_preview: null,
        },
      },
      literature: [
        { id: 'LIT-smith2024', source: 'arxiv', title: 'Smith et al. 2024', excerpt: 'Baseline accuracy is 0.72.' },
      ],
      scoop: [
        { id: 'SCOOP-1', source: 'crossref', title: 'Concurrent Study', excerpt: 'Similar formulation', verified_fulltext: true },
      ],
      fulltext: [
        { id: 'FT-1', paper_id: 'P-1', title: 'Fulltext Sec 3', page: 4, char_offset: 120, excerpt: 'Exact table 2 value.' },
      ],
    },
    live_compiler: {
      ok: true,
      integrity_ok: true,
      integrity_reason: null,
      global_liveness: 'valid',
      study_id: 'S-live',
      study_state_version: 4,
      concluded_bindings: [
        {
          claim_id: 'clm_aaaaaaaaaaaaaaaaaaaaaaaaaa',
          hypothesis_id: 'H-1',
          hypothesis_version: 2,
          revision_ids: ['REV-rev001', 'REV-rev003'],
          observation_refs: ['OBS-confirm-1'],
          diagnostic_refs: ['DIAG-abcdef0123456789'],
          compiled_sentence: 'H-1 v2 improves accuracy by 0.18 in registered confirmation scope.',
          effect_type: 'delta',
          effect_value: 0.18,
          effect_unit: 'accuracy',
          ci95: [0.15, 0.21],
          scope: 'registered_independent_confirmation',
          liveness: 'valid',
        },
        {
          claim_id: 'clm_bbbbbbbbbbbbbbbbbbbbbbbbbb',
          hypothesis_id: 'H-2',
          hypothesis_version: 1,
          revision_ids: ['REV-rev002'],
          observation_refs: ['OBS-confirm-1'],
          compiled_sentence: 'H-2 v1 old hypothesis claim.',
          effect_type: 'delta',
          effect_value: 0.12,
          effect_unit: 'accuracy',
          liveness: 'stale_superseded',
          liveness_reasons: ['H-2 v2 superseded v1', 'dirty source_control'],
        },
        {
          claim_id: 'clm_cccccccccccccccccccccccccc',
          hypothesis_id: 'H-3',
          hypothesis_version: 1,
          observation_refs: ['OBS-confirm-1'],
          compiled_sentence: 'Refuted claim must never render as valid.',
          effect_type: 'delta',
          effect_value: -0.04,
          effect_unit: 'accuracy',
          liveness: 'invalidated_refuted',
          liveness_reasons: ['Judgment refuted', 'below threshold'],
        },
      ],
      live_bindings: [
        {
          observation_id: 'OBS-dev-1',
          hypothesis_id: 'H-4',
          hypothesis_version: 1,
          revision_id: 'REV-rev001',
          diagnostic_refs: ['DIAG-abcdef0123456789'],
          value: 0.21,
          unit: 'accuracy',
          scope: 'dev',
          confirmation_ready: false,
          liveness: 'in_progress_dev',
        },
      ],
      liveness_by_id: {
        clm_aaaaaaaaaaaaaaaaaaaaaaaaaa: 'valid',
        clm_bbbbbbbbbbbbbbbbbbbbbbbbbb: 'stale_superseded',
        clm_cccccccccccccccccccccccccc: 'invalidated_refuted',
        'OBS-dev-1': 'in_progress_dev',
      },
      liveness_summary: { valid: 1, stale_superseded: 1, invalidated_refuted: 1, in_progress_dev: 1 },
    },
    ...overrides,
  }
}

describe('ClaimCompilerWorkbench', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('enforces ?mode=ro read-only boundary while allowing stateless live compile preview', async () => {
    vi.mocked(api.compileLivePreview).mockResolvedValue({
      ok: true,
      status: 'passed',
      gate_result: {
        passed: true,
        status: 'passed',
        problems: [],
        cited_context_ids: ['OBS-confirm-1'],
      },
      live_evidence: makeLiveRun().live_compiler!,
      liveness_summary: { valid: 1 },
      global_liveness: 'valid',
      cited_details: [
        { id: 'OBS-confirm-1', kind: 'observation', liveness: 'valid', authoritative: { value: 0.18 } },
      ],
    })

    render(<ClaimCompilerWorkbench run={makeLiveRun()} trustedLocal={false} />)

    expect(screen.getByText(/只读观察者模式（\?mode=ro）/)).toBeTruthy()
    const persistBtn = screen.getByRole('button', { name: '写入持久化绑定草稿' }) as HTMLButtonElement
    expect(persistBtn.disabled).toBe(true)

    fireEvent.change(screen.getByLabelText('实时编译稿件文本'), {
      target: { value: '[[claim:clm_aaaaaaaaaaaaaaaaaaaaaaaaaa]] 提升 0.18 (OBS-confirm-1)' },
    })
    fireEvent.click(screen.getByRole('button', { name: '实时编译校验' }))

    await waitFor(() => expect(api.compileLivePreview).toHaveBeenCalledWith('S-live', {
      text: '[[claim:clm_aaaaaaaaaaaaaaaaaaaaaaaaaa]] 提升 0.18 (OBS-confirm-1)',
    }))
    expect(screen.getByText(/编译校验通过（只读预览）/)).toBeTruthy()
    expect(api.createBoundDraft).not.toHaveBeenCalled()
    expect(api.fetchRevision).not.toHaveBeenCalled()
  })

  it('renders stale amber warnings and refuses invalidated / integrity_locked claims as valid conclusions', () => {
    const { rerender } = render(<ClaimCompilerWorkbench run={makeLiveRun()} trustedLocal={true} />)

    // Valid badge
    expect(screen.getAllByText('已验证有效').length).toBeGreaterThan(0)
    // Stale warning
    expect(screen.getByText(/版本过时警告（stale）/)).toBeTruthy()
    expect(screen.getByText(/H-2 v2 superseded v1；dirty source_control/)).toBeTruthy()
    // Invalidated refusal banner
    expect(screen.getByText(/门禁拦截 \/ 声明已失效/)).toBeTruthy()
    expect(screen.getByText(/Judgment refuted；below threshold/)).toBeTruthy()

    // Now test global integrity_locked override
    const lockedRun = makeLiveRun({
      live_compiler: {
        ...makeLiveRun().live_compiler!,
        integrity_ok: false,
        integrity_reason: 'input_hashes mismatch on dev.json',
        global_liveness: 'integrity_locked',
      },
    })
    rerender(<ClaimCompilerWorkbench run={lockedRun} trustedLocal={true} />)
    expect(screen.getByText(/input_hashes mismatch on dev\.json/)).toBeTruthy()
    expect(screen.queryByText('已验证有效')).toBeNull()
    expect((screen.getByRole('button', { name: '写入持久化绑定草稿' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('displays DIAG-* replacement, numeric mismatch, invalidated citation gate failures and stale_warnings', async () => {
    vi.mocked(api.compileLivePreview).mockResolvedValue({
      ok: false,
      status: 'gate_failed',
      gate_result: {
        passed: false,
        status: 'gate_failed',
        problems: [
          { type: '诊断不可替代观察', text: 'DIAG-* 仅用于误差归因，不能替代 OBS-*' },
          { type: '数值与证据不一致', text: '0.99 不匹配已绑定证据' },
          { type: '引用已失效', text: 'clm_cccccccccccccccccccccccccc 状态为 invalidated_refuted' },
        ],
        stale_warnings: [{ type: '声明已过时', text: 'clm_bbbbbbbbbbbbbbbbbbbbbbbbbb 依赖旧版本' }],
      },
      live_evidence: makeLiveRun().live_compiler!,
      liveness_summary: { valid: 1 },
      global_liveness: 'valid',
      cited_details: [
        { id: 'OBS-confirm-1', kind: 'observation', liveness: 'valid', authoritative: { value: 0.18 } },
      ],
    })

    render(<ClaimCompilerWorkbench run={makeLiveRun()} trustedLocal={false} />)
    fireEvent.change(screen.getByLabelText('实时编译稿件文本'), {
      target: { value: '[[ev:DIAG-abcdef0123456789]] 误差降低 0.99' },
    })
    fireEvent.click(screen.getByRole('button', { name: '实时编译校验' }))

    await waitFor(() => expect(screen.getByText(/门禁拦截（gate_failed）/)).toBeTruthy())
    expect(screen.getByText('诊断不可替代观察')).toBeTruthy()
    expect(screen.getByText('数值与证据不一致')).toBeTruthy()
    expect(screen.getByText('引用已失效')).toBeTruthy()
    expect(screen.getByText(/声明已过时/)).toBeTruthy()
  })

  it('drills down into OBS-* receipts, REV-* diffs, DIAG-* diagnostics, and LIT/SCOOP/FT excerpts on click', async () => {
    vi.mocked(api.fetchRevision).mockResolvedValue({
      revision_id: 'REV-rev001',
      schema_version: '1.0',
      status: 'immutable',
      manifest_sha256: '0123456789abcdef0123456789abcdef',
      research_runs: ['C:/synthetic/study-live'],
      hypothesis_id: 'H-1',
      design_id: 'D-1',
      parent_revision_id: null,
      actor: 'researcher',
      source_control: { kind: 'git', source_files_clean: true },
      files: [{ path: 'model.py', sha256: 'abc' }],
      diff: '--- a/model.py\n+++ b/model.py\n+step = 0.01',
      diff_sha256: 'diffhash',
      diff_source: 'frozen_identity',
      diff_attestation_id: null,
    })

    render(<ClaimCompilerWorkbench run={makeLiveRun()} trustedLocal={false} />)
    expect(api.fetchRevision).not.toHaveBeenCalled()

    // 1. OBS-* drilldown (valid receipt)
    fireEvent.click(screen.getAllByRole('button', { name: /OBS OBS-confirm-1/ })[0])
    expect(screen.getByLabelText('证据溯源下钻抽屉')).toBeTruthy()
    expect(screen.getByText('sha256-obs-1')).toBeTruthy()
    expect(screen.getByText(/selected_value/)).toBeTruthy()

    // 2. OBS-* with broken receipt integrity
    fireEvent.click(screen.getByRole('button', { name: /OBS OBS-dev-1/ }))
    expect(screen.getByText(/回执完整性校验失败/)).toBeTruthy()

    // 3. REV-* diff drilldown (including revision_ids array on concluded_bindings)
    fireEvent.click(screen.getAllByRole('button', { name: /REV REV-rev001/ })[0])
    await waitFor(() => expect(api.fetchRevision).toHaveBeenCalledWith('REV-rev001'))
    expect(screen.getByText(/\+step = 0\.01/)).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: /REV REV-rev003/ }))
    await waitFor(() => expect(api.fetchRevision).toHaveBeenCalledWith('REV-rev003'))

    // 4. DIAG-* drilldown
    fireEvent.click(screen.getAllByRole('button', { name: /DIAG DIAG-abcdef0123456789/ })[0])
    expect(screen.getByText(/DIAG-\* 仅用于误差归因/)).toBeTruthy()

    // 5. LIT-* / SCOOP-* / FT-* drilldown
    fireEvent.click(screen.getByRole('button', { name: /LIT LIT-smith2024/ }))
    expect(screen.getByText('Smith et al. 2024')).toBeTruthy()
    expect(screen.getByText('Baseline accuracy is 0.72.')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: /SCOOP SCOOP-1/ }))
    expect(screen.getByText('Concurrent Study')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: /FT FT-1/ }))
    expect(screen.getByText('Exact table 2 value.')).toBeTruthy()

    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.queryByRole('note')).toBeNull()
  })

  it('resets internalDrilldown when switching studies', () => {
    const { rerender } = render(<ClaimCompilerWorkbench run={makeLiveRun()} trustedLocal={false} />)
    fireEvent.click(screen.getAllByRole('button', { name: /OBS OBS-confirm-1/ })[0])
    expect(screen.getByLabelText('证据溯源下钻抽屉')).toBeTruthy()

    rerender(
      <ClaimCompilerWorkbench
        run={makeLiveRun({
          run_dir: 'C:/synthetic/study-other',
          manifest: {
            study_id: 'S-other',
            project: 'C:/synthetic',
            study_ref: { kind: 'study', id: 'S-other' },
          },
        })}
        trustedLocal={false}
      />,
    )
    expect(screen.queryByLabelText('证据溯源下钻抽屉')).toBeNull()
  })
})
