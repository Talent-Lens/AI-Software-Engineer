import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { QuickTourModal } from '../QuickTourModal';

afterEach(() => {
  cleanup();
});

describe('QuickTourModal', () => {
  it('renders current architecture specs across all 3 tabs without legacy copy', () => {
    render(
      <QuickTourModal
        isOpen={true}
        onClose={() => {}}
        onStartDemo={() => {}}
      />
    );

    expect(screen.getByText('How CodeGuardian Works')).toBeInTheDocument();
    expect(screen.getByText('8-Node LangGraph Audit')).toBeInTheDocument();

    fireEvent.click(screen.getByText('Scope & Capabilities'));
    expect(screen.getByText(/Tiered Model Routing & Code Q&A/i)).toBeInTheDocument();
    expect(screen.getByText(/openai\/gpt-oss-120b/i)).toBeInTheDocument();
    expect(screen.queryByText(/7-Stage Verification Pipeline/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Qwen-2\.5 Coder 32B/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByText('Verification Pipeline'));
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
