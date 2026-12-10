import React, { useState, useEffect, useRef } from 'react';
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
import { ActiveTab, BackendAnalysisResult, CodeFile, PipelineExecutionState, PipelineSpec, UIMode, AuthState, UserPublic } from './types';
import { fetchHealthStatus, fetchCurrentUser, logoutUser, fetchPipelineSpec, startAnalyzeJob, fetchJobStatus } from './services/api';
import { formatEventMessage, reducePipelineEvents } from './utils/pipelineProgress';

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
  const [activeModel, setActiveModel] = useState<string>('auto');
  const pollAbortRef = useRef<AbortController | null>(null);
  const [isBackendConnected, setIsBackendConnected] = useState<boolean>(false);
  const [showUploadModal, setShowUploadModal] = useState<boolean>(false);
  const [isGuideOpen, setIsGuideOpen] = useState<boolean>(false);
  const [isChatOpen, setIsChatOpen] = useState<boolean>(true);

  // Pipeline Execution State (driven strictly by /api/v1/pipeline/spec and backend job events)
  const [pipelineState, setPipelineState] = useState<PipelineExecutionState>({
    isExecuting: false,
    activeNodeId: null,
    logs: [],
    nodes: {},
    spec: null,
    specError: null,
    events: [],
    fileProgressMap: {},
    activeFile: undefined,
    jobId: null,
    jobStatus: 'idle',
    errorMessage: null,
  });

  const applyBackendResultToFile = (fileToAnalyze: CodeFile, res: BackendAnalysisResult): CodeFile => {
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
    const patchStatus = res.patch_status || 'no_fix_proposed';
    const fixStatus = res.fix_status || testAnalysis.fix_status || patchStatus;
    const repairAttempts = res.repair_attempts ?? 0;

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

    return {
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
      analysisMode: res.mode || res.agent_response?.mode,
      staticOnlyReason: res.degraded_reason || res.agent_response?.degraded_reason || undefined,
    };
  };

  const pollJobUntilDone = async (
    jobId: string,
    filePath: string,
    specSnapshot: PipelineSpec | null,
    fileToAnalyze?: CodeFile
  ) => {
    pollAbortRef.current?.abort();
    const controller = new AbortController();
    pollAbortRef.current = controller;
    const { signal } = controller;

    const MAX_POLL_MS = 210_000;
    const startedAt = Date.now();

    while (!signal.aborted && Date.now() - startedAt < MAX_POLL_MS) {
      const job = await fetchJobStatus(jobId, signal);
      if (signal.aborted) return;
      const jobEvents = Array.isArray(job.events) ? job.events : [];
      const fpMap = reducePipelineEvents(specSnapshot, jobEvents, [filePath]);
      const fp = fpMap[filePath];

      setPipelineState(prev => ({
        ...prev,
        isExecuting: job.status === 'running' || job.status === 'queued',
        activeNodeId: fp?.activeNodeId || null,
        events: jobEvents,
        fileProgressMap: fpMap,
        activeFile: filePath,
        jobId,
        jobStatus: job.status,
        errorMessage: job.status === 'failed' ? (job.error || 'Analysis job failed.') : null,
        logs: jobEvents.map((e: any) => `[${e.node || 'pipeline'}] ${formatEventMessage(e)}`),
      }));

      if (job.status === 'completed') {
        sessionStorage.removeItem('cg_active_job_id');
        sessionStorage.removeItem('cg_active_job_file');
        const report = job.final_report;
        if (report && fileToAnalyze) {
          const updatedFile = applyBackendResultToFile(fileToAnalyze, report);
          setFiles(prev => prev.map(f => (f.id === updatedFile.id ? updatedFile : f)));
          setSelectedFile(updatedFile);
        }
        return;
      }

      if (job.status === 'failed' || job.status === 'cancelled') {
        sessionStorage.removeItem('cg_active_job_id');
        sessionStorage.removeItem('cg_active_job_file');
        throw new Error(job.error || `Analysis job ${job.status}.`);
      }

      await new Promise<void>(resolve => {
        const t = setTimeout(resolve, 600);
        signal.addEventListener('abort', () => {
          clearTimeout(t);
          resolve();
        }, { once: true });
      });
    }

    if (signal.aborted) return;
    throw new Error('Analysis job polling timed out waiting for backend completion.');
  };

  useEffect(() => {
    fetchHealthStatus().then((res) => {
      setIsBackendConnected(res.ok);
    });

    fetchPipelineSpec()
      .then((spec) => {
        setPipelineState(prev => ({ ...prev, spec, specError: null }));
        const savedJobId = sessionStorage.getItem('cg_active_job_id');
        const savedFile = sessionStorage.getItem('cg_active_job_file') || 'app.py';
        if (savedJobId) {
          setPipelineState(prev => ({
            ...prev,
            isExecuting: true,
            jobId: savedJobId,
            jobStatus: 'running',
            activeFile: savedFile,
          }));
          pollJobUntilDone(savedJobId, savedFile, spec).catch((err: any) => {
            setPipelineState(prev => ({
              ...prev,
              isExecuting: false,
              jobStatus: 'failed',
              errorMessage: err?.message || 'Failed to restore job progress.',
            }));
          });
        }
      })
      .catch((err: any) => {
        setPipelineState(prev => ({
          ...prev,
          specError: err?.message || 'Backend unreachable: could not load pipeline specification.',
        }));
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
    return () => {
      pollAbortRef.current?.abort();
    };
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
        errorMessage: 'No file selected for analysis.',
      }));
      return;
    }

    const filePath = fileToAnalyze.path || fileToAnalyze.name;
    let specSnapshot = pipelineState.spec || null;
    if (!specSnapshot) {
      try {
        specSnapshot = await fetchPipelineSpec();
      } catch (err: any) {
        setPipelineState(prev => ({
          ...prev,
          isExecuting: false,
          jobStatus: 'failed',
          specError: err?.message || 'Backend unreachable: could not load pipeline specification.',
          errorMessage: err?.message || 'Backend unreachable: could not load pipeline specification.',
        }));
        return;
      }
    }

    setPipelineState(prev => ({
      ...prev,
      isExecuting: true,
      spec: specSnapshot,
      specError: null,
      activeNodeId: null,
      activeFile: filePath,
      jobId: null,
      jobStatus: 'running',
      errorMessage: null,
      events: [],
      fileProgressMap: reducePipelineEvents(specSnapshot, [], [filePath]),
      logs: [],
    }));

    try {
      const started = await startAnalyzeJob(
        filePath,
        undefined,
        fileToAnalyze.originalCode,
        fileToAnalyze.language,
        fileToAnalyze.repoId,
        activeModel === 'auto' ? undefined : activeModel
      );
      sessionStorage.setItem('cg_active_job_id', started.job_id);
      sessionStorage.setItem('cg_active_job_file', filePath);
      await pollJobUntilDone(started.job_id, filePath, specSnapshot, fileToAnalyze);
    } catch (err: any) {
      sessionStorage.removeItem('cg_active_job_id');
      sessionStorage.removeItem('cg_active_job_file');
      const status = err?.status;
      const errMsg =
        status === 401
          ? 'Authentication required (401). Please sign in to run analysis.'
          : err?.message || 'Backend unreachable or analysis request failed.';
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
        summary: `Backend analysis failed: ${errMsg}`,
      };
      const updatedFile: CodeFile = {
        ...fileToAnalyze,
        proposedFix: fileToAnalyze.originalCode,
        patchStatus: 'failed',
        fixStatus: 'unverified',
        sandboxStatus: 'unavailable',
        sandboxReason: errMsg,
        sandboxResults: errorSandbox,
        sandboxResultsOriginal: errorSandbox,
        sandboxResultsPatched: undefined,
        testAnalysis: errorAnalysis,
        pipelineStatus: 'failed',
        backendErrors: [errMsg],
      };

      setFiles(prev => prev.map(f => (f.id === updatedFile.id ? updatedFile : f)));
      setSelectedFile(updatedFile);

      setPipelineState(prev => ({
        ...prev,
        isExecuting: false,
        jobStatus: 'failed',
        errorMessage: errMsg,
      }));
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

