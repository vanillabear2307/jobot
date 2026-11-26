"""Tests for tailor.py: LaTeX escaping, 0-token default selection, rendering, and 1-page loop."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from app.agents import tailor
from app.config import JAKES_TEMPLATE_PATH, MASTER_RESUME_PATH


def test_escape_latex_special_chars() -> None:
    raw = r"C++ & Python 100% $50 #1 _test {a} ~ ^ \end"
    escaped = tailor.escape_latex(raw)
    assert r"\&" in escaped
    assert r"\%" in escaped
    assert r"\$" in escaped
    assert r"\#" in escaped
    assert r"\_" in escaped
    assert r"\{" in escaped
    assert r"\}" in escaped
    assert r"\textasciitilde{}" in escaped
    assert r"\textasciicircum{}" in escaped
    assert r"\textbackslash{}" in escaped


def test_default_selection_when_no_jd_and_no_hint() -> None:
    resume = tailor.load_master_resume(MASTER_RESUME_PATH)
    sel = tailor.select_projects_and_skills(
        resume, jd_text="", role_hint=None, has_jd=False, llm_model="google-gla:gemini-2.5-flash"
    )
    assert sel.selected_project_ids == resume.default_project_ids[:2]
    assert sel.skill_group_order == list(resume.skills.keys())


def test_render_jakes_template_delimiters() -> None:
    resume = tailor.load_master_resume(MASTER_RESUME_PATH)
    sel = tailor.select_projects_and_skills(resume, has_jd=False, role_hint=None)
    tex = tailor.render_resume_tex(resume, sel, template_path=JAKES_TEMPLATE_PATH)
    assert r"\documentclass" in tex
    assert r"\VAR{" not in tex
    assert r"\BLOCK{" not in tex
    assert r"\section{Projects}" in tex


def test_build_tailored_resume_pdf_trims_until_one_page(tmp_path: Path) -> None:
    resume = tailor.load_master_resume(MASTER_RESUME_PATH)
    sel = tailor.select_projects_and_skills(resume, has_jd=False, role_hint=None)
    out_pdf = tmp_path / "job_1.pdf"

    page_counts = iter([2, 2, 1])

    def fake_compile(tex_content: str, output_pdf_path: Path, tectonic_bin: str = "tectonic") -> Path:
        output_pdf_path.parent.mkdir(parents=True, exist_ok=True)
        output_pdf_path.write_bytes(b"%PDF-1.4\n")
        return output_pdf_path

    with (
        patch("app.agents.tailor.compile_tex_with_tectonic", side_effect=fake_compile) as mock_comp,
        patch("app.agents.tailor.get_pdf_page_count", side_effect=lambda _: next(page_counts)),
    ):
        result = tailor.build_tailored_resume_pdf(resume, sel, out_pdf)
        assert result == out_pdf
        assert mock_comp.call_count == 3
