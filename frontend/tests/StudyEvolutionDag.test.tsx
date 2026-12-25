import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import type { ResearchRunState } from '../src/api'
import { StudyEvolutionDag } from '../src/components/StudyEvolutionDag'

function makeRun(overrides: Partial<ResearchRunState> = {}): ResearchRunState {
  return {
    ok: true,
    run_dir: 'C:/synthetic/study-evo',
    manifest: {
      study_id: 'S-evo',
      project: 'C:/synthetic',
      study_ref: { kind: 'study', id: 'S-evo' },
    },
    study: {
      entity_id: 'S-evo',
      entity_ref: { kind: 'study', id: 'S-evo' },
      status: 'active',
      family_id: 'fam-1',
      question: 'Evolution test question',
    },
    hypotheses: [
      {
        entity_id: 'H-1',
        entity_ref: { kind: 'hypothesis', id: 'H-1' },
        status: 'tested',
        version: 2,
        parent_version: 1,
        mechanism: 'Adaptive step size refinement',
        applicability: 'smooth ODE',
        predictions: ['Lower error'],
        falsification: ['Error increases'],
        alternatives: [],
      },
    ],
    observations: [
      {
        entity_id: 'OBS-dev-1',
        entity_ref: { kind: 'observation', id: 'OBS-dev-1' },
        status: 'recorded',
        hypothesis_id: 'H-1',
        run_id: 'RUN-1',
        value: 0.012,
        unit: 'mae',
        uncertainty: 0.002,
        scope: 'dev',
        trust: 'dev',
      },
    ],
    claims: [
      {
        entity_id: 'clm_aaaaaaaaaaaaaaaaaaaaaaaaaa',
        entity_ref: { kind: 'claim', id: 'clm_aaaaaaaaaaaaaaaaaaaaaaaaaa' },
        status: 'supported_in_scope',
        study_id: 'S-evo',
        decision_id: 'DEC-1',
        hypothesis_id: 'H-1',
        hypothesis_version: 2,
        design_id: 'D-1',
        observation_refs: ['OBS-dev-1'],
        metric: 'mae',
        metric_direction: 'min',
        oriented_delta: 0.05,
        min_meaningful_effect: 0.01,
        scope: 'registered_independent_confirmation',
        limitations: [],
      },
    ],
    experiment_graph: {
      schema_version: '1.0',
      study_id: 'S-evo',
      nodes: [
        {
          kind: 'code_revision',
          id: 'REV-1111',
          status: 'immutable',
          source_control: { kind: 'git', source_files_clean: false },
        },
      ],
      edges: [],
      integrity: { ok: true, issues: [] },
    },
    evolution_graph: {
      schema_version: '1.0',
      study_id: 'S-evo',
      followup_lineage: null,
      revisions: [
        { hypothesis_id: 'H-1', version: 1, parent_version: null, origin: 'created', seq: 1 },
        { hypothesis_id: 'H-1', version: 2, parent_version: 1, origin: 'revised', seq: 4 },
      ],
      edges: [
        {
          edge_id: 'E-1',
          study_id: 'S-evo',
          source_kind: 'hypothesis',
          source_id: 'H-1',
          relation: 'evolved_to',
          target_kind: 'hypothesis',
          target_id: 'H-2',
          created_seq: 5,
        },
        {
          edge_id: 'E-2',
          study_id: 'S-evo',
          source_kind: 'code_revision',
          source_id: 'REV-1111',
          relation: 'mutated_to',
          target_kind: 'code_revision',
          target_id: 'REV-2222',
          created_seq: 6,
        },
        {
          edge_id: 'E-3',
          study_id: 'S-evo',
          source_kind: 'run',
          source_id: 'RUN-1',
          relation: 'diagnosed_as',
          target_kind: 'diagnostic',
          target_id: 'DIAG-0123456789abcdef',
          created_seq: 7,
        },
      ],
      failure_modes: [
        {
          pattern_id: 'PAT-dead-001',
          study_id: 'S-evo',
          hypothesis_id: 'H-1',
          hypothesis_version: 1,
          design_id: 'D-1',
          revision_id: 'REV-1111',
          source_split: 'dev_diag',
          failure_kind: 'boundary_violation',
          signature_hash: 'deadbeef12345678',
          pattern: { reason: 'Stiff boundary instability on high-step regime' },
          evidence_refs: ['OBS-dev-1'],
          diagnostic_refs: ['DIAG-0123456789abcdef'],
          created_seq: 8,
        },
      ],
      diagnostics: [
        {
          diag_id: 'DIAG-0123456789abcdef',
          run_id: 'RUN-1',
          design_id: 'D-1',
          hypothesis_id: 'H-1',
          hypothesis_version: 1,
          source_split: 'dev_diag',
        },
      ],
      counts: {
        edges: 3,
        failure_modes: 1,
        diagnostics: 1,
        revisions: 2,
      },
    },
    ...overrides,
  }
}

describe('StudyEvolutionDag', () => {
  it('renders a clean empty state without role=status/note when evolution_graph is absent', () => {
    render(
      <StudyEvolutionDag
        run={{
          ok: true,
          run_dir: 'C:/synthetic/empty',
          hypotheses: [],
          revisions: [],
        }}
      />,
    )
    expect(screen.getByText(/当前 Study 尚无演化图谱记录/)).toBeTruthy()
    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.queryByRole('note')).toBeNull()
  })

  it('renders M5 hypothesis versions, lineage edges, dead-end failure modes, and fires drilldown callbacks', () => {
    const onDrilldown = vi.fn()
    render(<StudyEvolutionDag run={makeRun()} onDrilldown={onDrilldown} />)

    expect(screen.getByText(/假设修订 2/)).toBeTruthy()
    expect(screen.getByText(/谱系边 3/)).toBeTruthy()
    expect(screen.getByText(/死胡同 1/)).toBeTruthy()
    expect(screen.getByText('v2 ← v1 (revised)')).toBeTruthy()
    expect(screen.getByText('未提交改动')).toBeTruthy()
    expect(screen.getByText('Stiff boundary instability on high-step regime')).toBeTruthy()
    expect(screen.getByText('deadbeef12345678')).toBeTruthy()

    // Filter edges by relation
    fireEvent.change(screen.getByLabelText('筛选演化关系'), { target: { value: 'mutated_to' } })
    expect(screen.getByText(/谱系演化边（1\/3）/)).toBeTruthy()
    expect(screen.getByText('REV-2222')).toBeTruthy()
    expect(screen.queryByText('H-2')).toBeNull()

    // Drilldown clicks
    fireEvent.click(screen.getByRole('button', { name: /REV REV-1111/ }))
    expect(onDrilldown).toHaveBeenCalledWith({ kind: 'revision', id: 'REV-1111' })

    fireEvent.click(screen.getByRole('button', { name: /DIAG DIAG-0123456789abcdef/ }))
    expect(onDrilldown).toHaveBeenCalledWith({ kind: 'diagnostic', id: 'DIAG-0123456789abcdef' })

    fireEvent.click(screen.getByRole('button', { name: /OBS OBS-dev-1/ }))
    expect(onDrilldown).toHaveBeenCalledWith({ kind: 'observation', id: 'OBS-dev-1' })

    fireEvent.click(screen.getByRole('button', { name: /CLAIM clm_aaaaaaaaaaaaaaaaaaaaaaaaaa/ }))
    expect(onDrilldown).toHaveBeenCalledWith({ kind: 'claim', id: 'clm_aaaaaaaaaaaaaaaaaaaaaaaaaa' })

    fireEvent.click(screen.getByRole('button', { name: 'PAT-dead-001' }))
    expect(onDrilldown).toHaveBeenCalledWith({ kind: 'failure_mode', id: 'PAT-dead-001' })
    expect(screen.getByText('失败模式详情 · PAT-dead-001')).toBeTruthy()

    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.queryByRole('note')).toBeNull()
  })

  it('surfaces experiment_graph integrity issues when integrity.ok is false', () => {
    const run = makeRun({
      experiment_graph: {
        schema_version: '1.0',
        study_id: 'S-evo',
        nodes: [],
        edges: [],
        integrity: {
          ok: false,
          issues: [{ code: 'revision_hash_mismatch', entity_id: 'REV-1111', reference: 'model.py' }],
        },
      },
    })
    render(<StudyEvolutionDag run={run} />)
    expect(screen.getByText(/实验溯源图完整性：存在断链 \/ 篡改/)).toBeTruthy()
    expect(screen.getByText('revision_hash_mismatch')).toBeTruthy()
  })
})
