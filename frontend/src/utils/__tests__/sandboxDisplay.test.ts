import { describe, it, expect } from 'vitest';
import { formatContainerRunSummary, formatPatchedContainerSummary, getSandboxDisplayInfo } from '../sandboxDisplay';
import { CodeFile } from '../../types';

const baseFile: CodeFile = {
  id: 'f1',
  name: 'app.py',
  path: 'repo/app.py',
  language: 'python',
  originalCode: 'print(1)\n',
  proposedFix: 'print(1)\n',
  hasSecurityRisk: false,
  hasBug: false,
  docstringStatus: 'missing',
  lineCitations: [],
  securityIssues: [],
};

describe('sandboxDisplay helpers', () => {
  it('shows Not run for both containers when sandbox analysis has not executed yet', () => {
    const info = getSandboxDisplayInfo(baseFile);
    expect(info.headline).toBe('Pending Container Execution');
    expect(formatContainerRunSummary(baseFile.sandboxResultsOriginal || baseFile.sandboxResults)).toBe('Not run');
    expect(formatPatchedContainerSummary(baseFile)).toBe('Not run');
  });

  it('shows Skipped (no bugs found — patch not needed) only after analysis ran cleanly', () => {
    const cleanAnalyzed: CodeFile = {
      ...baseFile,
      patchStatus: 'no_fix_proposed',
      sandboxResults: {
        status: 'PASSED',
        exit_code: 0,
        passed_count: 1,
        failed_count: 0,
        duration: 1.2,
        stdout: '1 passed',
        stderr: '',
        executed_in_container: true,
      },
      sandboxResultsOriginal: {
        status: 'PASSED',
        exit_code: 0,
        passed_count: 1,
        failed_count: 0,
        duration: 1.2,
        stdout: '1 passed',
        stderr: '',
        executed_in_container: true,
      },
      sandboxResultsPatched: {
        status: 'SKIPPED',
        exit_code: 0,
        passed_count: 0,
        failed_count: 0,
        duration: 0,
        stdout: '',
        stderr: '',
        executed_in_container: false,
      },
    };
    expect(formatPatchedContainerSummary(cleanAnalyzed)).toBe('Skipped (no bugs found — patch not needed)');
  });

  it('shows Container 2 test results when patchStatus is applied', () => {
    const patchedFile: CodeFile = {
      ...baseFile,
      hasBug: true,
      patchStatus: 'applied',
      sandboxResultsPatched: {
        status: 'PASSED',
        exit_code: 0,
        passed_count: 2,
        failed_count: 0,
        duration: 1.5,
        stdout: '2 passed',
        stderr: '',
        executed_in_container: true,
      },
    };
    expect(formatPatchedContainerSummary(patchedFile)).toBe('PASSED (2 passed, 1.5s)');
  });
});
