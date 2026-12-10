import React, { useState } from 'react';
import {
  Activity,
  AlertCircle,
  Check,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Clock,
  FileCode2,
  Loader2,
  RotateCw,
  SkipForward,
  Terminal,
  XCircle,
} from 'lucide-react';
import {
  FileNodeProgress,
  FileProgressState,
  PipelineEvent,
  PipelineNodeSpec,
  PipelineSpec,
} from '../types';
import { formatEventMessage, formatEventTime } from '../utils/pipelineProgress';

export interface PipelineProgressPanelProps {
  spec: PipelineSpec | null;
  specError?: string | null;
  fileProgressMap: Record<string, FileProgressState>;
  events: PipelineEvent[];
  activeFile?: string;
  jobStatus?: 'idle' | 'running' | 'completed' | 'failed' | 'cancelled';
  errorMessage?: string | null;
  isRepoMode?: boolean;
}

function badgeClass(tone: 'emerald' | 'rose' | 'amber' | 'indigo' | 'slate'): string {
  switch (tone) {
    case 'emerald':
      return 'text-emerald-300 bg-emerald-950/60 border-emerald-500/30';
    case 'rose':
      return 'text-rose-300 bg-rose-950/60 border-rose-500/30';
    case 'amber':
      return 'text-amber-300 bg-amber-950/60 border-amber-500/30';
    case 'indigo':
      return 'text-indigo-300 bg-indigo-950/60 border-indigo-500/30';
    default:
      return 'text-slate-300 bg-slate-900/80 border-slate-700/60';
  }
}

function renderOutcomeBadges(nodeId: string, progress: FileNodeProgress) {
  const meta = progress.metadata || {};
  const badges: React.ReactNode[] = [];

  if (nodeId === 'context' && meta.context_status) {
    const st = String(meta.context_status);
    const tone = st === 'ok' ? 'emerald' : st === 'partial' ? 'amber' : 'slate';
    badges.push(
      <span
        key="ctx"
        data-testid="badge-context-status"
        className={`text-[10px] font-medium px-2 py-0.5 rounded-md border ${badgeClass(tone)}`}
      >
        {st}
      </span>
    );
  }

  if (nodeId === 'review' && meta.review_status) {
    const st = String(meta.review_status);
    const tone = st === 'approved' ? 'emerald' : st === 'rejected' ? 'rose' : 'amber';
    badges.push(
      <span
        key="rev"
        data-testid="badge-review-status"
        className={`text-[10px] font-medium px-2 py-0.5 rounded-md border ${badgeClass(tone)}`}
      >
        {st}
      </span>
    );
  }

  if (nodeId === 'sandbox') {
    const sbStatus = meta.sandbox_status ? String(meta.sandbox_status) : undefined;
    if (sbStatus) {
      const tone =
        sbStatus === 'verified' || sbStatus === 'passed'
          ? 'emerald'
          : sbStatus === 'unverified' || sbStatus === 'unavailable'
            ? 'amber'
            : sbStatus === 'failed'
              ? 'rose'
              : 'slate';
      badges.push(
        <span
          key="sb"
          data-testid="badge-sandbox-status"
          className={`text-[10px] font-medium px-2 py-0.5 rounded-md border ${badgeClass(tone)}`}
        >
          {sbStatus}
        </span>
      );
    }
    if (meta.original_status || meta.patched_status) {
      const patchedLabel =
        meta.patched_status === 'SKIPPED' &&
        meta.patch_status === 'no_fix_proposed' &&
        meta.has_issues === false
          ? 'not needed (clean)'
          : meta.patched_status || 'N/A';
      badges.push(
        <span
          key="sb-runs"
          data-testid="badge-sandbox-runs"
          className="text-[10px] text-[#94a3b8] bg-[#0d0f17] px-2 py-0.5 rounded-md border border-[#232638]"
        >
          original: {meta.original_status || 'N/A'} + patched: {patchedLabel}
        </span>
      );
    }
  }

  if (nodeId === 'analyze_results' && meta.fix_status) {
    const fs = String(meta.fix_status);
    const tone = fs === 'verified' ? 'emerald' : fs === 'rejected' ? 'rose' : 'amber';
    badges.push(
      <span
        key="fix"
        className={`text-[10px] font-medium px-2 py-0.5 rounded-md border ${badgeClass(tone)}`}
      >
        {fs}
      </span>
    );
  }

  return badges;
}

const NodeList: React.FC<{
  nodes: PipelineNodeSpec[];
  fileProgress: FileProgressState;
}> = ({ nodes, fileProgress }) => {
  return (
    <div className="space-y-2.5 max-h-[52vh] overflow-y-auto pr-1" data-testid="pipeline-node-list">
      {nodes.map((step, idx) => {
        const prog: FileNodeProgress = fileProgress.nodes[step.id] || { status: 'pending' };
        const st = prog.status;
        const isDone = st === 'done';
        const isRunning = st === 'running';
        const isRetrying = st === 'retrying';
        const isSkipped = st === 'skipped';
        const isFailed = st === 'failed';

        const containerClass = isDone
          ? 'bg-[#11131c] border-emerald-500/30'
          : isRunning || isRetrying
            ? 'bg-indigo-950/20 border-indigo-500/50 shadow-sm'
            : isFailed
              ? 'bg-rose-950/20 border-rose-500/40'
              : isSkipped
                ? 'bg-[#11131c]/70 border-slate-700/50 opacity-80'
                : 'bg-[#11131c]/60 border-[#1f2233] opacity-70';

        const loopLabel =
          step.id === 'prepare_repair' && fileProgress.repairAttempt > 0
            ? `Repair ${fileProgress.repairAttempt} of ${fileProgress.maxRepairAttempts}`
            : prog.attempt && prog.maxAttempts && prog.attempt > 1
              ? `${step.label}: attempt ${prog.attempt} of ${prog.maxAttempts}`
              : prog.attempt && prog.maxAttempts && (isRunning || isRetrying)
                ? `${step.label}: attempt ${prog.attempt} of ${prog.maxAttempts}`
                : null;

        return (
          <div
            key={step.id}
            data-testid={`pipeline-node-${step.id}`}
            data-status={st}
            className={`p-3 rounded-2xl border transition-all flex items-start space-x-3.5 ${containerClass}`}
          >
            <div className="mt-0.5 flex-shrink-0">
              {isDone ? (
                <div className="w-5 h-5 rounded-full bg-emerald-500/20 text-emerald-400 flex items-center justify-center">
                  <Check className="w-3 h-3 stroke-[3]" />
                </div>
              ) : isRunning ? (
                <div className="w-5 h-5 rounded-full bg-indigo-500/20 text-indigo-400 flex items-center justify-center">
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                </div>
              ) : isRetrying ? (
                <div className="w-5 h-5 rounded-full bg-amber-500/20 text-amber-400 flex items-center justify-center">
                  <RotateCw className="w-3 h-3 animate-spin" />
                </div>
              ) : isFailed ? (
                <div className="w-5 h-5 rounded-full bg-rose-500/20 text-rose-400 flex items-center justify-center">
                  <XCircle className="w-3.5 h-3.5" />
                </div>
              ) : isSkipped ? (
                <div className="w-5 h-5 rounded-full bg-slate-700/40 text-slate-400 flex items-center justify-center">
                  <SkipForward className="w-3 h-3" />
                </div>
              ) : (
                <div className="w-5 h-5 rounded-full bg-[#232638] text-[#64748b] flex items-center justify-center text-[10px] font-bold">
                  {step.order || idx + 1}
                </div>
              )}
            </div>

            <div className="flex-1 min-w-0">
              <div className="flex items-center justify-between gap-2 flex-wrap">
                <div className="flex items-center gap-2 flex-wrap">
                  <span
                    className={`text-xs font-semibold ${
                      isDone
                        ? 'text-emerald-300'
                        : isRunning || isRetrying
                          ? 'text-white font-bold'
                          : isFailed
                            ? 'text-rose-300'
                            : 'text-[#94a3b8]'
                    }`}
                  >
                    {step.label}
                  </span>
                  {step.conditional && (
                    <span className="text-[9px] uppercase tracking-wider text-slate-400 bg-slate-800/70 px-1.5 py-0.5 rounded border border-slate-700/60">
                      Conditional
                    </span>
                  )}
                  {loopLabel && (
                    <span
                      data-testid={`loop-label-${step.id}`}
                      className="text-[10px] font-medium text-amber-300 bg-amber-950/50 px-2 py-0.5 rounded-md border border-amber-500/30"
                    >
                      {loopLabel}
                    </span>
                  )}
                </div>

                <div className="flex items-center gap-1.5 flex-wrap">
                  {renderOutcomeBadges(step.id, prog)}
                  {isDone && (
                    <span className="text-[10px] text-emerald-400 font-medium bg-emerald-950/60 px-2 py-0.5 rounded-md border border-emerald-500/20">
                      Done{typeof prog.durationMs === 'number' ? ` (${Math.round(prog.durationMs)}ms)` : ''}
                    </span>
                  )}
                  {isRunning && (
                    <span className="text-[10px] text-indigo-400 font-medium bg-indigo-950/60 px-2 py-0.5 rounded-md border border-indigo-500/20">
                      Running...
                    </span>
                  )}
                  {isRetrying && (
                    <span className="text-[10px] text-amber-300 font-medium bg-amber-950/60 px-2 py-0.5 rounded-md border border-amber-500/20">
                      Retrying
                    </span>
                  )}
                  {isSkipped && (
                    <span className="text-[10px] text-slate-300 font-medium bg-slate-800/80 px-2 py-0.5 rounded-md border border-slate-600/40">
                      Skipped
                    </span>
                  )}
                  {isFailed && (
                    <span className="text-[10px] text-rose-300 font-medium bg-rose-950/70 px-2 py-0.5 rounded-md border border-rose-500/30">
                      Failed
                    </span>
                  )}
                  {st === 'pending' && (
                    <span className="text-[10px] text-[#64748b] font-medium">Pending</span>
                  )}
                </div>
              </div>

              <p className="text-[11px] text-[#94a3b8] mt-0.5 leading-relaxed">
                {step.description}
              </p>

              {(() => {
                const detailReason =
                  prog.reason ||
                  (step.id === 'sandbox' &&
                  prog.metadata?.sandbox_status &&
                  prog.metadata.sandbox_status !== 'verified' &&
                  prog.metadata.sandbox_status !== 'passed'
                    ? String(prog.metadata.sandbox_reason || '')
                    : '') ||
                  (step.id === 'context' && prog.metadata?.context_status === 'unavailable'
                    ? String(prog.metadata.context_reason || '')
                    : '');
                if (
                  !detailReason ||
                  (!isSkipped &&
                    !isFailed &&
                    !isRetrying &&
                    !(
                      step.id === 'sandbox' &&
                      prog.metadata?.sandbox_status &&
                      prog.metadata.sandbox_status !== 'verified' &&
                      prog.metadata.sandbox_status !== 'passed'
                    ) &&
                    !(step.id === 'context' && prog.metadata?.context_status === 'unavailable'))
                ) {
                  return null;
                }
                return (
                  <p
                    className={`text-[11px] mt-1 ${
                      isFailed || prog.metadata?.sandbox_status === 'failed'
                        ? 'text-rose-300'
                        : isRetrying || prog.metadata?.sandbox_status === 'unavailable'
                          ? 'text-amber-300'
                          : 'text-slate-400'
                    }`}
                  >
                    {detailReason}
                  </p>
                );
              })()}
            </div>
          </div>
        );
      })}
    </div>
  );
};

export const PipelineProgressPanel: React.FC<PipelineProgressPanelProps> = ({
  spec,
  specError,
  fileProgressMap,
  events,
  activeFile,
  jobStatus = 'idle',
  errorMessage,
  isRepoMode = false,
}) => {
  const [showLogs, setShowLogs] = useState(false);
  const fileKeys = Object.keys(fileProgressMap);
  const [expandedFile, setExpandedFile] = useState<string | null>(null);

  const selectedFileKey =
    (expandedFile && fileProgressMap[expandedFile] ? expandedFile : undefined) ||
    (activeFile && fileProgressMap[activeFile] ? activeFile : undefined) ||
    fileKeys[0] ||
    activeFile ||
    '';

  const currentProgress: FileProgressState = fileProgressMap[selectedFileKey] || {
    file: selectedFileKey,
    status: jobStatus === 'running' ? 'running' : 'pending',
    repairAttempt: 0,
    maxRepairAttempts: spec?.max_repair_attempts ?? 2,
    nodes: {},
    events: [],
  };

  const nodeCount = spec ? spec.node_count ?? spec.nodes.length : 0;
  const multiFile = isRepoMode || fileKeys.length > 1;
  const visibleLogs = selectedFileKey && fileProgressMap[selectedFileKey]
    ? fileProgressMap[selectedFileKey].events
    : events;

  return (
    <div className="max-w-2xl w-full space-y-5 my-auto" data-testid="pipeline-progress-panel">
      {/* Header */}
      <div className="text-center space-y-2">
        <div className="inline-flex items-center space-x-2 px-3 py-1 rounded-full bg-indigo-500/10 border border-indigo-500/20 text-indigo-300 text-xs font-medium">
          <Activity className={`w-3.5 h-3.5 ${jobStatus === 'running' ? 'animate-spin' : ''}`} />
          <span data-testid="pipeline-title">
            {spec
              ? `Auditing & Verifying Code (${nodeCount} Agent Nodes)`
              : 'Auditing & Verifying Code (Loading Pipeline Spec...)'}
          </span>
        </div>
        <h2 className="text-2xl font-bold text-white tracking-tight">
          Reviewing{' '}
          <span className="text-indigo-400" data-testid="pipeline-active-file">
            {selectedFileKey || activeFile || 'selected file'}
          </span>
        </h2>
        <p className="text-xs text-[#94a3b8]">
          Live LangGraph execution state streamed from backend pipeline events.
        </p>
      </div>

      {/* Error / Warning Banners */}
      {(specError || errorMessage) && (
        <div
          data-testid="pipeline-error-banner"
          className="p-3 rounded-2xl bg-rose-950/40 border border-rose-500/40 text-rose-200 text-xs flex items-start space-x-2.5"
        >
          <AlertCircle className="w-4 h-4 text-rose-400 flex-shrink-0 mt-0.5" />
          <span>{errorMessage || specError}</span>
        </div>
      )}

      {currentProgress.throttleMessage && (
        <div
          data-testid="pipeline-throttle-banner"
          className="p-3 rounded-2xl bg-amber-950/40 border border-amber-500/40 text-amber-200 text-xs flex items-center space-x-2.5"
        >
          <Clock className="w-4 h-4 text-amber-400 flex-shrink-0 animate-pulse" />
          <span>{currentProgress.throttleMessage}</span>
        </div>
      )}

      {currentProgress.status === 'static-only' && (
        <div
          data-testid="pipeline-static-fallback-banner"
          className="p-3 rounded-2xl bg-amber-950/30 border border-amber-500/30 text-amber-200 text-xs flex items-center justify-between"
        >
          <span className="font-semibold">Static-only fallback</span>
          <span className="text-amber-300/80">{currentProgress.staticOnlyReason}</span>
        </div>
      )}

      {/* Main Card */}
      <div className="bg-[#151722] p-6 rounded-3xl border border-[#232638] shadow-xl space-y-4">
        {/* Per-file mini progress list for repo analysis */}
        {multiFile && (
          <div className="space-y-1.5 border-b border-[#232638] pb-3" data-testid="repo-file-progress-list">
            <div className="text-[11px] font-semibold text-[#94a3b8] uppercase tracking-wider">
              Files ({fileKeys.length})
            </div>
            <div className="space-y-1 max-h-44 overflow-y-auto pr-1">
              {fileKeys.map((fk) => {
                const fp = fileProgressMap[fk];
                const doneCount = Object.values(fp.nodes).filter(
                  (n) => n.status === 'done' || n.status === 'skipped'
                ).length;
                const isSelected = fk === selectedFileKey;
                return (
                  <button
                    key={fk}
                    type="button"
                    onClick={() => setExpandedFile(fk)}
                    data-testid={`repo-file-row-${fk}`}
                    className={`w-full text-left px-3 py-2 rounded-xl border text-xs flex items-center justify-between transition-colors cursor-pointer ${
                      isSelected
                        ? 'bg-indigo-950/30 border-indigo-500/40 text-white'
                        : 'bg-[#11131c] border-[#232638] text-[#94a3b8] hover:text-white'
                    }`}
                  >
                    <div className="flex items-center space-x-2 min-w-0">
                      {isSelected ? (
                        <ChevronDown className="w-3.5 h-3.5 text-indigo-400 flex-shrink-0" />
                      ) : (
                        <ChevronRight className="w-3.5 h-3.5 text-[#64748b] flex-shrink-0" />
                      )}
                      <FileCode2 className="w-3.5 h-3.5 flex-shrink-0" />
                      <span className="truncate">{fk}</span>
                    </div>
                    <div className="flex items-center space-x-2 flex-shrink-0">
                      {fp.status === 'static-only' && (
                        <span className="text-[10px] text-amber-300 bg-amber-950/60 px-1.5 py-0.5 rounded border border-amber-500/30">
                          Static-only
                        </span>
                      )}
                      <span className="text-[10px] text-[#94a3b8]">
                        {doneCount}/{nodeCount || '?'}
                      </span>
                      <span className="text-[10px] font-medium capitalize">{fp.status}</span>
                    </div>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {/* Node List from /pipeline/spec */}
        {spec ? (
          <NodeList nodes={spec.nodes} fileProgress={currentProgress} />
        ) : (
          <div className="text-xs text-[#94a3b8] py-4 text-center">
            {specError ? 'Unable to load pipeline specification.' : 'Loading pipeline nodes...'}
          </div>
        )}

        {/* Detailed Execution Logs */}
        <div className="border-t border-[#232638] pt-3">
          <button
            type="button"
            onClick={() => setShowLogs(!showLogs)}
            className="flex items-center space-x-1.5 text-xs text-[#94a3b8] hover:text-white cursor-pointer transition-colors"
          >
            <Terminal className="w-3.5 h-3.5" />
            <span>{showLogs ? 'Hide detailed execution logs' : 'Show detailed execution logs'}</span>
            {showLogs ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
          </button>

          {showLogs && (
            <div
              data-testid="pipeline-execution-logs"
              className="mt-3 bg-[#0a0b10] p-3 rounded-xl border border-[#232638] font-mono text-[11px] text-emerald-400 space-y-1 max-h-44 overflow-y-auto"
            >
              {visibleLogs.length === 0 ? (
                <div className="text-[#64748b]">Waiting for backend events...</div>
              ) : (
                visibleLogs.map((ev, i) => (
                  <div key={ev.seq ?? i} className="leading-relaxed">
                    <span className="text-[#64748b] select-none mr-2">
                      [{formatEventTime(ev.timestamp)}]
                    </span>
                    {ev.node && (
                      <span className="text-indigo-400 mr-2">[{ev.node}]</span>
                    )}
                    <span>{formatEventMessage(ev)}</span>
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
