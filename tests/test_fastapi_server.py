"""
Comprehensive Unit & Integration Test Suite for FastAPI Backend & WebSockets (TASK-FS1)
"""
import pytest
from fastapi.testclient import TestClient
from src.api.server import app

client = TestClient(app)


def test_root_endpoint():
    response = client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "running"
    assert "version" in data


def test_health_check_endpoint():
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["database"] == "connected"
    assert data["vector_store"] == "ready"


def test_retrieval_search_endpoint():
    payload = {
        "query": "function to parse AST python chunks",
        "top_k": 3,
        "use_hybrid": True,
        "rerank": False
    }
    response = client.post("/api/v1/retrieval/search", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert "query" in data
    assert "results" in data
    assert isinstance(data["results"], list)


def test_security_audit_endpoint():
    from unittest.mock import patch

    with (
        patch("src.agents.security_auditor.GroqSecurityAuditor._call_groq_api", return_value=None),
        patch("src.agents.security_auditor.GroqSecurityAuditor._call_ollama_api", return_value=None),
    ):
        payload = {"filepath": "graph.py"}
        response = client.post("/api/v1/security/audit", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "completed"
    assert "scorecard" in data


def test_feedback_endpoint():
    payload = {
        "query": "how to search ChromaDB",
        "chunk_id": "chunk_123",
        "file_path": "src/retrieval/retriever.py",
        "code_snippet": "def retrieve(): pass",
        "feedback_type": "REJECT",
        "user_comment": "Irrelevant chunk retrieved for query"
    }
    response = client.post("/api/v1/feedback", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["feedback_type"] == "REJECT"
    assert "event_id" in data


def test_eval_run_endpoint():
    payload = {}
    response = client.post("/api/v1/eval/run", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "completed"
    assert "mean_context_recall" in data
    assert "mean_context_precision" in data


def test_analyze_endpoint(monkeypatch):
    from unittest.mock import patch
    from src.config.settings import get_settings

    monkeypatch.setenv("ENABLE_SANDBOX", "false")
    get_settings.cache_clear()
    fake_detect = {
        "agent_name": "bug_detection",
        "summary": "No critical bugs found.",
        "details": {"raw_findings": "", "filepath": "graph.py", "bug_detected": False},
        "confidence": 0.9,
    }
    fake_review = {"agent_name": "review_agent", "approved": True, "review_status": "approved", "issues": [], "llm_available": False}
    fake_sec = {"agent_name": "security_auditor", "summary": "ok", "details": {"scorecard": {"status": "PASS", "score": 100, "vulnerabilities": []}}}

    with (
        patch("graph.analyze_and_explain", return_value=fake_detect),
        patch("graph.review_bug_detection_output", return_value=fake_review),
        patch("graph.audit_file", return_value=fake_sec),
        patch("src.agents.test_generation.generate_test_suite_for_file", return_value={
            "status": "NO_TESTS",
            "per_function": {},
            "function_code": {},
            "generation_errors": {},
            "summary": "0 functions",
        }),
    ):
        payload = {"filepath": "graph.py"}
        response = client.post("/api/v1/analyze", json=payload)
    get_settings.cache_clear()
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "completed"
    assert "agent_response" in data
    assert "review" in data
    assert "security_response" in data
    assert "test_generation" in data
    assert "sandbox_results" in data
    assert "test_analysis" in data
    assert "review_approved" in data


def test_websocket_ping_pong():
    with client.websocket_connect("/ws/graph-stream") as websocket:
        # First message is connection_established
        conn_msg = websocket.receive_json()
        assert conn_msg["event"] == "connection_established"

        # Send ping
        websocket.send_json({"action": "ping"})
        response = websocket.receive_json()
        assert response["event"] == "pong"


def test_websocket_stream_analysis(monkeypatch):
    from unittest.mock import patch
    from src.config.settings import get_settings

    monkeypatch.setenv("ENABLE_SANDBOX", "false")
    get_settings.cache_clear()
    fake_detect = {
        "agent_name": "bug_detection",
        "summary": "Clean.",
        "details": {"raw_findings": "", "filepath": "graph.py", "bug_detected": False},
        "confidence": 0.9,
    }
    fake_review = {"agent_name": "review_agent", "approved": True, "review_status": "approved", "issues": [], "llm_available": False}
    fake_sec = {"agent_name": "security_auditor", "summary": "ok", "details": {"scorecard": {"status": "PASS", "score": 100, "vulnerabilities": []}}}

    with (
        patch("graph.analyze_and_explain", return_value=fake_detect),
        patch("graph.review_bug_detection_output", return_value=fake_review),
        patch("graph.audit_file", return_value=fake_sec),
        patch("src.agents.test_generation.generate_test_suite_for_file", return_value={
            "status": "NO_TESTS",
            "per_function": {},
            "function_code": {},
            "generation_errors": {},
            "summary": "0 functions",
        }),
    ):
        with client.websocket_connect("/ws/graph-stream") as websocket:
            # First message: connection_established
            conn_msg = websocket.receive_json()
            assert conn_msg["event"] == "connection_established"

            # Send start_analysis
            websocket.send_json({"action": "start_analysis", "filepath": "graph.py"})

            events = []
            while True:
                msg = websocket.receive_json()
                events.append(msg["event"])
                if msg["event"] in ("pipeline_complete", "pipeline_error"):
                    break

            assert "pipeline_start" in events
            assert "pipeline_complete" in events
    get_settings.cache_clear()
