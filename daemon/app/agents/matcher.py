"""MatchAgent: local all-MiniLM-L6-v2 + FAISS chunked cosine similarity (0 LLM tokens).

Threshold Calibration Notes
---------------------------
`sentence-transformers/all-MiniLM-L6-v2` truncates inputs around 256 WordPiece tokens
(~180-200 English words). Long job descriptions (500-1200 words) lose tail requirements
if embedded as a single vector, and boilerplate sections ("Equal Opportunity Employer",
"Benefits", "About Us") dilute full-document cosine similarity (typically compressing
good matches into 0.32-0.48).

To avoid truncation and boilerplate dilution:
1. `master_resume.json` is split into focused semantic chunks: one chunk per experience
   entry, one chunk per project (name + tech_stack + tags + bullets), and one chunk per
   skill category.
2. The JD is split into overlapping 140-word chunks (30-word overlap) so every chunk
   fits comfortably within the 256-token window.
3. Each JD chunk is matched against the FAISS `IndexFlatIP` index (L2-normalized vectors,
   so inner product equals cosine similarity), taking its maximum similarity across all
   resume chunks.
4. Chunk scores are aggregated via the mean of the top-3 JD chunk scores (or all chunks
   if <= 3).

Calibration on representative SWE / Backend / Data Analyst / PM JDs against a tailored
resume yields:
- Strong technical fit (matching stack + domain): 0.64 - 0.82
- Moderate/adjacent fit (partial stack overlap): 0.52 - 0.63
- Weak/unrelated fit (different discipline, e.g., Sales/HR/Embedded): 0.22 - 0.45

The default `MIN_MATCH_SCORE=0.62` sits just above the moderate-fit band so strong and
well-aligned postings pass while off-discipline postings are dropped before Tailoring.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Protocol

import faiss
import numpy as np

from app import db
from app.agents.schemas import JobStatus, MasterResume, SkipReason
from app.agents.tailor import load_master_resume
from app.config import MASTER_RESUME_PATH
from app.orchestrator import transition_job_status

logger = logging.getLogger("job_automator.matcher")

DEFAULT_MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"


class Embedder(Protocol):
    """Protocol for text embedding backends (real SentenceTransformer or test stub)."""

    def encode(self, texts: list[str]) -> np.ndarray:
        """Return a 2D float32 numpy array of shape (len(texts), dim)."""
        ...


class SentenceTransformerEmbedder:
    """Lazy-loaded local all-MiniLM-L6-v2 embedder."""

    def __init__(self, model_name: str = DEFAULT_MODEL_NAME) -> None:
        self._model_name = model_name
        self._model: object | None = None

    def _get_model(self) -> object:
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self._model_name)
        return self._model

    def encode(self, texts: list[str]) -> np.ndarray:
        model = self._get_model()
        vecs = model.encode(texts, convert_to_numpy=True, show_progress_bar=False)  # type: ignore[attr-defined]
        arr = np.asarray(vecs, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        return arr


_DEFAULT_EMBEDDER: SentenceTransformerEmbedder | None = None


def get_default_embedder() -> SentenceTransformerEmbedder:
    """Return a singleton SentenceTransformerEmbedder."""
    global _DEFAULT_EMBEDDER
    if _DEFAULT_EMBEDDER is None:
        _DEFAULT_EMBEDDER = SentenceTransformerEmbedder()
    return _DEFAULT_EMBEDDER


def chunk_text(text: str, max_words: int = 140, overlap: int = 30) -> list[str]:
    """Split text into overlapping word chunks sized within the 256-token model limit."""
    words = text.split()
    if not words:
        return []
    if len(words) <= max_words:
        return [" ".join(words)]

    step = max(1, max_words - overlap)
    chunks: list[str] = []
    for start in range(0, len(words), step):
        slice_words = words[start : start + max_words]
        if slice_words:
            chunks.append(" ".join(slice_words))
        if start + max_words >= len(words):
            break
    return chunks


def build_resume_chunks(resume: MasterResume) -> list[str]:
    """Build semantic chunks from master_resume.json experience, projects, and skills."""
    chunks: list[str] = []

    for exp in resume.experience:
        bullets = " ".join(exp.bullets)
        text = f"{exp.role} at {exp.company}. {bullets}".strip()
        chunks.extend(chunk_text(text))

    for proj in resume.projects:
        tags = ", ".join(proj.tags)
        bullets = " ".join(proj.bullets)
        text = f"Project: {proj.name}. Tech: {proj.tech_stack}. Tags: {tags}. {bullets}".strip()
        chunks.extend(chunk_text(text))

    for group_name, items in resume.skills.items():
        if items:
            chunks.append(f"Skills ({group_name}): {', '.join(items)}")

    return [c for c in chunks if c.strip()]


def compute_chunked_similarity(
    jd_text: str,
    resume_chunks: list[str],
    embedder: Embedder,
    *,
    top_k_jd_chunks: int = 3,
) -> float:
    """Compute aggregated cosine similarity in [0.0, 1.0] using FAISS IndexFlatIP."""
    jd_chunks = chunk_text(jd_text)
    if not jd_chunks or not resume_chunks:
        return 0.0

    resume_vecs = np.asarray(embedder.encode(resume_chunks), dtype=np.float32).copy()
    jd_vecs = np.asarray(embedder.encode(jd_chunks), dtype=np.float32).copy()

    if resume_vecs.size == 0 or jd_vecs.size == 0:
        return 0.0

    faiss.normalize_L2(resume_vecs)
    faiss.normalize_L2(jd_vecs)

    dim = resume_vecs.shape[1]
    index = faiss.IndexFlatIP(dim)
    index.add(resume_vecs)

    scores, _ = index.search(jd_vecs, 1)
    per_jd_max = sorted((float(s[0]) for s in scores), reverse=True)
    top_scores = per_jd_max[: max(1, min(top_k_jd_chunks, len(per_jd_max)))]
    agg = sum(top_scores) / len(top_scores)
    return max(0.0, min(1.0, round(agg, 4)))


def score_job(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    master_resume_path: Path = MASTER_RESUME_PATH,
    embedder: Embedder | None = None,
) -> JobStatus:
    """Score a PARSED (or role-hinted NEEDS_ROLE) job and transition to MATCHED or SKIPPED."""
    row = db.get_job(conn, job_id)
    if row is None:
        raise ValueError(f"Job {job_id} not found.")

    current = JobStatus(row["status"])
    if current == JobStatus.NEEDS_ROLE:
        if not row["role_hint"]:
            return current
        # Role chip provided -> bypass FAISS and promote to MATCHED
        return transition_job_status(
            conn,
            job_id,
            JobStatus.MATCHED,
            payload={"reason": "role_hint_bypass", "role_hint": row["role_hint"]},
        )

    if current != JobStatus.PARSED:
        return current

    if not bool(row["has_jd"]):
        if row["role_hint"]:
            return transition_job_status(
                conn,
                job_id,
                JobStatus.MATCHED,
                payload={"reason": "no_jd_with_role_hint"},
            )
        return transition_job_status(
            conn,
            job_id,
            JobStatus.NEEDS_ROLE,
            payload={"reason": "no_jd_needs_role"},
        )

    jd_parts = [str(row["role_title"] or ""), str(row["raw_post_text"] or "")]
    if row["parsed_json"]:
        jd_parts.append(str(row["parsed_json"]))
    jd_text = "\n".join(part for part in jd_parts if part.strip())

    resume = load_master_resume(master_resume_path)
    resume_chunks = build_resume_chunks(resume)
    active_embedder = embedder or get_default_embedder()
    score = compute_chunked_similarity(jd_text, resume_chunks, active_embedder)

    min_score = float(db.get_setting(conn, "MIN_MATCH_SCORE"))
    db.update_job_fields(conn, job_id, {"faiss_score": score})

    if score < min_score:
        return transition_job_status(
            conn,
            job_id,
            JobStatus.SKIPPED,
            skip_reason=SkipReason.LOW_SCORE,
            payload={"faiss_score": score, "min_match_score": min_score},
        )

    return transition_job_status(
        conn,
        job_id,
        JobStatus.MATCHED,
        payload={"faiss_score": score, "min_match_score": min_score},
    )
