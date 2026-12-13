import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { UnifiedWorkspace } from '../UnifiedWorkspace';
import * as api from '../../services/api';
import { CodeFile, PipelineExecutionState, UserPublic } from '../../types';

let lastDiffEditorProps: any = null;

vi.mock('@monaco-editor/react', () => ({
  DiffEditor: (props: any) => {
    lastDiffEditorProps = props;
    return (
      <div
        data-testid="mock-diff-editor"
        data-readonly={String(Boolean(props.options?.readOnly))}
        data-original-editable={String(Boolean(props.options?.originalEditable))}
      >
        {props.modified}
      </div>
    );
  },
}));

vi.mock('../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/api')>();
  return {
    ...actual,
    fetchGitHubInstallationStatus: vi.fn(),
    fetchGitHubBranches: vi.fn(),
    analyzeGithubRepository: vi.fn(),
    fetchJobStatus: vi.fn(),
    createGitHubPullRequest: vi.fn(),
    fetchGitHubConnectUrl: vi.fn(),
    disconnectGitHubApp: vi.fn(),
    sendCodeChatMessage: vi.fn(),
  };
});

const MOCK_USER: UserPublic = {
  id: 'u-1',
  email: 'dev@example.com',
  username: 'devuser',
  display_name: 'Dev User',
  role: 'user',
};

const BASE_PIPELINE: PipelineExecutionState = {
  isExecuting: false,
  activeNodeId: null,
  logs: [],
  nodes: {},
};

const BASE_FILES: CodeFile[] = [
  {
    id: 'init-1',
    name: 'app.py',
    path: 'app.py',
    language: 'python',
    originalCode: 'print("old")\n',
    proposedFix: 'print("new")\n',
    hasBug: false,
    hasSecurityRisk: true,
    docstringStatus: 'verified',
    lineCitations: [],
    securityIssues: [],
  },
];

describe('UnifiedWorkspace PR & Read-only Behavior', () => {
  beforeEach(() => {
    lastDiffEditorProps = null;
    vi.clearAllMocks();
    Element.prototype.scrollIntoView = vi.fn();
    vi.mocked(api.fetchGitHubBranches).mockResolvedValue(['main', 'develop']);
  });

  afterEach(() => {
    cleanup();
  });

  it('keeps Create PR enabled and DiffEditor editable after connected GitHub repo analysis', async () => {
    vi.mocked(api.fetchGitHubInstallationStatus).mockResolvedValue({
      connected: true,
      installation: {
        installation_id: 99,
        account_login: 'tomar',
        account_avatar_url: '',
      },
      repos: [
        {
          id: 'repo-1',
          name: 'secure-app',
          fullName: 'tomar/secure-app',
          isPrivate: true,
          language: 'Python',
          defaultBranch: 'main',
          updatedAt: '2026-12-10T00:00:00Z',
        },
      ],
      app_configured: true,
    });

    vi.mocked(api.analyzeGithubRepository).mockResolvedValue({
      status: 'success',
      repo_id: 'tomar/secure-app',
      files: [
        {
          id: 'f-1',
          name: 'auth.py',
          path: 'secure-app/src/auth.py',
          language: 'python',
          original_code: 'password = "123"\n',
          patched_code: 'password = os.getenv("PASS")\n',
          patch_status: 'applied',
          fix_status: 'verified',
          has_security_risk: true,
          has_bug: false,
          security_issues: [],
        },
      ],
    });

    vi.mocked(api.createGitHubPullRequest).mockResolvedValue({
      status: 'success',
      pr_url: 'https://github.com/tomar/secure-app/pull/12',
      pr_number: 12,
      branch: 'codeguardian/fix-auth-1',
      base_branch: 'main',
      repo: 'tomar/secure-app',
    });

    function Wrapper() {
      const [files, setFiles] = React.useState<CodeFile[]>(BASE_FILES);
      const [selected, setSelected] = React.useState<CodeFile | undefined>(BASE_FILES[0]);
      return (
        <UnifiedWorkspace
          files={files}
          selectedFile={selected}
          onSelectFile={setSelected}
          onUploadCustomFile={(f) => {
            setFiles([f]);
            setSelected(f);
          }}
          onUploadMultipleFiles={(fs) => {
            setFiles(fs);
            setSelected(fs[0]);
          }}
          pipelineState={BASE_PIPELINE}
          onRunPipeline={vi.fn()}
          currentUser={MOCK_USER}
        />
      );
    }

    render(<Wrapper />);

    await waitFor(() => {
      expect(screen.getByText('Analyze Repository')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText('Analyze Repository'));

    await waitFor(() => {
      expect(screen.getByTestId('mock-diff-editor')).toBeInTheDocument();
    });

    // Must NOT fall back to "PR Disabled (Read-only)"
    expect(screen.queryByText('PR Disabled (Read-only)')).not.toBeInTheDocument();
    expect(screen.getByText('Create PR')).toBeInTheDocument();

    // Right-hand proposed fix pane must be editable while original remains locked
    expect(lastDiffEditorProps?.options?.readOnly).toBe(false);
    expect(lastDiffEditorProps?.options?.originalEditable).toBe(false);

    // Open Case 1 PR Modal and submit
    fireEvent.click(screen.getByText('Create PR'));
    expect(screen.getByText('Create GitHub Pull Request')).toBeInTheDocument();

    fireEvent.click(screen.getByText('Confirm & Open Pull Request'));

    await waitFor(() => {
      expect(api.createGitHubPullRequest).toHaveBeenCalledWith(
        expect.objectContaining({
          repo_full_name: 'tomar/secure-app',
          file_path: 'secure-app/src/auth.py',
          patch_content: 'password = os.getenv("PASS")\n',
          base_branch: 'main',
        })
      );
    });
    expect(await screen.findByText('Pull Request Created Successfully!')).toBeInTheDocument();
  });

  it('offers actionable Connect to Create PR modal instead of dead PR Disabled pill on unconnected public URL scans', async () => {
    vi.mocked(api.fetchGitHubInstallationStatus).mockResolvedValue({
      connected: false,
      repos: [],
      app_configured: true,
    });

    vi.mocked(api.analyzeGithubRepository).mockResolvedValue({
      status: 'success',
      repo_id: 'other/public-repo',
      files: [
        {
          id: 'f-2',
          name: 'main.py',
          path: 'public-repo/main.py',
          language: 'python',
          original_code: 'eval(x)\n',
          patched_code: 'ast.literal_eval(x)\n',
          patch_status: 'applied',
          fix_status: 'verified',
          has_security_risk: true,
          has_bug: false,
          security_issues: [],
        },
      ],
    });

    function Wrapper() {
      const [files, setFiles] = React.useState<CodeFile[]>(BASE_FILES);
      const [selected, setSelected] = React.useState<CodeFile | undefined>(BASE_FILES[0]);
      return (
        <UnifiedWorkspace
          files={files}
          selectedFile={selected}
          onSelectFile={setSelected}
          onUploadCustomFile={(f) => {
            setFiles([f]);
            setSelected(f);
          }}
          onUploadMultipleFiles={(fs) => {
            setFiles(fs);
            setSelected(fs[0]);
          }}
          pipelineState={BASE_PIPELINE}
          onRunPipeline={vi.fn()}
          currentUser={MOCK_USER}
        />
      );
    }

    render(<Wrapper />);

    fireEvent.click(screen.getByText('Paste a public repo URL (read-only)'));
    fireEvent.change(screen.getByPlaceholderText('https://github.com/owner/repository'), {
      target: { value: 'https://github.com/other/public-repo' },
    });
    fireEvent.click(screen.getByText('Scan'));

    await waitFor(() => {
      expect(screen.getByTestId('mock-diff-editor')).toBeInTheDocument();
    });

    expect(screen.queryByText('PR Disabled (Read-only)')).not.toBeInTheDocument();
    const connectBtn = screen.getByText('Connect to Create PR');
    fireEvent.click(connectBtn);

    expect(screen.getByText('Installation Required for Pull Requests')).toBeInTheDocument();
    expect(screen.getByText('Connect GitHub App')).toBeInTheDocument();
  });
});
