import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { PipelineProgressPanel } from '../PipelineProgressPanel';
import { reducePipelineEvents } from '../../utils/pipelineProgress';
import { PipelineEvent, PipelineSpec } from '../../types';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const REAL_8_NODE_SPEC: PipelineSpec = {
  version: '1.0',
  node_count: 8,
  max_review_attempts: 3,
  max_test_attempts: 2,
  max_repair_attempts: 2,
  nodes: [
    { id: 'context', label: 'Context', description: 'Resolve imports + retrieve repo context', order: 1, conditional: false },
    { id: 'detect', label: 'Detect', description: 'Find bugs, cite exact lines', order: 2, conditional: false, max_attempts: 3 },
    { id: 'review', label: 'Review', description: 'Validate citations and patch', order: 3, conditional: false },
    { id: 'security', label: 'Security', description: 'SAST + patched-file scan', order: 4, conditional: false },
    { id: 'generate_tests', label: 'Generate Tests', description: 'Generate targeted pytest suite', order: 5, conditional: false, max_attempts: 2 },
    { id: 'sandbox', label: 'Sandbox', description: 'Original vs patched in isolated container', order: 6, conditional: false },
    { id: 'analyze_results', label: 'Analyze Results', description: 'Classify outcome', order: 7, conditional: false },
    { id: 'prepare_repair', label: 'Prepare Repair', description: 'Conditional loop back to Detect, max 2', order: 8, conditional: true, max_attempts: 2 },
  ],
};

describe('PipelineProgressPanel', () => {
  it('renders 8 nodes from spec and uses no timers to advance state', () => {
    vi.useFakeTimers();
    const events: PipelineEvent[] = [
      { event_type: 'node_started', run_id: 'r1', file: 'app.py', node: 'context', timestamp: '2026-12-04T10:00:00Z' },
    ];
    const fpMap = reducePipelineEvents(REAL_8_NODE_SPEC, events, ['app.py']);

    render(
      <PipelineProgressPanel
        spec={REAL_8_NODE_SPEC}
        fileProgressMap={fpMap}
        events={events}
        activeFile="app.py"
        jobStatus="running"
      />
    );

    expect(screen.getByTestId('pipeline-title')).toHaveTextContent('Auditing & Verifying Code (8 Agent Nodes)');
    expect(screen.getByTestId('pipeline-active-file')).toHaveTextContent('app.py');

    for (const node of REAL_8_NODE_SPEC.nodes) {
      expect(screen.getByTestId(`pipeline-node-${node.id}`)).toBeInTheDocument();
    }
    expect(screen.getByTestId('pipeline-node-context')).toHaveAttribute('data-status', 'running');
    expect(screen.getByTestId('pipeline-node-detect')).toHaveAttribute('data-status', 'pending');

    // Advancing timers must NOT advance any node state
    vi.advanceTimersByTime(60_000);
    expect(screen.getByTestId('pipeline-node-context')).toHaveAttribute('data-status', 'running');
    expect(screen.getByTestId('pipeline-node-detect')).toHaveAttribute('data-status', 'pending');
  });

  it('shows done, retrying, skipped, failed, loop iterations, outcome badges, and real logs', () => {
    const events: PipelineEvent[] = [
      {
        event_type: 'node_finished', run_id: 'r1', file: 'app.py', node: 'context',
        timestamp: '2026-12-04T10:00:01Z', duration_ms: 45, summary: 'Context ok (2 dependencies)',
        metadata: { context_status: 'ok' },
      },
      {
        event_type: 'retry', run_id: 'r1', file: 'app.py', node: 'detect',
        timestamp: '2026-12-04T10:00:02Z', attempt: 2, max_attempts: 3,
        reason: 'Review rejected previous patch', summary: 'Detect: attempt 2 of 3',
      },
      {
        event_type: 'node_finished', run_id: 'r1', file: 'app.py', node: 'review',
        timestamp: '2026-12-04T10:00:03Z', duration_ms: 120, summary: 'Review approved',
        metadata: { review_status: 'approved' },
      },
      {
        event_type: 'node_skipped', run_id: 'r1', file: 'app.py', node: 'generate_tests',
        timestamp: '2026-12-04T10:00:04Z', reason: 'No testable functions',
      },
      {
        event_type: 'node_failed', run_id: 'r1', file: 'app.py', node: 'sandbox',
        timestamp: '2026-12-04T10:00:05Z', duration_ms: 300, reason: 'Docker daemon unavailable',
      },
      {
        event_type: 'repair', run_id: 'r1', file: 'app.py', node: 'prepare_repair',
        timestamp: '2026-12-04T10:00:06Z', attempt: 1, max_attempts: 2,
        reason: 'fix_insufficient', summary: 'Repair 1 of 2',
      },
      {
        event_type: 'throttle_wait', run_id: 'r1', file: 'app.py', node: 'detect',
        timestamp: '2026-12-04T10:00:07Z', reason: 'waiting on rate limit (4s)',
        metadata: { wait_seconds: 4 },
      },
    ];
    const fpMap = reducePipelineEvents(REAL_8_NODE_SPEC, events, ['app.py']);

    render(
      <PipelineProgressPanel
        spec={REAL_8_NODE_SPEC}
        fileProgressMap={fpMap}
        events={events}
        activeFile="app.py"
        jobStatus="running"
      />
    );

    expect(screen.getByTestId('pipeline-node-context')).toHaveAttribute('data-status', 'done');
    expect(screen.getByTestId('badge-context-status')).toHaveTextContent('ok');
    expect(screen.getByTestId('pipeline-node-detect')).toHaveAttribute('data-status', 'retrying');
    expect(screen.getByTestId('loop-label-detect')).toHaveTextContent('Detect: attempt 2 of 3');
    expect(screen.getByTestId('badge-review-status')).toHaveTextContent('approved');
    expect(screen.getByTestId('pipeline-node-generate_tests')).toHaveAttribute('data-status', 'skipped');
    expect(screen.getByText('No testable functions')).toBeInTheDocument();
    expect(screen.getByTestId('pipeline-node-sandbox')).toHaveAttribute('data-status', 'failed');
    expect(screen.getByText('Docker daemon unavailable')).toBeInTheDocument();
    expect(screen.getByTestId('loop-label-prepare_repair')).toHaveTextContent('Repair 1 of 2');
    expect(screen.getByTestId('pipeline-throttle-banner')).toHaveTextContent('waiting on rate limit (4s)');

    // Never mark a node done unless node_finished arrived
    expect(screen.getByTestId('pipeline-node-security')).toHaveAttribute('data-status', 'pending');
    expect(screen.getByTestId('pipeline-node-analyze_results')).toHaveAttribute('data-status', 'pending');

    // Toggle real execution logs
    fireEvent.click(screen.getByText('Show detailed execution logs'));
    const logsEl = screen.getByTestId('pipeline-execution-logs');
    expect(logsEl).toHaveTextContent('Context ok (2 dependencies)');
    expect(logsEl).toHaveTextContent('Repair 1 of 2');
  });

  it('never marks un-finished nodes as done when pipeline_finished arrives and supports multi-file repo rows', () => {
    const events: PipelineEvent[] = [
      {
        event_type: 'node_finished', run_id: 'r1', file: 'a.py', node: 'context',
        timestamp: '2026-12-04T10:00:01Z', duration_ms: 10, summary: 'Context ok',
        metadata: { context_status: 'ok' },
      },
      {
        event_type: 'pipeline_finished', run_id: 'r1', file: 'a.py',
        timestamp: '2026-12-04T10:00:02Z', summary: 'Completed',
      },
      {
        event_type: 'static_fallback', run_id: 'r2', file: 'b.py',
        timestamp: '2026-12-04T10:00:03Z', reason: 'job_llm_budget_exceeded',
      },
    ];
    const fpMap = reducePipelineEvents(REAL_8_NODE_SPEC, events);

    render(
      <PipelineProgressPanel
        spec={REAL_8_NODE_SPEC}
        fileProgressMap={fpMap}
        events={events}
        isRepoMode={true}
      />
    );

    expect(screen.getByTestId('repo-file-row-a.py')).toBeInTheDocument();
    expect(screen.getByTestId('repo-file-row-b.py')).toBeInTheDocument();
    // On a.py, context is done, detect was never finished so it remains pending
    expect(screen.getByTestId('pipeline-node-context')).toHaveAttribute('data-status', 'done');
    expect(screen.getByTestId('pipeline-node-detect')).toHaveAttribute('data-status', 'pending');

    // Expand b.py and verify static-only fallback banner
    fireEvent.click(screen.getByTestId('repo-file-row-b.py'));
    expect(screen.getByTestId('pipeline-static-fallback-banner')).toHaveTextContent('Static-only fallback');
    expect(screen.getByTestId('pipeline-static-fallback-banner')).toHaveTextContent('job_llm_budget_exceeded');
  });

  it('displays not needed (clean) for clean files with skipped patched sandbox and PASSED when patched ran', () => {
    const cleanEvents: PipelineEvent[] = [
      {
        event_type: 'node_finished',
        run_id: 'r1',
        file: 'compress.py',
        node: 'sandbox',
        timestamp: '2026-12-04T10:00:05Z',
        metadata: {
          sandbox_status: 'executed',
          original_status: 'PASSED',
          patched_status: 'SKIPPED',
          patch_status: 'no_fix_proposed',
          has_issues: false,
        },
      },
    ];
    const cleanMap = reducePipelineEvents(REAL_8_NODE_SPEC, cleanEvents, ['compress.py']);
    render(
      <PipelineProgressPanel
        spec={REAL_8_NODE_SPEC}
        fileProgressMap={cleanMap}
        events={cleanEvents}
        activeFile="compress.py"
      />
    );
    expect(screen.getByTestId('badge-sandbox-runs')).toHaveTextContent(
      'original: PASSED + patched: not needed (clean)'
    );

    cleanup();

    const patchedEvents: PipelineEvent[] = [
      {
        event_type: 'node_finished',
        run_id: 'r2',
        file: 'app.py',
        node: 'sandbox',
        timestamp: '2026-12-04T10:00:06Z',
        metadata: {
          sandbox_status: 'executed',
          original_status: 'PASSED',
          patched_status: 'PASSED',
          patch_status: 'applied',
          has_issues: true,
        },
      },
    ];
    const patchedMap = reducePipelineEvents(REAL_8_NODE_SPEC, patchedEvents, ['app.py']);
    render(
      <PipelineProgressPanel
        spec={REAL_8_NODE_SPEC}
        fileProgressMap={patchedMap}
        events={patchedEvents}
        activeFile="app.py"
      />
    );
    expect(screen.getByTestId('badge-sandbox-runs')).toHaveTextContent(
      'original: PASSED + patched: PASSED'
    );
  });
});
