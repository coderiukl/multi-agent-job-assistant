from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CVSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PersonalInformation(CVSchema):
    full_name: str | None = Field(description="Candidate's full name.")
    email: str | None = Field(description="Candidate's email address.")
    phone: str | None = Field(description="Candidate's phone number.")
    location: str | None = Field(description="Candidate's location.")
    linkedin_url: str | None = Field(description="LinkedIn profile URL.")
    github_url: str | None = Field(description="GitHub profile URL.")
    portfolio_url: str | None = Field(description="Portfolio or personal website URL.")


class WorkExperience(CVSchema):
    job_title: str | None
    company: str | None
    location: str | None
    start_date: str | None
    end_date: str | None
    is_current: bool
    responsibilities: list[str]
    achievements: list[str]


class Education(CVSchema):
    institution: str | None
    degree: str | None
    field_of_study: str | None
    start_date: str | None
    end_date: str | None
    description: str | None


class Project(CVSchema):
    name: str | None
    description: str | None
    technologies: list[str]
    url: str | None


class Certification(CVSchema):
    name: str | None
    issuer: str | None
    issue_date: str | None
    credential_url: str | None


class Language(CVSchema):
    name: str
    proficiency: str | None


class CVFieldProvenance(CVSchema):
    """Trace one important parsed value back to the uploaded document."""

    field_path: str = Field(
        pattern=(
            r"^(?:skills\[\d+\]"
            r"|work_experiences\[\d+\](?:\.(?:responsibilities|achievements)\[\d+\]"
            r"|\.[a-z_]+)?"
            r"|(?:educations|projects)\[\d+\](?:\.[a-z_]+)?"
            r"|(?:certifications|languages)\[\d+\])$"
        ),
        description=(
            "JSON-style path to a skill, work experience (or one of its "
            "responsibilities/achievements), education, project, "
            "certification, or language value."
        ),
    )
    page_number: int = Field(ge=1)
    source_text: str = Field(
        min_length=1,
        max_length=500,
        description="Short verbatim excerpt supporting the parsed value.",
    )
    confidence: float = Field(ge=0.0, le=1.0)
    extraction_method: Literal["native", "ocr"] | None = None


class CVProfile(CVSchema):
    personal_information: PersonalInformation
    professional_summary: str | None
    skills: list[str]
    work_experiences: list[WorkExperience]
    educations: list[Education]
    projects: list[Project]
    certifications: list[Certification]
    languages: list[Language]
    provenance: list[CVFieldProvenance] = Field(default_factory=list)
    needs_review: bool = Field(
        default=False,
        description=(
            "True when important fields have weak or incomplete source evidence."
        ),
    )
