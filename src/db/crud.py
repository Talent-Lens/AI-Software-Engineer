"""
Database CRUD & Analytics Service Layer (TASK-FS6)
Provides typed querying, persisting, and aggregation helper functions.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional
from sqlalchemy import func, desc
from sqlalchemy.orm import Session

from src.db.models import (
    Repository,
    AnalysisRun,
    EvalExperiment,
    UserFeedback,
    AuditLog,
    User,
    GitHubInstallation,
    utc_now,
)
import bcrypt


logger = logging.getLogger("ai_engineer.db.crud")


# ==========================================
# REPOSITORY CRUD
# ==========================================

def create_repository(
    db: Session,
    name: str,
    owner: Optional[str] = None,
    url: Optional[str] = None,
    default_branch: str = "main",
    primary_language: Optional[str] = None,
    total_files: int = 0,
    total_chunks: int = 0,
    metadata: Optional[Dict[str, Any]] = None,
    tenant_id: str = "default",
) -> Repository:
    repo = Repository(
        tenant_id=tenant_id,
        name=name,
        owner=owner,
        url=url,
        default_branch=default_branch,
        primary_language=primary_language,
        total_files=total_files,
        total_chunks=total_chunks,
        metadata_json=metadata or {},
    )
    db.add(repo)
    db.commit()
    db.refresh(repo)
    return repo


def get_repository(db: Session, repo_id: str, tenant_id: Optional[str] = None) -> Optional[Repository]:
    q = db.query(Repository).filter(Repository.id == repo_id)
    if tenant_id is not None:
        q = q.filter(Repository.tenant_id == tenant_id)
    return q.first()


def get_repository_by_name(db: Session, name: str, tenant_id: Optional[str] = None) -> Optional[Repository]:
    q = db.query(Repository).filter(Repository.name == name)
    if tenant_id is not None:
        q = q.filter(Repository.tenant_id == tenant_id)
    return q.first()


def list_repositories(
    db: Session,
    skip: int = 0,
    limit: int = 100,
    tenant_id: Optional[str] = None,
) -> List[Repository]:
    q = db.query(Repository)
    if tenant_id is not None:
        q = q.filter(Repository.tenant_id == tenant_id)
    return q.order_by(desc(Repository.created_at)).offset(skip).limit(limit).all()


# ==========================================
# ANALYSIS RUN CRUD
# ==========================================

def create_analysis_run(
    db: Session,
    filepath: str,
    status: str = "completed",
    attempts: int = 1,
    duration_ms: float = 0.0,
    has_vulnerabilities: bool = False,
    has_bugs: bool = False,
    agent_response: Optional[Dict[str, Any]] = None,
    review: Optional[Dict[str, Any]] = None,
    security_response: Optional[Dict[str, Any]] = None,
    patch_diff: Optional[str] = None,
    summary: Optional[str] = None,
    repo_id: Optional[str] = None,
    tenant_id: str = "default",
) -> AnalysisRun:
    run = AnalysisRun(
        tenant_id=tenant_id,
        repo_id=repo_id,
        filepath=filepath,
        status=status,
        attempts=attempts,
        duration_ms=duration_ms,
        has_vulnerabilities=has_vulnerabilities,
        has_bugs=has_bugs,
        agent_response=agent_response or {},
        review=review or {},
        security_response=security_response or {},
        patch_diff=patch_diff,
        summary=summary,
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    # Log audit event
    create_audit_log(
        db,
        action="analysis_completed",
        entity_type="analysis_run",
        entity_id=run.id,
        details={"filepath": filepath, "status": status, "has_vulnerabilities": has_vulnerabilities},
        tenant_id=tenant_id,
    )

    return run


def get_analysis_run(db: Session, run_id: str, tenant_id: Optional[str] = None) -> Optional[AnalysisRun]:
    q = db.query(AnalysisRun).filter(AnalysisRun.id == run_id)
    if tenant_id is not None:
        q = q.filter(AnalysisRun.tenant_id == tenant_id)
    return q.first()


def list_analysis_runs(
    db: Session,
    skip: int = 0,
    limit: int = 50,
    status: Optional[str] = None,
    has_vulnerabilities: Optional[bool] = None,
    tenant_id: Optional[str] = None,
) -> List[AnalysisRun]:
    query = db.query(AnalysisRun)
    if tenant_id is not None:
        query = query.filter(AnalysisRun.tenant_id == tenant_id)
    if status:
        query = query.filter(AnalysisRun.status == status)
    if has_vulnerabilities is not None:
        query = query.filter(AnalysisRun.has_vulnerabilities == has_vulnerabilities)
    return query.order_by(desc(AnalysisRun.created_at)).offset(skip).limit(limit).all()


# ==========================================
# EVALUATION EXPERIMENT CRUD
# ==========================================

def create_eval_experiment(
    db: Session,
    experiment_name: str = "rag_triad_benchmark",
    test_cases_file: Optional[str] = None,
    total_test_cases: int = 0,
    mean_context_recall: float = 0.0,
    mean_context_precision: float = 0.0,
    mean_faithfulness: float = 0.0,
    mean_mrr: float = 0.0,
    hits_at_1_rate: float = 0.0,
    hits_at_3_rate: float = 0.0,
    hits_at_5_rate: float = 0.0,
    hits_at_10_rate: float = 0.0,
    results_summary: Optional[List[Dict[str, Any]]] = None,
    tenant_id: str = "default",
) -> EvalExperiment:
    experiment = EvalExperiment(
        tenant_id=tenant_id,
        experiment_name=experiment_name,
        test_cases_file=test_cases_file,
        total_test_cases=total_test_cases,
        mean_context_recall=mean_context_recall,
        mean_context_precision=mean_context_precision,
        mean_faithfulness=mean_faithfulness,
        mean_mrr=mean_mrr,
        hits_at_1_rate=hits_at_1_rate,
        hits_at_3_rate=hits_at_3_rate,
        hits_at_5_rate=hits_at_5_rate,
        hits_at_10_rate=hits_at_10_rate,
        results_summary=results_summary or [],
    )
    db.add(experiment)
    db.commit()
    db.refresh(experiment)

    create_audit_log(
        db,
        action="eval_experiment_recorded",
        entity_type="eval_experiment",
        entity_id=experiment.id,
        details={
            "experiment_name": experiment_name,
            "total_test_cases": total_test_cases,
            "mean_faithfulness": mean_faithfulness,
        },
        tenant_id=tenant_id,
    )

    return experiment


def get_eval_experiment(db: Session, experiment_id: str, tenant_id: Optional[str] = None) -> Optional[EvalExperiment]:
    q = db.query(EvalExperiment).filter(EvalExperiment.id == experiment_id)
    if tenant_id is not None:
        q = q.filter(EvalExperiment.tenant_id == tenant_id)
    return q.first()


def list_eval_experiments(
    db: Session,
    skip: int = 0,
    limit: int = 50,
    tenant_id: Optional[str] = None,
) -> List[EvalExperiment]:
    q = db.query(EvalExperiment)
    if tenant_id is not None:
        q = q.filter(EvalExperiment.tenant_id == tenant_id)
    return q.order_by(desc(EvalExperiment.created_at)).offset(skip).limit(limit).all()


# ==========================================
# USER FEEDBACK CRUD
# ==========================================

def create_user_feedback(
    db: Session,
    query: str,
    chunk_id: str,
    file_path: str,
    feedback_type: str,
    code_snippet: Optional[str] = None,
    user_comment: Optional[str] = None,
    tenant_id: str = "default",
) -> UserFeedback:
    feedback = UserFeedback(
        tenant_id=tenant_id,
        query=query,
        chunk_id=chunk_id,
        file_path=file_path,
        code_snippet=code_snippet,
        feedback_type=feedback_type.lower(),
        user_comment=user_comment,
    )
    db.add(feedback)
    db.commit()
    db.refresh(feedback)

    create_audit_log(
        db,
        action="feedback_submitted",
        entity_type="user_feedback",
        entity_id=feedback.id,
        details={"chunk_id": chunk_id, "feedback_type": feedback_type},
        tenant_id=tenant_id,
    )

    return feedback


def list_user_feedback(
    db: Session,
    skip: int = 0,
    limit: int = 100,
    feedback_type: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> List[UserFeedback]:
    query = db.query(UserFeedback)
    if tenant_id is not None:
        query = query.filter(UserFeedback.tenant_id == tenant_id)
    if feedback_type:
        query = query.filter(UserFeedback.feedback_type == feedback_type.lower())
    return query.order_by(desc(UserFeedback.created_at)).offset(skip).limit(limit).all()


# ==========================================
# AUDIT LOG CRUD
# ==========================================

def create_audit_log(
    db: Session,
    action: str,
    actor: str = "system",
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    tenant_id: str = "default",
) -> AuditLog:
    log = AuditLog(
        tenant_id=tenant_id,
        action=action,
        actor=actor,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details or {},
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    return log


def list_audit_logs(
    db: Session,
    skip: int = 0,
    limit: int = 100,
    tenant_id: Optional[str] = None,
) -> List[AuditLog]:
    q = db.query(AuditLog)
    if tenant_id is not None:
        q = q.filter(AuditLog.tenant_id == tenant_id)
    return q.order_by(desc(AuditLog.created_at)).offset(skip).limit(limit).all()


# ==========================================
# AGGREGATE DASHBOARD METRICS
# ==========================================

def get_analytics_overview(db: Session, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Compute aggregate platform statistics scoped to `tenant_id` when provided.
    """
    repo_q = db.query(func.count(Repository.id))
    run_q = db.query(func.count(AnalysisRun.id))
    vuln_q = db.query(func.count(AnalysisRun.id)).filter(AnalysisRun.has_vulnerabilities == True)
    fb_q = db.query(func.count(UserFeedback.id))
    acc_q = db.query(func.count(UserFeedback.id)).filter(UserFeedback.feedback_type == "accept")
    eval_q = db.query(EvalExperiment)

    if tenant_id is not None:
        repo_q = repo_q.filter(Repository.tenant_id == tenant_id)
        run_q = run_q.filter(AnalysisRun.tenant_id == tenant_id)
        vuln_q = vuln_q.filter(AnalysisRun.tenant_id == tenant_id)
        fb_q = fb_q.filter(UserFeedback.tenant_id == tenant_id)
        acc_q = acc_q.filter(UserFeedback.tenant_id == tenant_id)
        eval_q = eval_q.filter(EvalExperiment.tenant_id == tenant_id)

    total_repos = repo_q.scalar() or 0
    total_analysis_runs = run_q.scalar() or 0
    total_vulnerabilities_detected = vuln_q.scalar() or 0

    total_feedback = fb_q.scalar() or 0
    total_accepts = acc_q.scalar() or 0
    acceptance_rate = (total_accepts / total_feedback * 100.0) if total_feedback > 0 else 100.0

    # Latest eval metrics
    latest_eval = eval_q.order_by(desc(EvalExperiment.created_at)).first()

    return {
        "total_repositories": total_repos,
        "total_analysis_runs": total_analysis_runs,
        "vulnerabilities_detected": total_vulnerabilities_detected,
        "feedback": {
            "total": total_feedback,
            "accepted": total_accepts,
            "rejected": total_feedback - total_accepts,
            "acceptance_rate_percent": round(acceptance_rate, 2),
        },
        "latest_eval_metrics": latest_eval.to_dict() if latest_eval else None,
    }


# ==========================================
# USER & AUTHENTICATION CRUD
# ==========================================

def hash_secret(secret_text: str) -> str:
    """Generates a secure salt and hashes the plaintext password."""
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(secret_text.encode("utf-8"), salt).decode("utf-8")


def check_secret(plain_text: str, stored_hash: str) -> bool:
    """Compares plaintext secret against stored bcrypt hash."""
    return bcrypt.checkpw(plain_text.encode("utf-8"), stored_hash.encode("utf-8"))


def create_user(
    db: Session,
    email: str,
    username: str,
    password: str,
    display_name: Optional[str] = None
) -> User:
    new_user = User(
        email=email.strip().lower(),
        username=username.strip(),
        display_name=(display_name or username).strip(),
        hashed_password=hash_secret(password),
        role="user",
        is_active=True,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user


def get_user_by_email(db: Session, email: str) -> Optional[User]:
    return db.query(User).filter(User.email == email.strip().lower()).first()


def get_user_by_username(db: Session, username: str) -> Optional[User]:
    clean = username.strip()
    exact = db.query(User).filter(User.username == clean).first()
    if exact:
        return exact
    return db.query(User).filter(func.lower(User.username) == clean.lower()).first()


def get_user_by_id(db: Session, user_id: str) -> Optional[User]:
    return db.query(User).filter(User.id == user_id).first()


def authenticate_user(db: Session, login: str, password: str) -> Optional[User]:
    clean_login = login.strip()
    target_user = (
        get_user_by_email(db, clean_login)
        if "@" in clean_login
        else get_user_by_username(db, clean_login)
    )
    if not target_user or not target_user.is_active:
        return None
    if not check_secret(password, target_user.hashed_password):
        return None
    return target_user


def update_last_login(db: Session, user_id: str) -> None:
    found = get_user_by_id(db, user_id)
    if found:
        found.last_login_at = utc_now()
        db.commit()


# ==========================================
# GITHUB APP INSTALLATION CRUD
# ==========================================

def get_github_installation_by_user_id(db: Session, user_id: str) -> Optional[GitHubInstallation]:
    """Retrieve the GitHub App installation record for an authenticated user."""
    return db.query(GitHubInstallation).filter(GitHubInstallation.user_id == user_id).first()


def upsert_github_installation(
    db: Session,
    user_id: str,
    installation_id: int,
    account_login: str = "",
    account_avatar_url: str = "",
    account_type: str = "User",
    repository_selection: str = "selected",
) -> GitHubInstallation:
    """Create or update a GitHub App installation record for a user."""
    existing = get_github_installation_by_user_id(db, user_id)
    if existing:
        existing.installation_id = installation_id
        existing.account_login = account_login
        existing.account_avatar_url = account_avatar_url
        existing.account_type = account_type
        existing.repository_selection = repository_selection
        existing.updated_at = utc_now()
        db.commit()
        db.refresh(existing)
        return existing

    new_inst = GitHubInstallation(
        user_id=user_id,
        installation_id=installation_id,
        account_login=account_login,
        account_avatar_url=account_avatar_url,
        account_type=account_type,
        repository_selection=repository_selection,
    )
    db.add(new_inst)
    db.commit()
    db.refresh(new_inst)
    return new_inst


def delete_github_installation(db: Session, user_id: str) -> bool:
    """Disconnect and delete the GitHub App installation record for a user."""
    existing = get_github_installation_by_user_id(db, user_id)
    if existing:
        db.delete(existing)
        db.commit()
        return True
    return False

