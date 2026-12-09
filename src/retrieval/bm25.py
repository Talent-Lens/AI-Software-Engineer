"""
BM25 Keyword Search Indexer module for sparse code retrieval.
Task: TASK-R3 (Hybrid Search Engine)
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Sequence
from src.schema import Chunk


class _PureBM25Plus:
    """
    Zero-dependency pure-Python implementation of BM25+ matching
    rank_bm25.BM25Plus without pulling in numpy (~60 MB on disk).
    """

    def __init__(
        self,
        corpus: Sequence[list[str]],
        k1: float = 1.5,
        b: float = 0.75,
        delta: float = 1.0,
    ) -> None:
        self.k1 = k1
        self.b = b
        self.delta = delta
        self.corpus_size = len(corpus)
        self.doc_len: list[int] = []
        self.doc_freqs: list[dict[str, int]] = []
        self.idf: dict[str, float] = {}

        nd: dict[str, int] = {}
        total_len = 0
        for document in corpus:
            dl = len(document)
            self.doc_len.append(dl)
            total_len += dl
            freqs = dict(Counter(document))
            self.doc_freqs.append(freqs)
            for word in freqs:
                nd[word] = nd.get(word, 0) + 1

        self.avgdl = (total_len / self.corpus_size) if self.corpus_size else 0.0
        for word, freq in nd.items():
            self.idf[word] = math.log((self.corpus_size + 1) / freq)

    def get_scores(self, query: Sequence[str]) -> list[float]:
        return self.get_batch_scores(query, range(self.corpus_size))

    def get_batch_scores(self, query: Sequence[str], doc_ids: Sequence[int]) -> list[float]:
        scores = [0.0] * len(doc_ids)
        avgdl = self.avgdl
        k1 = self.k1
        b = self.b
        delta = self.delta

        norms = [
            k1 * (1.0 - b + b * (self.doc_len[di] / avgdl)) if avgdl > 0 else k1
            for di in doc_ids
        ]
        for q in query:
            idf = self.idf.get(q, 0.0)
            if idf == 0.0:
                continue
            for idx, di in enumerate(doc_ids):
                q_freq = self.doc_freqs[di].get(q, 0)
                denom = norms[idx] + q_freq
                tf_component = (q_freq * (k1 + 1.0)) / denom if denom > 0 else 0.0
                scores[idx] += idf * (delta + tf_component)
        return scores


def tokenize_code(text: str) -> list[str]:
    """
    Tokenizes raw code or text into normalized search terms.
    Splits identifiers into snake_case and camelCase components.
    """
    if not text:
        return []

    # Find word tokens (letters, numbers, underscores)
    tokens = re.findall(r'[a-zA-Z0-9_]+', text)
    result_tokens: list[str] = []

    for token in tokens:
        lower_token = token.lower()
        result_tokens.append(lower_token)

        # Split snake_case
        if "_" in lower_token:
            parts = [p for p in lower_token.split("_") if p]
            result_tokens.extend(parts)

        # Split camelCase / PascalCase
        camel_parts = re.findall(r'[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|[0-9]+', token)
        if len(camel_parts) > 1:
            result_tokens.extend([p.lower() for p in camel_parts if p])

    return result_tokens


class BM25Indexer:
    """
    BM25 Keyword Search Indexer using pure-Python BM25Plus for code chunks.
    BM25Plus prevents negative/zero IDF on small corpora or code identifiers.
    """

    def __init__(self, chunks: Sequence[Chunk] | None = None) -> None:
        self.chunks: list[Chunk] = []
        self.corpus_tokens: list[list[str]] = []
        self.bm25: _PureBM25Plus | None = None

        if chunks:
            self.fit(chunks)

    def fit(self, chunks: Sequence[Chunk]) -> None:
        """
        Builds the BM25 index from a collection of Chunk objects.
        """
        self.chunks = list(chunks)
        self.corpus_tokens = []

        for chunk in self.chunks:
            # Index code content + identifier name + parent_name + file_path
            doc_text = f"{chunk.file_path} {chunk.name} {chunk.parent_name or ''} {chunk.code}"
            tokens = tokenize_code(doc_text)
            self.corpus_tokens.append(tokens)

        if self.corpus_tokens:
            self.bm25 = _PureBM25Plus(self.corpus_tokens)
        else:
            self.bm25 = None

    def search(self, query: str, top_k: int = 20) -> list[tuple[Chunk, float, int]]:
        """
        Searches the BM25 index for the given query string.
        Returns a list of tuples: (Chunk, bm25_score, 1_based_rank).
        """
        if not self.bm25 or not self.chunks:
            return []

        query_tokens = tokenize_code(query)
        if not query_tokens:
            return []

        scores = self.bm25.get_scores(query_tokens)

        # Pair chunks with scores
        scored_chunks = list(zip(self.chunks, scores))

        # Sort by descending score
        scored_chunks.sort(key=lambda x: x[1], reverse=True)

        results: list[tuple[Chunk, float, int]] = []
        for rank, (chunk, score) in enumerate(scored_chunks[:top_k], start=1):
            results.append((chunk, float(score), rank))

        return results
