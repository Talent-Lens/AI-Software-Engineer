import React, { useRef, useState } from 'react';
import {
  ShieldCheck,
  Sparkles,
  X,
  ArrowRight,
  Play,
  Layers,
  Film,
  AlertCircle,
} from 'lucide-react';

interface QuickTourModalProps {
  isOpen: boolean;
  onClose: () => void;
  onStartDemo: () => void;
}

const DEMO_CHAPTERS = [
  { id: 'intro', label: 'Intro & Overview', time: 0, display: '0:00' },
  { id: 'github', label: 'GitHub Connect & Inputs', time: 2, display: '0:02' },
  { id: 'graphrag', label: 'AST + Hybrid GraphRAG', time: 6, display: '0:06' },
  { id: 'nodes', label: '8-Node LangGraph Loop', time: 8, display: '0:08' },
  { id: 'diff', label: 'Diff, OWASP & Sandbox', time: 18, display: '0:18' },
  { id: 'chat', label: 'Code Q&A Chat', time: 33, display: '0:33' },
  { id: 'pr', label: 'Sandbox PR & MCP', time: 37, display: '0:37' },
  { id: 'benchmarks', label: 'Benchmarks & Triage', time: 44, display: '0:44' },
];

const PIPELINE_STEPS = [
  {
    id: 'context',
    title: 'Context',
    badge: 'GraphRAG + Imports',
    desc: 'Resolves cross-file imports deterministically and retrieves Hybrid/GraphRAG repository context across pgvector/ChromaDB and BM25.',
  },
  {
    id: 'detect',
    title: 'Detect',
    badge: 'Max 3 attempts',
    desc: 'Combines Tree-sitter/AST analysis with tiered LLMs (GPT-OSS 120B / 20B) to locate bugs, cite exact lines, and synthesize candidate patches.',
  },
  {
    id: 'review',
    title: 'Review',
    badge: 'Fail-Closed Gate',
    desc: 'Validates AST patch syntax, verified line citations, and LLM approval (approved / rejected / unreviewed) before verification proceeds.',
  },
  {
    id: 'security',
    title: 'Security',
    badge: 'OWASP A01–A10',
    desc: 'Runs custom SecurityASTScanner + LLM security checks across original and materialized patched files to block new High/Critical regressions.',
  },
  {
    id: 'generate_tests',
    title: 'Generate Tests',
    badge: 'Max 2 attempts',
    desc: 'Generates targeted pytest suites strictly from the original function signature, docstring, and repo context (never inspects patched code).',
  },
  {
    id: 'sandbox',
    title: 'Sandbox',
    badge: 'E2B / Docker / Remote',
    desc: 'Runs generated tests against both original and patched code inside isolated Remote runners, hardened Docker containers, or E2B Firecracker microVMs.',
  },
  {
    id: 'analyze_results',
    title: 'Analyze Results',
    badge: 'Verification Verdict',
    desc: 'Classifies dual-run results: verified only when original fails, patched passes, review is approved, and security is clean; otherwise fails honest as unverified/rejected.',
  },
  {
    id: 'prepare_repair',
    title: 'Prepare Repair',
    badge: 'Conditional · Max 2 loops',
    desc: 'Loops test/sandbox regression diagnostics back to Detect (up to 2 repair iterations) or terminates with explicit fix_status and logs.',
  },
];

export const QuickTourModal: React.FC<QuickTourModalProps> = ({
  isOpen,
  onClose,
  onStartDemo,
}) => {
  const [activeTab, setActiveTab] = useState<'video' | 'architecture'>('video');
  const [activeChapterId, setActiveChapterId] = useState<string>('intro');
  const videoRef = useRef<HTMLVideoElement | null>(null);

  if (!isOpen) return null;

  const handleJumpChapter = (chapterId: string, timeSeconds: number) => {
    setActiveChapterId(chapterId);
    const vid = videoRef.current;
    if (vid) {
      vid.currentTime = timeSeconds;
      const playPromise = vid.play();
      if (playPromise && typeof playPromise.catch === 'function') {
        playPromise.catch(() => {});
      }
    }
  };

  const handleVideoTimeUpdate = () => {
    const t = videoRef.current?.currentTime ?? 0;
    let current = DEMO_CHAPTERS[0].id;
    for (const ch of DEMO_CHAPTERS) {
      if (t >= ch.time - 0.15) {
        current = ch.id;
      }
    }
    setActiveChapterId(current);
  };

  return (
    <div className="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4 select-text animate-fadeIn">
      <div className="bg-[#151722] border border-[#232638] rounded-3xl w-full max-w-4xl max-h-[90vh] flex flex-col shadow-2xl overflow-hidden">

        {/* Modal Header */}
        <div className="p-5 border-b border-[#232638] flex items-center justify-between bg-[#11131c]">
          <div className="flex items-center space-x-3">
            <div className="w-9 h-9 rounded-xl bg-indigo-600 flex items-center justify-center text-white shadow-md shadow-indigo-950/50">
              <ShieldCheck className="w-5 h-5" />
            </div>
            <div>
              <div className="flex items-center space-x-2">
                <h3 className="font-bold text-white text-base">
                  How CodeGuardian Works
                </h3>
                <span className="text-[10px] px-2 py-0.5 rounded-full bg-indigo-500/15 border border-indigo-500/30 text-indigo-300 font-semibold">
                  Movie Recommender Technical Demo
                </span>
              </div>
              <p className="text-xs text-[#94a3b8]">
                Full technical walkthrough on a Movie Recommender System: GitHub App, GraphRAG, 8-Node LangGraph, Dual Sandbox, PRs &amp; 15-Repo Benchmarks.
              </p>
            </div>
          </div>

          <button
            onClick={onClose}
            className="text-[#94a3b8] hover:text-white p-1.5 rounded-xl hover:bg-[#1c2030] transition-colors cursor-pointer"
            title="Close Guide"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Tab Switcher */}
        <div className="flex border-b border-[#232638] bg-[#11131c] px-5 gap-4 text-xs">
          <button
            onClick={() => setActiveTab('video')}
            className={`pb-3 px-2 border-b-2 font-semibold transition-colors cursor-pointer flex items-center space-x-1.5 ${
              activeTab === 'video'
                ? 'border-indigo-400 text-white'
                : 'border-transparent text-[#94a3b8] hover:text-white'
            }`}
          >
            <Film className="w-3.5 h-3.5" />
            <span>Demo Walkthrough</span>
          </button>

          <button
            onClick={() => setActiveTab('architecture')}
            className={`pb-3 px-2 border-b-2 font-semibold transition-colors cursor-pointer flex items-center space-x-1.5 ${
              activeTab === 'architecture'
                ? 'border-indigo-400 text-white'
                : 'border-transparent text-[#94a3b8] hover:text-white'
            }`}
          >
            <Layers className="w-3.5 h-3.5" />
            <span>8-Node Pipeline &amp; Boundaries</span>
          </button>
        </div>

        {/* Modal Body Content */}
        <div className="p-5 overflow-y-auto space-y-4 flex-1 text-xs text-[#cbd5e1]">

          {/* TAB 1: SILENT DEMO VIDEO WALKTHROUGH */}
          {activeTab === 'video' && (
            <div className="space-y-4 animate-fadeIn">

              {/* Responsive 16:9 Video Player */}
              <div className="rounded-2xl overflow-hidden border border-[#2a3048] bg-[#070912] shadow-lg">
                <video
                  ref={videoRef}
                  src="/codeguardian-demo.mp4"
                  controls
                  muted
                  autoPlay
                  loop
                  playsInline
                  preload="metadata"
                  onTimeUpdate={handleVideoTimeUpdate}
                  className="w-full aspect-video block bg-[#070912]"
                  aria-label="CodeGuardian End-to-End Architecture Demo Video"
                />
              </div>

              {/* Interactive Chapter Jump Bar */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-[11px] font-semibold uppercase tracking-wider text-[#94a3b8]">
                    Jump to Workflow Chapter (0:56 Live UI Tour)
                  </span>
                  <span className="text-[10px] text-indigo-300">
                    Click any step to seek directly
                  </span>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                  {DEMO_CHAPTERS.map((ch) => {
                    const isActive = activeChapterId === ch.id;
                    return (
                      <button
                        key={ch.id}
                        type="button"
                        onClick={() => handleJumpChapter(ch.id, ch.time)}
                        className={`px-2.5 py-2 rounded-xl border text-left transition-all cursor-pointer flex items-center justify-between gap-1.5 ${
                          isActive
                            ? 'bg-indigo-600/20 border-indigo-400/60 text-white shadow-sm'
                            : 'bg-[#11131c] border-[#232638] text-[#cbd5e1] hover:border-[#343a56] hover:text-white'
                        }`}
                      >
                        <span className="flex items-center space-x-1.5 min-w-0">
                          <Play className={`w-3 h-3 flex-shrink-0 ${isActive ? 'text-indigo-400' : 'text-[#64748b]'}`} />
                          <span className="text-[11px] font-medium truncate">{ch.label}</span>
                        </span>
                        <span className="text-[10px] font-mono text-[#94a3b8] flex-shrink-0">
                          {ch.display}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* 1-Click Interactive Demo CTA */}
              <div className="p-3.5 rounded-2xl bg-[#11131c] border border-indigo-500/30 flex flex-col sm:flex-row items-center justify-between gap-3">
                <div>
                  <div className="font-semibold text-white text-xs flex items-center space-x-1.5">
                    <Sparkles className="w-3.5 h-3.5 text-indigo-400" />
                    <span>Try live in the workspace</span>
                  </div>
                  <p className="text-[11px] text-[#94a3b8] mt-0.5">
                    Loads the SMS-Spam-Classifier snippet or connect GitHub / paste your own Python or TypeScript repo to run the live 8-node pipeline.
                  </p>
                </div>
                <button
                  onClick={() => {
                    onClose();
                    onStartDemo();
                  }}
                  className="w-full sm:w-auto px-4 py-2 bg-indigo-600 hover:bg-indigo-500 text-white rounded-xl font-semibold transition-all cursor-pointer flex items-center justify-center space-x-1.5 shadow-sm text-xs flex-shrink-0"
                >
                  <span>Launch Live Demo</span>
                  <ArrowRight className="w-3.5 h-3.5" />
                </button>
              </div>

            </div>
          )}

          {/* TAB 2: 8-NODE LANGGRAPH PIPELINE & OPERATIONAL BOUNDARIES */}
          {activeTab === 'architecture' && (
            <div className="space-y-4 animate-fadeIn">
              <div className="flex items-center justify-between gap-2">
                <p className="text-[11px] text-[#94a3b8] leading-relaxed">
                  CodeGuardian executes an 8-node LangGraph state machine with fail-closed citation gates, isolated sandboxes, and bounded repair loops:
                </p>
                <span className="text-[10px] bg-indigo-500/10 text-indigo-300 font-semibold px-2 py-0.5 rounded-full border border-indigo-500/20 flex-shrink-0">
                  8 LangGraph Nodes
                </span>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
                {PIPELINE_STEPS.map((step, i) => (
                  <div key={step.id} className="p-3 rounded-2xl bg-[#11131c] border border-[#232638] flex items-start space-x-3 hover:border-[#2f354d] transition-colors">
                    <div className="w-6 h-6 rounded-full bg-indigo-500/10 border border-indigo-500/30 text-indigo-300 flex items-center justify-center text-[10px] font-bold mt-0.5 flex-shrink-0">
                      {i + 1}
                    </div>
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-white text-xs">{step.title}</span>
                        <span className="text-[10px] px-2 py-0.5 rounded-full bg-[#1a1e2e] border border-[#2a3048] text-indigo-300 font-medium flex-shrink-0">
                          {step.badge}
                        </span>
                      </div>
                      <div className="text-[11px] text-[#94a3b8] mt-1 leading-relaxed">{step.desc}</div>
                    </div>
                  </div>
                ))}
              </div>

              {/* Compact Operational Boundaries Summary */}
              <div className="p-3.5 rounded-2xl bg-[#11131c] border border-amber-500/20 flex items-start space-x-2.5">
                <AlertCircle className="w-4 h-4 text-amber-400 flex-shrink-0 mt-0.5" />
                <div className="text-[11px] text-[#94a3b8] leading-relaxed">
                  <strong className="text-white">Operational Boundaries: </strong>
                  GitHub scans default to <code className="text-amber-300">50</code> files (<code className="text-amber-300">250 KB</code> max/file, <code className="text-amber-300">150s</code>/file budget). Isolated Python sandboxes include stdlib + <code className="text-amber-300">pytest</code> only; fixes needing external packages classify honestly as unverified (<code className="text-amber-300">dependency_unavailable</code>).
                </div>
              </div>
            </div>
          )}

        </div>

        {/* Modal Footer */}
        <div className="p-4 border-t border-[#232638] bg-[#11131c] flex items-center justify-end">
          <button
            onClick={onClose}
            className="px-4 py-2 bg-indigo-600 hover:bg-indigo-500 text-white rounded-xl font-semibold transition-colors cursor-pointer text-xs"
          >
            Got it, Let&apos;s Review
          </button>
        </div>

      </div>
    </div>
  );
};
