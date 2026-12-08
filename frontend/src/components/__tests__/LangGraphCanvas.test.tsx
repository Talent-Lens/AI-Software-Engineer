import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { LangGraphCanvas } from '../LangGraphCanvas';
import { reducePipelineEvents } from '../../utils/pipelineProgress';
import { PipelineEvent, PipelineExecutionState, PipelineSpec } from '../../types';

afterEach(() => {
  cleanup();
});

const SPEC_8: PipelineSpec = {
  version: '2.0',
  node_count: 8,
  max_review_attempts: 3,
  max_test_attempts: 2,
  max_repair_attempts: 2,
  nodes: [
    { id: 'context', label: 'Context', description: 'Retrieve repo context', order: 1, conditional: false },
    { id: 'detect', label: 'Detect', description: 'Detect bugs & patch', order: 2, conditional: false },
    { id: 'review', label: 'Review', description: 'Fail-closed review gate', order: 3, conditional: false },
    { id: 'security', label: 'Security', description: 'SAST + LLM audit', order: 4, conditional: false },
    { id: 'generate_tests', label: 'Generate Tests', description: 'Generate pytest suite', order: 5, conditional: false },
    { id: 'sandbox', label: 'Sandbox', description: 'Dual sandbox verification', order: 6, conditional: false },
    { id: 'analyze_results', label: 'Analyze Results', description: 'Classify verification verdict', order: 7, conditional: false },
    { id: 'prepare_repair', label: 'Prepare Repair', description: 'Conditional repair loop', order: 8, conditional: true },
  ],
};

describe('LangGraphCanvas', () => {
  it('renders 8 spec nodes driven dynamically by fileProgressMap and node events', () => {
    const events: PipelineEvent[] = [
      {
        event_type: 'node_finished',
        run_id: 'r1',
        file: 'app.py',
        node: 'context',
        timestamp: '2026-12-08T10:00:00Z',
        duration_ms: 25,
        summary: 'Context ok',
      },
      {
        event_type: 'node_started',
        run_id: 'r1',
        file: 'app.py',
        node: 'detect',
        timestamp: '2026-12-08T10:00:01Z',
        summary: 'Running bug detection',
      },
    ];

    const fpMap = reducePipelineEvents(SPEC_8, events, ['app.py']);
    const pipelineState: PipelineExecutionState = {
      isExecuting: true,
      activeNodeId: 'detect',
      activeFile: 'app.py',
      logs: [],
      nodes: {},
      spec: SPEC_8,
      specError: null,
      events,
      fileProgressMap: fpMap,
      jobId: 'job-1',
      jobStatus: 'running',
    };

    render(<LangGraphCanvas pipelineState={pipelineState} onRunPipeline={() => {}} />);

    for (const n of SPEC_8.nodes) {
      expect(screen.getByTestId(`canvas-node-${n.id}`)).toBeInTheDocument();
    }
    expect(screen.getByTestId('canvas-node-context')).toHaveAttribute('data-status', 'done');
    expect(screen.getByTestId('canvas-node-detect')).toHaveAttribute('data-status', 'running');
    expect(screen.getByTestId('canvas-node-sandbox')).toHaveAttribute('data-status', 'pending');

    fireEvent.click(screen.getByTestId('canvas-node-context'));
    fireEvent.click(screen.getByText('logs'));
    expect(screen.getByText('[node_finished]')).toBeInTheDocument();
    expect(screen.getAllByText('Context ok').length).toBeGreaterThanOrEqual(2);
  });
});
