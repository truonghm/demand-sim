"""Public response bodies for the planning HTTP routes."""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from .storage import Document
from .transport import ResultFields


class VersionData(BaseModel):
    """References and schema for one published table version."""

    dataset_id: UUID
    version_id: UUID
    row_count: int
    schema_: dict[str, str] = Field(alias="schema")


class VersionResult(ResultFields):
    """A table was published."""

    data: VersionData


class PublishedChange(VersionData):
    """The resulting version and its approved change impact."""

    impact: Document


class ChangeResult(ResultFields):
    """A change was applied to a table version."""

    data: PublishedChange


class ImportPartData(BaseModel):
    """A part available within a published import."""

    name: str
    headers: list[Document] = Field(default_factory=list)
    row_count: int | None = None
    sample_rows: list[Document] = Field(default_factory=list)
    warnings: list[Document] = Field(default_factory=list)
    visibility: str | None = None
    column_metadata: str | None = None


class ImportData(BaseModel):
    """Metadata for the original import bytes and its readable parts."""

    original_name: str
    sha256: str
    format: Literal["csv", "xlsx", "xls", "mdb", "accdb"]
    parts: list[ImportPartData]
    read_settings: Document


class ImportResult(ResultFields):
    """Metadata for a new import."""

    data: ImportData


class PageData(BaseModel):
    """A stable page of rows or findings."""

    rows: list[Document]
    next_cursor: str | None
    schema_: dict[str, str] | None = Field(None, alias="schema")


class PageResult(ResultFields):
    """A page of version rows or validation findings."""

    data: PageData


class VersionLine(BaseModel):
    """The history entry for a committed version."""

    id: UUID
    parent_id: UUID | None
    operation: str
    row_count: int
    created_at: datetime


class VersionListData(BaseModel):
    """The dataset head and a page of version history."""

    current_version_id: UUID
    versions: list[VersionLine]
    next_cursor: str | None


class VersionListResult(ResultFields):
    """A dataset's current version and history."""

    data: VersionListData


class ChangePreviewData(BaseModel):
    """Fingerprint and impact of a reproducible change before approval."""

    preview_id: UUID
    preview_hash: str
    input_hashes: dict[str, str]
    settings_hash: str
    output_hash: str
    impact: Document
    preview: list[Document]


class ChangePreviewResult(ResultFields):
    """An isolated change awaiting a decision."""

    data: ChangePreviewData


class ValidationData(BaseModel):
    """Counts and bounded examples from selected validation rules."""

    counts: dict[str, int]
    blocked_rules: list[Document]
    skipped_rules: list[Document]
    affected_row_count: int
    issues: list[Document]


class ValidationResult(ResultFields):
    """A completed validation, which can contain failures."""

    data: ValidationData


class ControlCheck(BaseModel):
    """An audited control result at the supplied unit or currency."""

    control_id: UUID
    actual: Decimal | None
    expected: Decimal
    delta: Decimal | None
    matching_row_count: int
    status: Literal["passed", "failed", "unresolved"]
    passed: bool
    contributing_keys: list[Document]


class ReconciliationData(BaseModel):
    """Reported status and independently auditable checks."""

    status: Literal["reconciled", "unreconciled", "no_controls"]
    checks: list[ControlCheck]
    internal_checks: list[Document]


class ReconciliationResult(ResultFields):
    """A reconciliation against the requested control totals."""

    data: ReconciliationData


class ManifestData(BaseModel):
    """Versions and their pinned provenance for one completed calculation."""

    run_id: UUID
    inputs: dict[str, UUID]
    settings: Document
    tables: dict[str, VersionData]
    diagnostics: Document
    package_versions: dict[str, str] | None = None


class ManifestResult(ResultFields):
    """A calculation published one or more result tables."""

    data: ManifestData


class JobData(BaseModel):
    """Durable state of one job and its latest attempt."""

    kind: str
    status: Literal["queued", "running", "succeeded", "failed"]
    attempt: int
    created_at: datetime
    started_at: datetime | None
    heartbeat_at: datetime | None
    finished_at: datetime | None
    error: Document | None


class JobResult(ResultFields):
    """The current state of a queued calculation."""

    data: JobData


class Scenario(BaseModel):
    """Pinned scope, settings and metrics for one successful simulation."""

    run_id: UUID
    inputs: dict[str, UUID]
    settings: Document
    metrics: dict[str, Decimal | None]


class ComparisonData(BaseModel):
    """Side-by-side scenario results and candidate minus baseline differences."""

    baseline: Scenario
    candidate: Scenario
    changed_settings: dict[str, Document]
    deltas: dict[str, Decimal | None]


class ComparisonResult(ResultFields):
    """Two compatible scenario manifests and their differences."""

    data: ComparisonData
