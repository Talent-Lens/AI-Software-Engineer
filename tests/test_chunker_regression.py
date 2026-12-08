"""Task 1.5 regression tests: golden multi-language chunk equivalence & concurrent thread-safety."""
from __future__ import annotations

import concurrent.futures
import json
from dataclasses import asdict
from pathlib import Path

from src.indexing.chunker import chunk_file

GOLDEN_PATH = Path(__file__).resolve().parent / "fixtures" / "golden_chunks.json"


def _normalize_chunks(chunks):
    return [
        {k: v for k, v in asdict(c).items() if k not in ("id", "file_path", "embedding")}
        for c in chunks
    ]


def test_chunker_matches_pre_refactor_golden_across_all_languages(tmp_path: Path):
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    for ext, entry in golden.items():
        p = tmp_path / f"sample{ext}"
        p.write_text(entry["code"], encoding="utf-8")
        actual = _normalize_chunks(chunk_file(str(p)))
        assert actual == entry["chunks"], f"Chunk mismatch for {ext}"


def test_chunker_concurrent_multithreaded_no_corruption(tmp_path: Path):
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    files = {}
    for ext, entry in golden.items():
        p = tmp_path / f"concurrent{ext}"
        p.write_text(entry["code"], encoding="utf-8")
        files[ext] = (str(p), entry["chunks"])

    def worker(ext: str):
        path, expected = files[ext]
        for _ in range(5):
            actual = _normalize_chunks(chunk_file(path))
            assert actual == expected, f"Concurrent corruption for {ext}"
        return ext

    exts = list(files.keys()) * 4
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, exts))
    assert len(results) == len(exts)
