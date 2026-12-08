import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { startAnalyzeJob, fetchJobStatus } from '../api';

describe('API authFetch & 401 single-flight refresh', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    localStorage.clear();
    localStorage.setItem('access_token', 'expired-token');
    localStorage.setItem('refresh_token', 'valid-refresh');
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it('refreshes access token once and retries concurrent 401 requests', async () => {
    let refreshCalls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const authHeader = (init?.headers as Record<string, string> | undefined)?.Authorization;

      if (url.includes('/api/v1/auth/refresh')) {
        refreshCalls += 1;
        return new Response(
          JSON.stringify({ access_token: 'fresh-token', refresh_token: 'fresh-refresh' }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      }

      if (authHeader !== 'Bearer fresh-token') {
        return new Response(JSON.stringify({ detail: 'Expired' }), { status: 401 });
      }

      if (url.includes('/api/v1/analyze/jobs')) {
        return new Response(
          JSON.stringify({ job_id: 'job-1', run_id: 'run-1', status: 'running', filepath: 'app.py' }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      }

      return new Response(
        JSON.stringify({ job_id: 'job-1', status: 'running', events: [] }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      );
    });
    globalThis.fetch = fetchMock as any;

    const [started, job] = await Promise.all([
      startAnalyzeJob('app.py', undefined, 'def f(): pass', 'python', 'repo-42', 'openai/gpt-oss-120b'),
      fetchJobStatus('job-1'),
    ]);

    expect(refreshCalls).toBe(1);
    expect(started.job_id).toBe('job-1');
    expect(job.status).toBe('running');
    expect(localStorage.getItem('access_token')).toBe('fresh-token');

    const startCall = fetchMock.mock.calls.find(
      (c) => String(c[0]).includes('/api/v1/analyze/jobs') && JSON.parse(String(c[1]?.body || '{}')).repo_id === 'repo-42'
    );
    expect(startCall).toBeTruthy();
    const sentBody = JSON.parse(String(startCall![1]?.body));
    expect(sentBody.repo_id).toBe('repo-42');
    expect(sentBody.model).toBe('openai/gpt-oss-120b');
  });
});
