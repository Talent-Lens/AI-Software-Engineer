import React, { useMemo, useState } from 'react';
import {
  GitFork,
  Play,
  Clock,
  Terminal,
  Database,
  Bug,
  ShieldCheck,
  TestTube2,
  FileCheck,
  Cpu,
  ZoomIn,
  ZoomOut,
  RotateCcw,
  Sparkles,
  Info,
  Check,
  AlertCircle,
  RefreshCw,
  Box,
  BarChart2,
} from 'lucide-react';
import {
  FileNodeProgress,
  PipelineEvent,
  PipelineExecutionState,
  PipelineNodeSpec,
} from '../types';

interface LangGraphCanvasProps {
  pipelineState: PipelineExecutionState;
  onRunPipeline: () => void;
}

const CANONICAL_FALLBACK_NODES: PipelineNodeSpec[] = [
  { id: 'context', label: 'Context', description: 'Resolve imports and retrieve hybrid/graph repo context', order: 1, conditional: false },
  { id: 'detect', label: 'Detect', description: 'Tree-sitter/AST + LLM bug detection & patch synthesis', order: 2, conditional: false, max_attempts: 3 },
  { id: 'review', label: 'Review', description: 'Fail-closed citation & patch verification gate', order: 3, conditional: false },
  { id: 'security', label: 'Security', description: 'Custom SecurityASTScanner + LLM OWASP audit', order: 4, conditional: false },
  { id: 'generate_tests', label: 'Generate Tests', description: 'Synthesize targeted pytest suite', order: 5, conditional: false, max_attempts: 2 },
  { id: 'sandbox', label: 'Sandbox', description: 'Dual original vs patched isolated execution', order: 6, conditional: false },
  { id: 'analyze_results', label: 'Analyze Results', description: 'Classify verification outcome & regression verdict', order: 7, conditional: false },
  { id: 'prepare_repair', label: 'Prepare Repair', description: 'Conditional repair loop back to Detect', order: 8, conditional: true, max_attempts: 2 },
];

const DAG_EDGES: Array<{ from: string; to: string; label: string; conditional?: boolean }> = [
  { from: 'context', to: 'detect', label: 'Context Prefix' },
  { from: 'detect', to: 'review', label: 'Proposed Fix' },
  { from: 'review', to: 'security', label: 'Approved' },
  { from: 'security', to: 'generate_tests', label: 'SAST Diff' },
  { from: 'generate_tests', to: 'sandbox', label: 'Test Suite' },
  { from: 'sandbox', to: 'analyze_results', label: 'Dual Results' },
  { from: 'analyze_results', to: 'prepare_repair', label: 'Needs Repair', conditional: true },
  { from: 'prepare_repair', to: 'detect', label: 'Repair Loop', conditional: true },
];

const NODE_ICONS: Record<string, any> = {
  context: Database,
  detect: Bug,
  review: FileCheck,
  security: ShieldCheck,
  generate_tests: TestTube2,
  sandbox: Box,
  analyze_results: BarChart2,
  prepare_repair: RefreshCw,
};

export const LangGraphCanvas: React.FC<LangGraphCanvasProps> = ({
  pipelineState,
  onRunPipeline,
}) => {
  const orderedNodes = useMemo(() => {
    const raw = pipelineState.spec?.nodes && pipelineState.spec.nodes.length > 0
      ? pipelineState.spec.nodes
      : CANONICAL_FALLBACK_NODES;
    return [...raw].sort((a, b) => a.order - b.order);
  }, [pipelineState.spec]);

  const [selectedNodeId, setSelectedNodeId] = useState<string>('detect');
  const [zoomLevel, setZoomLevel] = useState<number>(1);
  const [inspectorTab, setInspectorTab] = useState<'summary' | 'metadata' | 'logs'>('summary');

  const activeFileKey =
    pipelineState.activeFile ||
    Object.keys(pipelineState.fileProgressMap || {})[0] ||
    '';
  const activeFileProgress = activeFileKey
    ? pipelineState.fileProgressMap?.[activeFileKey]
    : undefined;
  const allEvents: PipelineEvent[] = pipelineState.events || [];

  const getNodeProgress = (nodeId: string): FileNodeProgress => {
    const fromProgress = activeFileProgress?.nodes?.[nodeId];
    if (fromProgress) {
      return fromProgress;
    }
    return { status: 'pending' };
  };

  // Compute grid coordinates dynamically from orderedNodes (4 per row)
  const positions = useMemo(() => {
    const map: Record<string, { x: number; y: number }> = {};
    orderedNodes.forEach((n, idx) => {
      const col = idx % 4;
      const row = Math.floor(idx / 4);
      map[n.id] = {
        x: 40 + col * 290,
        y: 50 + row * 220,
      };
    });
    return map;
  }, [orderedNodes]);

  const selectedSpecNode =
    orderedNodes.find((n) => n.id === selectedNodeId) || orderedNodes[0];
  const selectedProgress = getNodeProgress(selectedSpecNode.id);
  const selectedNodeEvents = allEvents.filter((ev) => ev.node === selectedSpecNode.id);

  const renderEdge = (conn: { from: string; to: string; label: string; conditional?: boolean }, index: number) => {
    const fromPos = positions[conn.from];
    const toPos = positions[conn.to];
    if (!fromPos || !toPos) return null;

    const startX = fromPos.x + 125;
    const startY = fromPos.y + 56;
    const endX = toPos.x + 125;
    const endY = toPos.y + 56;
    const midX = (startX + endX) / 2;
    const curveOffset = conn.conditional ? -70 : Math.abs(startY - endY) > 10 ? 45 : 0;
    const pathData = `M ${startX} ${startY} Q ${midX} ${(startY + endY) / 2 + curveOffset} ${endX} ${endY}`;

    const fromSt = getNodeProgress(conn.from).status;
    const toSt = getNodeProgress(conn.to).status;
    const isActive = toSt === 'running' || toSt === 'retrying';
    const isDone = fromSt === 'done' && (toSt === 'done' || toSt === 'running');

    return (
      <g key={`${conn.from}-${conn.to}-${index}`}>
        <path
          d={pathData}
          fill="none"
          stroke={isActive ? '#14b8a6' : isDone ? '#10b981' : conn.conditional ? '#6366f1' : '#252536'}
          strokeWidth={isActive ? '3' : isDone ? '2.5' : '1.5'}
          strokeDasharray={conn.conditional ? '6 6' : undefined}
          strokeOpacity={isActive ? '0.95' : isDone ? '0.75' : '0.45'}
        />
      </g>
    );
  };

  return (
    <div className="flex-1 bg-[#0b0b10] flex flex-col h-full overflow-hidden select-none relative">
      {/* Header Bar */}
      <div className="bg-[#14141d] border-b border-[#252536] p-3 px-6 flex flex-col md:flex-row items-center justify-between gap-3 z-20 shadow-xl">
        <div className="flex items-center space-x-3">
          <div className="p-2 bg-teal-500/10 text-teal-400 rounded-xl border border-teal-500/30 shadow-md">
            <GitFork className="w-5 h-5" />
          </div>
          <div>
            <div className="flex items-center space-x-2 text-white font-bold text-sm tracking-wide font-mono">
              <span>LangGraph Execution Graph ({orderedNodes.length} Agent Nodes)</span>
              <span className="bg-teal-500/20 text-teal-300 text-[10px] font-mono px-2 py-0.5 rounded-full border border-teal-500/30">
                {pipelineState.spec ? `Spec v${pipelineState.spec.version}` : 'Loading Spec'}
              </span>
            </div>
            <p className="text-xs text-[#8e8ea6] mt-0.5">
              Driven live by `/api/v1/pipeline/spec` and persisted job node events.
              {activeFileKey ? ` Active file: ${activeFileKey}` : ''}
            </p>
          </div>
        </div>

        <div className="flex items-center space-x-3 flex-shrink-0 font-mono">
          <div className="flex items-center space-x-1 bg-[#0b0b10] p-1 rounded-xl border border-[#252536]">
            <button
              onClick={() => setZoomLevel((prev) => Math.min(prev + 0.1, 1.3))}
              title="Zoom In"
              className="p-1.5 text-[#787890] hover:text-white hover:bg-[#1a1a28] rounded-lg transition-colors cursor-pointer"
            >
              <ZoomIn className="w-4 h-4" />
            </button>
            <span className="text-[11px] font-mono text-teal-300 px-1">{Math.round(zoomLevel * 100)}%</span>
            <button
              onClick={() => setZoomLevel((prev) => Math.max(prev - 0.1, 0.7))}
              title="Zoom Out"
              className="p-1.5 text-[#787890] hover:text-white hover:bg-[#1a1a28] rounded-lg transition-colors cursor-pointer"
            >
              <ZoomOut className="w-4 h-4" />
            </button>
            <button
              onClick={() => setZoomLevel(1)}
              title="Reset View"
              className="p-1.5 text-[#787890] hover:text-white hover:bg-[#1a1a28] rounded-lg transition-colors cursor-pointer"
            >
              <RotateCcw className="w-4 h-4" />
            </button>
          </div>

          <button
            onClick={onRunPipeline}
            disabled={pipelineState.isExecuting}
            className={`flex items-center space-x-2 px-4 py-2 rounded-xl text-xs font-bold text-white shadow-xl transition-all cursor-pointer font-mono ${
              pipelineState.isExecuting
                ? 'bg-amber-600/80 cursor-not-allowed'
                : 'bg-gradient-to-r from-teal-500 to-emerald-600 hover:from-teal-400 hover:to-emerald-500'
            }`}
          >
            <Play className={`w-3.5 h-3.5 fill-current ${pipelineState.isExecuting ? 'animate-spin' : ''}`} />
            <span>{pipelineState.isExecuting ? 'Agent Graph Executing...' : 'Trigger Full Pipeline'}</span>
          </button>
        </div>
      </div>

      {pipelineState.specError && (
        <div className="bg-rose-950/70 border-b border-rose-500/40 px-6 py-2 text-xs text-rose-200 flex items-center space-x-2">
          <AlertCircle className="w-4 h-4 text-rose-400 flex-shrink-0" />
          <span>{pipelineState.specError}</span>
        </div>
      )}

      {/* Main Canvas Workspace */}
      <div className="flex-1 flex overflow-hidden relative">
        <div className="flex-1 overflow-auto bg-[#08080c] relative flex items-center justify-center p-8">
          <div
            className="relative transition-transform duration-300 ease-out z-10 my-auto"
            style={{
              width: '1220px',
              height: '460px',
              transform: `scale(${zoomLevel})`,
              transformOrigin: 'center center',
            }}
          >
            <svg className="absolute inset-0 w-full h-full pointer-events-none z-0">
              {DAG_EDGES.map((conn, idx) => renderEdge(conn, idx))}
            </svg>

            {orderedNodes.map((specNode) => {
              const pos = positions[specNode.id] || { x: 40, y: 50 };
              const prog = getNodeProgress(specNode.id);
              const status = prog.status;
              const IconComponent = NODE_ICONS[specNode.id] || Cpu;
              const isSelected = selectedSpecNode.id === specNode.id;

              const isRunning = status === 'running' || status === 'retrying';
              const isDone = status === 'done';
              const isFailed = status === 'failed';
              const isSkipped = status === 'skipped';

              return (
                <div
                  key={specNode.id}
                  data-testid={`canvas-node-${specNode.id}`}
                  data-status={status}
                  onClick={() => setSelectedNodeId(specNode.id)}
                  style={{
                    position: 'absolute',
                    left: `${pos.x}px`,
                    top: `${pos.y}px`,
                    width: '250px',
                  }}
                  className={`group cursor-pointer rounded-2xl border p-4 transition-all duration-300 backdrop-blur-xl z-10 shadow-2xl ${
                    isRunning
                      ? 'bg-gradient-to-b from-teal-950/90 to-[#121c24] border-teal-400 shadow-[0_0_30px_rgba(20,184,166,0.5)]'
                      : isDone
                      ? 'bg-[#14141d]/90 border-emerald-500/50 hover:border-emerald-400'
                      : isFailed
                      ? 'bg-[#241418]/90 border-rose-500'
                      : isSkipped
                      ? 'bg-[#14141d]/60 border-slate-600/50 opacity-75'
                      : 'bg-[#14141d]/80 border-[#252536] hover:border-teal-500/50'
                  } ${isSelected ? 'ring-2 ring-teal-400 ring-offset-4 ring-offset-[#08080c]' : ''}`}
                >
                  <div className="flex items-center justify-between mb-2">
                    <div className="flex items-center space-x-2.5">
                      <div
                        className={`p-2 rounded-xl ${
                          isRunning
                            ? 'bg-teal-500 text-black'
                            : isDone
                            ? 'bg-emerald-500/20 text-emerald-400 border border-emerald-500/40'
                            : isFailed
                            ? 'bg-rose-500/20 text-rose-400'
                            : 'bg-[#1a1a28] text-[#8e8ea6]'
                        }`}
                      >
                        <IconComponent className="w-4 h-4" />
                      </div>
                      <div>
                        <div className="font-bold text-xs text-white tracking-wide font-mono">
                          {specNode.order}. {specNode.label}
                        </div>
                        <div className="text-[10px] text-[#8e8ea6] font-mono">
                          {specNode.conditional ? 'Conditional Edge' : 'Pipeline Stage'}
                        </div>
                      </div>
                    </div>
                  </div>

                  <p className="text-[11px] text-[#8e8ea6] line-clamp-2 mb-3 leading-relaxed">
                    {prog.summary || prog.reason || specNode.description}
                  </p>

                  <div className="flex items-center justify-between pt-2.5 border-t border-[#252536] text-[10px] font-mono">
                    <span
                      className={`px-2.5 py-0.5 rounded-full text-[9px] font-bold tracking-wider ${
                        isRunning
                          ? 'bg-teal-950 text-teal-300 border border-teal-500'
                          : isDone
                          ? 'bg-emerald-950/60 text-emerald-400 border border-emerald-500/40'
                          : isFailed
                          ? 'bg-rose-950/70 text-rose-300 border border-rose-500/50'
                          : 'bg-[#1a1a28] text-[#8e8ea6]'
                      }`}
                    >
                      {isDone && <Check className="w-2.5 h-2.5 inline mr-1" />}
                      {status.toUpperCase()}
                    </span>

                    <span className="text-[#8e8ea6] flex items-center space-x-1">
                      <Clock className="w-3 h-3 text-teal-400" />
                      <span>{prog.durationMs !== undefined ? `${prog.durationMs}ms` : '--'}</span>
                    </span>
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {/* Right Drawer Inspector */}
        <div className="w-[390px] bg-[#14141d] border-l border-[#252536] flex flex-col h-full z-20 shadow-2xl">
          <div className="p-4 border-b border-[#252536] bg-[#101018] flex items-center justify-between">
            <div className="flex items-center space-x-2.5">
              <div className="p-1.5 bg-teal-500/10 text-teal-400 rounded-xl border border-teal-500/30">
                <Sparkles className="w-4 h-4" />
              </div>
              <div>
                <div className="text-xs font-bold text-white font-mono">{selectedSpecNode.label}</div>
                <div className="text-[10px] text-[#8e8ea6] font-mono">Node `{selectedSpecNode.id}`</div>
              </div>
            </div>
            <span className="text-[10px] font-mono bg-emerald-950/60 text-emerald-400 px-2.5 py-1 rounded-full border border-emerald-500/40 font-bold">
              {selectedProgress.status.toUpperCase()}
            </span>
          </div>

          <div className="flex border-b border-[#252536] bg-[#0b0b10] p-1 gap-1 text-xs font-mono">
            {(['summary', 'metadata', 'logs'] as const).map((tab) => (
              <button
                key={tab}
                onClick={() => setInspectorTab(tab)}
                className={`flex-1 py-1.5 rounded-lg font-bold capitalize transition-all cursor-pointer ${
                  inspectorTab === tab ? 'bg-teal-600 text-white shadow-md' : 'text-[#8e8ea6] hover:text-white'
                }`}
              >
                {tab}
              </button>
            ))}
          </div>

          <div className="flex-1 overflow-y-auto p-4 space-y-4">
            {inspectorTab === 'summary' && (
              <div className="space-y-4">
                <div className="bg-[#0b0b10] p-4 rounded-2xl border border-[#252536] space-y-2">
                  <div className="flex items-center space-x-2 text-teal-400 font-bold text-xs font-mono">
                    <Info className="w-4 h-4" />
                    <span>Stage Role</span>
                  </div>
                  <p className="text-xs text-[#c2c2d6] leading-relaxed">
                    {selectedSpecNode.description}
                  </p>
                </div>
                {(selectedProgress.summary || selectedProgress.reason) && (
                  <div className="bg-[#0b0b10] p-4 rounded-2xl border border-[#252536] space-y-1.5">
                    <div className="text-xs font-bold text-emerald-400 font-mono">Latest Run Status</div>
                    {selectedProgress.summary && (
                      <p className="text-xs text-white">{selectedProgress.summary}</p>
                    )}
                    {selectedProgress.reason && (
                      <p className="text-xs text-[#94a3b8]">{selectedProgress.reason}</p>
                    )}
                  </div>
                )}
              </div>
            )}

            {inspectorTab === 'metadata' && (
              <div className="bg-[#0b0b10] p-4 rounded-2xl border border-[#252536] font-mono text-[11px] text-teal-300 overflow-x-auto max-h-96">
                <pre>{JSON.stringify(selectedProgress.metadata || {}, null, 2)}</pre>
              </div>
            )}

            {inspectorTab === 'logs' && (
              <div>
                <div className="text-[11px] font-bold text-[#8e8ea6] uppercase font-mono tracking-wider mb-2 flex items-center space-x-1.5">
                  <Terminal className="w-3.5 h-3.5 text-teal-400" />
                  <span>Node Events</span>
                </div>
                <div className="bg-[#0b0b10] p-3.5 rounded-2xl border border-[#252536] font-mono text-[10px] text-[#c2c2d6] space-y-2 max-h-96 overflow-y-auto">
                  {selectedNodeEvents.length > 0 ? (
                    selectedNodeEvents.map((ev, i) => (
                      <div key={i} className="border-b border-[#181824] pb-1.5">
                        <span className="text-teal-400 mr-2">[{ev.event_type}]</span>
                        <span className="text-emerald-300">{ev.summary || ev.reason || ev.node}</span>
                      </div>
                    ))
                  ) : (
                    <div className="text-[#787890] italic">No events recorded for this node yet.</div>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
