export type ActiveTab = 'explorer' | 'langgraph' | 'diff' | 'eval' | 'settings';
export type UIMode = 'simple' | 'advanced';

export interface SandboxExecutionResult {
  status: 'PASSED' | 'FAILED' | 'ERROR' | 'TIMEOUT' | 'SKIPPED';
  exit_code: number;
  passed_count: number;
  failed_count: number;
  duration: number;
  stdout: string;
  stderr: string;
  error_traceback?: string | null;
  executed_in_container?: boolean;
  cleanup_verified?: boolean;
  per_function?: Record<string, any>;
  security_profile?: Record<string, any>;
}

export interface TestGenerationResult {
  status?: string;
  filepath?: string;
  language?: string;
  function_count?: number;
  per_function?: Record<string, string>;
  generation_errors?: Record<string, string>;
  summary?: string;
}

export interface ProposedFixEntry {
  function: string;
  line_start: number;
  line_end: number;
  original_snippet: string;
  replacement_snippet: string;
  rationale: string;
}

export interface SecurityDiffResult {
  findings_original?: any[];
  findings_patched?: any[];
  new_findings_introduced_by_patch?: any[];
  resolved_findings?: any[];
  has_new_high_or_critical?: boolean;
  patched_scanned?: boolean;
}

export interface TestAnalysisResult {
  verdict?: string;
  classification?: string;
  failure_classification?: string;
  fix_status?: string;
  loop_target?: string | null;
  repair_feedback?: string | null;
  per_function?: Record<string, any>;
  refinable_functions?: string[];
  dependency_unavailable_functions?: string[];
  missing_modules?: string[];
  possible_bug_functions?: string[];
  ambiguous_functions?: string[];
  passed_functions?: number;
  total_functions?: number;
  requires_manual_review?: boolean;
  summary?: string;
}

export interface BackendAnalysisResult {
  filepath: string;
  status: string;
  pipeline_status?: string;
  review_approved?: boolean;
  agent_response: Record<string, any>;
  review: Record<string, any>;
  security_response: Record<string, any>;
  security_diff?: SecurityDiffResult;
  attempts: number;
  proposed_fix?: ProposedFixEntry[];
  patched_code?: string | null;
  patch_status?: string;
  patch_error?: string | null;
  fix_status?: string;
  test_generation?: TestGenerationResult;
  sandbox_results?: SandboxExecutionResult;
  sandbox_results_original?: SandboxExecutionResult;
  sandbox_results_patched?: SandboxExecutionResult;
  test_analysis?: TestAnalysisResult;
  test_attempts?: number;
  repair_attempts?: number;
  exit_reason?: string;
  errors?: string[];
  context_status?: string;
  context_reason?: string;
  sandbox_status?: string;
  sandbox_reason?: string;
  mode?: string;
  degraded_reason?: string | null;
  repo_id?: string;
}

export interface CodeFile {
  id: string;
  name: string;
  path: string;
  language: string;
  originalCode: string;
  proposedFix: string;
  hasBug: boolean;
  hasSecurityRisk: boolean;
  docstringStatus: 'missing' | 'generated' | 'verified';
  lineCitations: { line: number; text: string; status: 'verified' | 'hallucinated' }[];
  securityIssues: { severity: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW'; title: string; line: number; rule: string; cwe?: string; description?: string; remediation?: string }[];
  testGeneration?: TestGenerationResult;
  sandboxResults?: SandboxExecutionResult;
  sandboxResultsOriginal?: SandboxExecutionResult;
  sandboxResultsPatched?: SandboxExecutionResult;
  testAnalysis?: TestAnalysisResult;
  securityDiff?: SecurityDiffResult;
  proposedFixEntries?: ProposedFixEntry[];
  patchStatus?: string;
  patchError?: string | null;
  fixStatus?: string;
  repairAttempts?: number;
  exitReason?: string;
  reviewApproved?: boolean;
  pipelineStatus?: string;
  backendErrors?: string[];
  contextStatus?: string;
  contextReason?: string;
  sandboxStatus?: string;
  sandboxReason?: string;
  analysisMode?: string;
  staticOnlyReason?: string;
  repoId?: string;
}

export type GraphNodeStatus = 'idle' | 'running' | 'success' | 'error';

export interface GraphNode {
  id: string;
  name: string;
  description: string;
  category: 'retrieval' | 'agent' | 'verifier' | 'sandbox';
  status: GraphNodeStatus;
  durationMs?: number;
  inputPayload?: any;
  outputPayload?: any;
  logs?: string[];
}

export type LiveNodeStatus = 'pending' | 'running' | 'done' | 'skipped' | 'failed' | 'retrying';

export interface PipelineNodeSpec {
  id: string;
  label: string;
  description: string;
  order: number;
  conditional: boolean;
  max_attempts?: number;
}

export interface PipelineSpec {
  version: string;
  node_count: number;
  max_review_attempts?: number;
  max_test_attempts?: number;
  max_repair_attempts?: number;
  nodes: PipelineNodeSpec[];
}

export interface PipelineEvent {
  seq?: number;
  event_type: string;
  run_id: string;
  job_id?: string | null;
  tenant_id?: string;
  file: string;
  node?: string | null;
  timestamp: string;
  duration_ms?: number;
  summary?: string;
  reason?: string;
  attempt?: number;
  max_attempts?: number;
  metadata?: Record<string, any>;
}

export interface FileNodeProgress {
  status: LiveNodeStatus;
  durationMs?: number;
  summary?: string;
  reason?: string;
  attempt?: number;
  maxAttempts?: number;
  metadata?: Record<string, any>;
}

export interface FileProgressState {
  file: string;
  status: 'pending' | 'running' | 'completed' | 'failed' | 'static-only' | 'cached';
  activeNodeId?: string | null;
  repairAttempt: number;
  maxRepairAttempts: number;
  staticOnlyReason?: string;
  throttleMessage?: string;
  nodes: Record<string, FileNodeProgress>;
  events: PipelineEvent[];
}

export interface PipelineExecutionState {
  isExecuting: boolean;
  activeNodeId: string | null;
  logs: string[];
  nodes: Record<string, GraphNode>;
  traceId?: string;
  startTime?: string;
  endTime?: string;
  spec?: PipelineSpec | null;
  specError?: string | null;
  events?: PipelineEvent[];
  fileProgressMap?: Record<string, FileProgressState>;
  activeFile?: string;
  jobId?: string | null;
  jobStatus?: 'idle' | 'running' | 'completed' | 'failed' | 'cancelled';
  errorMessage?: string | null;
}

export interface RAGTriadMetrics {
  meanContextRecall: number;
  meanContextPrecision: number;
  meanFaithfulness: number;
  meanF1Score?: number;
  meanMrr: number;
  hitsAt1Rate: number;
  hitsAt3Rate: number;
  hitsAt5Rate: number;
  hitsAt10Rate: number;
}

export interface BenchmarkTestCase {
  testCaseId: string;
  query: string;
  contextRecall: number;
  contextPrecision: number;
  faithfulness: number;
  f1Score?: number;
  reciprocalRank: number;
  hitsAt1: number;
  hitsAt3: number;
  hitsAt5: number;
  hitsAt10: number;
  generatedAnswer: string;
  retrievedChunkIds: string[];
}

export interface EvalReport {
  timestamp: string;
  totalTestCases: number;
  metrics: RAGTriadMetrics;
  results: BenchmarkTestCase[];
}

export interface UserFeedbackRequest {
  chunk_id: string;
  user_action: 'accept' | 'reject';
  feedback_note?: string;
  user_id?: string;
}

export type ChecklistStatus = 'PASS' | 'FAIL' | 'MANUAL_REVIEW' | 'NOT_APPLICABLE';
export type ChecklistSeverity = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW' | 'INFO';

export interface ChecklistItem {
  id: string;
  title: string;
  category: string;
  status: ChecklistStatus;
  severity: ChecklistSeverity;
  explanation: string;
  remediation: string;
  filePath?: string;
  file_path?: string;
  lineNumber?: number;
  line_number?: number;
  snippet?: string;
  manualReviewReason?: string;
  manual_review_reason?: string;
}

export interface LaunchChecklistReport {
  timestamp: string;
  totalChecks: number;
  total_checks?: number;
  passedCount: number;
  passed_count?: number;
  failedCount: number;
  failed_count?: number;
  manualReviewCount: number;
  manual_review_count?: number;
  notApplicableCount: number;
  not_applicable_count?: number;
  readinessPercentage: number;
  readiness_percentage?: number;
  grade: string;
  launchStatus: 'LAUNCH_READY' | 'NEEDS_REVIEW' | 'BLOCK_DEPLOYMENT';
  launch_status?: string;
  summary: string;
  items: ChecklistItem[];
  categorySummary?: Record<string, { total: number; passed: number; failed: number; manual: number; na: number }>;
  category_summary?: Record<string, { total: number; passed: number; failed: number; manual: number; na: number }>;
}

export interface RepoBenchmarkDetail {
  file: string;
  line: string;
  issue?: string;
  severity?: string;
  [key: string]: any;
}

export interface RepoBenchmarkMetrics {
  total_cases: number;
  detected_cases: number;
  false_positives: number;
  precision: number;
  recall: number;
  f1_score: number;
  details: RepoBenchmarkDetail[];
}

export interface RepoBenchmarkResponse {
  status: string;
  repo_url: string;
  test_type: string;
  metrics: RepoBenchmarkMetrics;
  timestamp: string;
}

export interface SampledPrecisionStats {
  sampled_precision: number | null;
  ci_low: number | null;
  ci_high: number | null;
  true_vuln: number;
  false_alarm: number;
  uncertain: number;
  n_decided: number;
  n_total: number;
}

export interface BenchmarkToolMetrics {
  precision: number | null;
  sampled_precision?: SampledPrecisionStats | null;
  recall: number | null;
  f1_score?: number | null;
  false_positive_rate: number;
  zero_findings_only?: boolean;
  localization_accuracy: number | null;
  classification_accuracy: number | null;
  classification_family_accuracy?: number | null;
  scan_latency: number | null;
  latency_spread?: number | null;
  latency_measured?: boolean;
  ast_latency?: number | null;
  codeql_db_create_median_s?: number | null;
  codeql_analyze_median_s?: number | null;
  end_to_end_latency?: number | null;
  latency_scope?: string | null;
  latency_measurement_mode?: string;
  tool_version: string;
  sample_size: number;
  sample_counts?: Record<string, number>;
  has_data?: boolean;
  status?: string;
  status_detail?: string | null;
}

export interface BenchmarkLatencyPassInfo {
  id: string;
  pass_version: number;
  status: string;
  repeats: number;
  repo_ids: string[];
  host_info: {
    cpu_model?: string;
    cpu_cores_logical?: number;
    cpu_cores_physical?: number;
    ram_gb?: number | null;
    os?: string;
    machine?: string;
  };
  stale?: boolean;
  stale_reasons?: string[];
  started_at?: string | null;
  completed_at?: string | null;
  results?: {
    per_tool_macro?: Record<string, any>;
    per_repo?: Record<string, any>;
  };
}

export interface BenchmarkCapabilitiesResponse {
  benchmark_mode: 'readonly' | 'research';
  readonly: boolean;
  can_mutate: boolean;
  can_run: boolean;
  can_add: boolean;
  can_recompute: boolean;
  can_triage: boolean;
  can_latency_pass: boolean;
}

export interface BenchmarkOverviewResponse {
  total_repos: number;
  verified_repos: number;
  provisional_repos: number;
  verified_only?: boolean;
  has_provisional?: boolean;
  fpr_is_upper_bound?: boolean;
  total_loc: number;
  sanity_warnings?: string[];
  tools: Record<string, BenchmarkToolMetrics>;
  latency_pass?: BenchmarkLatencyPassInfo | null;
  active_latency_pass?: BenchmarkLatencyPassInfo | null;
  snapshot?: {
    snapshot_id: string;
    schema_version: string;
    sha256: string;
    generated_at: string;
    repos_count: number;
    imported_at?: string | null;
  } | null;
  generated_at: string;
}

export interface ResearchRepoItem {
  id: string;
  name: string;
  url: string;
  pinned_sha?: string | null;
  clean_sha?: string | null;
  cve_id?: string;
  repo_type?: string;
  fix_commit?: string;
  parent_commit?: string;
  language: string;
  loc?: number | null;
  status: string;
  label_quality?: 'provisional' | 'verified';
  is_excluded?: boolean;
  exclusion_reason?: string;
  job_stage?: string;
  job_progress?: number;
  job_error?: string;
  last_heartbeat?: string | null;
  ignored_candidates?: any[];
  notes?: string;
  metrics?: Record<string, any>;
  required_tools?: string[];
  tools_ran?: string[];
  tool_statuses?: Record<string, {
    status: string;
    tool_version?: string;
    duration_s?: number;
    error_message?: string | null;
    required?: boolean;
    cached?: boolean;
    original_timestamp?: string | null;
    original_duration_s?: number | null;
  }>;
  completed_runs_count?: number;
  has_completed_run?: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface BenchmarkRunPlanTool {
  tool: string;
  action: 'reuse' | 'rescan';
  reason?: string;
  cached_run_id?: string | null;
  tool_version: string;
  ruleset_id?: string | null;
  scope_policy_hash: string;
  original_timestamp?: string | null;
  original_duration_s?: number | null;
}

export interface BenchmarkRunPlanResponse {
  repo_id: string;
  repo_name: string;
  force_rescan: boolean;
  scope_policy_hash: string;
  reuse: string[];
  rescan: string[];
  tools: BenchmarkRunPlanTool[];
}

export interface ResearchRepoDetailResponse {
  repo: ResearchRepoItem;
  ground_truth: any;
  metrics: Record<string, any>;
  runs: any[];
  findings: any[];
  stage_timings?: Record<string, any>;
}

export interface UserPublic {
  id: string;
  email: string;
  username: string;
  display_name?: string;
  avatar_url?: string;
  role: string;
  created_at?: string;
}

export interface AuthState {
  user: UserPublic | null;
  isAuthenticated: boolean;
  isLoading: boolean;
}

