"""
Repository Context Service — deterministic import resolution + HybridRetriever
semantic neighbors, bounded by token budget with provenance and caching.
"""
from __future__ import annotations

import ast
import hashlib
import logging
import os
import re
import threading
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from src.config.settings import get_settings

logger = logging.getLogger("ai_engineer.context.repository_context")


class Provenance(BaseModel):
    path: str
    start_line: int
    end_line: int
    commit_sha: Optional[str] = None


class ResolvedImportItem(BaseModel):
    module: str
    path: str
    symbol_signatures: list[str] = Field(default_factory=list)
    definitions_source: str = ""
    start_line: int = 1
    end_line: int = 1
    commit_sha: Optional[str] = None

    @property
    def provenance(self) -> Provenance:
        return Provenance(
            path=self.path,
            start_line=self.start_line,
            end_line=self.end_line,
            commit_sha=self.commit_sha,
        )


class NeighborChunkItem(BaseModel):
    path: str
    name: str
    chunk_type: str = "code_block"
    start_line: int = 1
    end_line: int = 1
    score: float = 0.0
    code: str = ""
    commit_sha: Optional[str] = None

    @property
    def provenance(self) -> Provenance:
        return Provenance(
            path=self.path,
            start_line=self.start_line,
            end_line=self.end_line,
            commit_sha=self.commit_sha,
        )


class ContextBundle(BaseModel):
    repo_id: str
    repo_root: str = ""
    target_filepath: str
    commit_sha: Optional[str] = None
    status: Literal["ok", "partial", "unavailable"] = "unavailable"
    reason: str = ""
    resolved_imports: list[ResolvedImportItem] = Field(default_factory=list)
    neighbors: list[NeighborChunkItem] = Field(default_factory=list)
    dependency_files: list[str] = Field(default_factory=list)
    token_budget: int = 4000
    tokens_used: int = 0
    truncated: bool = False
    truncation_details: list[str] = Field(default_factory=list)

    def all_provenance(self) -> list[Provenance]:
        items = [imp.provenance for imp in self.resolved_imports]
        items.extend(n.provenance for n in self.neighbors)
        return items

    def validate_citation(self, path: str, start_line: int, end_line: int | None = None) -> bool:
        """Return True if (path, start_line..end_line) is within any provenance range in this bundle."""
        norm = _norm_path(path)
        end = end_line if end_line is not None else start_line
        if start_line < 1 or end < start_line:
            return False
        for prov in self.all_provenance():
            p_norm = _norm_path(prov.path)
            if p_norm == norm or p_norm.endswith("/" + norm) or norm.endswith("/" + p_norm):
                if prov.start_line <= start_line and end <= prov.end_line:
                    return True
        return False

    def format_prefix(self) -> str:
        """
        Render a deterministic, byte-identical prompt prefix for provider prompt caching
        across detect, review, security, and generate_tests nodes.
        """
        if not self.resolved_imports and not self.neighbors:
            return ""

        lines: list[str] = [
            "=== REPOSITORY CONTEXT (READ-ONLY) ===",
            f"Repo: {self.repo_id} | Target: {self.target_filepath} | ContextStatus: {self.status}",
            "CITATION RULE: Only cite external files/line ranges shown below. Do not invent paths or line numbers.",
            "",
        ]
        if self.resolved_imports:
            lines.append("--- RESOLVED LOCAL IMPORTS ---")
            for imp in self.resolved_imports:
                sha_tag = f"@{imp.commit_sha[:8]}" if imp.commit_sha else ""
                lines.append(
                    f"[{imp.path}:{imp.start_line}-{imp.end_line}{sha_tag}] (module: {imp.module})"
                )
                if imp.symbol_signatures:
                    lines.append("Signatures: " + "; ".join(imp.symbol_signatures))
                if imp.definitions_source:
                    lines.append(imp.definitions_source.rstrip())
                lines.append("")

        if self.neighbors:
            lines.append("--- SEMANTIC NEIGHBORS ---")
            for n in self.neighbors:
                sha_tag = f"@{n.commit_sha[:8]}" if n.commit_sha else ""
                lines.append(
                    f"[{n.path}:{n.start_line}-{n.end_line}{sha_tag}] ({n.chunk_type} {n.name})"
                )
                if n.code:
                    lines.append(n.code.rstrip())
                lines.append("")

        if self.truncated:
            lines.append(f"[Context truncated to budget={self.token_budget} tokens]")

        lines.append("=== END REPOSITORY CONTEXT ===")
        return "\n".join(lines)


def _norm_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


def _infer_repo_root(filepath: str) -> Path:
    p = Path(filepath).resolve()
    parent = p.parent if p.is_file() or not p.exists() else p
    for candidate in [parent, *parent.parents]:
        if (candidate / ".git").exists() or (candidate / "pyproject.toml").exists():
            return candidate
    return parent


def _extract_attr_usages(tree: ast.AST, alias_name: str) -> set[str]:
    attrs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == alias_name:
                attrs.add(node.attr)
    return attrs


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    if isinstance(node, ast.ClassDef):
        bases = [ast.unparse(b) for b in node.bases] if hasattr(ast, "unparse") else []
        base_str = f"({', '.join(bases)})" if bases else ""
        return f"class {node.name}{base_str}"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args = [a.arg for a in node.args.args]
    return f"{prefix} {node.name}({', '.join(args)})"


def _extract_symbol_definitions(
    mod_source: str,
    requested_symbols: set[str] | None,
) -> tuple[list[str], str, int, int]:
    """
    Extract only the requested symbol definitions (or top-level signatures if wildcard/module)
    from `mod_source`. Returns (signatures, source_snippet, start_line, end_line).
    """
    lines = mod_source.splitlines()
    if not lines:
        return [], "", 1, 1
    try:
        tree = ast.parse(mod_source)
    except SyntaxError:
        snippet = "\n".join(lines[:30])
        return [], snippet, 1, min(len(lines), 30)

    signatures: list[str] = []
    blocks: list[tuple[int, int, str]] = []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if requested_symbols is None or "*" in requested_symbols or node.name in requested_symbols:
                signatures.append(_format_signature(node))
                s = node.lineno
                e = getattr(node, "end_lineno", s) or s
                blocks.append((s, e, "\n".join(lines[s - 1 : e])))
        elif isinstance(node, ast.Assign) and requested_symbols:
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in requested_symbols:
                    s = node.lineno
                    e = getattr(node, "end_lineno", s) or s
                    signatures.append(target.id)
                    blocks.append((s, e, "\n".join(lines[s - 1 : e])))

    if not blocks:
        # Fallback: return module-level signatures without dumping whole file
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                signatures.append(_format_signature(node))
        return signatures, "\n".join(lines[:20]), 1, min(len(lines), 20)

    min_s = min(b[0] for b in blocks)
    max_e = max(b[1] for b in blocks)
    snippet = "\n\n".join(b[2] for b in blocks)
    return signatures, snippet, min_s, max_e


def _resolve_module_to_file(
    repo_root: Path,
    current_file: Path,
    module: str | None,
    level: int,
) -> tuple[Path | None, list[Path]]:
    """
    Resolve a Python import (absolute or relative) to a file inside `repo_root`.
    Returns (target_file_or_None, intermediate_init_files).
    """
    init_files: list[Path] = []
    if level > 0:
        base_dir = current_file.parent
        for _ in range(level - 1):
            base_dir = base_dir.parent
        parts = module.split(".") if module else []
    else:
        base_dir = repo_root
        parts = module.split(".") if module else []

    if not parts:
        init_candidate = base_dir / "__init__.py"
        if init_candidate.is_file() and _is_within(init_candidate, repo_root):
            return init_candidate, [init_candidate]
        return None, []

    cur = base_dir
    for part in parts[:-1]:
        cur = cur / part
        pkg_init = cur / "__init__.py"
        if pkg_init.is_file() and _is_within(pkg_init, repo_root):
            init_files.append(pkg_init)

    last = parts[-1]
    file_candidate = cur / f"{last}.py"
    if file_candidate.is_file() and _is_within(file_candidate, repo_root):
        return file_candidate, init_files

    pkg_dir_init = cur / last / "__init__.py"
    if pkg_dir_init.is_file() and _is_within(pkg_dir_init, repo_root):
        init_files.append(pkg_dir_init)
        return pkg_dir_init, init_files

    return None, init_files


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _follow_init_reexport(
    init_path: Path,
    symbol: str,
    repo_root: Path,
) -> Path | None:
    """If `init_path` re-exports `symbol` via `from .sub import symbol`, return `sub.py`."""
    try:
        src = init_path.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src)
    except Exception:
        return None

    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            names = {alias.asname or alias.name for alias in node.names}
            if symbol in names or "*" in names:
                target, _ = _resolve_module_to_file(
                    repo_root, init_path, node.module, node.level or 0
                )
                if target and target != init_path:
                    return target
    return None


class RepositoryContextService:
    """Builds budget-bounded, provenance-tracked ContextBundles for a repository."""

    def __init__(
        self,
        repo_id: str,
        repo_root: str | Path | None = None,
        retriever: Any | None = None,
        collection: Any | None = None,
        commit_sha: str | None = None,
        tenant_id: str = "default",
    ) -> None:
        self.repo_id = repo_id
        self.repo_root = Path(repo_root).resolve() if repo_root else None
        self.retriever = retriever
        self.collection = collection
        self.commit_sha = commit_sha
        self.tenant_id = tenant_id
        self._settings = get_settings()
        self._cache: OrderedDict[tuple[str, str, str | None], ContextBundle] = OrderedDict()
        self._cache_lock = threading.Lock()

    def _get_retriever(self) -> Any | None:
        if self.retriever is not None:
            return self.retriever
        if self.collection is None and self.repo_id and self.repo_id != "default":
            try:
                from src.indexing.repo_manager import RepositoryManager
                from src.indexing.vector_store import get_collection, make_repo_collection_name

                mgr = RepositoryManager()
                rec = mgr.get_repo(self.tenant_id, self.repo_id)
                if rec and rec.get("index_status") == "ready":
                    col_name = make_repo_collection_name(self.tenant_id, self.repo_id)
                    self.collection = get_collection(
                        name=col_name,
                        tenant_id=self.tenant_id,
                        repo_id=self.repo_id,
                    )
            except Exception as err:
                logger.debug("Auto-lookup collection for repo=%s skipped: %s", self.repo_id, err)

        if self.collection is not None:
            try:
                from src.retrieval.retriever import HybridRetriever

                if hasattr(self.collection, "count") and self.collection.count() == 0:
                    return None
                self.retriever = HybridRetriever(collection=self.collection, repo_id=self.repo_id)
                return self.retriever
            except Exception as err:
                logger.warning("Failed to initialize HybridRetriever for repo=%s: %s", self.repo_id, err)
        return None

    def build_context(
        self,
        filepath: str,
        source: str | None = None,
        budget: int | None = None,
    ) -> ContextBundle:
        settings = self._settings
        token_budget = budget if budget is not None else settings.context_token_budget
        target_path = Path(filepath).resolve()
        repo_root = self.repo_root or _infer_repo_root(filepath)

        if source is None:
            if not target_path.is_file():
                return ContextBundle(
                    repo_id=self.repo_id,
                    repo_root=str(repo_root),
                    target_filepath=filepath,
                    commit_sha=self.commit_sha,
                    status="unavailable",
                    reason=f"Target file does not exist: {filepath}",
                    token_budget=token_budget,
                )
            source = target_path.read_text(encoding="utf-8", errors="ignore")

        content_hash = hashlib.sha256(source.encode("utf-8", errors="ignore")).hexdigest()
        cache_key = (self.repo_id, content_hash, self.commit_sha)
        with self._cache_lock:
            cached = self._cache.get(cache_key)
            if cached is not None and cached.token_budget == token_budget:
                self._cache.move_to_end(cache_key)
                return cached.model_copy(deep=True)

        # 1. Deterministic import resolution
        resolved_imports, dependency_files = self._resolve_local_imports(
            target_path=target_path,
            repo_root=repo_root,
            source=source,
            max_depth=settings.context_dep_max_depth,
            max_files=settings.context_dep_max_files,
        )

        # 2. Semantic neighbor retrieval via HybridRetriever
        neighbors, retriever_reason = self._retrieve_neighbors(
            target_path=target_path,
            repo_root=repo_root,
            source=source,
            resolved_imports=resolved_imports,
            top_k=settings.context_max_neighbors,
        )

        # 3. Rank, dedupe, and trim to token budget
        kept_imports, kept_neighbors, tokens_used, truncated, trunc_details = self._trim_to_budget(
            resolved_imports, neighbors, token_budget
        )

        if retriever_reason is None:
            status: Literal["ok", "partial", "unavailable"] = "ok"
            reason = "Resolved local imports and semantic neighbors."
        elif kept_imports:
            status = "partial"
            reason = retriever_reason
        else:
            status = "unavailable"
            reason = retriever_reason

        try:
            rel_target = _norm_path(str(target_path.relative_to(repo_root)))
        except ValueError:
            rel_target = _norm_path(filepath)

        bundle = ContextBundle(
            repo_id=self.repo_id,
            repo_root=str(repo_root),
            target_filepath=rel_target,
            commit_sha=self.commit_sha,
            status=status,
            reason=reason,
            resolved_imports=kept_imports,
            neighbors=kept_neighbors,
            dependency_files=dependency_files,
            token_budget=token_budget,
            tokens_used=tokens_used,
            truncated=truncated,
            truncation_details=trunc_details,
        )

        with self._cache_lock:
            self._cache[cache_key] = bundle.model_copy(deep=True)
            while len(self._cache) > settings.context_cache_size:
                self._cache.popitem(last=False)

        return bundle

    def _resolve_local_imports(
        self,
        target_path: Path,
        repo_root: Path,
        source: str,
        max_depth: int,
        max_files: int,
    ) -> tuple[list[ResolvedImportItem], list[str]]:
        if not target_path.suffix.lower() == ".py":
            return [], []

        try:
            tree = ast.parse(source)
        except SyntaxError:
            return [], []

        resolved_items: list[ResolvedImportItem] = []
        dep_files: list[str] = []
        dep_set: set[str] = set()
        visited_files: set[Path] = {target_path}

        def _add_dep(p: Path) -> None:
            if len(dep_files) >= max_files:
                return
            try:
                rel = _norm_path(str(p.relative_to(repo_root)))
            except ValueError:
                rel = _norm_path(str(p))
            if rel not in dep_set:
                dep_set.add(rel)
                dep_files.append(rel)

        # Direct imports from target file -> extract definitions
        direct_queue: deque[tuple[Path, int]] = deque()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mod_file, inits = _resolve_module_to_file(repo_root, target_path, alias.name, 0)
                    for init_f in inits:
                        _add_dep(init_f)
                    if mod_file and mod_file not in visited_files:
                        local_name = alias.asname or alias.name.split(".")[0]
                        used_attrs = _extract_attr_usages(tree, local_name)
                        self._append_resolved_item(
                            mod_file, repo_root, alias.name, used_attrs or None, resolved_items
                        )
                        _add_dep(mod_file)
                        visited_files.add(mod_file)
                        direct_queue.append((mod_file, 1))

            elif isinstance(node, ast.ImportFrom):
                level = node.level or 0
                mod_file, inits = _resolve_module_to_file(repo_root, target_path, node.module, level)
                for init_f in inits:
                    _add_dep(init_f)

                imported_names = [a.name for a in node.names]
                if mod_file is None and level > 0 and not node.module:
                    # e.g., `from . import helper`
                    for name in imported_names:
                        sub_file, sub_inits = _resolve_module_to_file(repo_root, target_path, name, level)
                        for init_f in sub_inits:
                            _add_dep(init_f)
                        if sub_file and sub_file not in visited_files:
                            used_attrs = _extract_attr_usages(tree, name)
                            self._append_resolved_item(
                                sub_file, repo_root, name, used_attrs or None, resolved_items
                            )
                            _add_dep(sub_file)
                            visited_files.add(sub_file)
                            direct_queue.append((sub_file, 1))
                elif mod_file is not None:
                    # Check __init__.py re-exports
                    if mod_file.name == "__init__.py":
                        _add_dep(mod_file)
                        for sym in imported_names:
                            reexp = _follow_init_reexport(mod_file, sym, repo_root)
                            target_def_file = reexp or mod_file
                            if target_def_file not in visited_files:
                                self._append_resolved_item(
                                    target_def_file,
                                    repo_root,
                                    node.module or target_def_file.stem,
                                    {sym},
                                    resolved_items,
                                )
                                _add_dep(target_def_file)
                                visited_files.add(target_def_file)
                                direct_queue.append((target_def_file, 1))
                    elif mod_file not in visited_files:
                        self._append_resolved_item(
                            mod_file,
                            repo_root,
                            node.module or mod_file.stem,
                            set(imported_names),
                            resolved_items,
                        )
                        _add_dep(mod_file)
                        visited_files.add(mod_file)
                        direct_queue.append((mod_file, 1))

        # Transitive dependency discovery (depth-limited, circular-safe)
        while direct_queue and len(dep_files) < max_files:
            cur_file, depth = direct_queue.popleft()
            if depth >= max_depth:
                continue
            try:
                cur_src = cur_file.read_text(encoding="utf-8", errors="ignore")
                cur_tree = ast.parse(cur_src)
            except Exception:
                continue
            for node in ast.walk(cur_tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mf, inits = _resolve_module_to_file(repo_root, cur_file, alias.name, 0)
                        for init_f in inits:
                            _add_dep(init_f)
                        if mf and mf not in visited_files:
                            visited_files.add(mf)
                            _add_dep(mf)
                            direct_queue.append((mf, depth + 1))
                elif isinstance(node, ast.ImportFrom):
                    mf, inits = _resolve_module_to_file(repo_root, cur_file, node.module, node.level or 0)
                    for init_f in inits:
                        _add_dep(init_f)
                    if mf and mf not in visited_files:
                        visited_files.add(mf)
                        _add_dep(mf)
                        direct_queue.append((mf, depth + 1))

        return resolved_items, dep_files

    def _append_resolved_item(
        self,
        mod_file: Path,
        repo_root: Path,
        module_name: str,
        requested_symbols: set[str] | None,
        out: list[ResolvedImportItem],
    ) -> None:
        try:
            mod_src = mod_file.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return
        sigs, snippet, s_line, e_line = _extract_symbol_definitions(mod_src, requested_symbols)
        try:
            rel = _norm_path(str(mod_file.relative_to(repo_root)))
        except ValueError:
            rel = _norm_path(str(mod_file))
        out.append(
            ResolvedImportItem(
                module=module_name,
                path=rel,
                symbol_signatures=sigs,
                definitions_source=snippet,
                start_line=s_line,
                end_line=e_line,
                commit_sha=self.commit_sha,
            )
        )

    def _retrieve_neighbors(
        self,
        target_path: Path,
        repo_root: Path,
        source: str,
        resolved_imports: list[ResolvedImportItem],
        top_k: int,
    ) -> tuple[list[NeighborChunkItem], str | None]:
        retriever = self._get_retriever()
        if retriever is None:
            return [], "Vector/BM25 index unavailable or empty; running without semantic neighbors."

        try:
            rel_target = _norm_path(str(target_path.relative_to(repo_root)))
        except ValueError:
            rel_target = _norm_path(str(target_path))

        query_lines = [line for line in source.splitlines()[:40] if line.strip()]
        query = f"{rel_target}\n" + "\n".join(query_lines[:15])
        target_k = top_k + len(resolved_imports) + 2
        try:
            bm25 = getattr(retriever, "bm25_indexer", None)
            bm25_chunks = getattr(bm25, "chunks", None) if bm25 is not None else None
            if bm25_chunks:
                from src.retrieval.graph_rag import GraphRetriever

                g_ret = GraphRetriever(hybrid_retriever=retriever)
                results = g_ret.retrieve(
                    query=query,
                    top_k=target_k,
                    enable_graph_expansion=True,
                    max_hops=1,
                )
            else:
                results = retriever.retrieve(query=query, top_k=target_k)
        except Exception as err:
            logger.warning("HybridRetriever.retrieve failed for repo=%s: %s", self.repo_id, err)
            return [], f"Retriever error: {err}"

        seen_ranges = {
            (_norm_path(imp.path), imp.start_line, imp.end_line) for imp in resolved_imports
        }
        neighbors: list[NeighborChunkItem] = []
        for r in results:
            c = r.chunk
            c_path = _norm_path(c.file_path)
            if c_path == rel_target:
                continue
            key = (c_path, c.start_line, c.end_line)
            if key in seen_ranges:
                continue
            seen_ranges.add(key)
            neighbors.append(
                NeighborChunkItem(
                    path=c_path,
                    name=c.name,
                    chunk_type=c.type,
                    start_line=c.start_line,
                    end_line=c.end_line,
                    score=float(r.score),
                    code=c.code,
                    commit_sha=self.commit_sha,
                )
            )
            if len(neighbors) >= top_k:
                break

        mismatch_reason = getattr(retriever, "embedding_mismatch_reason", None)
        if mismatch_reason:
            logger.warning("Context retrieval degraded for repo_id=%s: %s", self.repo_id, mismatch_reason)
            return neighbors, mismatch_reason

        return neighbors, None

    def _trim_to_budget(
        self,
        resolved_imports: list[ResolvedImportItem],
        neighbors: list[NeighborChunkItem],
        token_budget: int,
    ) -> tuple[list[ResolvedImportItem], list[NeighborChunkItem], int, bool, list[str]]:
        used = 0
        kept_imports: list[ResolvedImportItem] = []
        kept_neighbors: list[NeighborChunkItem] = []
        truncated = False
        details: list[str] = []

        for imp in resolved_imports:
            cost = _estimate_tokens(imp.definitions_source) + 20
            if used + cost <= token_budget:
                kept_imports.append(imp)
                used += cost
            else:
                truncated = True
                details.append(f"Dropped resolved import {imp.path}:{imp.start_line}-{imp.end_line} (budget)")

        for n in neighbors:
            cost = _estimate_tokens(n.code) + 15
            if used + cost <= token_budget:
                kept_neighbors.append(n)
                used += cost
            else:
                truncated = True
                details.append(f"Dropped neighbor {n.path}:{n.start_line}-{n.end_line} (budget)")

        return kept_imports, kept_neighbors, used, truncated, details


# Cross-file citation pattern: e.g. `src/foo.py:10-20` or `foo.py line 10`
_CROSS_FILE_CITE_RE = re.compile(
    r"([A-Za-z0-9_./\\-]+\.(?:py|js|ts|tsx|jsx|go|java))(?::|\s+lines?\s+)(\d+)(?:\s*[-–]\s*(\d+))?",
    re.IGNORECASE,
)


def validate_cross_file_citations(
    text: str,
    bundle: ContextBundle | None,
    target_filepath: str,
    target_total_lines: int,
    structured_findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Validate any cross-file citations in `text` or `structured_findings` against `bundle`.
    Citations to `target_filepath` are validated against `target_total_lines`.
    Citations to other files MUST match a (path, start_line..end_line) in `bundle`.
    """
    target_norm = _norm_path(target_filepath)
    target_base = os.path.basename(target_norm)

    verified: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []

    for match in _CROSS_FILE_CITE_RE.finditer(text or ""):
        raw_path, s_str, e_str = match.group(1), match.group(2), match.group(3)
        start_l = int(s_str)
        end_l = int(e_str) if e_str else start_l
        p_norm = _norm_path(raw_path)

        is_target = p_norm == target_norm or p_norm == target_base or target_norm.endswith("/" + p_norm)
        if is_target:
            if 1 <= start_l <= end_l <= max(1, target_total_lines):
                verified.append({"path": raw_path, "start_line": start_l, "end_line": end_l})
            else:
                unverified.append({
                    "path": raw_path,
                    "start_line": start_l,
                    "end_line": end_l,
                    "reason": f"Line range {start_l}-{end_l} out of bounds for target ({target_total_lines} lines).",
                })
        else:
            if bundle is not None and bundle.validate_citation(p_norm, start_l, end_l):
                verified.append({"path": raw_path, "start_line": start_l, "end_line": end_l})
            else:
                unverified.append({
                    "path": raw_path,
                    "start_line": start_l,
                    "end_line": end_l,
                    "reason": "Cross-file citation not present in ContextBundle.",
                })

    filtered_findings: list[dict[str, Any]] | None = None
    if structured_findings is not None:
        filtered_findings = []
        dep_paths = {_norm_path(p) for p in (bundle.dependency_files if bundle else [])}
        imp_paths = {_norm_path(i.path) for i in (bundle.resolved_imports if bundle else [])}
        known_ext = dep_paths | imp_paths
        for item in structured_findings:
            if not isinstance(item, dict):
                continue
            item_copy = dict(item)
            ext_file = item_copy.get("resolved_file") or item_copy.get("file") or item_copy.get("path")
            if ext_file:
                ext_norm = _norm_path(str(ext_file))
                is_target = (
                    ext_norm == target_norm
                    or ext_norm == target_base
                    or target_norm.endswith("/" + ext_norm)
                )
                line_no = int(
                    item_copy.get("line_number")
                    or item_copy.get("start_line")
                    or item_copy.get("line_start")
                    or 1
                )
                end_no = int(
                    item_copy.get("end_line")
                    or item_copy.get("line_end")
                    or line_no
                )
                if not is_target:
                    in_bundle = bundle is not None and bundle.validate_citation(ext_norm, line_no, end_no)
                    in_dep_disk = False
                    if not in_bundle and bundle is not None and bundle.repo_root:
                        if any(
                            kp == ext_norm or kp.endswith("/" + ext_norm) or ext_norm.endswith("/" + kp)
                            for kp in known_ext
                        ):
                            cand = Path(bundle.repo_root) / ext_norm
                            if cand.is_file():
                                dep_lines = len(cand.read_text(encoding="utf-8", errors="ignore").splitlines())
                                if 1 <= line_no <= end_no <= max(1, dep_lines):
                                    in_dep_disk = True
                    if in_bundle or in_dep_disk:
                        item_copy["citation_verified"] = True
                        filtered_findings.append(item_copy)
                        continue
                    item_copy["citation_verified"] = False
                    unverified.append({
                        "path": str(ext_file),
                        "start_line": line_no,
                        "end_line": end_no,
                        "reason": "Structured finding cross-file citation not in ContextBundle.",
                    })
                    # Drop unverified cross-file finding
                    continue
            filtered_findings.append(item_copy)

    return {
        "valid": len(unverified) == 0,
        "verified_citations": verified,
        "unverified_citations": unverified,
        "filtered_findings": filtered_findings,
    }
