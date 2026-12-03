import React, { useState, useEffect } from 'react';
import { Header } from './components/Header';
import { Sidebar } from './components/Sidebar';
import { StatusBar } from './components/StatusBar';
import { ExplorerPanel } from './components/ExplorerPanel';
import { LangGraphCanvas } from './components/LangGraphCanvas';
import { CodeDiffEditor } from './components/CodeDiffEditor';
import { EvalDashboard } from './components/EvalDashboard';
import { SimpleUserWizard } from './components/SimpleUserWizard';
import { DeveloperLanding } from './components/DeveloperLanding';
import { UnifiedWorkspace } from './components/UnifiedWorkspace';
import { QuickTourModal } from './components/QuickTourModal';
import { AuthPage } from './components/AuthPage';
import { ActiveTab, CodeFile, PipelineExecutionState, UIMode, AuthState, UserPublic } from './types';
import { fetchHealthStatus, fetchCurrentUser, logoutUser, analyzeCode } from './services/api';

const defaultSampleFiles: CodeFile[] = [
  {
    id: 'sms-spam-app',
    name: 'app.py',
    path: 'SMS-Spam-Classifier/app.py',
    language: 'python',
    originalCode: `import streamlit as st
import pickle
import string
from nltk.corpus import stopwords
import nltk
from nltk.stem.porter import PorterStemmer

ps = PorterStemmer()

def transform_text(text):
    text = text.lower()
    text = nltk.word_tokenize(text)
    y = []
    for i in text:
        if i.isalnum():
            y.append(i)
    text = y[:]
    y.clear()
    for i in text:
        if i not in stopwords.words('english') and i not in string.punctuation:
            y.append(i)
    text = y[:]
    y.clear()
    for i in text:
        y.append(ps.stem(i))
    return " ".join(y)

# OWASP A08: Insecure deserialization using untrusted pickle model
tfidf = pickle.load(open('vectorizer.pkl','rb'))
model = pickle.load(open('model.pkl','rb'))

st.title("SMS Spam Classifier")
input_sms = st.text_area("Enter the message")

if st.button('Predict'):
    transformed_sms = transform_text(input_sms)
    vector_input = tfidf.transform([transformed_sms])
    result = model.predict(vector_input)[0]
    if result == 1:
        st.error("Spam")
    else:
        st.success("Not Spam")`,
    proposedFix: `import streamlit as st
import pickle
import string
from nltk.corpus import stopwords
import nltk
from nltk.stem.porter import PorterStemmer

ps = PorterStemmer()

def transform_text(text):
    """Clean, tokenize, remove stopwords and stem input message.
    
    Args:
        text (str): Raw input SMS message string.
    Returns:
        str: Processed text token string for classification.
    """
    text = text.lower()
    text = nltk.word_tokenize(text)
    y = [i for i in text if i.isalnum()]
    y = [ps.stem(i) for i in y if i not in stopwords.words('english') and i not in string.punctuation]
    return " ".join(y)

# SAFE: Managed file context handling for deserialization verification
with open('vectorizer.pkl', 'rb') as f_vec:
    tfidf = pickle.load(f_vec)

with open('model.pkl', 'rb') as f_mdl:
    model = pickle.load(f_mdl)

st.title("SMS Spam Classifier")
input_sms = st.text_area("Enter the message")

if st.button('Predict'):
    transformed_sms = transform_text(input_sms)
    vector_input = tfidf.transform([transformed_sms])
    result = model.predict(vector_input)[0]
    if result == 1:
        st.error("Spam")
    else:
        st.success("Not Spam")`,
    hasBug: false,
    hasSecurityRisk: true,
    docstringStatus: 'generated',
    lineCitations: [
      { line: 28, text: "tfidf = pickle.load(open('vectorizer.pkl','rb'))", status: 'verified' },
      { line: 29, text: "model = pickle.load(open('model.pkl','rb'))", status: 'verified' }
    ],
    securityIssues: [
      { severity: 'HIGH', title: 'OWASP A08: Insecure Deserialization via untrusted pickle payload', line: 28, rule: 'SAST-INSECURE-DESERIALIZATION' }
    ]
  },
  {
    id: 'sms-spam-nltk',
    name: 'nltk_download.py',
    path: 'SMS-Spam-Classifier/nltk_download.py',
    language: 'python',
    originalCode: `import nltk

# Download essential NLTK data packages
try:
    nltk.download('punkt')
    nltk.download('stopwords')
    print("NLTK data packages downloaded successfully.")
except:
    pass`,
    proposedFix: `import nltk
import logging

logger = logging.getLogger("nltk_setup")

# Download essential NLTK data packages with explicit exception handling
try:
    nltk.download('punkt', quiet=True)
    nltk.download('stopwords', quiet=True)
    logger.info("NLTK data packages downloaded successfully.")
except Exception as e:
    logger.error(f"Failed to download NLTK packages: {e}")
    raise e`,
    hasBug: true,
    hasSecurityRisk: false,
    docstringStatus: 'verified',
    lineCitations: [
      { line: 8, text: "except: pass", status: 'verified' }
    ],
    securityIssues: []
  }
];

export const App: React.FC = () => {
  const [authState, setAuthState] = useState<AuthState>({
    user: null,
    isAuthenticated: false,
    isLoading: true,
  });
  const [uiMode, setUiMode] = useState<UIMode>('advanced');
  const [currentView, setCurrentView] = useState<'workspace' | 'eval'>('workspace');
  const [files, setFiles] = useState<CodeFile[]>(defaultSampleFiles);
  const [selectedFile, setSelectedFile] = useState<CodeFile | undefined>(defaultSampleFiles[0]);
  const [activeModel, setActiveModel] = useState<string>('qwen-2.5-coder-32b');
  const [isBackendConnected, setIsBackendConnected] = useState<boolean>(false);
  const [showUploadModal, setShowUploadModal] = useState<boolean>(false);
  const [isGuideOpen, setIsGuideOpen] = useState<boolean>(false);
  const [isChatOpen, setIsChatOpen] = useState<boolean>(true);

  // Pipeline Execution State
  const [pipelineState, setPipelineState] = useState<PipelineExecutionState>({
    isExecuting: false,
    activeNodeId: 'detect',
    logs: ['[System] LangGraph execution engine initialized.'],
    nodes: {
      retrieval: {
        id: 'retrieval',
        name: 'Retrieval Agent',
        description: 'Retrieves relevant repository context and symbols for analysis.',
        category: 'retrieval',
        status: 'idle',
        durationMs: 42,
        outputPayload: { top_candidates: 20, reranked_top_k: 3, rrf_score: 0.982 },
        logs: ['[ChromaDB] Querying code embeddings...', '[BM25] AST Token matching...', '[RRF] Reciprocal Rank Fusion completed.']
      },
      detect: {
        id: 'detect',
        name: 'AST Bug Detector',
        description: 'Builds Tree-Sitter syntax trees and scans code for bugs.',
        category: 'agent',
        status: 'idle',
        durationMs: 120,
        outputPayload: { bug_type: 'BARE_EXCEPT', lineno: 12, severity: 'HIGH' },
        logs: ['[AST Parser] Constructing Python AST syntax tree...', '[Rule Engine] Scanning ExceptHandler nodes...', '[ALERT] Found bare except at line 12.']
      },
      syntax_check: {
        id: 'syntax_check',
        name: 'Syntax Verifier',
        description: 'Validates proposed fixes for syntactic correctness.',
        category: 'verifier',
        status: 'idle',
        durationMs: 25,
        outputPayload: { syntax_valid: true, lint_errors: 0 },
        logs: ['[ast.parse] Validating suggested fix...', '[Ruff] 0 syntax errors detected.']
      },
      security_audit: {
        id: 'security_audit',
        name: 'SAST Security Auditor',
        description: 'Scans for OWASP Top 10 risks and security vulnerabilities.',
        category: 'agent',
        status: 'idle',
        durationMs: 85,
        outputPayload: { security_score: 'PASS', vulnerabilities: [] },
        logs: ['[SAST Scanner] Checking SQL string formatters...', '[SAST Scanner] Checking secret key entropy... Clean.']
      },
      line_verifier: {
        id: 'line_verifier',
        name: 'Line Grounding Verifier',
        description: 'Confirms line numbers and grounding accuracy of suggested fixes.',
        category: 'verifier',
        status: 'idle',
        durationMs: 18,
        outputPayload: { grounded: true, cited_line: 12, raw_match: 'except:' },
        logs: ['[Grounding] Cross-referencing line citations against raw source...', '[MATCH] Verified line match.']
      },
      test_generator: {
        id: 'test_generator',
        name: 'Pytest Docker Sandbox',
        description: 'Generates unit tests and executes them inside an isolated Docker container.',
        category: 'sandbox',
        status: 'idle',
        durationMs: 0,
        outputPayload: { status: 'idle', executed_in_container: false },
        logs: ['Waiting for pipeline execution...']
      },
      doc_verifier: {
        id: 'doc_verifier',
        name: 'Docstring Auto-Verifier',
        description: 'Validates and generates accurate docstrings for changes.',
        category: 'verifier',
        status: 'idle',
        durationMs: 30,
        outputPayload: { docstring_accuracy: 1.0, missing_params: [] },
        logs: ['[Docstring Auditor] Extracted AST signatures...', '[MATCH] All params present in docstring.']
      }
    }
  });

  useEffect(() => {
    fetchHealthStatus().then((res) => {
      setIsBackendConnected(res.ok);
    });

    const token = localStorage.getItem('access_token');
    if (token) {
      fetchCurrentUser()
        .then((user: UserPublic) => {
          setAuthState({ user, isAuthenticated: true, isLoading: false });
        })
        .catch(() => {
          logoutUser();
          setAuthState({ user: null, isAuthenticated: false, isLoading: false });
        });
    } else {
      setAuthState({ user: null, isAuthenticated: false, isLoading: false });
    }
  }, []);

  const handleAuthSuccess = (user: UserPublic) => {
    setAuthState({ user, isAuthenticated: true, isLoading: false });
  };

  const handleLogout = () => {
    logoutUser();
    setAuthState({ user: null, isAuthenticated: false, isLoading: false });
  };

  const handleRunPipeline = async (targetFile?: CodeFile) => {
    const fileToAnalyze = targetFile || selectedFile;
    if (!fileToAnalyze) {
      setPipelineState(prev => ({
        ...prev,
        isExecuting: false,
        logs: [...prev.logs, `[${new Date().toLocaleTimeString()}] No file selected for analysis.`],
      }));
      return;
    }

    const filePath = fileToAnalyze.path || fileToAnalyze.name;

    setPipelineState(prev => {
      const resetNodes = { ...prev.nodes };
      Object.keys(resetNodes).forEach(key => {
        resetNodes[key] = {
          ...resetNodes[key],
          status: key === 'detect' ? 'running' : 'idle',
          durationMs: 0,
          outputPayload: {},
          logs: key === 'detect' ? [`Analyzing ${filePath}...`] : ['Pending...'],
        };
      });
      return {
        ...prev,
        isExecuting: true,
        activeNodeId: 'detect',
        nodes: resetNodes,
        logs: [
          ...prev.logs,
          `[${new Date().toLocaleTimeString()}] Triggering integrated backend LangGraph + Docker pipeline for ${filePath}...`,
        ],
      };
    });

    try {
      const res = await analyzeCode(
        filePath,
        undefined,
        fileToAnalyze.originalCode,
        fileToAnalyze.language
      );

      const sandboxRes = res.sandbox_results || {
        status: 'ERROR' as const,
        exit_code: -1,
        passed_count: 0,
        failed_count: 0,
        duration: 0,
        stdout: '',
        stderr: 'No sandbox result returned by backend.',
        executed_in_container: false,
      };
      const sandboxOrig = res.sandbox_results_original || sandboxRes;
      const sandboxPatched = res.sandbox_results_patched;
      const testGen = res.test_generation || {};
      const testAnalysis = res.test_analysis || {};
      const reviewObj = res.review || {};
      const secScorecard = res.security_response?.details?.scorecard || res.security_response || {};
      const secDiff = res.security_diff || {};
      const ranInContainer = Boolean(sandboxRes.executed_in_container);
      const containerPassed = Boolean(
        ranInContainer && sandboxRes.status === 'PASSED' && (sandboxRes.passed_count || 0) > 0
      );
      const patchStatus = res.patch_status || 'no_fix_proposed';
      const fixStatus = res.fix_status || testAnalysis.fix_status || patchStatus;
      const repairAttempts = res.repair_attempts ?? 0;

      const testNodeStatus: 'success' | 'error' | 'idle' =
        containerPassed && fixStatus !== 'rejected'
          ? 'success'
          : sandboxRes.status === 'SKIPPED' || testAnalysis.classification === 'dependency_unavailable' || testAnalysis.verdict === 'dependency_unavailable'
          ? 'idle'
          : 'error';

      const testLogs: string[] = [];
      testLogs.push(`[Fix Status] ${fixStatus} (patch_status=${patchStatus}, repair_attempt=${repairAttempts}/2)`);
      if (testAnalysis.summary) testLogs.push(`[Result Analysis] ${testAnalysis.summary}`);
      if (sandboxOrig?.executed_in_container) {
        testLogs.push(`[Docker Original] status=${sandboxOrig.status}, passed=${sandboxOrig.passed_count}, failed=${sandboxOrig.failed_count}`);
      }
      if (sandboxPatched?.executed_in_container) {
        testLogs.push(`[Docker Patched] status=${sandboxPatched.status}, passed=${sandboxPatched.passed_count}, failed=${sandboxPatched.failed_count}`);
      }
      if (sandboxRes.stdout) testLogs.push(`[Docker stdout] ${sandboxRes.stdout}`);
      if (sandboxRes.stderr) testLogs.push(`[Docker stderr] ${sandboxRes.stderr}`);
      if (sandboxRes.error_traceback) testLogs.push(`[Traceback] ${sandboxRes.error_traceback}`);

      const resolvedProposedFix =
        patchStatus === 'applied' && res.patched_code
          ? res.patched_code
          : fileToAnalyze.originalCode;

      const backendVulns = Array.isArray(secScorecard.vulnerabilities)
        ? secScorecard.vulnerabilities.map((v: any) => ({
            severity: String(v.severity || 'LOW').toUpperCase() as any,
            title: v.title || 'Security Issue',
            line: Number(v.line_number || 1),
            rule: v.owasp_category || 'OWASP',
            description: v.description,
            remediation: v.remediation,
          }))
        : fileToAnalyze.securityIssues;

      const hasBackendBug = Boolean(
        res.agent_response?.details?.bug_detected ||
        (res.proposed_fix && res.proposed_fix.length > 0) ||
        fixStatus === 'verified' ||
        testAnalysis.classification === 'fix_insufficient'
      );

      const updatedFile: CodeFile = {
        ...fileToAnalyze,
        proposedFix: resolvedProposedFix,
        hasBug: hasBackendBug,
        hasSecurityRisk: backendVulns.length > 0,
        securityIssues: backendVulns,
        testGeneration: testGen,
        sandboxResults: sandboxRes,
        sandboxResultsOriginal: sandboxOrig,
        sandboxResultsPatched: sandboxPatched,
        testAnalysis,
        securityDiff: secDiff,
        proposedFixEntries: res.proposed_fix || [],
        patchStatus,
        patchError: res.patch_error || null,
        fixStatus,
        repairAttempts,
        exitReason: res.exit_reason,
        reviewApproved: Boolean(res.review_approved ?? reviewObj.approved),
        pipelineStatus: res.pipeline_status || res.status,
        backendErrors: res.errors || [],
        contextStatus: res.context_status,
        contextReason: res.context_reason,
        sandboxStatus: res.sandbox_status,
        sandboxReason: res.sandbox_reason,
      };

      setFiles(prev => prev.map(f => (f.id === updatedFile.id ? updatedFile : f)));
      setSelectedFile(prev => (prev && prev.id === updatedFile.id ? updatedFile : updatedFile));

      setPipelineState(prev => {
        const updatedNodes = { ...prev.nodes };
        updatedNodes.retrieval = {
          ...updatedNodes.retrieval,
          status: 'success',
          outputPayload: { filepath: filePath, mode: 'integrated_pipeline' },
          logs: [`Target resolved: ${filePath}`],
        };
        updatedNodes.detect = {
          ...updatedNodes.detect,
          status: res.agent_response?.details?.error ? 'error' : 'success',
          outputPayload: res.agent_response || {},
          logs: [res.agent_response?.summary || 'Bug detection completed.'],
        };
        updatedNodes.syntax_check = {
          ...updatedNodes.syntax_check,
          status: reviewObj.syntax_validation?.valid === false ? 'error' : 'success',
          outputPayload: reviewObj.syntax_validation || { approved: reviewObj.approved },
          logs: reviewObj.issues?.length ? reviewObj.issues : ['Syntax validation passed.'],
        };
        updatedNodes.line_verifier = {
          ...updatedNodes.line_verifier,
          status: reviewObj.grounding?.valid === false ? 'error' : (reviewObj.approved === false ? 'error' : 'success'),
          outputPayload: reviewObj.grounding || { approved: reviewObj.approved },
          logs: reviewObj.issues?.length ? reviewObj.issues : ['Line grounding verified.'],
        };
        updatedNodes.security_audit = {
          ...updatedNodes.security_audit,
          status: secScorecard.status === 'FAIL' || secDiff.has_new_high_or_critical ? 'error' : 'success',
          outputPayload: { scorecard: secScorecard, security_diff: secDiff },
          logs: [
            res.security_response?.summary || 'SAST security audit completed.',
            `New patch findings: ${(secDiff.new_findings_introduced_by_patch || []).length}`,
          ],
        };
        updatedNodes.test_generator = {
          ...updatedNodes.test_generator,
          status: testNodeStatus,
          durationMs: Math.round(((sandboxOrig.duration || 0) + (sandboxPatched?.duration || 0)) * 1000),
          outputPayload: {
            fix_status: fixStatus,
            patch_status: patchStatus,
            repair_attempts: repairAttempts,
            exit_reason: res.exit_reason,
            original: sandboxOrig,
            patched: sandboxPatched,
            classification: testAnalysis.classification || testAnalysis.verdict,
            test_attempts: res.test_attempts || 0,
          },
          logs: testLogs,
        };
        updatedNodes.doc_verifier = {
          ...updatedNodes.doc_verifier,
          status: 'idle',
          outputPayload: { status: 'not_part_of_analyze_graph' },
          logs: ['Docstring verification is available via /api/v1/docstrings/generate.'],
        };

        return {
          ...prev,
          isExecuting: false,
          activeNodeId: 'test_generator',
          nodes: updatedNodes,
          logs: [
            ...prev.logs,
            `[Pipeline Complete] Status=${res.pipeline_status || res.status}, Sandbox=${sandboxRes.status}, Verdict=${testAnalysis.verdict || 'unknown'}`,
          ],
        };
      });
    } catch (err: any) {
      const errMsg = err?.message || 'Backend analysis request failed.';
      const errorSandbox = {
        status: 'ERROR' as const,
        exit_code: -1,
        passed_count: 0,
        failed_count: 0,
        duration: 0,
        stdout: '',
        stderr: errMsg,
        error_traceback: errMsg,
        executed_in_container: false,
      };
      const errorAnalysis = {
        verdict: 'sandbox_error',
        failure_classification: 'sandbox_error',
        requires_manual_review: true,
        summary: `Backend analysis failed: ${errMsg}. Tests did not run in Docker.`,
      };
      const updatedFile: CodeFile = {
        ...fileToAnalyze,
        sandboxResults: errorSandbox,
        testAnalysis: errorAnalysis,
        pipelineStatus: 'failed',
        backendErrors: [errMsg],
      };

      setFiles(prev => prev.map(f => (f.id === updatedFile.id ? updatedFile : f)));
      setSelectedFile(prev => (prev && prev.id === updatedFile.id ? updatedFile : updatedFile));

      setPipelineState(prev => {
        const updatedNodes = { ...prev.nodes };
        updatedNodes.detect = { ...updatedNodes.detect, status: 'error', logs: [errMsg] };
        updatedNodes.test_generator = {
          ...updatedNodes.test_generator,
          status: 'error',
          durationMs: 0,
          outputPayload: { status: 'ERROR', executed_in_container: false, error: errMsg },
          logs: [errMsg],
        };
        return {
          ...prev,
          isExecuting: false,
          activeNodeId: 'test_generator',
          nodes: updatedNodes,
          logs: [...prev.logs, `[Pipeline Error] ${errMsg}`],
        };
      });
    }
  };

  const handleUploadCustomFile = (newFile: CodeFile) => {
    setFiles([newFile]);
    setSelectedFile(newFile);
    setCurrentView('workspace');
  };

  const handleUploadMultipleFiles = (newFiles: CodeFile[]) => {
    if (newFiles.length === 0) return;
    setFiles(newFiles);
    setSelectedFile(newFiles[0]);
    setCurrentView('workspace');
  };

  const handleLoadDemoFiles = () => {
    setFiles(defaultSampleFiles);
    setSelectedFile(defaultSampleFiles[0]);
    setCurrentView('workspace');
  };

  const handleLaunchGuidedDemo = () => {
    setFiles(defaultSampleFiles);
    setSelectedFile(defaultSampleFiles[0]);
    setCurrentView('workspace');
    handleRunPipeline(defaultSampleFiles[0]);
  };

  if (authState.isLoading) {
    return (
      <div className="flex flex-col h-screen w-screen bg-[#0a0a0f] text-zinc-400 overflow-hidden animate-pulse">
        {/* Skeleton Header */}
        <div className="h-14 border-b border-slate-800/80 px-6 flex items-center justify-between bg-[#0d0d14]">
          <div className="flex items-center gap-3">
            <div className="w-7 h-7 rounded-lg bg-slate-800" />
            <div className="h-4 w-32 rounded bg-slate-800" />
          </div>
          <div className="flex items-center gap-3">
            <div className="h-7 w-24 rounded-lg bg-slate-800" />
            <div className="h-7 w-24 rounded-lg bg-slate-800" />
            <div className="h-7 w-28 rounded-lg bg-slate-800" />
          </div>
        </div>
        {/* Skeleton Main Workspace */}
        <div className="flex-1 p-8 max-w-6xl w-full mx-auto space-y-6">
          <div className="space-y-2">
            <div className="h-8 w-72 rounded-lg bg-slate-800" />
            <div className="h-4 w-96 rounded bg-slate-800/70" />
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            <div className="h-64 rounded-2xl bg-slate-900/70 border border-slate-800/80 p-6 space-y-4">
              <div className="h-5 w-40 rounded bg-slate-800" />
              <div className="h-4 w-full rounded bg-slate-800/70" />
              <div className="h-11 w-full rounded-xl bg-slate-800" />
            </div>
            <div className="h-64 rounded-2xl bg-slate-900/70 border border-slate-800/80 p-6 space-y-4">
              <div className="h-5 w-40 rounded bg-slate-800" />
              <div className="h-4 w-full rounded bg-slate-800/70" />
              <div className="h-11 w-full rounded-xl bg-slate-800" />
            </div>
          </div>
        </div>
      </div>
    );
  }

  if (!authState.isAuthenticated) {
    return <AuthPage onAuthSuccess={handleAuthSuccess} />;
  }

  return (
    <div className="flex flex-col h-screen w-screen bg-[#0d0d12] text-[#cccccc] overflow-hidden select-none">
      {/* Top Header */}
      <Header
        activeModel={activeModel}
        setActiveModel={setActiveModel}
        isBackendConnected={isBackendConnected}
        isExecuting={pipelineState.isExecuting}
        onRunPipeline={() => handleRunPipeline()}
        selectedFileName={selectedFile?.name}
        activeView={currentView}
        onSelectView={setCurrentView}
        onOpenGuide={() => setIsGuideOpen(true)}
        isChatOpen={isChatOpen}
        onToggleChat={() => setIsChatOpen(!isChatOpen)}
        currentUser={authState.user}
        onLogout={handleLogout}
      />

      {/* Main Workbench Body Area */}
      <div className="flex-1 flex overflow-hidden">
        <main className={`flex-1 flex relative ${currentView === 'eval' ? 'overflow-y-auto' : 'overflow-hidden'}`}>
          {currentView === 'eval' ? (
            <EvalDashboard />
          ) : (
            <UnifiedWorkspace
              files={files}
              selectedFile={selectedFile}
              onSelectFile={setSelectedFile}
              onUploadCustomFile={handleUploadCustomFile}
              onUploadMultipleFiles={handleUploadMultipleFiles}
              pipelineState={pipelineState}
              onRunPipeline={handleRunPipeline}
              onOpenGuide={() => setIsGuideOpen(true)}
              isChatOpen={isChatOpen}
              onToggleChat={() => setIsChatOpen(!isChatOpen)}
              activeModel={activeModel}
              onModelChange={setActiveModel}
              currentUser={authState.user}
            />
          )}
        </main>
      </div>

      {/* Interactive Onboarding & Scope Guide Modal */}
      <QuickTourModal
        isOpen={isGuideOpen}
        onClose={() => setIsGuideOpen(false)}
        onStartDemo={handleLaunchGuidedDemo}
      />

      {/* Bottom Status Bar */}
      {selectedFile && (
        <StatusBar
          selectedFile={selectedFile}
          isExecuting={pipelineState.isExecuting}
          activeNodeName={pipelineState.nodes[pipelineState.activeNodeId || 'detect']?.name}
          isBackendConnected={isBackendConnected}
          isChatOpen={isChatOpen}
          onToggleChat={() => setIsChatOpen(!isChatOpen)}
        />
      )}
    </div>
  );
};

export default App;

