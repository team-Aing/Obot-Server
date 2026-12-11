"""Retrieval benchmark on 50 000 chunks. Run with `uv run pytest -m slow -q -s`."""

import importlib
import time

import numpy as np
import pytest

from tests.obot_runtime.obot_pkg import build_package, import_fresh

ROWS, DIM = 50_000, 1024
WORDS = ["무선이어폰", "노이즈캔슬링", "스마트워치", "심박수", "게이밍", "마우스", "배터리"]
WORDS += ["wireless", "earbuds", "battery", "charger", "gaming", "mouse", "watch", "heart"]


def _texts(rng) -> list:
    picks = rng.integers(0, len(WORDS), size=(ROWS, 12))
    return [" ".join(WORDS[j] for j in row) + f" item{i}" for i, row in enumerate(picks)]


def _matrix(rng) -> np.ndarray:
    mat = rng.standard_normal((ROWS, DIM), dtype=np.float32)
    mat /= np.linalg.norm(mat, axis=1, keepdims=True)
    return mat.astype(np.float16)


def _timed(fn):
    start = time.perf_counter()
    out = fn()
    return out, time.perf_counter() - start


@pytest.mark.slow
def test_retrieval_bench(tmp_path):
    build_package(tmp_path, {"d": ("d.json", [{"id": "a", "name": "x"}])})
    import_fresh(tmp_path)
    retriever = importlib.import_module("obot_rag.retriever")
    rng = np.random.default_rng(0)
    texts, matrix = _texts(rng), _matrix(rng)
    q = matrix[123].astype(np.float32)

    bm, t_build = _timed(lambda: retriever.BM25(texts))
    scores, t_scores = _timed(lambda: bm.scores("무선이어폰 배터리 gaming mouse"))
    top, t_cos = _timed(lambda: np.argsort(-retriever._cosine(matrix, q))[:20])
    print(f"\nbm25 build {t_build:.3f}s  scores {t_scores:.4f}s  cosine top-k {t_cos:.4f}s")

    assert matrix.nbytes == ROWS * DIM * 2
    assert scores.shape == (ROWS,) and int(top[0]) == 123
    assert t_build < 10 and t_scores < 0.2 and t_cos < 0.5
