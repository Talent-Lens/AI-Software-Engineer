import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { QuickTourModal } from '../QuickTourModal';
import { analyzeCodeFile } from '../../utils/codeAnalyzer';

afterEach(() => {
  cleanup();
});

describe('QuickTourModal', () => {
  it('renders the silent walkthrough video with chapter controls and 8-node architecture tab', () => {
    render(
      <QuickTourModal
        isOpen={true}
        onClose={() => {}}
        onStartDemo={() => {}}
      />
    );

    expect(screen.getByText('How CodeGuardian Works')).toBeInTheDocument();
    const video = screen.getByLabelText('CodeGuardian End-to-End Architecture Demo Video') as HTMLVideoElement;
    expect(video).toBeInTheDocument();
    expect(video.getAttribute('src')).toBe('/codeguardian-demo.mp4');
    expect(video.muted).toBe(true);

    // Interactive chapters cover all requested flows
    expect(screen.getByText('GitHub Connect & Inputs')).toBeInTheDocument();
    expect(screen.getByText('8-Node LangGraph Loop')).toBeInTheDocument();
    expect(screen.getByText('Code Q&A Chat')).toBeInTheDocument();
    expect(screen.getByText('Benchmarks & Triage')).toBeInTheDocument();

    // Legacy function/scope cards are gone
    expect(screen.queryByText(/7-Stage Verification Pipeline/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Qwen-2\.5 Coder 32B/i)).not.toBeInTheDocument();

    // 8-Node Pipeline & Boundaries tab shows canonical 8 nodes
    fireEvent.click(screen.getByText('8-Node Pipeline & Boundaries'));
    expect(screen.getByText('8 LangGraph Nodes')).toBeInTheDocument();
    for (const title of [
      'Context',
      'Detect',
      'Review',
      'Security',
      'Generate Tests',
      'Sandbox',
      'Analyze Results',
      'Prepare Repair',
    ]) {
      expect(screen.getByText(title)).toBeInTheDocument();
    }
  });
});

describe('codeAnalyzer client safety', () => {
  it('does not inject bogus C-style SAFE comments into Python SQL snippets', () => {
    const code = 'query = f"SELECT * FROM users WHERE username = \'{username}\'"\ncursor.execute(query)';
    const parsed = analyzeCodeFile('snippet.py', code, 'src/snippet.py');
    expect(parsed.proposedFix).toBe(code);
    expect(parsed.proposedFix).not.toContain('/* SAFE');
    expect(parsed.hasSecurityRisk).toBe(true);
  });
});
