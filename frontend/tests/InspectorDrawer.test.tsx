import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as api from '../src/api'
import { InspectorDrawer } from '../src/components/InspectorDrawer'

vi.mock('../src/api', async (original) => ({
  ...(await original<typeof api>()),
  fetchRevision: vi.fn(),
}))

describe('InspectorDrawer', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders nothing when item is null and closes on Escape or close button', () => {
    const onClose = vi.fn()
    const { rerender } = render(<InspectorDrawer item={null} onClose={onClose} />)
    expect(screen.queryByLabelText('证据溯源下钻抽屉')).toBeNull()

    rerender(
      <InspectorDrawer
        item={{
          kind: 'obs',
          id: 'OBS-confirm-1',
          value: 0.912,
          unit: 'f1',
          uncertainty: 0.008,
          scope: 'registered_independent_confirmation',
          runId: 'RUN-01',
          artifactSha256: 'deadbeef1234',
          receiptIntegrityOk: true,
        }}
        onClose={onClose}
      />,
    )

    expect(screen.getByLabelText('证据溯源下钻抽屉')).toBeTruthy()
    expect(screen.getByText('0.912 f1')).toBeTruthy()
    expect(screen.getByText('deadbeef1234')).toBeTruthy()

    fireEvent.keyDown(document, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: '关闭检查器' }))
    expect(onClose).toHaveBeenCalledTimes(2)
  })

  it('lazy-loads REV-* diff via fetchRevision when diff is omitted', async () => {
    vi.mocked(api.fetchRevision).mockResolvedValue({
      revision_id: 'REV-abc',
      schema_version: '1.0',
      status: 'immutable',
      manifest_sha256: 'sha256-manifest-abc',
      research_runs: [],
      hypothesis_id: 'H-1',
      design_id: 'D-1',
      parent_revision_id: null,
      actor: 'agent',
      source_control: { kind: 'git', source_files_clean: true },
      files: [{ path: 'solver.py', sha256: '111' }],
      diff: '--- a/solver.py\n+++ b/solver.py\n@@ -1,2 +1,2 @@\n-dt = 0.1\n+dt = 0.05',
      diff_sha256: 'diff-hash',
      diff_source: 'frozen_identity',
      diff_attestation_id: null,
    })

    render(<InspectorDrawer item={{ kind: 'rev', id: 'REV-abc' }} onClose={vi.fn()} />)
    await waitFor(() => expect(api.fetchRevision).toHaveBeenCalledWith('REV-abc'))
    expect(screen.getByText('+dt = 0.05')).toBeTruthy()
    expect(screen.getByText('-dt = 0.1')).toBeTruthy()
    expect(screen.getByText('干净快照')).toBeTruthy()
  })

  it('renders verbatim highlighted FT-* quote with span offsets and SHA-256', () => {
    render(
      <InspectorDrawer
        item={{
          kind: 'ft',
          id: 'FT-paper1-04',
          title: 'Adaptive Solvers in Stiff Systems',
          paperId: 'P-2025-01',
          quote: 'Symplectic RK4 reduces global energy drift by 42% over 10^4 steps.',
          charStart: 1204,
          charEnd: 1272,
          page: 7,
          spanSha256: 'span-hash-9999',
          verifiedFulltext: true,
        }}
        onClose={vi.fn()}
      />,
    )

    expect(screen.getByText('Symplectic RK4 reduces global energy drift by 42% over 10^4 steps.')).toBeTruthy()
    expect(screen.getByText('p.7 · chars 1204–1272')).toBeTruthy()
    expect(screen.getByText('span-hash-9999')).toBeTruthy()
    expect(screen.getByText('已全文定位')).toBeTruthy()
  })

  it('renders DIAG-* non-claim disclaimer, Claim OBS links, Mechanism, Paper, and Swarm Envelope', () => {
    const onSelectItem = vi.fn()
    const { rerender } = render(
      <InspectorDrawer
        item={{
          kind: 'diag',
          id: 'DIAG-01',
          sourceSplit: 'dev_diag',
          residualQuantiles: { p50: 0.02, p90: 0.11 },
        }}
        onClose={vi.fn()}
        onSelectItem={onSelectItem}
      />,
    )
    expect(screen.getByText(/DIAG-\* 仅用于开发集误差归因/)).toBeTruthy()
    expect(screen.getByText('0.02000')).toBeTruthy()
    expect(screen.getByText('0.1100')).toBeTruthy()

    rerender(
      <InspectorDrawer
        item={{
          kind: 'mechanism',
          id: 'MECH-01',
          nodeRole: 'mediator',
          verdictStatus: 'corroborated',
          verdictSha256: 'verdict-hash-42',
          description: 'Adaptive damping mediates energy stability.',
        }}
        onClose={vi.fn()}
      />,
    )
    expect(screen.getByText('机理获实证')).toBeTruthy()
    expect(screen.getByText('中介机制')).toBeTruthy()
    expect(screen.getByText('verdict-hash-42')).toBeTruthy()

    rerender(
      <InspectorDrawer
        item={{
          kind: 'claim',
          id: 'clm_01',
          liveness: 'valid',
          compiledSentence: 'Confirmed delta +0.18.',
          observationRefs: ['OBS-99'],
        }}
        onClose={vi.fn()}
        onSelectItem={onSelectItem}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /OBS OBS-99/ }))
    expect(onSelectItem).toHaveBeenCalledWith({ kind: 'obs', id: 'OBS-99' })

    rerender(
      <InspectorDrawer
        item={{
          kind: 'swarm_envelope',
          id: 'ENV-3',
          round: 2,
          role: 'skeptic',
          blocking: true,
          content: 'Confounder bias on regime B not controlled.',
          envelopeSha256: 'env-sha-1',
        }}
        onClose={vi.fn()}
      />,
    )
    expect(screen.getByText('Blocking Skeptic')).toBeTruthy()
    expect(screen.getByText('Confounder bias on regime B not controlled.')).toBeTruthy()

    rerender(
      <InspectorDrawer
        item={{
          kind: 'paper',
          id: 'manuscript.tex',
          format: 'tex',
          verificationOk: true,
          manifestSha256: 'man-sha-7',
          content: '\\section{Results}',
        }}
        onClose={vi.fn()}
      />,
    )
    expect(screen.getByText('离线验真通过')).toBeTruthy()
    expect(screen.getByText('\\section{Results}')).toBeTruthy()
  })

  it('formats tiny observations in Unicode scientific notation and renders structured swarm envelope fields', () => {
    const { rerender } = render(
      <InspectorDrawer
        item={{
          kind: 'obs',
          id: 'OBS-liouville',
          value: 8.5774e-12,
          unit: '|det(J)-1|',
          scope: 'registered_independent_confirmation',
          receiptIntegrityOk: true,
        }}
        onClose={vi.fn()}
      />,
    )
    expect(screen.getByText('8.58 × 10⁻¹² |det(J)-1|')).toBeTruthy()
    expect(screen.getByText('预注册独立确认集')).toBeTruthy()

    rerender(
      <InspectorDrawer
        item={{
          kind: 'swarm_envelope',
          id: 'ENV-skeptic-2',
          round: 2,
          role: 'skeptic',
          blocking: true,
          raw: {
            payload: {
              summary: 'Chaos regime damping check required.',
              findings: ['Damped control increases drift to 0.1077'],
              required_remediation: 'Add explicit negative control row.',
              claim_ids: ['CLM-01'],
            },
          },
        }}
        onClose={vi.fn()}
      />,
    )
    expect(screen.getByText('红队质疑')).toBeTruthy()
    expect(screen.getByText('Chaos regime damping check required.')).toBeTruthy()
    expect(screen.getByText('Damped control increases drift to 0.1077')).toBeTruthy()
    expect(screen.getByText('Add explicit negative control row.')).toBeTruthy()
    expect(screen.getByText('CLM-01')).toBeTruthy()
  })
})
