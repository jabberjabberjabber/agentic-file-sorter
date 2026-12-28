"""Schemas.

The single most important design decision in this file: `FileEvidence` has no
field for "what unit does this belong to". Extraction reports evidence.
Only the coordinator, which is the only actor holding folder-level aggregates,
assigns units -- and it does so through `record_unit`, which refuses any
attribution other than the coordinator itself.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .config import CONFIG


class DocType(str, Enum):
    """Closed vocabulary. Enums, not free text, so that rolling files up into
    candidate units is a GROUP BY rather than another model call."""

    academic_paper = "academic_paper"
    manuscript_draft = "manuscript_draft"
    legal_filing = "legal_filing"
    technical_report = "technical_report"
    datasheet_spec = "datasheet_spec"
    service_manual = "service_manual"
    user_manual = "user_manual"
    invoice_receipt = "invoice_receipt"
    correspondence = "correspondence"
    form = "form"
    presentation = "presentation"
    spreadsheet_data = "spreadsheet_data"
    source_code = "source_code"
    config_or_manifest = "config_or_manifest"
    log_or_output = "log_or_output"
    notes = "notes"
    ebook = "ebook"
    scanned_page = "scanned_page"
    photograph = "photograph"
    screenshot = "screenshot"
    diagram_or_schematic = "diagram_or_schematic"
    artwork_or_render = "artwork_or_render"
    map_or_gis = "map_or_gis"
    audio_video = "audio_video"
    archive_or_installer = "archive_or_installer"
    web_page_capture = "web_page_capture"
    machine_artifact = "machine_artifact"  # caches, thumbnails, .npz, lockfiles
    blank_or_corrupt = "blank_or_corrupt"
    other = "other"


Confidence = Literal["low", "medium", "high"]


class FileEvidence(BaseModel):
    """Structured output of the vision / text extraction pass.

    Deliberately absent: unit_id, belongs_with, suggested_destination,
    is_standalone. Those are coordinator decisions.
    """

    doc_type: DocType
    subject: str = Field(
        description="One sentence on what this file is about. No hedging, no preamble."
    )
    keywords: list[str] = Field(default_factory=list)
    entities: list[str] = Field(
        default_factory=list,
        description="Proper nouns that could link this file to siblings: brands, "
        "model numbers, case numbers, authors, project names.",
    )
    dates_mentioned: list[str] = Field(default_factory=list)
    adjacency_signals: list[str] = Field(
        default_factory=list,
        description="Observable facts that might tie this file to neighbours: "
        "'page 3 of 12', 'references Binder1.pdf', 'same letterhead as sibling'. "
        "Observations only -- never a conclusion about grouping.",
    )
    anomalies: list[str] = Field(
        default_factory=list,
        description="Anything that contradicts the folder it sits in, is "
        "truncated, or looks misfiled.",
    )
    confidence: Confidence = "medium"

    @field_validator("subject")
    @classmethod
    def _cap_subject(cls, v: str) -> str:
        v = " ".join(v.split())
        return v[: CONFIG.max_subject_chars]

    @field_validator(
        "keywords", "entities", "dates_mentioned", "adjacency_signals", "anomalies"
    )
    @classmethod
    def _cap_list(cls, v: list[str]) -> list[str]:
        out, seen = [], set()
        for item in v:
            item = " ".join(str(item).split())[:80]
            k = item.lower()
            if item and k not in seen:
                seen.add(k)
                out.append(item)
        return out[: CONFIG.max_keywords]


class MemberRule(BaseModel):
    """Declarative membership. Preferred over listing 1,900 paths: it is
    re-resolvable, diffable, and costs ~30 tokens instead of ~40,000."""

    path_prefix: str | None = None
    ext: list[str] | None = None
    name_regex: str | None = None
    mtime_from: str | None = None
    mtime_to: str | None = None
    exclude_path_prefix: list[str] | None = None


class UnitRecord(BaseModel):
    """The write contract. Free-form unit *definition*, rigid unit *recording*."""

    unit_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{2,63}$")
    label: str = Field(max_length=120)
    unit_type: DocType | Literal["mixed_collection", "project", "container"]
    root: str = Field(description="Directory the unit is anchored at.")
    confidence: Confidence
    evidence: list[str] = Field(
        min_length=1,
        description="Why this is a unit. At least one item. 'looks right' is "
        "not evidence; cite an aggregate, a marker file, a temporal span, or "
        "a FileEvidence row.",
    )
    member_rule: MemberRule | None = None
    member_paths: list[str] | None = None
    suggested_destination: str | None = None
    supersedes: list[str] | None = Field(
        default=None, description="unit_ids this record replaces (splits/merges)."
    )
    notes: str | None = Field(default=None, max_length=600)

    @field_validator("evidence")
    @classmethod
    def _cap_evidence(cls, v: list[str]) -> list[str]:
        return [" ".join(s.split())[:200] for s in v][: CONFIG.max_evidence_items]


class DecisionRecord(BaseModel):
    """Audit log for sign-off. Makes 'the coordinator accepted the investigator
    verbatim' visible instead of invisible."""

    subject_ref: str = Field(description="unit_id or path the decision concerns.")
    verdict: Literal["accept", "revise", "reject", "defer"]
    rationale: str = Field(min_length=10, max_length=600)
    source: Literal["extraction", "aggregate", "user_correction", "own_reasoning"]
    changed: str | None = Field(
        default=None, description="What concretely changed vs the prior state."
    )
