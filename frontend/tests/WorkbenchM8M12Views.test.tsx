import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import {
  fetchWorkbenchLiterature,
  fetchWorkbenchMechanism,
  fetchWorkbenchOverview,
  fetchWorkbenchPaper,
  fetchWorkbenchSwarm,
  resetWorkbenchTokenCache,
  type M8LiteraturePayload,
  type M10SwarmPayload,
  type M11MechanismPayload,
  type M12PaperPayload,
} from '../src/apiWorkbench'
import { LiteratureGraphView } from '../src/components/LiteratureGraphView'
import { SwarmDebateView } from '../src/components/SwarmDebateView'
import { MechanismPaperView } from '../src/components/MechanismPaperView'
import type { InspectorItem } from '../src/workbench'

function makeM8Payload(): M8LiteraturePayload {
  return {
    schema_version: 'popper.workbench-m8-m12/v1',
    available: true,
    root_label: 'first-proof-carrying-paper',
    stats: {
      papers_total: 2,
      papers_fulltext: 1,
      papers_abstract_only: 1,
      claims_total: 3,
      claims_grounded: 2,
      claims_quarantined: 1,
      citations_total: 2,
      citations_grounded: 1,
      citations_quarantined: 1,
      contradictions_total: 1,
      contradictions_verified: 1,
    },
    papers: [
      {
        paper_id: 'P-chen-2019',
        title: 'Symplectic Recurrent Neural Networks',
        year: 2019,
        arxiv_id: '1909.13334',
        access_tier: 'fulltext',
        fulltext_sha256: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
        ft_id: 'FT-fe489fc5df94cf52',
      },
      {
        paper_id: 'P-gruver-2022',
        title: 'Deconstructing Inductive Biases of HNNs',
        year: 2022,
        arxiv_id: '2202.04836',
        access_tier: 'abstract_only',
        fulltext_sha256: null,
        ft_id: null,
      },
    ],
    claims: [
      {
        claim_id: 'CLM-chen-symplectic-stability',
        paper_id: 'P-chen-2019',
        claim_type: 'finding',
        statement: 'Symplectic integrators preserve Hamiltonian energy over long horizons.',
        ft_id: 'FT-fe489fc5df94cf52',
        quote: 'Symplectic integrators respect conserved quantities in Hamiltonian systems.',
        char_start: 2199,
        char_end: 2274,
        span_sha256: '05d993ad0eb91efe15a6ecee77d4b6b42bd42ea37424d115686bcba88bae3439',
        grounded: true,
        rejection_reason: null,
      },
      {
        claim_id: 'CLM-gruver-not-symplectic',
        paper_id: 'P-gruver-2022',
        claim_type: 'finding',
        statement: 'Direct acceleration modeling drives generalization over symplectic priors.',
        ft_id: 'FT-d7a3829904804153',
        quote: 'Improved generalization is the result of modeling acceleration directly.',
        char_start: 858,
        char_end: 930,
        span_sha256: 'b5eda6152f5db8915015a53b6d4f708916ce9f3159da0d5447a5f06e395be113',
        grounded: true,
        rejection_reason: null,
      },
      {
        claim_id: 'CLM-hallucinated-1',
        paper_id: 'P-gruver-2022',
        claim_type: 'finding',
        statement: 'Fabricated claim without fulltext span.',
        ft_id: null,
        quote: 'Not in source text.',
        char_start: null,
        char_end: null,
        span_sha256: 'deadbeef',
        grounded: false,
        rejection_reason: 'abstract_only_cannot_ground_fulltext',
      },
    ],
    citations: [],
    contradictions: [
      {
        contradiction_id: 'CTR-symplectic-vs-gruver',
        claim_a_id: 'CLM-chen-symplectic-stability',
        claim_b_id: 'CLM-gruver-not-symplectic',
        contradiction_type: 'empirical_conflict',
        summary: 'Chen attributes long-horizon stability to symplecticity whereas Gruver challenges it.',
        verified_both_grounded: true,
      },
    ],
    knowledge_gaps: [
      {
        gap_id: 'GAP-low',
        gap_kind: 'unchallenged_limitation',
        summary: 'Lower ranked gap.',
        claim_ids: ['CLM-gruver-not-symplectic'],
        paper_ids: ['P-gruver-2022'],
        contradiction_id: null,
        ft_ids: ['FT-d7a3829904804153'],
        span_sha256s: ['b5eda6152f5db8915015a53b6d4f708916ce9f3159da0d5447a5f06e395be113'],
        score: 0.75,
      },
      {
        gap_id: 'GAP-high',
        gap_kind: 'unresolved_contradiction',
        summary: 'Top ranked symplectic conflict.',
        claim_ids: ['CLM-chen-symplectic-stability', 'CLM-gruver-not-symplectic'],
        paper_ids: ['P-chen-2019', 'P-gruver-2022'],
        contradiction_id: 'CTR-symplectic-vs-gruver',
        ft_ids: ['FT-fe489fc5df94cf52', 'FT-d7a3829904804153'],
        span_sha256s: [
          '05d993ad0eb91efe15a6ecee77d4b6b42bd42ea37424d115686bcba88bae3439',
          'b5eda6152f5db8915015a53b6d4f708916ce9f3159da0d5447a5f06e395be113',
        ],
        score: 1.0,
      },
    ],
    charter: {
      charter_id: 'CHARTER-05565cd6b6aec38a',
      title: 'Resolving Symplectic Conflict',
      research_question: 'Does exact symplectic splitting outperform equal-order RK4?',
      status: 'proposed_unregistered',
      execution_ready: false,
      source_mode: 'deterministic',
      hypotheses: [
        {
          hypothesis_id: 'H-charter-1',
          statement: 'Yoshida-4 reduces chaotic drift by >= 10x.',
          falsification_criteria: ['Drift ratio < 2x on confirmation split.'],
        },
      ],
      null_control_plan: 'Damped negative control arm with FDR <= 0.05.',
    },
    charter_verification: {
      ok: true,
      charter_id: 'CHARTER-05565cd6b6aec38a',
      issues: [],
      verified_ft_ids: ['FT-fe489fc5df94cf52'],
    },
  }
}

function makeM10Payload(): M10SwarmPayload {
  return {
    schema_version: 'popper.workbench-m8-m12/v1',
    available: true,
    root_label: 'first-proof-carrying-paper',
    authority_boundary: 'single_scientific_authority',
    confirmation_unlocked: false,
    chain_verification: { ok: true, count: 6, reason: null },
    summary: {
      schema_version: 'popper.research-swarm/v1',
      chain_ok: true,
      chain_reason: null,
      total_entries: 6,
      envelope_count: 5,
      decision_count: 1,
      envelopes_by_role: { scout: 1, theorist: 1, engineer: 1, skeptic: 1, statistician: 1 },
      rounds: [1],
      latest_decision: {
        decision_id: 'ADJ-R1-001',
        proposal_id: 'H-charter-1',
        round_idx: 1,
        outcome: 'revisions_required',
        reasons: ['Skeptic flagged missing damped control baseline.'],
        blocking_skeptic_ids: ['ENV-SKEP-R1-block'],
        statistician_envelope_id: 'ENV-STAT-R1-001',
        authority_boundary: 'single_scientific_authority',
        confirmation_unlocked: false,
      },
      authority_boundary: 'single_scientific_authority',
      confirmation_unlocked: false,
    },
    envelopes: [
      {
        seq: 1,
        entry_kind: 'envelope',
        entry_id: 'ENV-SCOU-R1-001',
        round_idx: 1,
        role: 'scout',
        payload: {
          gap_ids: ['GAP-high'],
          contradiction_ids: ['CTR-symplectic-vs-gruver'],
          ft_ids: ['FT-fe489fc5df94cf52'],
          summary: 'Identified verified symplectic contradiction.',
        },
        prev_sha256: '0000000000000000',
        entry_sha256: '1111111111111111aaaa',
        created_at: '2026-12-26T17:25:28+00:00',
      },
      {
        seq: 2,
        entry_kind: 'envelope',
        entry_id: 'ENV-THEO-R1-001',
        round_idx: 1,
        role: 'theorist',
        payload: {
          hypothesis_id: 'H-charter-1',
          statement: 'Yoshida-4 splitting reduces chaotic drift.',
        },
        prev_sha256: '1111111111111111aaaa',
        entry_sha256: '2222222222222222bbbb',
        created_at: '2026-12-26T17:25:29+00:00',
      },
      {
        seq: 3,
        entry_kind: 'envelope',
        entry_id: 'ENV-ENGI-R1-001',
        round_idx: 1,
        role: 'engineer',
        payload: {
          preflight_ok: true,
          target_files: ['src/symplectic_splitting.py'],
          notes: 'Worktree preflight passed.',
        },
        prev_sha256: '2222222222222222bbbb',
        entry_sha256: '3333333333333333cccc',
        created_at: '2026-12-26T17:25:30+00:00',
      },
      {
        seq: 4,
        entry_kind: 'envelope',
        entry_id: 'ENV-SKEP-R1-block',
        round_idx: 1,
        role: 'skeptic',
        payload: {
          verdict: 'block',
          severity: 'blocking',
          check_kind: 'negative_control_gap',
          findings: ['Missing damped non-Hamiltonian negative control arm.'],
          required_remediation: ['Add gamma=0.02 damped control test.'],
        },
        prev_sha256: '3333333333333333cccc',
        entry_sha256: '4444444444444444dddd',
        created_at: '2026-12-26T17:25:31+00:00',
      },
      {
        seq: 5,
        entry_kind: 'envelope',
        entry_id: 'ENV-STAT-R1-001',
        round_idx: 1,
        role: 'statistician',
        payload: {
          approved: true,
          dev_runs_planned: 1,
          dev_runs_remaining: 4,
          multiplicity_m_after: 1,
          tau_eff: 0.05,
          reason: 'Approved within dev budget (1/4), M_after=1.',
        },
        prev_sha256: '4444444444444444dddd',
        entry_sha256: '5555555555555555eeee',
        created_at: '2026-12-26T17:25:32+00:00',
      },
    ],
    decisions: [
      {
        seq: 6,
        entry_kind: 'decision',
        entry_id: 'ADJ-R1-001',
        round_idx: 1,
        role: 'adjudicator',
        payload: {
          decision_id: 'ADJ-R1-001',
          proposal_id: 'H-charter-1',
          round_idx: 1,
          outcome: 'revisions_required',
          reasons: ['Skeptic flagged missing damped control baseline.'],
          blocking_skeptic_ids: ['ENV-SKEP-R1-block'],
          statistician_envelope_id: 'ENV-STAT-R1-001',
          authority_boundary: 'single_scientific_authority',
          confirmation_unlocked: false,
        },
        prev_sha256: '5555555555555555eeee',
        entry_sha256: '6666666666666666ffff',
        created_at: '2026-12-26T17:25:33+00:00',
      },
    ],
  }
}

function makeM11Payload(): M11MechanismPayload {
  return {
    schema_version: 'popper.workbench-m8-m12/v1',
    available: true,
    root_label: 'first-proof-carrying-paper',
    program: {
      program_id: 'PROG-henon-heiles-symplectic-v1',
      title: 'Symplectic Phase-Space Volume Preservation',
      claim_statement: 'Exact symplectic splitting bounds long-horizon energy drift.',
      nodes: [
        { node_id: 'symplectic_splitting', label: 'Yoshida-4 Splitting', role: 'intervention' },
        { node_id: 'phase_space_volume', label: 'Liouville det(J)=1', role: 'mediator' },
        { node_id: 'energy_drift', label: 'Bounded Energy Drift', role: 'outcome' },
        { node_id: 'truncation_order', label: 'Local Truncation Order O(dt^5)', role: 'confounder' },
      ],
      edges: [
        { source: 'symplectic_splitting', target: 'phase_space_volume', sign: 'positive', description: 'Canonical drift/kick' },
        { source: 'phase_space_volume', target: 'energy_drift', sign: 'positive', description: 'Shadow Hamiltonian' },
        { source: 'truncation_order', target: 'energy_drift', sign: 'nonlinear', description: 'Local step accuracy only' },
      ],
      rival_mechanism_id: 'RIVAL-local-order',
    },
    battery: {
      battery_id: 'BAT-037708ca',
      program_id: 'PROG-henon-heiles-symplectic-v1',
      battery_sha256: '037708ca7fd44778dc43a1a44dc68c8e5d911d7d00117bc9cb08d691b9e152aa',
      tests: [
        {
          test_id: 'IT-NEG-1',
          kind: 'negative_control',
          target_nodes: ['symplectic_splitting', 'energy_drift'],
          target_edges: [],
          expected_behavior: 'Damped system exhibits real dissipation.',
          required: true,
        },
        {
          test_id: 'IT-ABL-1',
          kind: 'targeted_ablation',
          target_nodes: ['phase_space_volume', 'energy_drift'],
          target_edges: ['phase_space_volume->energy_drift'],
          expected_behavior: 'RK4 degrades chaotic conservation.',
          required: true,
        },
        {
          test_id: 'IT-INV-1',
          kind: 'invariance_perturbation',
          target_nodes: ['truncation_order'],
          target_edges: [],
          expected_behavior: 'Shifted initial phase stays bounded.',
          required: true,
        },
        {
          test_id: 'IT-FRM-1',
          kind: 'formal_invariant_check',
          target_nodes: ['energy_drift'],
          target_edges: [],
          expected_behavior: '|det(J)-1| <= 1e-6.',
          required: true,
        },
      ],
    },
    results: [
      {
        test_id: 'IT-NEG-1',
        kind: 'negative_control',
        passed: true,
        metric_delta: 0.1077,
        evaluator_receipt_sha256: 'b0aafacab5bcf00165e955415754fd7a8f5c53af8aa225d35f89e456a9502591',
        notes: 'Damped drift confirmed.',
      },
      {
        test_id: 'IT-ABL-1',
        kind: 'targeted_ablation',
        passed: true,
        metric_delta: 12.2796,
        evaluator_receipt_sha256: 'b0aafacab5bcf00165e955415754fd7a8f5c53af8aa225d35f89e456a9502591',
        notes: '12.28x drift reduction.',
      },
      {
        test_id: 'IT-INV-1',
        kind: 'invariance_perturbation',
        passed: true,
        metric_delta: 3.358e-6,
        evaluator_receipt_sha256: 'b0aafacab5bcf00165e955415754fd7a8f5c53af8aa225d35f89e456a9502591',
        notes: 'Phase shift invariant.',
      },
      {
        test_id: 'IT-FRM-1',
        kind: 'formal_invariant_check',
        passed: true,
        metric_delta: 8.577e-12,
        evaluator_receipt_sha256: 'b0aafacab5bcf00165e955415754fd7a8f5c53af8aa225d35f89e456a9502591',
        notes: 'Liouville invariant holds.',
      },
    ],
    verdict: {
      verdict_id: 'MVR-c09a695bd8bbc6c1',
      program_id: 'PROG-henon-heiles-symplectic-v1',
      battery_id: 'BAT-037708ca',
      battery_sha256: '037708ca7fd44778dc43a1a44dc68c8e5d911d7d00117bc9cb08d691b9e152aa',
      mechanism_status: 'mechanistically_corroborated_within_tested_interventions',
      passed_tests: ['IT-NEG-1', 'IT-ABL-1', 'IT-INV-1', 'IT-FRM-1'],
      failed_tests: [],
      missing_tests: [],
      reasons: ['All 4 mandatory discriminating classes passed.'],
      verdict_sha256: 'c09a695bd8bbc6c1e5357b44d0208249c7302ccdf89d73f2f9582aec7c2e82fc',
    },
    evaluator_receipts: [],
  }
}

function makeM12Payload(): M12PaperPayload {
  return {
    schema_version: 'popper.workbench-m8-m12/v1',
    available: true,
    root_label: 'first-proof-carrying-paper',
    paper_ast: null,
    verification: {
      ok: true,
      paper_id: 'PAPER-henon-heiles-symplectic-v1',
      manifest_sha256: '7d849dd159b70d999e2d63409d74390b1f408e4f5a683f5d405b3ed50dd241c8',
      issues: [],
      verified_files: ['manuscript.md', 'manuscript.tex', 'paper_ast.json'],
      verified_citations: ['chen2019srnn'],
    },
    peer_review: {
      review_id: 'REVW-c734643387444f',
      paper_id: 'PAPER-henon-heiles-symplectic-v1',
      decision: 'accept_verified',
      critiques: [],
      follow_up_requests: [
        {
          request_id: 'FREQ-001',
          source_critique_id: 'CRIT-001',
          target_kind: 'ablation',
          specification: 'Test non-separable Hamiltonian extension in follow-up study.',
          status: 'proposed_unregistered',
          execution_ready: false,
        },
      ],
      verification_ok: true,
    },
    manuscript_md: [
      '# Proof-Carrying Symplectic Dynamics',
      '',
      '**Authors:** Popper Pipeline · **Paper ID:** `PAPER-henon-heiles-symplectic-v1`',
      '',
      '## Abstract',
      '',
      'Prior work debates symplectic structure [[ref:chen2019srnn|FT-fe489fc5df94cf52|05d993ad0eb9]].',
      'Yoshida splitting achieves a reduction ratio of 12.28 [[ev:chaotic_reduction_ratio|obs:OBS-m9-ratio-ch|rcpt:b0aafacab5bc]].',
      '',
      '| Integrator | Symplectic | Regular Max Drift | Chaotic Max Drift | Liouville |det(J)-1| |',
      '| --- | --- | --- | --- | --- |',
      '| Yoshida Splitting (4th-order) | Yes | 1.50e-6 [[ev:chaotic_reduction_ratio|obs:OBS-m9-ratio-ch]] | 3.11e-6 | 8.58e-12 |',
    ].join('\n'),
    manuscript_tex: '\\documentclass{article}\n\\begin{document}\nProof-Carrying Paper\n\\end{document}',
    manifest: {
      paper_id: 'PAPER-henon-heiles-symplectic-v1',
      title: 'Proof-Carrying Symplectic Dynamics',
      manifest_sha256: '7d849dd159b70d999e2d63409d74390b1f408e4f5a683f5d405b3ed50dd241c8',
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
          label: 'Chaotic energy drift reduction ratio (RK4/Yoshida-4)',
          value: 12.2796,
          unit: 'ratio',
          claim_id: 'CLM-henon-heiles-symplectic',
          observation_id: 'OBS-m9-ratio-ch',
          receipt_sha256: 'b0aafacab5bcf00165e955415754fd7a8f5c53af8aa225d35f89e456a9502591',
        },
      ],
    },
  }
}

describe('apiWorkbench typed read-only client', () => {
  beforeEach(() => {
    resetWorkbenchTokenCache()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    cleanup()
  })

  it('authenticates via /api/session and sends X-Popper-Token across all 5 endpoints', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/session') {
        return new Response(JSON.stringify({ token: 'tok-wb-123' }), { status: 200 })
      }
      expect((init?.headers as Record<string, string>)['X-Popper-Token']).toBe('tok-wb-123')
      expect(init?.method).toBe('GET')
      if (url === '/api/v1/workbench/overview') {
        return new Response(JSON.stringify({
          data: {
            schema_version: 'popper.workbench-m8-m12/v1',
            authority_boundary: 'single_scientific_authority',
            holdout_sealed: true,
            available: { literature: true, swarm: true, mechanism: true, paper: true },
            active_root_label: 'showcase',
          },
        }), { status: 200 })
      }
      return new Response(JSON.stringify({ data: { available: false, url } }), { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)

    const overview = await fetchWorkbenchOverview()
    expect(overview.holdout_sealed).toBe(true)
    expect(overview.available.literature).toBe(true)

    await fetchWorkbenchLiterature({ topic: 'symplectic', limit: 15 })
    await fetchWorkbenchSwarm()
    await fetchWorkbenchMechanism()
    await fetchWorkbenchPaper()

    const urls = fetchMock.mock.calls.map(([u]) => String(u))
    expect(urls).toEqual([
      '/api/session',
      '/api/v1/workbench/overview',
      '/api/v1/workbench/m8-literature?topic=symplectic&limit=15',
      '/api/v1/workbench/m10-swarm',
      '/api/v1/workbench/m11-mechanism',
      '/api/v1/workbench/m12-paper',
    ])
  })
})

describe('LiteratureGraphView (M8)', () => {
  afterEach(() => {
    cleanup()
  })

  it('renders papers, contradictions, ranked gaps, quarantined counter, charter card, and inspects FT quotes', () => {
    const onInspect = vi.fn<(item: InspectorItem) => void>()
    render(<LiteratureGraphView data={makeM8Payload()} onInspect={onInspect} />)

    expect(screen.getByText('Symplectic Recurrent Neural Networks')).toBeTruthy()
    expect(screen.getByText('Deconstructing Inductive Biases of HNNs')).toBeTruthy()
    expect(screen.getByText('CTR-symplectic-vs-gruver')).toBeTruthy()
    // Singular pluralization for 1 grounded claim
    expect(screen.getAllByText('1 grounded claim').length).toBe(2)
    expect(screen.queryByText('1 grounded claims')).toBeNull()

    // Quarantined hallucination counter = 1 claim + 1 citation = 2
    const quarantineCard = screen.getByTestId('quarantined-hallucination-counter')
    expect(within(quarantineCard).getByText('2')).toBeTruthy()

    // ResearchCharter card preserves safety invariants
    const charterCard = screen.getByTestId('research-charter-card')
    expect(within(charterCard).getByText('proposed_unregistered')).toBeTruthy()
    expect(within(charterCard).getByText('execution_ready=false')).toBeTruthy()
    expect(within(charterCard).getByText('Charter Verified')).toBeTruthy()

    // Fulltext filter hides abstract-only paper
    fireEvent.click(screen.getByRole('button', { name: /Fulltext \(1\)/i }))
    expect(screen.getByText('Symplectic Recurrent Neural Networks')).toBeTruthy()
    expect(screen.queryByText('Deconstructing Inductive Biases of HNNs')).toBeNull()

    // Clicking a verbatim quote opens InspectorDrawer payload with spanSha256
    const matchingQuotes = screen.getAllByText(/Symplectic integrators respect conserved quantities/i)
    expect(matchingQuotes.length).toBeGreaterThanOrEqual(2)
    fireEvent.click(matchingQuotes[0])
    expect(onInspect).toHaveBeenCalledTimes(1)
    const inspected = onInspect.mock.calls[0][0]
    expect(inspected.kind).toBe('ft')
    if (inspected.kind === 'ft') {
      expect(inspected.id).toBe('FT-fe489fc5df94cf52')
      expect(inspected.spanSha256).toBe('05d993ad0eb91efe15a6ecee77d4b6b42bd42ea37424d115686bcba88bae3439')
      expect(inspected.quote).toContain('Symplectic integrators')
    }

    // Ranked knowledge gaps are sorted by score descending (GAP-high before GAP-low)
    const highGapEl = screen.getByText('GAP-high')
    const lowGapEl = screen.getByText('GAP-low')
    expect(Boolean(highGapEl.compareDocumentPosition(lowGapEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
  })

  it('renders a graceful unavailable state when literature_graph.sqlite is absent', () => {
    render(
      <LiteratureGraphView
        data={{
          schema_version: 'popper.workbench-m8-m12/v1',
          available: false,
          root_label: null,
          stats: {},
          papers: [],
          claims: [],
          citations: [],
          contradictions: [],
          knowledge_gaps: [],
          charter: null,
          charter_verification: null,
        }}
      />,
    )
    expect(screen.getByText(/No indexed literature graph in this workspace/i)).toBeTruthy()
  })
})

describe('SwarmDebateView (M10)', () => {
  afterEach(() => {
    cleanup()
  })

  it('renders authority header, hash chain, tau_eff pill, blocking skeptic callout, role filtering, and inspect callback', () => {
    const onInspect = vi.fn<(item: InspectorItem) => void>()
    render(<SwarmDebateView data={makeM10Payload()} onInspect={onInspect} />)

    expect(screen.getByText('Single Authority · Confirmation Locked')).toBeTruthy()
    expect(screen.getByText(/SHA-256 Chain Verified · 6/i)).toBeTruthy()
    expect(screen.getByTestId('statistician-tau-pill').textContent).toContain('tau_eff(1) = 0.0500')
    expect(screen.getByRole('alert').textContent).toContain('Blocking Skeptic Callout')

    // Role filter narrows timeline to Statistician only
    fireEvent.click(screen.getByRole('button', { name: /Statistician \(1\)/i }))
    expect(screen.queryByText(/Identified verified symplectic contradiction/i)).toBeNull()
    expect(screen.getByText(/tau_eff\(1\) = 0.0500 · dev 1\/4/i)).toBeTruthy()

    // Expand envelope and click Inspect
    fireEvent.click(screen.getByRole('button', { name: /Statistician/i, expanded: false }))
    expect(screen.getByText(/Approved within dev budget/i)).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: /^Inspect$/i }))
    expect(onInspect).toHaveBeenCalledTimes(1)
    const item = onInspect.mock.calls[0][0]
    expect(item.kind).toBe('swarm_envelope')
    if (item.kind === 'swarm_envelope') {
      expect(item.id).toBe('ENV-STAT-R1-001')
      expect(item.role).toBe('statistician')
      expect(item.envelopeSha256).toBe('5555555555555555eeee')
    }
  })

  it('renders a graceful unavailable state when debate.sqlite is absent', () => {
    render(
      <SwarmDebateView
        data={{
          schema_version: 'popper.workbench-m8-m12/v1',
          available: false,
          root_label: null,
          summary: null,
          chain_verification: null,
          envelopes: [],
          decisions: [],
          authority_boundary: 'single_scientific_authority',
          confirmation_unlocked: false,
        }}
      />,
    )
    expect(screen.getByText(/No swarm debate transcript in this workspace/i)).toBeTruthy()
  })
})

describe('MechanismPaperView (M11–M12)', () => {
  afterEach(() => {
    cleanup()
  })

  it('renders M11 SVG DAG + 4-class battery + verdict, switches to M12 reader, and inspects [[ev]] / [[ref]] pills', async () => {
    const onInspect = vi.fn<(item: InspectorItem) => void>()
    render(
      <MechanismPaperView
        mechanismData={makeM11Payload()}
        paperData={makeM12Payload()}
        onInspect={onInspect}
      />,
    )

    // M11 Causal DAG & Verdict + word-boundary wrapping (O(dt^5) never split mid-token)
    const dagSvg = screen.getByRole('img', { name: /Causal DAG for PROG-henon-heiles-symplectic-v1/i })
    expect(dagSvg).toBeTruthy()
    const svgTextLines = Array.from(dagSvg.querySelectorAll('text')).map((el) => el.textContent ?? '')
    expect(svgTextLines.some((line) => line.includes('O(dt^5)'))).toBe(true)
    expect(screen.getByTestId('mechanism-verdict-badge').textContent).toContain(
      'mechanistically_corroborated_within_tested_interventions',
    )
    expect(screen.getByText('Negative Control')).toBeTruthy()
    expect(screen.getByText('Targeted Ablation')).toBeTruthy()
    expect(screen.getByText('Invariance Perturbation')).toBeTruthy()
    expect(screen.getByText('Formal Invariant Check')).toBeTruthy()

    // Click DAG intervention node -> triggers onInspect with kind='mechanism'
    fireEvent.click(screen.getByRole('button', { name: /intervention: Yoshida-4 Splitting/i }))
    expect(onInspect).toHaveBeenCalledTimes(1)
    expect(onInspect.mock.calls[0][0].kind).toBe('mechanism')

    // Switch segmented tab to Proof-Carrying Paper (M12)
    fireEvent.click(screen.getByRole('tab', { name: /Proof-Carrying Paper \(M12\)/i }))
    const reader = screen.getByLabelText('Rendered proof-carrying manuscript')
    expect(screen.getByText('Proof-Carrying Symplectic Dynamics')).toBeTruthy()
    expect(screen.getByText('accept_verified')).toBeTruthy()
    expect(screen.getByText('FREQ-001')).toBeTruthy()
    expect(screen.getByText(/execution_ready=false/i)).toBeTruthy()

    // Inline **bold** and `code` render semantically with zero literal markers
    expect(reader.querySelector('strong')?.textContent).toBe('Authors:')
    expect(within(reader).getByText('PAPER-henon-heiles-symplectic-v1').tagName).toBe('CODE')
    expect(reader.textContent).not.toContain('**Authors:**')

    // Markdown table preserves |det(J)-1| header in 5 columns and renders clickable [[ev:...]] pill inside cells
    const tableHeaders = Array.from(reader.querySelectorAll('th')).map((th) => th.textContent?.trim())
    expect(tableHeaders).toEqual([
      'Integrator',
      'Symplectic',
      'Regular Max Drift',
      'Chaotic Max Drift',
      'Liouville |det(J)-1|',
    ])

    // Click [[ref:...]] pill -> opens citation inspector with verbatim excerpt
    fireEvent.click(screen.getByRole('button', { name: /\[chen2019srnn/i }))
    expect(onInspect).toHaveBeenCalledTimes(2)
    const refInspect = onInspect.mock.calls[1][0]
    expect(refInspect.kind).toBe('citation')
    if (refInspect.kind === 'citation') {
      expect(refInspect.id).toBe('FT-fe489fc5df94cf52')
      expect(refInspect.quote).toContain('Symplectic integrators respect conserved quantities')
    }

    // Click [[ev:...]] pill in prose AND inside table cell -> opens observation inspector with value + receipt hash
    const evButtons = screen.getAllByRole('button', { name: /ev:chaotic_reduction_ratio/i })
    expect(evButtons.length).toBe(2)
    fireEvent.click(evButtons[1])
    expect(onInspect).toHaveBeenCalledTimes(3)
    const evInspect = onInspect.mock.calls[2][0]
    expect(evInspect.kind).toBe('obs')
    if (evInspect.kind === 'obs') {
      expect(evInspect.id).toBe('OBS-m9-ratio-ch')
      expect(evInspect.value).toBe(12.2796)
    }

    // Toggle to Raw LaTeX (manuscript.tex)
    fireEvent.click(screen.getByRole('tab', { name: /Raw LaTeX \(manuscript\.tex\)/i }))
    await waitFor(() => {
      expect(screen.getByLabelText('Raw LaTeX manuscript').textContent).toContain('\\documentclass{article}')
    })
  })

  it('renders graceful unavailable states when M11 and M12 artifacts are absent', () => {
    render(
      <MechanismPaperView
        mechanismData={{
          schema_version: 'popper.workbench-m8-m12/v1',
          available: false,
          root_label: null,
          program: null,
          battery: null,
          results: [],
          verdict: null,
          evaluator_receipts: [],
        }}
        paperData={{
          schema_version: 'popper.workbench-m8-m12/v1',
          available: false,
          root_label: null,
          paper_ast: null,
          verification: null,
          peer_review: null,
          manuscript_md: null,
          manuscript_tex: null,
          manifest: null,
        }}
      />,
    )

    expect(screen.getByText(/No causal mechanism artifacts in this workspace/i)).toBeTruthy()
    fireEvent.click(screen.getByRole('tab', { name: /Proof-Carrying Paper \(M12\)/i }))
    expect(screen.getByText(/No compiled proof-carrying paper in this workspace/i)).toBeTruthy()
  })
})
