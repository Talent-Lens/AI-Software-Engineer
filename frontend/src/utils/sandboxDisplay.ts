import { CodeFile, SandboxExecutionResult } from '../types';

export interface SandboxDisplayInfo {
  passedInContainer: boolean;
  badgeText: string;
  headline: string;
  detailText: string;
  tone: 'emerald' | 'rose' | 'amber' | 'neutral';
  classificationLabel: string;
  fixStatusLabel: string;
  totalCount: number;
  passedCount: number;
  failedCount: number;
}

export function getFixStatusLabel(fixStatus?: string, classification?: string): string {
  if (classification === 'fix_verified' || fixStatus === 'verified') {
    return 'Fix verified';
  }
  if (classification === 'fix_no_regression' || fixStatus === 'no_regression') {
    return 'Fix applied, no regression detected';
  }
  if (classification === 'fix_regression' || classification === 'fix_security_regression' || fixStatus === 'rejected') {
    return 'Fix failed verification';
  }
  if (fixStatus === 'not_applicable') {
    return 'Fix could not be applied';
  }
  if (classification === 'fix_insufficient' || classification === 'possible_implementation_bug') {
    return 'Possible implementation issue';
  }
  if (classification === 'dependency_unavailable') {
    return 'Dependency not available in sandbox';
  }
  if (fixStatus === 'no_fix_proposed') {
    return 'No fix proposed';
  }
  return 'Unverified';
}

export function getClassificationLabel(verdict?: string): string {
  switch (verdict) {
    case 'fix_verified':
      return 'Fix verified';
    case 'fix_no_regression':
      return 'Fix applied, no regression detected';
    case 'fix_regression':
    case 'fix_security_regression':
      return 'Fix failed verification';
    case 'fix_insufficient':
    case 'possible_implementation_bug':
      return 'Possible implementation issue';
    case 'ambiguous_failure':
    case 'ambiguous_assertion_failure':
      return 'Ambiguous failure';
    case 'broken_test':
    case 'test_code_error':
      return 'Test code error';
    case 'dependency_unavailable':
      return 'Dependency not available in sandbox';
    case 'generation_error':
      return 'Test generation error';
    case 'timeout':
      return 'Sandbox timeout';
    case 'sandbox_error':
      return 'Sandbox error';
    case 'passed':
      return 'Passed in Docker sandbox';
    case 'skipped':
      return 'Skipped';
    default:
      return 'Not executed';
  }
}

export function formatContainerRunSummary(sr?: SandboxExecutionResult | null): string {
  if (!sr) return 'Not run';
  if (sr.status === 'SKIPPED') return 'Skipped';
  if (!sr.executed_in_container) return `${sr.status} (did not run in container)`;
  if (sr.status === 'PASSED') return `PASSED (${sr.passed_count} passed, ${sr.duration ?? 0}s)`;
  if (sr.status === 'FAILED') return `FAILED (${sr.passed_count} passed, ${sr.failed_count} failed, ${sr.duration ?? 0}s)`;
  return `${sr.status} (exit ${sr.exit_code}, ${sr.duration ?? 0}s)`;
}

export function formatPatchedContainerSummary(file?: CodeFile | null): string {
  if (!file) return 'Not run';
  if (file.patchStatus === 'applied') {
    return formatContainerRunSummary(file.sandboxResultsPatched);
  }
  if (file.analysisMode === 'deterministic_fallback' || file.staticOnlyReason) {
    return 'Skipped (LLM degraded fallback — no automated fix proposed)';
  }
  if (
    !file.patchStatus &&
    !file.sandboxResults &&
    !file.sandboxResultsOriginal &&
    !file.sandboxResultsPatched
  ) {
    return 'Not run';
  }
  if (file.patchStatus === 'no_fix_proposed' || !file.patchStatus) {
    if (!file.hasBug && !file.hasSecurityRisk) {
      return 'Skipped (no bugs found — patch not needed)';
    }
    return `Skipped (patch_status=${file.patchStatus || 'no_fix_proposed'})`;
  }
  return `Skipped (patch_status=${file.patchStatus})`;
}

export function getSandboxDisplayInfo(file?: CodeFile | null): SandboxDisplayInfo {
  const sr = file?.sandboxResults;
  const ta = file?.testAnalysis;
  const classification = ta?.classification || ta?.verdict || ta?.failure_classification;
  const classificationLabel = getClassificationLabel(classification);
  const fixStatusLabel = getFixStatusLabel(file?.fixStatus || ta?.fix_status, classification);

  if (!sr) {
    return {
      passedInContainer: false,
      badgeText: 'Not Run',
      headline: 'Pending Container Execution',
      detailText: 'Run analysis to generate pytest tests and execute them inside isolated Docker containers.',
      tone: 'neutral',
      classificationLabel,
      fixStatusLabel,
      totalCount: 0,
      passedCount: 0,
      failedCount: 0,
    };
  }

  const passedCount = sr.passed_count || 0;
  const failedCount = sr.failed_count || 0;
  const totalCount = passedCount + failedCount;
  const ranInContainer = Boolean(sr.executed_in_container);

  if (file?.patchStatus === 'not_applicable' && !ranInContainer) {
    return {
      passedInContainer: false,
      badgeText: 'Not Applied',
      headline: 'Fix could not be applied',
      detailText: file.patchError || ta?.summary || 'Proposed fix did not match source lines cleanly.',
      tone: 'amber',
      classificationLabel,
      fixStatusLabel: 'Fix could not be applied',
      totalCount,
      passedCount,
      failedCount,
    };
  }

  if (classification === 'dependency_unavailable') {
    const missingText = ta?.missing_modules?.length
      ? `Missing module(s): ${ta.missing_modules.join(', ')}.`
      : 'A required third-party or sibling module is not installed in the isolated sandbox.';
    return {
      passedInContainer: false,
      badgeText: 'Dependency Unavailable',
      headline: 'Dependency not available in sandbox',
      detailText: ta?.summary || missingText,
      tone: 'amber',
      classificationLabel,
      fixStatusLabel,
      totalCount,
      passedCount,
      failedCount,
    };
  }

  if (sr.status === 'PASSED' && ranInContainer && passedCount > 0) {
    const isRejected = file?.fixStatus === 'rejected';
    return {
      passedInContainer: !isRejected,
      badgeText: isRejected ? 'Security Rejected' : `${passedCount} / ${totalCount} Passed`,
      headline: fixStatusLabel,
      detailText: ta?.summary || `Executed ${totalCount} test(s) inside Docker in ${sr.duration ?? 0}s.`,
      tone: isRejected ? 'rose' : 'emerald',
      classificationLabel,
      fixStatusLabel,
      totalCount,
      passedCount,
      failedCount,
    };
  }

  if (sr.status === 'SKIPPED') {
    return {
      passedInContainer: false,
      badgeText: 'Skipped',
      headline: 'Test Execution Skipped',
      detailText: ta?.summary || file?.testGeneration?.summary || 'No executable Python functions found.',
      tone: 'neutral',
      classificationLabel,
      fixStatusLabel,
      totalCount,
      passedCount: 0,
      failedCount: 0,
    };
  }

  if (sr.status === 'TIMEOUT') {
    return {
      passedInContainer: false,
      badgeText: 'Timed Out',
      headline: 'Docker Sandbox Timed Out',
      detailText: sr.error_traceback || sr.stderr || 'Container exceeded execution time limit and was terminated.',
      tone: 'amber',
      classificationLabel,
      fixStatusLabel,
      totalCount,
      passedCount,
      failedCount,
    };
  }

  if (sr.status === 'FAILED' && ranInContainer) {
    const isPossibleBug =
      classification === 'possible_implementation_bug' || classification === 'fix_insufficient';
    return {
      passedInContainer: false,
      badgeText: isPossibleBug ? 'Possible Issue' : `${failedCount || 1} Failed`,
      headline: fixStatusLabel,
      detailText: ta?.summary || sr.error_traceback || 'One or more tests failed inside the Docker sandbox.',
      tone: 'rose',
      classificationLabel,
      fixStatusLabel,
      totalCount,
      passedCount,
      failedCount,
    };
  }

  return {
    passedInContainer: false,
    badgeText: 'Not Executed',
    headline: 'Sandbox Execution Error',
    detailText: sr.stderr || sr.error_traceback || ta?.summary || 'Tests did not run inside a Docker container.',
    tone: 'amber',
    classificationLabel,
    fixStatusLabel,
    totalCount,
    passedCount: 0,
    failedCount: 0,
  };
}
