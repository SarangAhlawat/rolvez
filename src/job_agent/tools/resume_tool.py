"""Resume and candidate profile loader combining PDF parsing and YAML metadata."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pypdf import PdfReader

from job_agent.config import PROJECT_ROOT, get_settings, load_yaml_config, resolve_user_data_path


def extract_pdf_resume(pdf_path: Path) -> dict[str, Any]:
    """Extract plain text and embedded hyperlink URIs from the candidate PDF resume."""
    if not pdf_path.exists():
        return {"text": "", "links": []}

    reader = PdfReader(str(pdf_path))
    pages_text: list[str] = []
    links: list[str] = []
    for page in reader.pages:
        pages_text.append(page.extract_text() or "")
        annots = page.get("/Annots") or []
        for annot in annots:
            try:
                obj = annot.get_object()
                action = obj.get("/A")
                if action and "/URI" in action:
                    uri = str(action["/URI"])
                    if uri not in links:
                        links.append(uri)
            except Exception:
                continue

    return {
        "text": "\n".join(pages_text).strip(),
        "links": links,
    }


def load_candidate_context() -> dict[str, Any]:
    """Load merged candidate profile YAML + extracted PDF resume text & links from `user_data/`."""
    profile = load_yaml_config("candidate_profile.yaml")
    resume_rel = profile.get("resume_path", "resume.pdf")
    resume_path = Path(resume_rel)
    if not resume_path.is_absolute():
        user_candidate = get_settings().user_data_path / resume_rel
        if user_candidate.exists():
            resume_path = user_candidate
        else:
            resolved = resolve_user_data_path(resume_rel)
            resume_path = resolved if resolved.exists() else (PROJECT_ROOT / resume_rel)

    pdf_data = extract_pdf_resume(resume_path)
    return {
        "profile": profile,
        "resume_path": str(resume_path),
        "resume_text": pdf_data["text"],
        "resume_links": pdf_data["links"],
    }
