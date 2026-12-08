import React, { useState } from 'react';
import {
  ShieldCheck,
  Sparkles,
  X,
  ArrowRight,
  CheckCircle2,
  FileCode,
  AlertCircle,
  Layers,
  HelpCircle,
  Cpu,
  Box,
} from 'lucide-react';

interface QuickTourModalProps {
  isOpen: boolean;
  onClose: () => void;
  onStartDemo: () => void;
}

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
  const [activeTab, setActiveTab] = useState<'quickstart' | 'scope' | 'architecture'>('quickstart');

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4 select-text animate-fadeIn">
      <div className="bg-[#151722] border border-[#232638] rounded-3xl w-full max-w-2xl max-h-[85vh] flex flex-col shadow-2xl overflow-hidden">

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
              </div>
              <p className="text-xs text-[#94a3b8]">
                Context-grounded 8-node LangGraph audit, GraphRAG retrieval, and sandbox verification.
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
        <div className="flex border-b border-[#232638] bg-[#11131c] px-5 gap-2 text-xs">
          <button
            onClick={() => setActiveTab('quickstart')}
            className={`pb-3 px-2 border-b-2 font-semibold transition-colors cursor-pointer flex items-center space-x-1.5 ${
              activeTab === 'quickstart'
                ? 'border-indigo-400 text-white'
                : 'border-transparent text-[#94a3b8] hover:text-white'
            }`}
          >
            <Sparkles className="w-3.5 h-3.5" />
            <span>3-Step Walkthrough</span>
          </button>

          <button
            onClick={() => setActiveTab('scope')}
            className={`pb-3 px-2 border-b-2 font-semibold transition-colors cursor-pointer flex items-center space-x-1.5 ${
              activeTab === 'scope'
                ? 'border-indigo-400 text-white'
                : 'border-transparent text-[#94a3b8] hover:text-white'
            }`}
          >
            <CheckCircle2 className="w-3.5 h-3.5" />
            <span>Scope & Capabilities</span>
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
            <span>Verification Pipeline</span>
          </button>
        </div>

        {/* Modal Body Content */}
        <div className="p-6 overflow-y-auto space-y-5 flex-1 text-xs text-[#cbd5e1]">

          {/* TAB 1: 3-STEP QUICKSTART */}
          {activeTab === 'quickstart' && (
            <div className="space-y-5 animate-fadeIn">

              {/* Introduction Banner */}
              <div className="p-4 rounded-2xl bg-indigo-950/20 border border-indigo-500/20 space-y-2">
                <div className="flex items-center space-x-2 text-indigo-300 font-semibold text-xs">
                  <HelpCircle className="w-4 h-4" />
                  <span>Why CodeGuardian?</span>
                </div>
                <p className="text-[#94a3b8] leading-relaxed text-[11px]">
                  Traditional AI assistants often guess line numbers or suggest unverified edits. CodeGuardian pairs deterministic AST/import &amp; GraphRAG context with an 8-node LangGraph workflow, fail-closed citation review, and dual original-vs-patched pytest runs in isolated sandboxes (E2B microVMs, hardened Docker, or remote runners).
                </p>
              </div>

              {/* 3 Steps Visual Breakdown */}
              <div className="space-y-2.5">
                <h4 className="text-white font-bold text-xs uppercase tracking-wider">
                  How To Complete Your First Review:
                </h4>

                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">

                  {/* Step 1 Card */}
                  <div className="p-3.5 rounded-2xl bg-[#11131c] border border-[#232638] space-y-1.5">
                    <div className="w-5 h-5 rounded-full bg-indigo-500/20 text-indigo-300 font-bold flex items-center justify-center text-[10px]">
                      1
                    </div>
                    <div className="font-semibold text-white text-xs">Input Your Code</div>
                    <p className="text-[11px] text-[#94a3b8] leading-relaxed">
                      Upload local files, enter a public/PAT GitHub repo URL, connect a GitHub App installation, or paste a snippet.
                    </p>
                  </div>

                  {/* Step 2 Card */}
                  <div className="p-3.5 rounded-2xl bg-[#11131c] border border-[#232638] space-y-1.5">
                    <div className="w-5 h-5 rounded-full bg-indigo-500/20 text-indigo-300 font-bold flex items-center justify-center text-[10px]">
                      2
                    </div>
                    <div className="font-semibold text-white text-xs">8-Node LangGraph Audit</div>
                    <p className="text-[11px] text-[#94a3b8] leading-relaxed">
                      Resolves imports &amp; GraphRAG context, audits OWASP &amp; AST bugs, validates citations fail-closed, and runs sandbox pytest checks.
                    </p>
                  </div>

                  {/* Step 3 Card */}
                  <div className="p-3.5 rounded-2xl bg-[#11131c] border border-[#232638] space-y-1.5">
                    <div className="w-5 h-5 rounded-full bg-indigo-500/20 text-indigo-300 font-bold flex items-center justify-center text-[10px]">
                      3
                    </div>
                    <div className="font-semibold text-white text-xs">Verify, Chat &amp; Export</div>
                    <p className="text-[11px] text-[#94a3b8] leading-relaxed">
                      Inspect side-by-side diffs with honest verified/unverified status badges, ask AST-grounded Q&amp;A questions, or open a GitHub PR.
                    </p>
                  </div>

                </div>
              </div>

              {/* 1-Click Interactive Demo CTA */}
              <div className="p-4 rounded-2xl bg-[#11131c] border border-indigo-500/30 flex flex-col sm:flex-row items-center justify-between gap-3">
                <div>
                  <div className="font-semibold text-white text-xs flex items-center space-x-1.5">
                    <Sparkles className="w-3.5 h-3.5 text-indigo-400" />
                    <span>Try with sample project</span>
                  </div>
                  <p className="text-[11px] text-[#94a3b8] mt-0.5">
                    Loads the SMS-Spam-Classifier snippet with an OWASP insecure pickle finding to preview AST audit, diff review, and Code Q&amp;A.
                  </p>
                </div>
                <button
                  onClick={() => {
                    onClose();
                    onStartDemo();
                  }}
                  className="w-full sm:w-auto px-4 py-2 bg-indigo-600 hover:bg-indigo-500 text-white rounded-xl font-semibold transition-all cursor-pointer flex items-center justify-center space-x-1.5 shadow-sm text-xs flex-shrink-0"
                >
                  <span>Launch Demo</span>
                  <ArrowRight className="w-3.5 h-3.5" />
                </button>
              </div>

            </div>
          )}

          {/* TAB 2: SUPPORTED SCOPE */}
          {activeTab === 'scope' && (
            <div className="space-y-4 animate-fadeIn">

              {/* Top Overview Callout */}
              <div className="p-3.5 rounded-2xl bg-indigo-950/20 border border-indigo-500/20 flex items-start space-x-2.5">
                <Sparkles className="w-4 h-4 text-indigo-400 flex-shrink-0 mt-0.5" />
                <div className="text-[11px] text-[#94a3b8] leading-relaxed">
                  <strong className="text-white">Current Architecture Scope: </strong>
                  CodeGuardian unifies Tree-Sitter/AST analysis, NetworkX GraphRAG + hybrid retrieval, tiered Groq/Gemini/Ollama routing, and isolated sandbox verification (E2B, hardened Docker, or Remote) inside a fail-closed 8-node LangGraph workflow.
                </div>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">

                {/* Card 1: Supported File Types & Languages */}
                <div className="p-4 rounded-2xl bg-[#11131c] border border-[#232638] space-y-2.5">
                  <div className="flex items-center space-x-2 text-indigo-300 font-semibold text-xs">
                    <FileCode className="w-4 h-4 text-indigo-400" />
                    <span>Supported File Types &amp; Formats</span>
                  </div>
                  <ul className="space-y-1.5 text-[11px] text-[#94a3b8] list-disc list-inside leading-relaxed">
                    <li><strong className="text-white">Python:</strong> <code className="text-indigo-300">.py</code> (Tree-Sitter + Python AST, SAST, and isolated <code className="text-indigo-300">pytest</code> sandbox).</li>
                    <li><strong className="text-white">Jupyter Notebooks:</strong> <code className="text-indigo-300">.ipynb</code> (code cell extraction &amp; audit).</li>
                    <li><strong className="text-white">TypeScript / JS:</strong> <code className="text-indigo-300">.ts</code>, <code className="text-indigo-300">.tsx</code>, <code className="text-indigo-300">.js</code>, <code className="text-indigo-300">.jsx</code> (Tree-Sitter AST chunking).</li>
                    <li><strong className="text-white">Systems &amp; Backend:</strong> <code className="text-indigo-300">.java</code>, <code className="text-indigo-300">.go</code> (Tree-Sitter) + <code className="text-indigo-300">.rs</code>, <code className="text-indigo-300">.cpp</code>, <code className="text-indigo-300">.c</code>, <code className="text-indigo-300">.cs</code>, <code className="text-indigo-300">.php</code>, <code className="text-indigo-300">.rb</code>.</li>
                    <li><strong className="text-white">Data &amp; Config:</strong> <code className="text-indigo-300">.sql</code>, <code className="text-indigo-300">.json</code>, <code className="text-indigo-300">.yaml</code>, <code className="text-indigo-300">.yml</code>.</li>
                  </ul>
                </div>

                {/* Card 2: Context, Security & Sandbox Stack */}
                <div className="p-4 rounded-2xl bg-[#11131c] border border-emerald-500/20 space-y-2.5">
                  <div className="flex items-center space-x-2 text-emerald-400 font-semibold text-xs">
                    <Box className="w-4 h-4" />
                    <span>Context, Security &amp; Sandbox Stack</span>
                  </div>
                  <ul className="space-y-1.5 text-[11px] text-[#94a3b8] list-disc list-inside leading-relaxed">
                    <li><strong className="text-white">Hybrid + GraphRAG:</strong> Import graph + NetworkX dependency expansion + <code className="text-emerald-300">pgvector</code>/<code className="text-emerald-300">ChromaDB</code> + BM25 + Cross-Encoder re-ranker.</li>
                    <li><strong className="text-white">OWASP A01–A10 SAST:</strong> <code className="text-emerald-300">SecurityASTScanner</code> + LLM checks for SQLi, <code className="text-emerald-300">eval</code>/<code className="text-emerald-300">shell=True</code>, secrets, <code className="text-emerald-300">pickle</code>, SSRF, and debug flags.</li>
                    <li><strong className="text-white">Isolated Sandbox Backends:</strong> Auto-selects <code className="text-emerald-300">Remote</code> runner, hardened non-root <code className="text-emerald-300">Docker</code> (<code className="text-emerald-300">--network none</code>), or <code className="text-emerald-300">E2B</code> microVMs.</li>
                    <li><strong className="text-white">Fail-Closed Verification:</strong> Only stamps <code className="text-emerald-300">Verified Safe Fix</code> when original fails, patch passes, review approves, and security stays clean.</li>
                  </ul>
                </div>

                {/* Card 3: Tiered Model Routing & Code Q&A */}
                <div className="p-4 rounded-2xl bg-[#11131c] border border-indigo-500/30 space-y-2.5">
                  <div className="flex items-center space-x-2 text-indigo-300 font-semibold text-xs">
                    <Cpu className="w-4 h-4 text-indigo-400" />
                    <span>Tiered Model Routing &amp; Code Q&amp;A</span>
                  </div>
                  <ul className="space-y-1.5 text-[11px] text-[#94a3b8] list-disc list-inside leading-relaxed">
                    <li><strong className="text-white">Auto Tiered Routing:</strong> Routes deep detection, security &amp; test synthesis to <code className="text-indigo-300">openai/gpt-oss-120b</code> and fast checks to <code className="text-indigo-300">openai/gpt-oss-20b</code>, with selectable <code className="text-indigo-300">Gemini 2.5 Flash</code> or local <code className="text-indigo-300">Ollama (qwen2.5:7b)</code>.</li>
                    <li><strong className="text-white">AST-Grounded Q&amp;A:</strong> Explains code behavior, OWASP risks, edge cases, and diffs using active file context and security findings.</li>
                    <li><strong className="text-white">Clickable Line Jump:</strong> Citations link straight to Monaco editor lines with per-file chat history preserved.</li>
                  </ul>
                </div>

                {/* Card 4: Operational Boundaries & Limits */}
                <div className="p-4 rounded-2xl bg-[#11131c] border border-amber-500/20 space-y-2.5">
                  <div className="flex items-center space-x-2 text-amber-400 font-semibold text-xs">
                    <AlertCircle className="w-4 h-4" />
                    <span>Operational Boundaries &amp; Limits</span>
                  </div>
                  <ul className="space-y-1.5 text-[11px] text-[#94a3b8] list-disc list-inside leading-relaxed">
                    <li><strong className="text-white">Repo &amp; Runtime Caps:</strong> Defaults to <code className="text-amber-300">50</code> files per repo scan, <code className="text-amber-300">250 KB</code> max file size, <code className="text-amber-300">20</code> LLM calls / <code className="text-amber-300">150s</code> per file (<code className="text-amber-300">600s</code> per job).</li>
                    <li><strong className="text-white">Sandbox Packages:</strong> Sandbox containers bundle stdlib + <code className="text-amber-300">pytest</code> only; files needing uninstalled third-party libraries or binary fixtures classify honestly as <code className="text-amber-300">dependency_unavailable</code> / unverified.</li>
                    <li><strong className="text-white">GitHub &amp; Tenancy:</strong> Supports connected GitHub Apps and private-repo PATs; tenant-scoped jobs and repos persist in PostgreSQL/Supabase.</li>
                    <li><strong className="text-white">Honest Patch Status:</strong> Patches shown as <code className="text-amber-300">Proposed Patch (Unverified)</code> did not pass dual sandbox + review verification and need human review.</li>
                  </ul>
                </div>

              </div>
            </div>
          )}

          {/* TAB 3: 8-NODE LANGGRAPH VERIFICATION PIPELINE */}
          {activeTab === 'architecture' && (
            <div className="space-y-3 animate-fadeIn">
              <div className="flex items-center justify-between gap-2">
                <p className="text-[11px] text-[#94a3b8] leading-relaxed">
                  CodeGuardian executes an 8-node LangGraph state machine with strict fail-closed verification gates and bounded repair loops:
                </p>
                <span className="text-[10px] bg-indigo-500/10 text-indigo-300 font-semibold px-2 py-0.5 rounded-full border border-indigo-500/20 flex-shrink-0">
                  8 LangGraph Nodes
                </span>
              </div>

              <div className="space-y-2 max-h-[48vh] overflow-y-auto pr-1">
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
