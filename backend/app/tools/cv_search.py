"""Search the parsed CV for evidence (a tool of the CV Agent).

Every text field of the profile (skills, summary, work experience, projects,
education, certifications, languages and the provenance excerpts of the
original file) is searched for a term, ignoring case and Vietnamese
diacritics. A few common aliases are tried as well (k8s for Kubernetes,
Postgres for PostgreSQL...). The CV Agent's LLM decides which terms to try;
this tool only says where they appear.
"""

import re
import unicodedata
from collections.abc import Iterable, Iterator

from app.schemas.cv_profile import CVProfile

MAX_HITS = 6
SNIPPET_CHARS = 180

ALIASES: dict[str, tuple[str, ...]] = {
    "kubernetes": ("k8s",),
    "k8s": ("kubernetes",),
    "postgresql": ("postgres",),
    "postgres": ("postgresql",),
    "javascript": ("js",),
    "typescript": ("ts",),
    "node.js": ("nodejs", "node"),
    "nodejs": ("node.js",),
    "react": ("reactjs", "react.js"),
    "reactjs": ("react",),
    "vue": ("vuejs", "vue.js"),
    "ci/cd": ("cicd", "ci cd", "github actions", "gitlab ci", "jenkins"),
    "aws": ("amazon web services",),
    "gcp": ("google cloud",),
    "machine learning": ("ml",),
    "golang": ("go",),
    "c#": (".net", "dotnet"),
    "rest": ("restful", "rest api"),
    "docker": ("docker compose", "container"),
    "english": ("tiếng anh", "ielts", "toeic"),
}


def fold(text: str) -> str:
    """Lowercase without Vietnamese diacritics."""
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return "".join(char for char in decomposed if unicodedata.category(char) != "Mn")


def expand_terms(terms: Iterable[str]) -> list[str]:
    expanded: list[str] = []
    for term in terms:
        term = term.strip()
        if not term:
            continue
        for value in (term, *ALIASES.get(term.casefold(), ())):
            if value.casefold() not in {item.casefold() for item in expanded}:
                expanded.append(value)
    return expanded[:12]


def _term_pattern(term: str) -> re.Pattern[str]:
    folded = re.escape(fold(term))
    # Word boundaries only where the term starts/ends with a word character,
    # so "c#", ".net" and "ci/cd" still match.
    left = r"(?<![\w])" if folded[:1].isalnum() else ""
    right = r"(?![\w])" if folded[-1:].isalnum() else ""
    return re.compile(f"{left}{folded}{right}")


def profile_fields(profile: CVProfile) -> Iterator[tuple[str, str]]:
    """(field path, text) for every searchable value of the profile."""
    if profile.professional_summary:
        yield "professional_summary", profile.professional_summary
    for index, skill in enumerate(profile.skills):
        yield f"skills[{index}]", skill
    for index, job in enumerate(profile.work_experiences):
        title = " ".join(part for part in (job.job_title, job.company) if part)
        if title:
            yield f"work_experiences[{index}]", title
        for item_index, item in enumerate(job.responsibilities):
            yield f"work_experiences[{index}].responsibilities[{item_index}]", item
        for item_index, item in enumerate(job.achievements):
            yield f"work_experiences[{index}].achievements[{item_index}]", item
    for index, project in enumerate(profile.projects):
        if project.name:
            yield f"projects[{index}].name", project.name
        if project.description:
            yield f"projects[{index}].description", project.description
        if project.technologies:
            yield f"projects[{index}].technologies", ", ".join(project.technologies)
    for index, education in enumerate(profile.educations):
        text = " ".join(
            part
            for part in (
                education.degree,
                education.field_of_study,
                education.institution,
                education.description,
            )
            if part
        )
        if text:
            yield f"educations[{index}]", text
    for index, certification in enumerate(profile.certifications):
        text = " ".join(
            part for part in (certification.name, certification.issuer) if part
        )
        if text:
            yield f"certifications[{index}]", text
    for index, language in enumerate(profile.languages):
        yield f"languages[{index}]", " ".join(
            part for part in (language.name, language.proficiency) if part
        )
    for item in profile.provenance:
        yield f"source_text(page {item.page_number})", item.source_text


def search_cv(profile: CVProfile, terms: Iterable[str]) -> list[str]:
    """Excerpts of the CV that mention any of ``terms`` (or their aliases)."""
    patterns = [(term, _term_pattern(term)) for term in expand_terms(terms)]
    if not patterns:
        return []
    hits: list[str] = []
    seen: set[str] = set()
    for path, text in profile_fields(profile):
        folded = fold(text)
        if not any(pattern.search(folded) for _term, pattern in patterns):
            continue
        snippet = " ".join(text.split())
        if len(snippet) > SNIPPET_CHARS:
            snippet = snippet[: SNIPPET_CHARS - 1] + "…"
        key = snippet.casefold()
        if key in seen:
            continue
        seen.add(key)
        hits.append(f"{path}: {snippet}")
        if len(hits) >= MAX_HITS:
            break
    return hits


def has_skill(profile: CVProfile, skill: str) -> bool:
    """True when the profile's skill list (not just its text) names ``skill``."""
    pattern = _term_pattern(skill)
    return any(pattern.search(fold(item)) for item in profile.skills)
