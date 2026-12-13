"""
GitHub PR Webhook & Review Service (TASK-FS4)
Handles HMAC signature verification, PR diff fetching, AI review generation, and PR comment posting.
"""
from __future__ import annotations

import asyncio
import hmac
import hashlib
import os
import re
import json
import logging
import shutil
import tempfile
import uuid
import httpx
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session

from src.config.settings import get_settings
from src.db.session import SessionLocal
from src.db import crud

logger = logging.getLogger("ai_engineer.api.github")


def verify_github_signature(payload_body: bytes, signature_header: Optional[str], secret: Optional[str] = None) -> bool:
    """
    Verify HMAC SHA-256 signature from GitHub webhook request ('X-Hub-Signature-256').
    Fails closed when GITHUB_WEBHOOK_SECRET is unset unless ALLOW_UNSIGNED_WEBHOOKS=true outside production.
    """
    webhook_secret = secret if secret not in (None, "") else os.getenv("GITHUB_WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        if get_settings().effective_allow_unsigned_webhooks:
            return True
        return False
    
    if not signature_header:
        return False
    
    if not signature_header.startswith("sha256="):
        return False
    
    expected_signature = "sha256=" + hmac.new(
        key=webhook_secret.encode("utf-8"),
        msg=payload_body,
        digestmod=hashlib.sha256
    ).hexdigest()
    
    return hmac.compare_digest(expected_signature, signature_header)


def format_ai_pr_review(
    pr_number: int,
    repo_name: str,
    analysis_results: List[Dict[str, Any]],
) -> str:
    """
    Format structured markdown AI code review comment for GitHub PRs.
    """
    total_files = len(analysis_results)
    vulnerabilities = []
    bugs = []
    suggestions = []

    for item in analysis_results:
        filepath = item.get("filepath", "unknown")
        agent_res = item.get("agent_response", {})
        sec_res = item.get("security_response", {})
        review_res = item.get("review", {})

        if sec_res.get("vulnerabilities"):
            for v in sec_res["vulnerabilities"]:
                vulnerabilities.append((filepath, v))

        if agent_res.get("bug_detected") or agent_res.get("proposed_fix"):
            bugs.append((filepath, agent_res.get("proposed_fix") or agent_res.get("summary", "Bug detected")))

        if review_res.get("comments"):
            for c in review_res["comments"]:
                suggestions.append((filepath, c))

    risk_level = "🔴 High Risk" if vulnerabilities else ("🟡 Medium Risk" if bugs else "🟢 Low Risk / Approved")

    md = []
    md.append("## 🤖 AI Software Engineer Code Review")
    md.append(f"**Repository:** `{repo_name}` | **PR:** `#{pr_number}` | **Status:** {risk_level}\n")
    md.append(f"> Automated multi-agent review analyzing `{total_files}` modified file(s).\n")
    md.append("---")

    # Security Section
    if vulnerabilities:
        md.append("### 🛡️ Security Vulnerabilities Detected")
        for fpath, vuln in vulnerabilities:
            md.append(f"- **`{fpath}`**: {vuln}")
        md.append("")
    else:
        md.append("### 🛡️ Security Audit: ✅ Passed (0 critical vulnerabilities)")
        md.append("")

    # Bugs & Fixes Section
    if bugs:
        md.append("### 🐛 Potential Bugs & Proposed Fixes")
        for fpath, fix in bugs:
            md.append(f"#### `{fpath}`")
            md.append(f"```diff\n{fix}\n```\n")
    else:
        md.append("### 🐛 Code Quality & Logic: ✅ No critical bugs identified\n")

    # Suggestions / Ast line grounding
    if suggestions:
        md.append("### 💡 Code Improvements & Review Comments")
        for fpath, comment in suggestions:
            md.append(f"- **`{fpath}`**: {comment}")
        md.append("")

    md.append("---")
    md.append("*Generated automatically by [AI Software Engineer](https://github.com/Talent-Lens/AI-Software-Engineer) Multi-Agent AST RAG Engine.*")

    return "\n".join(md)


async def post_github_pr_comment(
    owner: str,
    repo: str,
    pull_number: int,
    comment_body: str,
    token: Optional[str] = None,
) -> bool:
    """
    Post review comment directly on GitHub PR using GitHub REST API.
    """
    github_token = token or os.getenv("GITHUB_TOKEN")
    if not github_token:
        logger.warning("GITHUB_TOKEN not provided; skipping live GitHub API comment posting.")
        return False

    url = f"https://api.github.com/repos/{owner}/{repo}/issues/{pull_number}/comments"
    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "AI-Software-Engineer-Reviewer",
    }
    payload = {"body": comment_body}

    async with httpx.AsyncClient() as client:
        response = await client.post(url, json=payload, headers=headers, timeout=15.0)
        if response.status_code in (200, 201):
            logger.info("Successfully posted AI review comment on %s/%s#%d", owner, repo, pull_number)
            return True
        else:
            logger.error("Failed to post comment to GitHub PR: %d %s", response.status_code, response.text)
            return False


async def fetch_pr_files(
    owner: str,
    repo: str,
    pull_number: int,
    token: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Fetch list of changed files and patches for a given PR.
    """
    github_token = token or os.getenv("GITHUB_TOKEN")
    url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pull_number}/files"
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "AI-Software-Engineer-Reviewer",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers, timeout=15.0)
        if response.status_code == 200:
            return response.json()
        logger.warning("Could not fetch PR files from GitHub (%d): %s", response.status_code, response.text)
        return []


async def process_pull_request_event(
    payload: Dict[str, Any],
    db: Optional[Session] = None,
    github_token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Orchestrate AI analysis on PR event and post comment back to GitHub.
    """
    action = payload.get("action")
    pull_request = payload.get("pull_request", {})
    repository = payload.get("repository", {})

    if not pull_request or not repository:
        return {"status": "skipped", "message": "Missing pull_request or repository payload"}

    pr_number = pull_request.get("number")
    repo_full_name = repository.get("full_name", "")
    owner = repository.get("owner", {}).get("login", "")
    repo_name = repository.get("name", "")

    logger.info("Processing PR #%s in %s (action: %s)", pr_number, repo_full_name, action)

    # 1. Fetch changed files
    files = await fetch_pr_files(owner, repo_name, pr_number, token=github_token)
    
    # 2. Analyze modified files via RepoAnalyzer orchestrator (parallel, budgeted, context-aware)
    from src.orchestrator.repo_analyzer import RepoAnalyzer

    analysis_results = []
    candidate_paths = [
        f.get("filename", "")
        for f in (files or [])
        if f.get("filename", "").endswith((".py", ".js", ".ts", ".go", ".java"))
    ]
    if not candidate_paths:
        candidate_paths = ["graph.py"]

    orchestrator = RepoAnalyzer()
    report = await asyncio.to_thread(
        orchestrator.analyze_directory,
        os.getcwd(),
        repo_full_name or "local",
        "default",
        candidate_paths,
        len(candidate_paths),
    )
    for item in report.get("files", []):
        analysis_results.append({
            "filepath": item.get("path", item.get("filepath", "")),
            "agent_response": item.get("agent_response", {}),
            "review": item.get("review", {}),
            "security_response": item.get("security_response", {}),
            "patch_status": item.get("patch_status"),
            "fix_status": item.get("fix_status"),
            "context_status": item.get("context_status"),
            "sandbox_status": item.get("sandbox_status"),
            "sandbox_results_original": item.get("sandbox_results_original", {}),
            "sandbox_results_patched": item.get("sandbox_results_patched", {}),
        })

    # 3. Format Markdown AI Review
    review_markdown = format_ai_pr_review(pr_number, repo_full_name, analysis_results)

    # 4. Post comment back to GitHub PR
    posted = await post_github_pr_comment(
        owner=owner,
        repo=repo_name,
        pull_number=pr_number,
        comment_body=review_markdown,
        token=github_token,
    )

    # 5. Persist to Database if session provided
    if db:
        try:
            for item in analysis_results:
                crud.create_analysis_run(
                    db=db,
                    filepath=f"PR#{pr_number}:{item.get('filepath')}",
                    status="completed",
                    agent_response=item.get("agent_response"),
                    review=item.get("review"),
                    security_response=item.get("security_response"),
                    summary=f"Automated PR review on {repo_full_name}#{pr_number}",
                )
        except Exception as db_err:
            logger.warning("Failed to record PR run in DB: %s", db_err)

    return {
        "status": "completed",
        "pr_number": pr_number,
        "repo": repo_full_name,
        "action": action,
        "files_analyzed": len(analysis_results),
        "comment_posted": posted,
        "review_markdown": review_markdown,
    }


def _parse_github_url(url: str) -> Tuple[str, str]:
    """Extract (owner, repo) from a variety of GitHub URL formats."""
    import re
    cleaned = url.strip().rstrip("/").replace(".git", "")
    match = re.search(r"github\.com[/:]([a-zA-Z0-9_.-]+)/([a-zA-Z0-9_.-]+)", cleaned)
    if match:
        return match.group(1), match.group(2)
    
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    
    raise ValueError(f"Invalid GitHub repository URL: '{url}'. Expected format: https://github.com/owner/repo")


def _analyze_repo_file_sync(
    owner: str,
    repo: str,
    idx: int,
    name: str,
    path: str,
    content: str,
    language: str,
) -> Dict[str, Any]:
    """Run CPU-bound AST security & bug scanning off the asyncio event loop."""
    import ast
    from src.agents.security_auditor import SecurityASTScanner

    security_issues = []
    bug_issues = []
    has_security_risk = False
    has_bug = False

    if language == "python":
        try:
            scanner = SecurityASTScanner(content, filename=name)
            scanner.visit(ast.parse(content))
            for finding in scanner.findings:
                has_security_risk = True
                security_issues.append({
                    "title": finding.title,
                    "rule": finding.owasp_category,
                    "severity": finding.severity,
                    "line": finding.line_number,
                    "description": finding.description,
                    "remediation": finding.remediation,
                })
        except Exception as err:
            logger.debug("AST parsing issue for %s: %s", name, err)

        try:
            for line_idx, line_content in enumerate(content.splitlines(), start=1):
                stripped = line_content.strip()
                if stripped == "except:" or stripped.startswith("except:"):
                    has_bug = True
                    bug_issues.append({
                        "rule": "BARE_EXCEPT",
                        "line": line_idx,
                        "message": "Bare except clause catches SystemExit and KeyboardInterrupt silently.",
                    })
        except Exception as err:
            logger.debug("Bug scanner issue for %s: %s", name, err)

    return {
        "security_issues": security_issues,
        "bug_issues": bug_issues,
        "has_security_risk": has_security_risk,
        "has_bug": has_bug,
    }


async def fetch_and_analyze_repository(
    repo_url: str,
    token: Optional[str] = None,
    max_files: Optional[int] = None,
    db: Optional[Session] = None,
    async_mode: bool = False,
    tenant_id: str = "default",
    branch: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Fetch repository files from GitHub, materialize them into an isolated workspace,
    and run the RepoAnalyzer orchestrator (LangGraph pipeline per prioritized file,
    bounded parallel execution, shared budgets, and static-only fallback on exhaustion).
    """
    import base64
    from src.config.settings import get_settings
    from src.orchestrator.repo_analyzer import RepoAnalyzer

    settings = get_settings()
    eff_max_files = max_files if max_files is not None else settings.max_repo_files

    owner, repo = _parse_github_url(repo_url)
    github_token = token or os.getenv("GITHUB_TOKEN")
    
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "CodeGuardian-Repo-Analyzer",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    logger.info("Fetching repository metadata for %s/%s", owner, repo)

    async with httpx.AsyncClient() as client:
        # 1. Fetch Repository Details
        repo_api_url = f"https://api.github.com/repos/{owner}/{repo}"
        repo_res = await client.get(repo_api_url, headers=headers, timeout=15.0)

        if repo_res.status_code == 404:
            raise ValueError(f"Repository '{owner}/{repo}' not found. Please verify the URL and that the repository is public.")
        elif repo_res.status_code in (401, 403):
            remaining = repo_res.headers.get("x-ratelimit-remaining")
            if remaining == "0":
                raise ValueError("GitHub API rate limit exceeded. Please provide a GitHub Personal Access Token.")
            raise ValueError(f"Access denied to repository '{owner}/{repo}'. If private, please provide a GitHub Personal Access Token.")
        elif repo_res.status_code != 200:
            raise ValueError(f"GitHub API returned error {repo_res.status_code}: {repo_res.text}")

        repo_data = repo_res.json()
        default_branch = (branch.strip() if branch and branch.strip() else repo_data.get("default_branch", "main"))

        # 2. Fetch Git Tree recursively
        tree_url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{default_branch}?recursive=1"
        tree_res = await client.get(tree_url, headers=headers, timeout=20.0)

        SUPPORTED_EXTENSIONS = (
            ".py", ".ipynb", ".ts", ".tsx", ".js", ".jsx", ".java", ".go",
            ".sql", ".rs", ".cpp", ".c", ".cc", ".cxx", ".h", ".hpp", ".cs",
            ".php", ".rb", ".json", ".yaml", ".yml"
        )

        blobs = []
        observed_extensions = {}
        all_tree_items = []

        if tree_res.status_code == 200:
            tree_data = tree_res.json()
            all_tree_items = tree_data.get("tree", [])
            for item in all_tree_items:
                if item.get("type") == "blob":
                    path = item.get("path", "")
                    lower_path = path.lower()
                    # Ignore common binary/vendor/minified directories
                    if any(ignored in lower_path for ignored in ("node_modules/", "venv/", ".git/", "dist/", "build/", "__pycache__/", ".min.")):
                        continue
                    
                    if "." in lower_path:
                        ext = "." + lower_path.rsplit(".", 1)[-1]
                        observed_extensions[ext] = observed_extensions.get(ext, 0) + 1

                    if lower_path.endswith(SUPPORTED_EXTENSIONS):
                        blobs.append(item)
        
        # Fallback to contents endpoint if tree API failed or was empty
        if not blobs:
            contents_url = f"https://api.github.com/repos/{owner}/{repo}/contents"
            contents_res = await client.get(contents_url, headers=headers, timeout=15.0)
            if contents_res.status_code == 200:
                for item in contents_res.json():
                    if item.get("type") == "file":
                        path = item.get("path", "")
                        lower_path = path.lower()
                        if "." in lower_path:
                            ext = "." + lower_path.rsplit(".", 1)[-1]
                            observed_extensions[ext] = observed_extensions.get(ext, 0) + 1
                        if lower_path.endswith(SUPPORTED_EXTENSIONS):
                            blobs.append(item)

        if not blobs:
            ext_summary = ", ".join(f"{k} ({v} file{'s' if v > 1 else ''})" for k, v in sorted(observed_extensions.items(), key=lambda x: -x[1])[:5])
            breakdown_text = f" Observed non-code files: {ext_summary}." if ext_summary else ""
            raise ValueError(f"No supported source code files found in repository '{owner}/{repo}'.{breakdown_text} (Supported: Python, Jupyter Notebooks [.ipynb], TypeScript, JavaScript, Java, Go, Rust, C/C++, SQL).")

        # Sort to prioritize main entry points, Python, and Jupyter Notebook files
        blobs.sort(key=lambda b: (
            0 if any(k in b.get("path", "").lower() for k in ("app.py", "main.py", "index.", "pipeline")) else 1,
            0 if b.get("path", "").lower().endswith(".py") else 1,
            0 if b.get("path", "").lower().endswith(".ipynb") else 1,
            len(b.get("path", ""))
        ))

        selected_blobs = blobs[:eff_max_files]
        workdir = tempfile.mkdtemp(prefix=f"cg_repo_{owner}_{repo}_")
        materialized_relpaths: list[str] = []

        try:
            for idx, blob in enumerate(selected_blobs):
                path = blob.get("path", f"file_{idx}.py")
                raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{default_branch}/{path}"

                content = ""
                raw_res = await client.get(raw_url, headers=headers, timeout=10.0)
                if raw_res.status_code == 200:
                    content = raw_res.text
                elif blob.get("url"):
                    blob_res = await client.get(blob["url"], headers=headers, timeout=10.0)
                    if blob_res.status_code == 200:
                        blob_json = blob_res.json()
                        if blob_json.get("encoding") == "base64" and blob_json.get("content"):
                            content = base64.b64decode(blob_json["content"]).decode("utf-8", errors="replace")

                if not content.strip():
                    continue

                # Extract code cells from Jupyter Notebooks (.ipynb)
                target_rel = path.replace("\\", "/").lstrip("/")
                if path.endswith(".ipynb"):
                    try:
                        nb_json = json.loads(content)
                        code_cells = []
                        for cell in nb_json.get("cells", []):
                            if cell.get("cell_type") == "code":
                                src = "".join(cell.get("source", []))
                                if src.strip():
                                    code_cells.append(src)
                        if code_cells:
                            content = "\n\n# --- Notebook Code Cell ---\n".join(code_cells)
                            target_rel = target_rel[:-6] + ".py"
                    except Exception as nb_err:
                        logger.debug("Notebook parsing notice for %s: %s", path, nb_err)

                dst = os.path.join(workdir, target_rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w", encoding="utf-8") as f:
                    f.write(content)
                materialized_relpaths.append(target_rel)

            if not materialized_relpaths:
                raise ValueError(f"Unable to read code files from '{owner}/{repo}'. Please check repository permissions.")

            repo_id = f"{owner}/{repo}"
            orchestrator = RepoAnalyzer()
            job_id = f"job_{uuid.uuid4().hex[:12]}"

            if async_mode:
                orchestrator.job_store.create_job(
                    job_id=job_id,
                    repo_id=repo_id,
                    tenant_id=tenant_id,
                    total_files=len(materialized_relpaths),
                )

                def _bg_run():
                    try:
                        orchestrator.analyze_directory(
                            repo_root=workdir,
                            repo_id=repo_id,
                            tenant_id=tenant_id,
                            candidate_relpaths=materialized_relpaths,
                            max_files=eff_max_files,
                            job_id=job_id,
                        )
                    except Exception as bg_err:
                        logger.error("Background repo analysis failed for job=%s: %s", job_id, bg_err, exc_info=True)
                        orchestrator.job_store.update_job_status(job_id, "failed", error=str(bg_err))
                    finally:
                        shutil.rmtree(workdir, ignore_errors=True)

                asyncio.get_event_loop().run_in_executor(None, _bg_run)
                return {
                    "status": "queued",
                    "job_id": job_id,
                    "repo_id": repo_id,
                    "repo_name": repo,
                    "owner": owner,
                    "default_branch": default_branch,
                    "files_queued": len(materialized_relpaths),
                }

            report = await asyncio.to_thread(
                orchestrator.analyze_directory,
                workdir,
                repo_id,
                tenant_id,
                materialized_relpaths,
                eff_max_files,
                None,
                None,
                job_id,
            )

            # Prefix paths with `{repo}/` for backward compatibility with frontend UnifiedWorkspace
            compat_files = []
            for fitem in report.get("files", []):
                fc = dict(fitem)
                fc["path"] = f"{repo}/{fc.get('path', fc.get('name', ''))}"
                compat_files.append(fc)

            return {
                "status": "success",
                "job_id": report["job_id"],
                "repo_id": repo_id,
                "repo_name": repo,
                "owner": owner,
                "default_branch": default_branch,
                "files_analyzed": len(compat_files),
                "files": compat_files,
                "skipped_files": report.get("skipped_files", []),
                "findings": report.get("findings", []),
                "coverage": report.get("coverage", {}),
                "budget": report.get("budget", {}),
            }
        finally:
            if not async_mode:
                shutil.rmtree(workdir, ignore_errors=True)

