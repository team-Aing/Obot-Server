"""Hybrid search: cosine + BM25 candidate lists fused with reciprocal rank fusion."""

import math
import re
from collections import Counter
from dataclasses import dataclass

import numpy as np

from . import embed_client
from .loader import IndexLoadError

RRF_K = 60
CANDIDATE_FACTOR = 4
_WORD = re.compile(r"\w+")
_HANGUL = re.compile("[\uac00-\ud7a3\u3131-\u318e]")


def tokenize(text: str) -> list:
    out = []
    for tok in _WORD.findall(text.lower()):
        out.append(tok)
        if _HANGUL.search(tok):
            out.extend(tok[i : i + 2] for i in range(len(tok) - 1))
    return out


class BM25:
    def __init__(self, texts: list, k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = [Counter(tokenize(t)) for t in texts]
        self.len = np.array([sum(c.values()) for c in self.tf], dtype=np.float32)
        self.avg = float(self.len.mean()) if len(texts) else 0.0
        df = Counter(tok for c in self.tf for tok in c)
        n = len(texts)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def scores(self, query: str) -> np.ndarray:
        out = np.zeros(len(self.tf), dtype=np.float32)
        norm = 1 - self.b + self.b * self.len / (self.avg or 1.0)
        for tok in set(tokenize(query)):
            idf = self.idf.get(tok)
            if idf is None:
                continue
            f = np.array([c.get(tok, 0) for c in self.tf], dtype=np.float32)
            out += idf * f * (self.k1 + 1) / (f + self.k1 * norm)
        return out


@dataclass
class Hit:
    doc_slug: str
    chunk_i: int
    record_id: str
    score: float
    rrf: float


def search(docs: list, question: str, top_k: int) -> list:
    """docs: [(Doc, Index, BM25)]. One query embedding per (mode, query_task)."""
    limit = top_k * CANDIDATE_FACTOR
    queries = {}
    fused = {}
    cosine = {}
    for doc, index, bm25 in docs:
        matrix = index.matrix
        if matrix is None:
            raise IndexLoadError(f"{doc.slug}: index is not ready")
        if matrix.shape[0] == 0:
            continue
        mode = doc.manifest["embedding_mode"]
        group = (mode, doc.manifest.get("embedding_model"), doc.config.get("query_task", ""))
        if group not in queries:
            queries[group] = embed_client.embed(
                [question], mode, doc.config, doc.manifest, query=True
            )[0]
        q = queries[group]
        if matrix.shape[1] != q.shape[0]:
            raise IndexLoadError(
                f"{doc.slug}: index dim {matrix.shape[1]} != query dim {q.shape[0]}"
                " (rebuild the cache or check EMBED_MODEL)"
            )
        sims = matrix @ q
        bm = bm25.scores(question)
        dense = np.argsort(-sims, kind="stable")[:limit]
        sparse = [i for i in np.argsort(-bm, kind="stable")[:limit] if bm[i] > 0]
        for ranking in (dense, sparse):
            for rank, i in enumerate(ranking, start=1):
                key = (doc.slug, int(i))
                fused[key] = fused.get(key, 0.0) + 1 / (RRF_K + rank)
        for i in dense:
            cosine[(doc.slug, int(i))] = float(sims[i])
    by_slug = {d.slug: d for d, _, _ in docs}
    ordered = sorted(fused, key=fused.get, reverse=True)[:top_k]
    return [
        Hit(
            slug,
            i,
            by_slug[slug].chunks[i]["record_id"],
            cosine.get((slug, i), 0.0),
            fused[(slug, i)],
        )
        for slug, i in ordered
    ]
