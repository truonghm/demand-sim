"""HTTP operations for profiling, mapping, approval and reconciliation."""

import json
from collections import Counter
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4

import polars as pl
from fastapi import Header, Query
from pydantic import Field, TypeAdapter

from . import changes, quality
from .result_models import ChangePreviewResult, ChangeResult, PageResult, ReconciliationResult, ValidationResult
from .schema import TABLES, table_schema
from .storage import Document, Problem, Value, cached_frame, checked, items, optional, required, text_mapping, texts
from .storage import mapping as fields
from .transport import RequestModel, Result, Scope, cursor_for, cursor_offset, envelope, router


class DataProfile(RequestModel):
    """Select data versions and bound the example size."""

    inputs: changes.Inputs
    sample_size: int = Field(20, ge=1, le=100)


class ProfileUnits(RequestModel):
    """Reusable unit references."""

    conversion_version_id: UUID | None = None


class ProfileSettings(RequestModel):
    """Typed reusable decisions for mappings, grain and planning defaults."""

    mappings: dict[str, changes.Mapping] = Field(default_factory=dict)
    transformations: dict[str, list[changes.Step]] = Field(default_factory=dict)
    units: ProfileUnits | None = None
    planning: dict[str, Document] = Field(default_factory=dict)
    grain: list[str] = Field(default_factory=list)
    notes: str = ""
    example_row_refs: list[Document] = Field(default_factory=list)
    rule_set: str = "standard"


class ClientProfile(RequestModel):
    """Save a named set of reusable data decisions."""

    name: str
    settings: Document


class Revision(RequestModel):
    """Extend the current revision with changed settings."""

    base_revision: int = Field(ge=1)
    settings: Document


class ProfileCompare(RequestModel):
    """Compare incoming table signatures with a saved profile."""

    revision: int = Field(ge=1)
    incoming_versions: changes.Inputs


def _profile_extreme(value: object) -> Value:
    if isinstance(value, str | int | float | Decimal | bytes | date | time | timedelta) or value is None:
        return value
    if isinstance(value, list):
        return [_profile_extreme(item) for item in value]
    raise ValueError(f"Unsupported profile statistic of type {type(value).__name__}.")


def serial(document: Document) -> Document:
    """Convert exact values and dates to JSON strings for storage."""
    return json.loads(json.dumps(document, default=str))


@router.get("/schemas/{table}")
def schema(table: str, store: Scope, revision: int = 1) -> Result:
    """Describe the requested canonical schema revision."""
    row = required(
        store.connection.execute(
            "SELECT definition FROM schema_definition WHERE client_id = %s AND table_name = %s AND revision = %s",
            (store.client_id, table, revision),
        ).fetchone()
    )
    return envelope(fields(row["definition"]))


@router.post("/profiles")
def profile_data(body: DataProfile, store: Scope) -> Result:
    """Profile the complete input and retain a bounded row sample."""
    reports: Document = {}
    for role, identity in body.inputs.items():
        frame = store.frame(identity)
        schema = TABLES.get(store.version(identity)["table_name"])
        keys = list(schema.keys) if schema and set(schema.keys) <= set(frame.columns) else []
        duplicates = frame.filter(frame.select(keys).is_duplicated()) if keys else frame.clear()
        columns: Document = {}
        for column in frame:
            name = column.name
            populated = column.drop_nulls()
            if column.dtype == pl.String:
                populated = populated.filter(populated != "")
            count = len(populated)
            candidates = {"string": 1.0}
            if column.dtype == pl.String and count:
                for kind, dtype in {"integer": pl.Int64, "decimal": pl.Float64}.items():
                    candidates[kind] = (count - populated.cast(dtype, strict=False).null_count()) / count
                candidates["date"] = (count - populated.str.to_date("%Y-%m-%d", strict=False).null_count()) / count
            columns[name] = {
                "type": str(column.dtype),
                "null_count": len(column) - count,
                "distinct_count": populated.n_unique(),
                "minimum": _profile_extreme(populated.min()),
                "maximum": _profile_extreme(populated.max()),
                "candidate_parse_rates": candidates,
                "examples": populated.unique(maintain_order=True).head(5).to_list(),
            }
        report: Document = {
            "version_id": identity,
            "row_count": frame.height,
            "columns": columns,
            "sample_size": min(body.sample_size, frame.height),
            "examples": frame.head(body.sample_size).to_dicts(),
            "key_columns": keys,
            "duplicate_key_rows": duplicates.height,
            "duplicate_examples": duplicates.head(body.sample_size).to_dicts(),
        }
        reports[role] = report
    identity = store.create_record("data_profile", serial({"reports": reports}))
    return envelope({"reports": reports}, identity)


@router.post("/mappings")
def propose_mapping(body: changes.Proposal, store: Scope) -> Result:
    """Suggest unambiguous column bindings or reuse a saved mapping."""
    return envelope(changes.propose(store, body))


@router.post("/mappings/preview", response_model=ChangePreviewResult)
def preview_mapping(body: changes.MapPreview, store: Scope) -> Result:
    """Prepare a reproducible mapping preview."""
    result = changes.prepare(store, "mapping", body.model_dump(mode="json", exclude_none=True))
    return envelope(result, checked(result["preview_id"], str))


@router.post("/transformations/preview", response_model=ChangePreviewResult)
def preview_transformation(body: changes.TransformPreview, store: Scope) -> Result:
    """Prepare a reproducible transformation preview."""
    result = changes.prepare(store, "transformation", body.model_dump(mode="json", exclude_none=True))
    return envelope(result, checked(result["preview_id"], str))


@router.get("/changes/{change_id}")
def inspect_change(change_id: UUID, store: Scope) -> Result:
    """Read the stored preview, its review requirements and publication status."""
    change = store.record("change", str(change_id))
    return envelope({k: change[k] for k in (
        "preview_hash", "parameters", "impact", "meaning", "decisions", "applied"
    )}, str(change_id))


@router.post("/changes/{change_id}/decisions", status_code=201)
def decide(
    change_id: UUID,
    body: changes.Decision,
    store: Scope,
    x_reviewer_id: Annotated[str | None, Header()] = None,
) -> Result:
    """Record a technical or planner decision."""
    return envelope(changes.decide(store, str(change_id), body, x_reviewer_id), str(change_id))


@router.post("/changes/{change_id}/apply", status_code=201, response_model=ChangeResult)
def apply(change_id: UUID, body: changes.Apply, store: Scope) -> Result:
    """Publish a fully approved preview."""
    result = changes.publish_change(store, str(change_id), body)
    return envelope(result, checked(result["version_id"], str))


@router.get("/validation-rules")
def validation_rules(store: Scope, table: str | None = None) -> Result:
    """List the standard rule definitions and revision."""
    if table:
        table_schema(table)
    rows = store.connection.execute(
        "SELECT DISTINCT ON (code) definition FROM validation_rule WHERE client_id = %s ORDER BY code, revision DESC",
        (store.client_id,),
    ).fetchall()
    return envelope({"rules": [row["definition"] for row in rows]})


@router.post("/validations", response_model=ValidationResult)
def validate(body: quality.Validation, store: Scope) -> Result:
    """Persist and report validation issues without advancing any version."""
    input_versions = dict(body.inputs)
    preview_output_hash = None
    target = None
    declared_preview_keys = None
    frames = store.frames(input_versions)
    if body.preview_id:
        preview = store.record("change", body.preview_id)
        parameters = dict(fields(preview["parameters"]))
        mapping = fields(parameters.get("mapping", parameters))
        target = checked(mapping["target"], str)
        if mapping.get("keys") is not None:
            declared_preview_keys = texts(mapping["keys"])
        input_versions = {**text_mapping(parameters["inputs"]), **input_versions}
        frames = store.frames(input_versions)
        frames[target], _, _ = changes.calculate_preview(store, checked(preview["kind"], str), parameters)
        preview_output_hash = changes.output_hash(frames[target])
    if not frames:
        raise Problem(422, "no_validation_input", "Select input versions or a change preview.")
    versions = {role: store.version(version) for role, version in input_versions.items()}
    raw_tables = {role for role, version in versions.items() if version["manifest"]["raw"]}
    if target is not None:
        raw_tables.discard(target)
    raw_dialects = {
        role: fields(versions[role]["manifest"]["settings"].get("read_settings", {})) for role in raw_tables
    }
    version_keys: dict[str, list[str] | None] = {
        role: version["manifest"].get("keys") for role, version in versions.items()
    }
    if target is not None and declared_preview_keys is not None:
        version_keys[target] = declared_preview_keys
    issues, blocked = quality.validate_frames(
        frames, body, raw_tables=raw_tables, raw_dialects=raw_dialects, version_keys=version_keys
    )
    counts = dict(Counter(checked(item["code"], str) for item in issues))
    issues_table = pl.DataFrame(
        {"code": [item["code"] for item in issues], "issue": [json.dumps(item, default=str) for item in issues]},
        schema={"code": pl.String, "issue": pl.String},
    )
    key = f"{store.client_id}/validations/{uuid4()}.parquet"
    checksum, _ = store.write_frame(issues_table, key)
    record: Document = {
        "inputs": input_versions,
        "preview_id": body.preview_id,
        "preview_output_hash": preview_output_hash,
        "input_hashes": {role: version["sha256"] for role, version in versions.items()},
        "mode": body.mode,
        "settings": body.settings,
        "blocking": bool(issues or blocked),
        "object_key": key,
        "sha256": checksum,
        "blocked_rules": blocked,
        "counts": counts,
        "rule_set": body.rule_set,
        "rule_revisions": {code: 1 for code in quality.RULES},
        "blocking_versions": sorted(
            {input_versions[checked(item["table"], str)] for item in issues if item["table"] in input_versions}
        )
        if not body.preview_id
        else [],
    }
    identity = store.create_record("validation", serial(record))
    affected = {
        (item["table"], json.dumps(ref or item["key"], sort_keys=True, default=str))
        for item in issues
        for ref in items(item["source_row_refs"] or [None])
    }
    skipped = [
        {"code": code, "reason": reason}
        for code, reason, applicable in (
            ("E11", "The selected mode does not append periods.", body.mode == "append"),
            ("E09", "The selection contains no mapped supply routes.", "map_supply_route" in set(frames) - raw_tables),
            (
                "E10",
                "The selection contains no mapped distributor allocations.",
                "map_distributor_allocation" in set(frames) - raw_tables,
            ),
            (
                "E07",
                "The selection has no mapped product references.",
                any(
                    "product_id" in frame.columns
                    for name, frame in frames.items()
                    if name not in raw_tables and name != "dim_product"
                ),
            ),
        )
        if not applicable
    ]
    result = envelope(
        {
            "counts": counts,
            "blocked_rules": blocked,
            "skipped_rules": skipped,
            "affected_row_count": len(affected),
            "issues": issues[:20],
        },
        identity,
    )
    result.open_items = [
        *blocked,
        *[
            {
                "code": item["code"],
                "table": item["table"],
                "key": item["key"],
                "effect": item["affected_operation"],
                "required_input": item["suggested_resolution"],
            }
            for item in issues[:20]
            if item["category"] == "meaning"
        ],
    ]
    return result


@router.get("/validations/{validation_id}/issues", response_model=PageResult)
def issues(
    validation_id: UUID,
    store: Scope,
    code: str | None = None,
    cursor: str | None = None,
    limit: int = Query(50, ge=1, le=500),
) -> Result:
    """Read complete issue records, with optional filtering by rule code."""
    identity = str(validation_id)
    resource = f"{identity}:{code}"
    report = store.record("validation", identity)
    frame = cached_frame(store.bucket, checked(report["object_key"], str), checked(report["sha256"], str))
    if code:
        frame = frame.filter(pl.col("code") == code)
    offset = cursor_offset(cursor, resource)
    rows = [json.loads(item) for item in frame.slice(offset, limit)["issue"]]
    return envelope({"rows": rows, "next_cursor": cursor_for(resource, offset + limit, frame.height)}, identity)


@router.post("/control-totals", status_code=201)
def control(body: quality.Control, store: Scope) -> Result:
    """Save an independent planning control."""
    contract = table_schema(body.table_name)
    fields = set((*contract.keys, *contract.required, *contract.optional))
    if body.measure not in fields or set(body.filters) - fields:
        raise Problem(422, "unknown_control_field", "A control field is absent from the selected schema.")
    quality.end_date(body.period)
    data = body.model_dump(mode="json")
    identity = store.create_record("control", data)
    return envelope(data, identity)


@router.post("/reconciliations", response_model=ReconciliationResult)
def reconcile(body: quality.Reconciliation, store: Scope) -> Result:
    """Check control totals at the selected dimensions and valuation basis."""
    return envelope(quality.reconcile(store, body))


def _profile_snapshot(settings: Document, store: Scope) -> Document:
    from .compute import SETTINGS

    profile = ProfileSettings.model_validate(settings)
    if profile.units and profile.units.conversion_version_id:
        version = store.version(str(profile.units.conversion_version_id))
        if version["table_name"] != "map_unit_conversion":
            raise Problem(
                422, "wrong_conversion_table", "The saved conversion reference must be a mapped conversion table."
            )
    for kind, defaults in profile.planning.items():
        if kind not in SETTINGS or set(defaults) - SETTINGS[kind].model_fields.keys():
            raise Problem(422, "invalid_profile_settings", f"Unknown planning operation or setting in {kind}.")
        model = SETTINGS[kind]
        model_fields = model.model_fields
        for name, value in defaults.items():
            field = model_fields[name]
            annotation = field.rebuild_annotation()
            TypeAdapter(annotation).validate_python(value)
        if all(not field.is_required() or name in defaults for name, field in model_fields.items()):
            model.model_validate(defaults)
    signatures = {}
    approvals = {}
    for table, raw in fields(settings.get("mappings", {})).items():
        mapping = changes.Mapping.model_validate(raw)
        if mapping.target != table:
            raise Problem(422, "profile_mapping_target", f"The saved mapping does not target {table}.")
        matching = store.connection.execute(
            """SELECT document FROM record WHERE client_id = %s AND kind = 'change'
               AND document->>'kind' = 'mapping' AND document->'applied' <> 'null'::jsonb
               AND document->'parameters'->'mapping'->>'dataset_name' = %s
               ORDER BY created_at DESC""",
            (store.client_id, mapping.dataset_name),
        ).fetchall()
        approved = next(
            (
                document
                for document in (fields(item["document"]) for item in matching)
                if changes.Mapping.model_validate(fields(document["parameters"])["mapping"]).model_dump(
                    exclude_none=True
                )
                == mapping.model_dump(exclude_none=True)
            ),
            None,
        )
        if approved is None:
            raise Problem(
                403, "unapproved_profile_mapping", f"Apply an approved preview of the mapping for {table} first."
            )
        approved_inputs = text_mapping(fields(approved["parameters"])["inputs"])
        mapped_version = fields(approved["applied"])["version_id"]
        source_id = approved_inputs.get("source")
        if source_id:
            source = store.version(source_id)
            signatures[table] = {
                "columns": source["column_types"],
                "headers": source["manifest"]["settings"].get("headers", []),
                "source_version_id": str(source["id"]),
                "mapped_version_id": mapped_version,
            }
        else:
            signatures[table] = {
                "input_versions": approved_inputs,
                "mapped_version_id": mapped_version,
            }
        approvals[table] = {"preview_hash": approved["preview_hash"], "decisions": approved["decisions"]}
    return {
        "source_signatures": signatures,
        "approvals": approvals,
        "rule_revisions": {code: 1 for code in quality.RULES},
    }


@router.post("/client-profiles", status_code=201)
def create_profile(body: ClientProfile, store: Scope) -> Result:
    """Create the first immutable client profile revision."""
    try:
        snapshot = _profile_snapshot(body.settings, store)
    except ValueError as error:
        raise Problem(422, "invalid_profile_settings", str(error), "settings") from error
    revision = {"name": body.name, "settings": body.settings, "revision": 1, **snapshot}
    identity = store.create_record("profile", {"revisions": [revision]})
    return envelope(revision, identity)


@router.get("/client-profiles/{profile_id}")
def read_profile(profile_id: UUID, store: Scope, revision: int | None = Query(None, ge=1)) -> Result:
    """Read a pinned or current client profile revision."""
    return envelope(changes.profile_revision(store, str(profile_id), revision), str(profile_id))


@router.post("/client-profiles/{profile_id}/revisions", status_code=201)
def revise_profile(profile_id: UUID, body: Revision, store: Scope) -> Result:
    """Append a revision after a stale-head check."""
    identity = str(profile_id)
    profile = store.record("profile", identity, lock=True)
    revisions = items(profile["revisions"])
    last = fields(revisions[-1])
    if last["revision"] != body.base_revision:
        raise Problem(409, "stale_profile", "The current profile revision has advanced.")
    settings = {**fields(last["settings"]), **body.settings}
    try:
        snapshot = _profile_snapshot(settings, store)
    except ValueError as error:
        raise Problem(422, "invalid_profile_settings", str(error), "settings") from error
    revision = {**last, "settings": settings, "revision": body.base_revision + 1, **snapshot}
    profile["revisions"] = [*revisions, revision]
    store.update_record("profile", identity, profile)
    return envelope(revision, identity)


@router.post("/client-profiles/{profile_id}/compare")
def compare_profile(profile_id: UUID, body: ProfileCompare, store: Scope) -> Result:
    """Report bindings affected by incoming source drift."""
    profile = changes.profile_revision(store, str(profile_id), body.revision)
    saved = fields(profile["settings"])
    result: Document = {}
    for table, version in body.incoming_versions.items():
        from .schema import parse

        mapping = fields(fields(saved.get("mappings", {})).get(table, {}))
        columns = store.version(version)["column_types"]
        signature = fields(fields(profile.get("source_signatures", {})).get(table, {}))
        prior_columns = {
            name: kind for name, kind in fields(signature.get("columns", {})).items() if not name.startswith("_source_")
        }
        bindings = [changes.Binding.model_validate(raw) for raw in items(mapping.get("columns", []))]
        expected = set(prior_columns or {binding.source: binding.type for binding in bindings})
        actual = {name for name in columns if not name.startswith("_source_")}
        mapped_id = optional(signature.get("mapped_version_id"), str)
        mapped = store.frame(mapped_id) if mapped_id else None
        incoming = store.frame(version)
        new_values: dict[str, list[Value]] = {}
        parsing = {}
        periods = {}
        source_id = optional(signature.get("source_version_id"), str)
        old_source = store.frame(source_id) if source_id else None
        for binding in bindings:
            if binding.source not in incoming.columns:
                continue
            before_failures, after_failures = 0, 0
            incoming_dates = []
            for source, previous in ((old_source, True), (incoming, False)):
                if source is None or binding.source not in source.columns:
                    continue
                for value in source[binding.source]:
                    try:
                        interpreted = parse(
                            value,
                            binding.type,
                            format=binding.format,
                            thousands=binding.thousands,
                            decimal=binding.decimal,
                        )
                        if not previous and binding.target == "date" and isinstance(interpreted, date):
                            incoming_dates.append(interpreted)
                    except Problem:
                        if previous:
                            before_failures += 1
                        else:
                            after_failures += 1
            if before_failures or after_failures:
                parsing[binding.target] = {
                    "saved_unparseable": before_failures,
                    "incoming_unparseable": after_failures,
                    "declared_type": binding.type,
                }
            if incoming_dates and mapped_id and mapped is not None and "date" in mapped.columns:
                version_meta = store.version(mapped_id)
                head = required(
                    store.connection.execute(
                        "SELECT current_version_id FROM dataset WHERE id = %s AND client_id = %s",
                        (version_meta["dataset_id"], store.client_id),
                    ).fetchone()
                )
                latest = store.frame(str(head["current_version_id"]))["date"].max()
                if not isinstance(latest, date):
                    raise ValueError("The accepted history requires a closing date.")
                periods = {
                    "accepted_last_date": latest,
                    "incoming_first_date": min(incoming_dates),
                    "incoming_last_date": max(incoming_dates),
                    "incoming_before_accepted_close": sum(day < checked(latest, date) for day in incoming_dates),
                }
        for name in ("product_id", "customer_id", "distributor_id", "unit"):
            source = next((binding.source for binding in bindings if binding.target == name), None)
            if mapped is not None and name in mapped.columns and source is not None and source in incoming.columns:
                if name == "unit":
                    previous = set(old_source[source].drop_nulls().unique()) if old_source is not None else set()
                else:
                    previous = set(mapped[name].drop_nulls().unique())
                new_values[name] = [
                    _profile_extreme(value)
                    for value in incoming[source].drop_nulls().unique().sort()
                    if value not in previous
                ]
        result[table] = {
            "new_columns": sorted(actual - expected),
            "missing_columns": sorted(expected - actual),
            "type_changes": {
                name: {"before": prior_columns[name], "after": columns[name]}
                for name in actual.intersection(prior_columns)
                if prior_columns[name] != columns[name]
            },
            "new_values": new_values,
            "missing_historical_references": new_values.get("product_id", []),
            "parseability": parsing,
            "periods": periods,
            "affected_steps": [
                step
                for step in map(fields, items(mapping.get("transformations", [])))
                if set(texts(step.get("columns", []))) - actual
            ],
        }
    return envelope({"tables": result}, str(profile_id))
