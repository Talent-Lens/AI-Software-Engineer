import {
  FileNodeProgress,
  FileProgressState,
  PipelineEvent,
  PipelineSpec,
} from '../types';

export function createEmptyFileProgress(
  file: string,
  spec: PipelineSpec | null
): FileProgressState {
  const nodes: Record<string, FileNodeProgress> = {};
  if (spec) {
    for (const n of spec.nodes) {
      nodes[n.id] = { status: 'pending' };
    }
  }
  return {
    file,
    status: 'pending',
    activeNodeId: null,
    repairAttempt: 0,
    maxRepairAttempts: spec?.max_repair_attempts ?? 2,
    nodes,
    events: [],
  };
}

export function reducePipelineEvents(
  spec: PipelineSpec | null,
  events: PipelineEvent[],
  initialFiles: string[] = []
): Record<string, FileProgressState> {
  const map: Record<string, FileProgressState> = {};

  for (const f of initialFiles) {
    if (f && !map[f]) {
      map[f] = createEmptyFileProgress(f, spec);
    }
  }

  for (const ev of events) {
    const fileKey = ev.file || 'unknown';
    if (!map[fileKey]) {
      map[fileKey] = createEmptyFileProgress(fileKey, spec);
    }
    const fp = map[fileKey];
    fp.events.push(ev);

    const nodeId = ev.node || undefined;
    if (nodeId && !fp.nodes[nodeId]) {
      fp.nodes[nodeId] = { status: 'pending' };
    }

    switch (ev.event_type) {
      case 'node_started': {
        fp.status = fp.status === 'pending' ? 'running' : fp.status;
        if (nodeId) {
          fp.activeNodeId = nodeId;
          fp.nodes[nodeId] = {
            ...fp.nodes[nodeId],
            status: 'running',
            attempt: ev.attempt ?? fp.nodes[nodeId].attempt,
            maxAttempts: ev.max_attempts ?? fp.nodes[nodeId].maxAttempts,
            summary: ev.summary ?? fp.nodes[nodeId].summary,
          };
        }
        break;
      }
      case 'retry': {
        fp.status = 'running';
        if (nodeId) {
          fp.activeNodeId = nodeId;
          fp.nodes[nodeId] = {
            ...fp.nodes[nodeId],
            status: 'retrying',
            attempt: ev.attempt,
            maxAttempts: ev.max_attempts,
            reason: ev.reason,
            summary: ev.summary,
          };
        }
        break;
      }
      case 'node_finished': {
        fp.throttleMessage = undefined;
        if (nodeId) {
          const prevMeta = fp.nodes[nodeId]?.metadata || {};
          const mergedMeta = ev.metadata ? { ...prevMeta, ...ev.metadata } : prevMeta;
          fp.nodes[nodeId] = {
            ...fp.nodes[nodeId],
            status: 'done',
            durationMs: ev.duration_ms,
            summary: ev.summary,
            attempt: ev.attempt ?? fp.nodes[nodeId].attempt,
            maxAttempts: ev.max_attempts ?? fp.nodes[nodeId].maxAttempts,
            metadata: mergedMeta,
          };
          if (fp.activeNodeId === nodeId) {
            fp.activeNodeId = null;
          }
          // Propagate final sandbox_status from analyze_results onto sandbox metadata if sandbox executed
          if (nodeId === 'analyze_results' && mergedMeta.sandbox_status && fp.nodes.sandbox) {
            fp.nodes.sandbox = {
              ...fp.nodes.sandbox,
              metadata: {
                ...(fp.nodes.sandbox.metadata || {}),
                sandbox_status: mergedMeta.sandbox_status,
                sandbox_reason: mergedMeta.sandbox_reason,
              },
            };
          }
        }
        break;
      }
      case 'node_skipped': {
        if (nodeId) {
          const prevMeta = fp.nodes[nodeId]?.metadata || {};
          fp.nodes[nodeId] = {
            ...fp.nodes[nodeId],
            status: 'skipped',
            durationMs: ev.duration_ms,
            reason: ev.reason || 'Skipped',
            attempt: ev.attempt ?? fp.nodes[nodeId].attempt,
            maxAttempts: ev.max_attempts ?? fp.nodes[nodeId].maxAttempts,
            metadata: ev.metadata ? { ...prevMeta, ...ev.metadata } : prevMeta,
          };
          if (fp.activeNodeId === nodeId) {
            fp.activeNodeId = null;
          }
        }
        break;
      }
      case 'node_failed': {
        fp.throttleMessage = undefined;
        if (nodeId) {
          fp.nodes[nodeId] = {
            ...fp.nodes[nodeId],
            status: 'failed',
            durationMs: ev.duration_ms,
            reason: ev.reason || ev.summary || 'Node failed',
            summary: ev.summary,
          };
        }
        fp.status = 'failed';
        break;
      }
      case 'repair': {
        fp.repairAttempt = ev.attempt ?? fp.repairAttempt + 1;
        fp.maxRepairAttempts = ev.max_attempts ?? fp.maxRepairAttempts;
        if (fp.nodes.prepare_repair) {
          fp.nodes.prepare_repair = {
            ...fp.nodes.prepare_repair,
            status: 'done',
            attempt: fp.repairAttempt,
            maxAttempts: fp.maxRepairAttempts,
            reason: ev.reason,
            summary: ev.summary,
          };
        }
        break;
      }
      case 'throttle_wait': {
        const secs = ev.metadata?.wait_seconds
          ? Math.max(1, Math.round(Number(ev.metadata.wait_seconds)))
          : undefined;
        fp.throttleMessage =
          ev.reason || (secs ? `waiting on rate limit (${secs}s)` : 'waiting on rate limit');
        break;
      }
      case 'static_fallback': {
        fp.status = 'static-only';
        fp.staticOnlyReason = ev.reason || ev.summary || 'Static-only fallback';
        fp.activeNodeId = null;
        break;
      }
      case 'pipeline_finished': {
        fp.throttleMessage = undefined;
        fp.activeNodeId = null;
        fp.status = ev.metadata?.cached ? 'cached' : 'completed';
        break;
      }
      case 'pipeline_failed': {
        fp.throttleMessage = undefined;
        fp.activeNodeId = null;
        fp.status = 'failed';
        break;
      }
      default:
        break;
    }
  }

  return map;
}

export function formatEventTime(ts: string): string {
  try {
    const d = new Date(ts);
    if (!Number.isNaN(d.getTime())) {
      return d.toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
    }
  } catch {
    // fallback
  }
  return ts || '--:--:--';
}

export function formatEventMessage(ev: PipelineEvent): string {
  if (ev.summary) return ev.summary;
  if (ev.reason) return ev.reason;
  return ev.event_type;
}
