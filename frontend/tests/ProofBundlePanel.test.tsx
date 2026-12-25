import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import * as api from '../src/api'
import type { ResearchRunState } from '../src/api'
import { ProofBundlePanel, uint8ArrayToBase64 } from '../src/components/ProofBundlePanel'

vi.mock('../src/api', async (original) => ({
  ...(await original<typeof api>()),
  exportProofBundle: vi.fn(),
  verifyProofBundle: vi.fn(),
}))

function makeRun(overrides: Partial<ResearchRunState> = {}): ResearchRunState {
  return {
    ok: true,
    run_dir: 'C:/synthetic/study-bundle',
    manifest: {
      study_id: 'S-bundle',
      project: 'C:/synthetic',
      study_ref: { kind: 'study', id: 'S-bundle' },
    },
    study: {
      entity_id: 'S-bundle',
      entity_ref: { kind: 'study', id: 'S-bundle' },
      status: 'concluded',
      family_id: 'fam-1',
      question: 'Bundle export test',
    },
    ...overrides,
  }
}

describe('ProofBundlePanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('does not fetch on mount and executes 1-click compile, export & verify with chunked base64', async () => {
    // 20,000 bytes > 8192 chunk size to exercise multi-chunk base64 encoding cleanly
    const bytes = new Uint8Array(20000)
    for (let i = 0; i < bytes.length; i++) bytes[i] = i % 256
    const expectedB64 = uint8ArrayToBase64(bytes)

    vi.mocked(api.exportProofBundle).mockResolvedValue({
      bytes,
      bundleSha256: 'abc123bundle',
      filename: 'proof-bundle-S-bundle-v2.zip',
    })
    vi.mocked(api.verifyProofBundle).mockResolvedValue({
      ok: true,
      reason: 'Proof Bundle v2 离线重放验真通过',
      verification_level: 'research_proof_bundle/v2',
      study_id: 'S-bundle',
      study_outcome: 'concluded',
      holdout_labels_excluded: true,
      bundle_sha256: 'abc123bundle',
      signed: false,
      signature_verified: false,
      claim_count: 1,
      observation_count: 2,
      judgment_count: 1,
      revision_count: 1,
      diagnostic_count: 2,
      lineage_edge_count: 4,
      failure_mode_count: 1,
      multiplicity_audit: { adjusted_alpha: 0.025, num_hypotheses: 2 },
    })

    render(<ProofBundlePanel run={makeRun()} />)

    expect(api.exportProofBundle).not.toHaveBeenCalled()
    expect(api.verifyProofBundle).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: '一键编译、导出并验真 Proof Bundle v2' }))

    await waitFor(() => expect(api.exportProofBundle).toHaveBeenCalledWith('S-bundle', 'v2'))
    await waitFor(() =>
      expect(api.verifyProofBundle).toHaveBeenCalledWith(expectedB64, { require_signature: false }),
    )

    expect(screen.getByText('Proof Bundle 离线验真通过')).toBeTruthy()
    expect(screen.getByText('research_proof_bundle/v2')).toBeTruthy()
    expect(screen.getByText('已确认零保留集标签/路径泄露')).toBeTruthy()
    expect(screen.getByText(/concluded \(S-bundle\)/)).toBeTruthy()
    expect(screen.getByText(/DIAG 2 · 谱系边 4 · 死胡同 1/)).toBeTruthy()
    expect(screen.getByText(/adjusted_alpha/)).toBeTruthy()
    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.queryByRole('note')).toBeNull()
  })

  it('displays failure receipt when verification fails (e.g. tampered bundle)', async () => {
    const bytes = new Uint8Array([80, 75, 3, 4])
    vi.mocked(api.exportProofBundle).mockResolvedValue({
      bytes,
      bundleSha256: 'tamperedsha',
      filename: 'proof-bundle-S-bundle-v2.zip',
    })
    vi.mocked(api.verifyProofBundle).mockResolvedValue({
      ok: false,
      reason: 'SQLite events hash chain mismatch at seq 3',
      verification_level: 'research_proof_bundle/v2',
      holdout_labels_excluded: true,
      bundle_sha256: 'tamperedsha',
    })

    render(<ProofBundlePanel run={makeRun()} />)
    fireEvent.click(screen.getByRole('button', { name: '一键编译、导出并验真 Proof Bundle v2' }))

    await waitFor(() => expect(screen.getByText(/Proof Bundle 验真失败/)).toBeTruthy())
    expect(screen.getByText('SQLite events hash chain mismatch at seq 3')).toBeTruthy()
  })

  it('locks export when study integrity_ok is false while still allowing local zip upload verify', async () => {
    const bytes = new Uint8Array([80, 75, 5, 6])
    vi.mocked(api.verifyProofBundle).mockResolvedValue({
      ok: true,
      reason: 'Local zip verified',
      verification_level: 'research_proof_bundle/v2',
      holdout_labels_excluded: true,
      bundle_sha256: 'localzipsha',
    })

    render(
      <ProofBundlePanel
        run={makeRun({
          live_compiler: {
            ok: false,
            integrity_ok: false,
            integrity_reason: 'tampered',
            global_liveness: 'integrity_locked',
            study_id: 'S-bundle',
            concluded_bindings: [],
            live_bindings: [],
            liveness_by_id: {},
            liveness_summary: {},
          },
        })}
      />,
    )

    const exportBtn = screen.getByRole('button', { name: '一键编译、导出并验真 Proof Bundle v2' }) as HTMLButtonElement
    expect(exportBtn.disabled).toBe(true)
    expect(screen.getByText(/当前 Study 未通过完整性校验，已禁止编译导出新的 Proof Bundle/)).toBeTruthy()

    const fileInput = screen.getByLabelText('上传本地 Proof Bundle ZIP 离线验真') as HTMLInputElement
    const file = {
      name: 'uploaded.zip',
      arrayBuffer: async () => bytes.buffer,
    } as unknown as File
    fireEvent.change(fileInput, { target: { files: [file] } })

    await waitFor(() =>
      expect(api.verifyProofBundle).toHaveBeenCalledWith(uint8ArrayToBase64(bytes), { require_signature: false }),
    )
    expect(screen.getByText('Proof Bundle 离线验真通过')).toBeTruthy()
  })
})
