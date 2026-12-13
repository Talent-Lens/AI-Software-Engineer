"""Regression tests for GitHub App PR creation, state redirects, and repo analysis."""
from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.server import app
from src.api.services import github_app
from src.api.services.auth_service import create_access_token
from src.db import crud
from src.db.models import Base
from src.db.session import engine, SessionLocal

Base.metadata.create_all(bind=engine)
client = TestClient(app)


def test_is_safe_redirect_origin_accepts_localhost_and_rejects_untrusted():
    assert github_app.is_safe_redirect_origin("http://localhost:5173/") == "http://localhost:5173"
    assert github_app.is_safe_redirect_origin("http://127.0.0.1:5173") == "http://127.0.0.1:5173"
    assert github_app.is_safe_redirect_origin("https://my-app.onrender.com") == "https://my-app.onrender.com"
    assert github_app.is_safe_redirect_origin("https://evil.example.com") is None
    assert github_app.is_safe_redirect_origin("javascript:alert(1)") is None


def test_github_connect_and_callback_preserves_safe_redirect_origin(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_SLUG", "codeguardian-tomar")
    monkeypatch.setenv("FRONTEND_BASE_URL", "https://ai-software-engineer-backend-tjbe.onrender.com")

    db = SessionLocal()
    try:
        user = crud.get_user_by_email(db, "pr-redirect@test.local")
        if not user:
            user = crud.create_user(db, "pr-redirect@test.local", "prredirectuser", "StrongPass!123")
        token = create_access_token({"sub": user.id})
    finally:
        db.close()

    resp = client.get(
        "/api/v1/github/app/connect?redirect_origin=http://localhost:5173",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    install_url = resp.json()["install_url"]
    assert "state=" in install_url
    state = install_url.split("state=")[1].split("&")[0]

    uid, origin = github_app.verify_github_state_payload(state)
    assert uid == user.id
    assert origin == "http://localhost:5173"

    cb = client.get(f"/api/v1/github/callback?state={state}", follow_redirects=False)
    assert cb.status_code in (302, 307)
    assert cb.headers["location"] == "http://localhost:5173/?github_connected=true"


def test_create_pr_resolves_repo_named_subfolder_and_rejects_noop_patch():
    async def _run():
        class FakeResponse:
            def __init__(self, status_code: int, data: dict):
                self.status_code = status_code
                self._data = data
                self.text = str(data)

            def json(self):
                return self._data

        original_src = "print('hello')\n"
        encoded_orig = base64.b64encode(original_src.encode("utf-8")).decode("utf-8")

        # 1. No-op patch must fail with 400 BEFORE creating any branch
        class NoopAsyncClient:
            def __init__(self, *args, **kwargs):
                self.post_calls = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                if "/git/ref/heads/main" in url:
                    return FakeResponse(200, {"object": {"sha": "abc123"}})
                if "/contents/myrepo/app.py" in url:
                    return FakeResponse(200, {"sha": "file_sha_1", "encoding": "base64", "content": encoded_orig})
                return FakeResponse(404, {})

            async def post(self, url, **kwargs):
                self.post_calls.append(url)
                return FakeResponse(201, {})

            async def put(self, url, **kwargs):
                raise AssertionError("PUT should not be called on no-op patch")

        noop_client = NoopAsyncClient()
        with (
            patch.object(github_app, "get_installation_access_token", AsyncMock(return_value="inst-tok")),
            patch("src.api.services.github_app.httpx.AsyncClient", return_value=noop_client),
        ):
            with pytest.raises(HTTPException) as exc:
                await github_app.create_pull_request_for_installation(
                    installation_id=42,
                    repo_owner="alice",
                    repo_name="myrepo",
                    file_path="myrepo/app.py",
                    patch_content=original_src,
                    base_branch="main",
                )
            assert exc.value.status_code == 400
            assert "No code changes detected" in exc.value.detail
            assert noop_client.post_calls == []

        # 2. Repo named `myrepo` containing `myrepo/app.py` keeps exact path instead of stripping `myrepo/`
        patched_src = "print('fixed')\n"
        captured_put_urls = []

        class HappyAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                if "/git/ref/heads/main" in url:
                    return FakeResponse(200, {"object": {"sha": "abc123"}})
                if "/contents/myrepo/app.py" in url:
                    return FakeResponse(200, {"sha": "file_sha_1", "encoding": "base64", "content": encoded_orig})
                return FakeResponse(404, {})

            async def post(self, url, **kwargs):
                if "/git/refs" in url:
                    return FakeResponse(201, {"ref": "refs/heads/fix"})
                if "/pulls" in url:
                    return FakeResponse(201, {"html_url": "https://github.com/alice/myrepo/pull/9", "number": 9})
                return FakeResponse(404, {})

            async def put(self, url, **kwargs):
                captured_put_urls.append(url)
                return FakeResponse(200, {"commit": {"sha": "def456"}})

        with (
            patch.object(github_app, "get_installation_access_token", AsyncMock(return_value="inst-tok")),
            patch("src.api.services.github_app.httpx.AsyncClient", return_value=HappyAsyncClient()),
        ):
            res = await github_app.create_pull_request_for_installation(
                installation_id=42,
                repo_owner="alice",
                repo_name="myrepo",
                file_path="myrepo/app.py",
                patch_content=patched_src,
                base_branch="main",
            )
            assert res["pr_number"] == 9
            assert captured_put_urls[0].endswith("/contents/myrepo/app.py")

    asyncio.run(_run())


def test_analyze_repo_uses_installation_token_and_forwards_branch():
    db = SessionLocal()
    try:
        user = crud.get_user_by_email(db, "pr-analyze@test.local")
        if not user:
            user = crud.create_user(db, "pr-analyze@test.local", "pranalyzeuser", "StrongPass!123")
        crud.upsert_github_installation(
            db=db,
            user_id=user.id,
            installation_id=777,
            account_login="alice",
        )
        token = create_access_token({"sub": user.id})
    finally:
        db.close()

    mock_fetch = AsyncMock(return_value={"status": "queued", "job_id": "job_123"})
    with (
        patch.object(github_app, "is_github_app_configured", return_value=True),
        patch.object(
            github_app,
            "get_installation_repositories",
            AsyncMock(return_value=[{"id": "1", "fullName": "alice/private-repo"}]),
        ),
        patch.object(github_app, "get_installation_access_token", AsyncMock(return_value="ghs_inst_secret")),
        patch("src.api.services.github_service.fetch_and_analyze_repository", mock_fetch),
    ):
        resp = client.post(
            "/api/v1/github/analyze-repo",
            json={
                "repo_url": "https://github.com/alice/private-repo",
                "branch": "feature/security",
                "async_mode": True,
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["job_id"] == "job_123"
        kwargs = mock_fetch.call_args.kwargs
        assert kwargs["token"] == "ghs_inst_secret"
        assert kwargs["branch"] == "feature/security"
