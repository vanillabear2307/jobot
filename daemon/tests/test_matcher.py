"""Tests for MatchAgent: chunking, FAISS IndexFlatIP scoring, and threshold routing."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np

from app import db
from app.agents.matcher import (
    build_resume_chunks,
    chunk_text,
    compute_chunked_similarity,
    score_job,
)
from app.agents.schemas import JobSource, JobStatus, SkipReason
from app.agents.tailor import load_master_resume
from app.config import MASTER_RESUME_PATH


class _KeywordStubEmbedder:
    """Deterministic offline embedder for fast unit testing of FAISS chunked similarity."""

    _VOCAB = (
        "python",
        "fastapi",
        "sql",
        "postgresql",
        "docker",
        "backend",
        "api",
        "react",
        "sales",
        "marketing",
        "cold",
        "outbound",
    )

    def encode(self, texts: list[str]) -> np.ndarray:
        vecs = np.zeros((len(texts), len(self._VOCAB)), dtype=np.float32)
        for i, text in enumerate(texts):
            lowered = text.lower()
            for j, term in enumerate(self._VOCAB):
                if term in lowered:
                    vecs[i, j] += 1.0
            if np.linalg.norm(vecs[i]) == 0.0:
                vecs[i, -1] = 1.0
        return vecs


def _write_sample_resume(path: Path) -> Path:
    data = {
        "contact": {"name": "Test User", "email": "test@example.com", "phone": "1234567890"},
        "education": [],
        "experience": [
            {
                "company": "Acme Tech",
                "role": "Backend Engineer Intern",
                "dates": "2025",
                "bullets": ["Built Python FastAPI REST APIs backed by PostgreSQL and Docker."],
            }
        ],
        "projects": [
            {
                "id": "proj_api",
                "name": "FastAPI Order Engine",
                "tech_stack": "Python, FastAPI, PostgreSQL, Docker",
                "tags": ["backend", "api"],
                "bullets": ["Designed low-latency SQL queries and containerized services."],
            }
        ],
        "default_project_ids": ["proj_api"],
        "skills": {"Languages": ["Python", "SQL"], "Frameworks": ["FastAPI", "Docker"]},
        "standing_answers": {},
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_chunk_text_respects_max_words_and_overlap() -> None:
    words = [f"w{i}" for i in range(320)]
    chunks = chunk_text(" ".join(words), max_words=140, overlap=30)
    assert len(chunks) == 3
    assert all(len(c.split()) <= 140 for c in chunks)


def test_build_resume_chunks_from_master_resume() -> None:
    resume = load_master_resume(MASTER_RESUME_PATH)
    chunks = build_resume_chunks(resume)
    assert len(chunks) >= 3


def test_faiss_similarity_high_vs_low_match() -> None:
    embedder = _KeywordStubEmbedder()
    resume_chunks = [
        "Backend Engineer Intern at Acme. Built Python FastAPI REST APIs with PostgreSQL and Docker."
    ]
    strong_jd = "Looking for a Backend Engineer skilled in Python, FastAPI, PostgreSQL, and Docker APIs."
    weak_jd = "Hiring an Outbound Sales Representative for cold calling and field marketing."

    strong_score = compute_chunked_similarity(strong_jd, resume_chunks, embedder)
    weak_score = compute_chunked_similarity(weak_jd, resume_chunks, embedder)

    assert strong_score >= 0.62
    assert weak_score < 0.62


def test_score_job_routes_matched_skipped_and_bypass(conn: sqlite3.Connection, tmp_path: Path) -> None:
    resume_path = _write_sample_resume(tmp_path / "resume.json")
    embedder = _KeywordStubEmbedder()

    high_id = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://example.com/jobs/backend",
        company="Acme",
        role_title="Backend Engineer",
        raw_post_text="Python FastAPI PostgreSQL Docker backend API engineer.",
        status=JobStatus.PARSED,
    )
    assert score_job(conn, high_id, master_resume_path=resume_path, embedder=embedder) == JobStatus.MATCHED
    high_row = db.get_job(conn, high_id)
    assert high_row is not None and high_row["faiss_score"] >= 0.62

    low_id = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://example.com/jobs/sales",
        company="SalesCo",
        role_title="Outbound Sales",
        raw_post_text="Outbound cold sales and field marketing lead.",
        status=JobStatus.PARSED,
    )
    assert score_job(conn, low_id, master_resume_path=resume_path, embedder=embedder) == JobStatus.SKIPPED
    low_row = db.get_job(conn, low_id)
    assert low_row is not None and low_row["skip_reason"] == SkipReason.LOW_SCORE.value

    no_jd_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://docs.google.com/forms/d/e/abc/viewform",
        has_jd=False,
        role_hint="SDE",
        status=JobStatus.PARSED,
    )
    assert score_job(conn, no_jd_id, master_resume_path=resume_path, embedder=embedder) == JobStatus.MATCHED
    no_jd_row = db.get_job(conn, no_jd_id)
    assert no_jd_row is not None and no_jd_row["faiss_score"] is None
