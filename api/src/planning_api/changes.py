"""Mapping, transformation previews and scoped approvals."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping as FieldMapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

import polars as pl
from pydantic import Field, model_validator

from .derived import Derivation, derive
from .operation_models import PARAMETERS
from .schema import DTYPES, field_type, parse, table_schema, version_keys
from .storage import (
    Document,
    Problem,
    Store,
    Value,
    checked,
    fingerprint,
    items,
    json_document,
    optional,
    text_mapping,
    texts,
)
from .storage import mapping as fields
from .transport import RequestModel

type Inputs = dict[str, str]


class ProfileRef(RequestModel):
    """Pin one immutable client profile revision."""

    profile_id: str
    revision: int = Field(ge=1)


class Binding(RequestModel):
    """Bind one internal source column to a canonical typed field."""

    source: str
    target: str
    type: Literal["string", "integer", "decimal", "date", "boolean", "json", "string_list"]
    format: str | None = None
    thousands: str | None = None
    decimal: str = "."


class Step(RequestModel):
    """One approved operation and its explicit parameters."""

    operation: str
    columns: list[str] = Field(default_factory=list)
    parameters: Document = Field(default_factory=dict)
    predicate: Document = Field(default_factory=dict)

    @model_validator(mode="after")
    def parameters_match_operation(self) -> "Step":
        """Reject unknown operations and malformed operation parameters."""
        model = PARAMETERS.get(self.operation)
        if model is None:
            raise ValueError(f"Unknown transformation {self.operation}.")
        model.model_validate(self.parameters)
        if (
            self.operation
            in {
                "set_value",
                "cast",
                "parse_date",
                "parse_number",
                "trim",
                "normalize_empty",
                "fill_down",
                "split",
                "combine",
                "deduplicate",
                "aggregate",
                "convert_currency",
            }
            and not self.columns
        ):
            raise ValueError(f"{self.operation} requires selected columns.")
        return self


class Mapping(RequestModel):
    """Ordered typed bindings and optional transformations."""

    target: str
    dataset_name: str | None = None
    part: str | None = None
    source_grain: list[str] = Field(default_factory=list)
    keys: list[str] = Field(default_factory=list)
    columns: list[Binding] = Field(default_factory=list)
    transformations: list[Step] = Field(default_factory=list)
    profile: ProfileRef | None = None
    derivation: Derivation | None = None

    @model_validator(mode="after")
    def prohibit_delivery_steps(self) -> "Mapping":
        """Reserve delivery changes for the validated delivery protocol."""
        if any(step.operation in {"append", "replace_period"} for step in self.transformations):
            raise ValueError("An append or replacement requires a transformation preview against the accepted history.")
        if self.keys and self.target != "fact_forecast" and tuple(self.keys) != table_schema(self.target).keys:
            raise ValueError(f"{self.target} uses the model's fixed keys.")
        if self.target == "fact_forecast" and self.keys:
            version_keys(self.target, self.keys)
        return self


class Proposal(RequestModel):
    """Ask for bindings for a raw part and known target."""

    inputs: Inputs
    target: str
    profile: ProfileRef | None = None
    derivation: Derivation | None = None


class MapPreview(RequestModel):
    """Preview a mapping against its pinned input versions."""

    inputs: Inputs
    mapping: Mapping


class TransformPreview(RequestModel):
    """Preview ordered changes to existing planning data."""

    inputs: Inputs
    target: str
    steps: list[Step] = Field(min_length=1)


class Decision(RequestModel):
    """Approve or reject the exact preview in the selected scope."""

    decision: Literal["approve", "reject"]
    scope: Literal["technical", "meaning"]
    notes: str
    preview_hash: str


class Apply(RequestModel):
    """Apply an approved change against an expected parent."""

    preview_hash: str
    expected_parent_id: str | None


def profile_revision(store: Store, identity: str, revision: int | None) -> Document:
    """Resolve a profile revision or its current head."""
    profile = store.record("profile", identity)
    revisions = items(profile["revisions"])
    if revision is None:
        return dict(fields(revisions[-1]))
    if revision < 1 or revision > len(revisions):
        raise Problem(404, "unknown_revision", "The selected profile revision does not exist.")
    return dict(fields(revisions[revision - 1]))


def _column_key(text: str) -> str:
    return "".join(char.lower() for char in text if char.isalnum())


def propose(store: Store, body: Proposal) -> Document:
    """Find unambiguous bindings against the target schema."""
    table = table_schema(body.target)
    if body.derivation:
        mapping = Mapping(target=body.target, derivation=body.derivation)
        return {
            "mapping": mapping.model_dump(mode="json", exclude_none=True),
            "unmet_dependencies": [],
            "dependency_report": dependency_report(body.target, body.inputs),
        }
    if "source" not in body.inputs:
        raise Problem(422, "missing_source", "Select a raw source version or a registered derivation.", "inputs")
    source = store.version(body.inputs["source"])
    source_columns = source["column_types"]
    manifest = source["manifest"]["settings"]
    headers = manifest.get("headers", [{"id": name, "heading": name} for name in source_columns])
    by_heading: defaultdict[str, list[str]] = defaultdict(list)
    for column in map(fields, items(headers)):
        by_heading[_column_key(checked(column["heading"], str))].append(checked(column["id"], str))
    if body.profile:
        saved = profile_revision(store, body.profile.profile_id, body.profile.revision)
        saved_mapping = fields(fields(saved["settings"]).get("mappings", {})).get(body.target)
        if saved_mapping:
            saved_document: Document = {
                **fields(saved_mapping),
                "profile": body.profile.model_dump(),
                "part": manifest.get("part"),
            }
            missing = [
                binding["source"]
                for binding in map(fields, items(saved_document["columns"]))
                if binding["source"] not in source_columns
            ]
            return {
                "mapping": saved_document,
                "unmet_dependencies": missing,
                "dependency_report": dependency_report(body.target, body.inputs),
            }
    bindings = []
    unresolved = []
    dialect = fields(manifest.get("read_settings", {}))
    for target in (*table.keys, *table.required, *table.optional):
        matches = by_heading[_column_key(target)]
        if len(matches) == 1:
            kind = field_type(target)
            bindings.append(
                Binding(
                    source=matches[0],
                    target=target,
                    type=kind,
                    decimal=checked(dialect.get("decimal", "."), str) if kind in {"decimal", "integer"} else ".",
                    thousands=optional(dialect.get("thousands"), str) if kind in {"decimal", "integer"} else None,
                )
            )
        elif matches or target not in table.optional:
            unresolved.append({"column": target, "matches": matches})
    mapping = Mapping(
        target=body.target,
        part=optional(manifest.get("part"), str),
        keys=list(table.keys),
        columns=bindings,
        source_grain=[item.source for item in bindings if item.target in table.keys],
    )
    return {
        "mapping": mapping.model_dump(exclude_none=True),
        "unmet_dependencies": unresolved,
        "dependency_report": dependency_report(body.target, body.inputs),
        "unmapped": [name for name in source_columns if name not in {binding.source for binding in bindings}],
    }


def dependency_report(target: str, inputs: Inputs) -> list[Document]:
    """List dependencies and the calculations affected by missing references."""
    dependencies = (
        ("dim_product", "product attributes and unit normalization"),
        ("map_unit_conversion", "non-base unit conversion"),
        ("dim_facility", "facility attributes and role validation"),
        ("fact_stock_snapshot", "opening stock projection"),
        ("fact_product_value", "valuation"),
        ("map_supply_route", "order sourcing"),
    )
    return [
        {
            "target": target,
            "input": role,
            "affected_operation": operation,
            "status": "selected" if role in inputs else "unavailable",
        }
        for role, operation in dependencies
    ]


def _convert_units(frame: pl.DataFrame, references: dict[str, pl.DataFrame], target: str) -> pl.DataFrame:
    if "dim_product" not in references or "map_unit_conversion" not in references:
        raise Problem(422, "conversion_dependencies", "Unit conversion requires product and conversion tables.")
    products = {row["product_id"]: row["base_unit"] for row in references["dim_product"].to_dicts()}
    factors = {}
    for row in references["map_unit_conversion"].to_dicts():
        key = row["product_id"], row["unit"]
        if key in factors or row["base_units_per_unit"] <= 0:
            raise Problem(422, "ambiguous_conversion", f"Expected one positive conversion for {key}.")
        factors[key] = row["base_units_per_unit"]
    normalized = []
    for row in frame.iter_rows(named=True):
        product = row["product_id"]
        base = products.get(product)
        destination = base if target == "base" else target
        source_factor = Decimal(1) if row["unit"] == base else factors.get((product, row["unit"]))
        target_factor = Decimal(1) if destination == base else factors.get((product, destination))
        if base is None or source_factor is None or target_factor is None:
            raise Problem(422, "missing_conversion", f"Missing unit conversion for {product} and {row['unit']}.")
        quantity = row["quantity"]
        normalized.append(
            (
                quantity * source_factor / target_factor if quantity is not None else None,
                destination,
                quantity,
                row["unit"],
                source_factor / target_factor,
            )
        )
    normalized_frame = pl.DataFrame(
        normalized,
        orient="row",
        schema=[
            ("quantity", DTYPES["decimal"]),
            ("unit", pl.String),
            ("_source_quantity", DTYPES["decimal"]),
            ("_source_unit", pl.String),
            ("_conversion_factor", DTYPES["decimal"]),
        ],
    )
    return frame.with_columns(*normalized_frame.get_columns())


def _predicate(frame: pl.DataFrame, predicate: FieldMapping[str, Value]) -> pl.Expr:
    clauses = []
    for name, value in predicate.items():
        if name not in frame.columns:
            raise Problem(422, "unknown_predicate_column", f"The selected table has no {name} column.")
        clauses.append(pl.col(name).eq_missing(parse(value, field_type(name))))
    return pl.all_horizontal(*clauses) if clauses else pl.lit(True)


def _replace_products(frame: pl.DataFrame, refs: dict[str, pl.DataFrame], at: date) -> pl.DataFrame:
    if "map_product_replacement" not in refs:
        raise Problem(422, "replacement_dependencies", "Select an approved product replacement table.")
    indexed = {}
    for row in refs["map_product_replacement"].iter_rows(named=True):
        if not row["effective_from"] <= at <= (row.get("effective_to") or date.max):
            continue
        if row["old_product_id"] in indexed or row["quantity_factor"] <= 0:
            raise Problem(
                422, "ambiguous_replacement", "Product replacements require one positive active factor per predecessor."
            )
        indexed[row["old_product_id"]] = (row["new_product_id"], row["quantity_factor"])
    output = []
    for row in frame.iter_rows(named=True):
        original = current = row["product_id"]
        factor, visited = Decimal(1), set()
        while current in indexed:
            if current in visited:
                raise Problem(422, "replacement_cycle", f"Active replacement links contain a cycle for {original}.")
            visited.add(current)
            successor, rate = indexed[current]
            factor *= rate
            current = successor
        output.append(
            {
                **row,
                "product_id": current,
                "quantity": row["quantity"] * factor,
                "_source_product_id": original,
                "_replacement_factor": factor,
            }
        )
    return pl.DataFrame(
        output,
        infer_schema_length=None,
        schema_overrides={
            **dict(frame.schema),
            "_source_product_id": pl.String,
            "_replacement_factor": DTYPES["decimal"],
        },
    )


def _convert_currency(
    frame: pl.DataFrame, refs: dict[str, pl.DataFrame], target: str, columns: list[str]
) -> pl.DataFrame:
    if "ref_exchange_rate" not in refs:
        raise Problem(422, "missing_exchange_rates", "Select the effective exchange rate table.")
    money_fields = {
        "gross_value",
        "net_value",
        "closing_value",
        "sales_in_value",
        "sales_out_value",
        "amount",
        "amount_per_unit",
        "amount_per_base_unit",
        "cost_per_base_unit",
        "cost_per_unit_day",
        "handling_per_received_unit",
    }
    if set(columns) - money_fields:
        raise Problem(422, "invalid_currency_columns", "Select canonical monetary columns for currency conversion.")
    unselected = money_fields.intersection(frame.columns) - set(columns)
    if (
        unselected
        and frame.filter(
            pl.col("currency").ne_missing(target)
            & pl.any_horizontal(*(pl.col(name).is_not_null() for name in unselected))
        ).height
    ):
        raise Problem(
            422, "partial_currency_conversion", "Convert every populated monetary field that shares the row currency."
        )
    rates: defaultdict[tuple[str, str], list[Document]] = defaultdict(list)
    for row in refs["ref_exchange_rate"].iter_rows(named=True):
        rates[row["from_currency"], row["to_currency"]].append(row)
    output = []
    for row in frame.iter_rows(named=True):
        currency = row["currency"]
        if all(row[column] is None for column in columns):
            output.append(row)
            continue
        if currency == target:
            rate = Decimal(1)
        else:
            active = [
                item
                for item in rates[currency, target]
                if checked(item["effective_from"], date)
                <= row["date"]
                <= checked(item.get("effective_to") or date.max, date)
            ]
            rate = active[0]["rate"] if len(active) == 1 else None
            if not isinstance(rate, Decimal | int | float) or rate <= 0:
                raise Problem(
                    422, "invalid_exchange_rate", f"Select one positive exchange rate for {currency} to {target}."
                )
        output.append(
            {
                **row,
                "currency": target,
                "_source_currency": currency,
                "_exchange_rate": rate,
                **{column: row[column] * rate if row[column] is not None else None for column in columns},
                **{f"_source_{column}": row[column] for column in columns},
            }
        )
    return pl.DataFrame(
        output,
        infer_schema_length=None,
        schema_overrides={
            **dict(frame.schema),
            "_source_currency": pl.String,
            "_exchange_rate": DTYPES["decimal"],
            **{f"_source_{column}": DTYPES["decimal"] for column in columns},
        },
    )


def _aggregate(frame: pl.DataFrame, step: Step) -> pl.DataFrame:
    keys = texts(step.parameters["group_by"])
    measures = step.columns
    if not keys or not measures:
        raise Problem(422, "invalid_aggregation", "Select grouping keys and sum measures.")
    for name in ("unit", "currency"):
        if name in frame.columns and name not in keys:
            counts = frame.group_by(*keys).agg(pl.col(name).n_unique().alias("_units"))
            if counts.filter(pl.col("_units") > 1).height:
                raise Problem(422, "mixed_units", f"Normalize or group by {name} before summing.")
    sources = [name for name in frame.columns if name.startswith("_source_")]
    return frame.group_by(*keys, maintain_order=True).agg(
        *[
            pl.when(pl.col(name).null_count() == 0).then(pl.col(name).sum()).otherwise(None).alias(name)
            for name in measures
        ],
        *([pl.struct(sources).alias("_source_membership")] if sources else []),
    )


def _totals(frame: pl.DataFrame) -> Document:
    """Summarize comparable amounts without mixing units or currencies."""
    totals: Document = {}
    for measure, basis in (("quantity", "unit"), ("gross_value", "currency"), ("net_value", "currency")):
        if not {measure, basis} <= set(frame.columns) or not frame.schema[measure].is_numeric():
            totals[measure] = {"status": "unavailable"}
            continue
        groups = frame.group_by(basis).agg(
            pl.col(measure).null_count().alias("missing"),
            pl.col(measure).sum().alias("total"),
        )
        totals[measure] = {
            str(row[basis]): {
                "status": "unavailable" if row["missing"] or row[basis] is None else "available",
                "total": None if row["missing"] or row[basis] is None else str(row["total"]),
            }
            for row in groups.iter_rows(named=True)
        }
    return totals


def _step(frame: pl.DataFrame, refs: dict[str, pl.DataFrame], step: Step) -> tuple[pl.DataFrame, int]:
    absent = set(step.columns) - set(frame.columns)
    if absent:
        raise Problem(422, "unknown_transformation_columns", f"Unknown selected columns: {', '.join(sorted(absent))}.")
    scoped_ops = {
        "convert_units",
        "convert_currency",
        "replace_products",
        "split",
        "combine",
        "deduplicate",
        "aggregate",
        "derive_value",
    }
    if step.predicate and step.operation in scoped_ops:
        indexed = frame.with_row_index("_change_order")
        condition = _predicate(indexed, step.predicate)
        selected = indexed.filter(condition)
        if selected.is_empty():
            return frame, 0
        changed, count = _step(selected, refs, step.model_copy(update={"predicate": {}}))
        combined = pl.concat([indexed.filter(~condition), changed], how="diagonal_relaxed")
        return combined.sort("_change_order", nulls_last=True, maintain_order=True).drop("_change_order"), count
    if step.predicate and step.operation in {"append", "rename"}:
        raise Problem(422, "unsupported_scope", f"{step.operation} requires a whole-table operation.")
    if step.operation == "convert_units":
        output = _convert_units(frame, refs, checked(step.parameters["target_unit"], str))
        changed = output.filter(pl.col("_source_unit") != pl.col("unit")).height
    elif step.operation == "set_value":
        condition = _predicate(frame, step.predicate)
        expressions = []
        for column in step.columns:
            value = parse(step.parameters["value"], field_type(column))
            expressions.append(
                pl.when(condition)
                .then(pl.lit(value, dtype=frame.schema[column]))
                .otherwise(pl.col(column))
                .alias(column)
            )
        changed = frame.filter(condition).height
        output = frame.with_columns(*expressions)
    elif step.operation == "append":
        output = pl.concat([frame, refs["incoming"]], how="diagonal_relaxed")
        changed = 0
    elif step.operation == "replace_period":
        start = date.fromisoformat(checked(step.parameters["start_date"], str))
        end = date.fromisoformat(checked(step.parameters["end_date"], str))
        if end < start:
            raise Problem(422, "invalid_replacement_scope", "The period ends before it starts.")
        predicate = fields(step.parameters.get("predicate", {}))
        if step.predicate and step.predicate != predicate:
            raise Problem(422, "replacement_scope_mismatch", "Specify the replacement predicate in its parameters.")
        selected = _predicate(frame, predicate) & pl.col("date").is_between(start, end)
        incoming = refs["incoming"]
        incoming_scope = _predicate(incoming, predicate) & pl.col("date").is_between(start, end)
        if incoming.filter(~incoming_scope).height:
            raise Problem(422, "replacement_scope_mismatch", "Replacement data has rows outside the declared scope.")
        changed = frame.filter(selected).height
        output = pl.concat([frame.filter(~selected), incoming], how="diagonal_relaxed")
    elif step.operation == "replace_products":
        output = _replace_products(frame, refs, date.fromisoformat(checked(step.parameters["as_of"], str)))
        changed = output.filter(pl.col("product_id") != pl.col("_source_product_id")).height
    elif step.operation == "convert_currency":
        output = _convert_currency(frame, refs, checked(step.parameters["target_currency"], str), step.columns)
        changed = output.filter(pl.col("currency") != pl.col("_source_currency")).height
    elif step.operation == "aggregate":
        output = _aggregate(frame, step)
        changed = 0
    elif step.operation == "split":
        targets = texts(step.parameters["targets"])
        if len(step.columns) != 1 or not targets:
            raise Problem(422, "invalid_split", "Select one source column and at least one target column.")
        parts = pl.col(step.columns[0]).str.split_exact(checked(step.parameters["separator"], str), len(targets) - 1)
        output = frame.with_columns(
            *(parts.struct.field(f"field_{index}").alias(field) for index, field in enumerate(targets))
        )
        changed = frame.height
    elif step.operation == "combine":
        output = frame.with_columns(
            pl.concat_str(step.columns, separator=checked(step.parameters["separator"], str)).alias(
                checked(step.parameters["target"], str)
            )
        )
        changed = frame.height
    elif step.operation == "derive_value":
        from .derived import derive_amounts

        output = derive_amounts(frame, refs, step.parameters)
        changed = frame.height
    elif step.operation == "filter":
        output = frame.filter(_predicate(frame, step.predicate))
        changed = 0
    elif step.operation == "deduplicate":
        output = frame.unique(subset=step.columns, keep="first", maintain_order=True)
        changed = 0
    elif step.operation in {"trim", "normalize_empty", "fill_down", "rename", "cast", "parse_number", "parse_date"}:
        if step.operation == "rename":
            output = frame.rename(text_mapping(step.parameters["names"]))
            return output, frame.height
        condition = _predicate(frame, step.predicate)
        expressions = []
        for column in step.columns:
            value = pl.col(column)
            if step.operation == "trim":
                changed_value = value.str.strip_chars()
            elif step.operation == "normalize_empty":
                changed_value = pl.when(value.is_in(texts(step.parameters["tokens"]))).then(None).otherwise(value)
            elif step.operation == "fill_down":
                changed_value = value.forward_fill()
            else:
                kind = checked(
                    step.parameters.get("type") or ("date" if step.operation == "parse_date" else "decimal"), str
                )
                changed_value = value.map_elements(
                    lambda item: parse(
                        item,
                        kind,
                        format=optional(step.parameters.get("format"), str),
                        thousands=optional(step.parameters.get("thousands"), str),
                        decimal=checked(step.parameters.get("decimal", "."), str),
                    ),
                    return_dtype=DTYPES[kind],
                )
                value = value.cast(DTYPES[kind], strict=False)
            expressions.append(pl.when(condition).then(changed_value).otherwise(value).alias(column))
        output = frame.with_columns(*expressions)
        changed = frame.filter(condition).height
    else:
        raise Problem(422, "unknown_transformation", f"No transformation is registered for {step.operation}.")
    return output, changed


def _distinct_changes(before: pl.DataFrame, after: pl.DataFrame) -> int:
    """Count changed row pairs once, with additions and removals counted separately."""
    fields = sorted({name for name in (*before.columns, *after.columns) if not name.startswith("_source_")})
    if not fields:
        return 0
    before, after = (
        frame.with_columns(
            *(pl.lit(None, dtype=other.schema[name]).alias(name) for name in fields if name not in frame.columns)
        )
        for frame, other in ((before, after), (after, before))
    )
    unchanged = sum((Counter(before.select(fields).hash_rows()) & Counter(after.select(fields).hash_rows())).values())
    return min(before.height - unchanged, after.height - unchanged)


def _resolve_parse_failures(frame: pl.DataFrame) -> pl.DataFrame:
    """Preserve original parse evidence and remove only successfully repaired cells."""
    if "_source_parse_failures" not in frame.columns:
        return frame
    active = []
    for row in frame.iter_rows(named=True):
        remaining = []
        for failure in json.loads(row["_source_parse_failures"] or "[]"):
            column = failure["column"]
            if row.get(column) is None:
                remaining.append(failure)
                continue
            try:
                parse(row[column], failure["type"])
            except Problem:
                remaining.append(failure)
        active.append(json.dumps(remaining) if remaining else None)
    expressions: list[pl.Series | pl.Expr] = [pl.Series("_source_parse_failures", active, dtype=pl.String)]
    if "_source_original_parse_failures" not in frame.columns:
        expressions.append(pl.col("_source_parse_failures").alias("_source_original_parse_failures"))
    return frame.with_columns(*expressions)


def calculate_preview(
    store: Store,
    kind: str,
    parameters: Document,
) -> tuple[pl.DataFrame, Document, bool]:
    """Recompute a preview from immutable inputs and typed operations."""
    body = MapPreview.model_validate(parameters) if kind == "mapping" else TransformPreview.model_validate(parameters)
    frames = store.frames(body.inputs)
    if isinstance(body, MapPreview) and body.mapping.derivation is not None:
        target = body.mapping.target
        steps = body.mapping.transformations
        frame = frames.get("source", pl.DataFrame())
        output = derive(target, frames, body.mapping.derivation, source_grain=body.mapping.source_grain)
        meaning = body.mapping.derivation.method != "calendar" or bool(steps)
    elif isinstance(body, MapPreview):
        mapping = body.mapping
        target = mapping.target
        if "source" not in frames:
            raise Problem(422, "missing_source", "Select the raw source version.", "inputs")
        frame = frames["source"]
        table = table_schema(target)
        by_target = {binding.target: binding for binding in mapping.columns}
        if len(by_target) != len(mapping.columns):
            raise Problem(422, "duplicate_binding", "A target column may only have one binding.")
        produces = {
            name
            for step in mapping.transformations
            if step.operation == "derive_value"
            for name in (
                ("quantity",)
                if step.parameters["operation"] == "quantity_from_value"
                else (checked(step.parameters["amount_column"], str),)
            )
        }
        declared_keys = version_keys(target, mapping.keys)
        missing = [name for name in (*declared_keys, *table.required) if name not in by_target and name not in produces]
        if missing:
            raise Problem(422, "missing_binding", f"Required columns lack bindings: {', '.join(missing)}.")
        expressions = []
        failures: defaultdict[int, list[Document]] = defaultdict(list)
        for name, binding in by_target.items():
            if binding.source not in frame.columns:
                raise Problem(422, "unknown_source_column", f"The source has no {binding.source} column.")
            if binding.type != field_type(name):
                raise Problem(422, "wrong_binding_type", f"{name} requires {field_type(name)}.")
            parsed = []
            for index, value in enumerate(frame[binding.source]):
                try:
                    parsed.append(
                        parse(
                            value,
                            binding.type,
                            format=binding.format,
                            thousands=binding.thousands,
                            decimal=binding.decimal,
                        )
                    )
                except Problem as error:
                    if error.code != "invalid_cell":
                        raise
                    failures[index].append({"column": name, "bad_value": value, "type": binding.type})
                    parsed.append(None)
            expressions.append(pl.Series(name, parsed, dtype=DTYPES[binding.type]))
        source_meta = store.version(body.inputs["source"])["manifest"]["settings"]
        output = frame.select([name for name in frame.columns if name.startswith("_source_")]).with_columns(
            *expressions,
            pl.lit(source_meta.get("import_id"), dtype=pl.String).alias("_source_import_id"),
            pl.lit(source_meta.get("part"), dtype=pl.String).alias("_source_part"),
        )
        if failures:
            output = output.with_columns(
                pl.Series(
                    "_source_parse_failures",
                    [json.dumps(failures[index]) if index in failures else None for index in range(frame.height)],
                    dtype=pl.String,
                )
            )
        steps = mapping.transformations
        meaning = any(
            step.operation != "convert_units" or step.parameters.get("target_unit") != "base" for step in steps
        )
    else:
        target = body.target
        frame = frames[target]
        output = frame
        steps = body.steps
        protected = [step for step in steps if step.operation in {"append", "replace_period"}]
        if protected and len(steps) != 1:
            raise Problem(
                422, "delivery_must_be_exact", "An append or period replacement must contain exactly one delivery step."
            )
        meaning = any(
            step.operation
            in {
                "set_value",
                "append",
                "replace_period",
                "replace_products",
                "normalize_empty",
                "fill_down",
                "filter",
                "deduplicate",
                "convert_currency",
            }
            for step in steps
        )
    before_transformations = output
    for step in steps:
        output, _ = _step(output, frames, step)
    if steps:
        output = _resolve_parse_failures(output)
    if target == "fact_demand" and any(step.operation == "replace_products" for step in steps):
        contract = table_schema(target)
        if output.select(contract.keys).is_duplicated().any():
            if "observed" not in output.columns:
                raise Problem(422, "missing_observed_mask", "Demand replacements require observed coverage flags.")
            keys = list(contract.keys)
            currency = ["currency"] if "currency" in output.columns else []
            measures = [name for name in ("quantity", "gross_value", "net_value") if name in output.columns]
            totals = _aggregate(output, Step(operation="aggregate", columns=measures, parameters={"group_by": keys}))
            flags = output.group_by(keys).agg(pl.col("observed").any(), *(pl.col(name).first() for name in currency))
            output = totals.join(flags, on=keys, validate="1:1")
    changed = _distinct_changes(before_transformations, output) if steps else 0
    base_keys = (
        body.mapping.keys
        if isinstance(body, MapPreview) and body.mapping.keys
        else (
            store.version(body.inputs[target])["manifest"].get("keys", []) if isinstance(body, TransformPreview) else []
        )
    )
    keys = [key for key in version_keys(target, base_keys) if key in output.columns]
    if (
        any(step.operation in {"append", "replace_period"} for step in steps)
        and output.select(keys).is_duplicated().any()
    ):
        raise Problem(
            422, "duplicate_delivery_key", "This delivery introduces duplicate keys in the final planning version."
        )
    if keys:
        output = output.sort(keys, maintain_order=True)
    impact: Document = {
        "rows_before": frame.height,
        "rows_after": output.height,
        "changed": changed,
        "added": max(0, output.height - frame.height),
        "removed": max(0, frame.height - output.height),
        "totals_before": _totals(frame),
        "totals_after": _totals(output),
    }
    if any(step.operation == "aggregate" for step in steps):
        impact["merged"] = impact["removed"]
        impact["removed"] = 0
    if any(step.operation == "replace_period" for step in steps):
        added = frames["incoming"].height
        impact.update({"removed": frame.height + added - output.height, "added": added})
    if "_source_parse_failures" in output.columns:
        impact["parse_failure_rows"] = output["_source_parse_failures"].drop_nulls().len()
    if "_source_quantity" in output.columns and "_conversion_factor" in output.columns:
        comparable = output.select(
            "unit", (pl.col("_source_quantity") * pl.col("_conversion_factor")).alias("quantity")
        )
        impact["base_quantity_before"] = _totals(comparable)["quantity"]
    if target == "map_distributor_allocation" and isinstance(body, TransformPreview):
        selection = {key: value for key, value in steps[-1].predicate.items() if key in {"product_id", "customer_id"}}
        impact["allocation_total_after"] = str(output.filter(_predicate(output, selection))["share_pct"].sum())
        if "fact_sales_out" in frames:
            sales_before = fields(_totals(frames["fact_sales_out"])["quantity"])
            sales_after = fields(_totals(frames.get("fact_sales_out", output))["quantity"])
            deltas = {
                unit: Decimal(checked(fields(sales_after[unit])["total"], str)) - Decimal(checked(item["total"], str))
                for unit, value in sales_before.items()
                for item in (fields(value),)
                if item["status"] == "available"
            }
            if len(deltas) == 1:
                impact["sales_quantity_delta"] = str(next(iter(deltas.values())))
            impact["sales_quantity_delta_by_unit"] = {unit: str(value) for unit, value in deltas.items()}
    if isinstance(body, TransformPreview) and steps[-1].predicate:
        matched = output.filter(_predicate(output, steps[-1].predicate)).head(20).to_dicts()
        impact["matched_examples"] = json.loads(json.dumps(matched, default=str))
    return output, impact, meaning


def output_hash(frame: pl.DataFrame) -> str:
    """Hash all output values and their types in deterministic row order."""
    return fingerprint({"schema": {name: str(dtype) for name, dtype in frame.schema.items()}, "rows": frame.rows()})


def prepare(store: Store, kind: str, parameters: Document) -> Document:
    """Persist the exact proposed change and immutable output fingerprint."""
    output, impact, meaning = calculate_preview(store, kind, parameters)
    inputs = text_mapping(parameters["inputs"])
    from .quality import Validation, validate_frames

    mapping = fields(parameters["mapping"]) if parameters.get("mapping") else None
    target = checked(mapping["target"] if mapping else parameters["target"], str)
    before_role = "source" if mapping else target
    references = {role: identity for role, identity in inputs.items() if role not in {before_role, target, "incoming"}}
    frames = store.frames(references)
    manifests = {role: store.version(identity)["manifest"] for role, identity in references.items()}
    raw = {role for role, manifest in manifests.items() if manifest["raw"]}
    before = {}
    before_keys = None
    dialects: dict[str, FieldMapping[str, Value]] = {}
    if before_role in inputs:
        source = store.version(inputs[before_role])["manifest"]
        before[target] = store.frame(inputs[before_role])
        before_keys = source.get("keys")
        if source["raw"]:
            dialects[target] = fields(source["settings"].get("read_settings", {}))
    baseline, blocked_before = validate_frames(
        {**frames, **before},
        Validation(),
        raw_tables=raw | dialects.keys(),
        raw_dialects=dialects,
        version_keys={target: before_keys},
        validation_scope={target},
    )
    after_keys = (texts(mapping.get("keys", [])) or None) if mapping else before_keys
    proposed, blocked_after = validate_frames(
        {**frames, target: output},
        Validation(),
        raw_tables=raw,
        version_keys={target: after_keys},
        validation_scope={target},
    )
    counts_before, counts_after = (
        dict(Counter(checked(item["code"], str) for item in records)) for records in (baseline, proposed)
    )
    impact["validation_counts"] = {"before": counts_before, "after": counts_after}
    impact["validation_examples"] = json.loads(
        json.dumps(
            {
                "before": baseline[:20],
                "after": proposed[:20],
                "blocked_before": blocked_before,
                "blocked_after": blocked_after,
            },
            default=str,
        )
    )
    input_hashes = {role: store.version(identity)["sha256"] for role, identity in inputs.items()}
    preview = {
        "kind": kind,
        "parameters": parameters,
        "input_hashes": input_hashes,
        "settings_hash": fingerprint(parameters),
        "output_hash": output_hash(output),
        "impact": impact,
        "meaning": meaning,
        "decisions": [],
        "applied": None,
    }
    preview["preview_hash"] = fingerprint(
        {name: preview[name] for name in ("input_hashes", "settings_hash", "output_hash")}
    )
    identity = store.create_record("change", preview)
    return {
        "preview_id": identity,
        "preview_hash": preview["preview_hash"],
        "input_hashes": input_hashes,
        "settings_hash": preview["settings_hash"],
        "output_hash": preview["output_hash"],
        "impact": impact,
        "preview": output.head(20).to_dicts(),
    }


def decide(store: Store, identity: str, decision: Decision, reviewer: str | None) -> Document:
    """Record a decision by a reviewer with the required stored role."""
    preview = store.record("change", identity, lock=True)
    if decision.preview_hash != preview["preview_hash"]:
        raise Problem(409, "stale_preview", "The preview hash does not match.")
    role = store.connection.execute(
        "SELECT role FROM reviewer WHERE client_id = %s AND name = %s",
        (store.client_id, reviewer),
    ).fetchone()
    if role is None or role["role"] != decision.scope:
        raise Problem(403, "reviewer_role", "The reviewer lacks the selected approval role.")
    if preview["applied"] is not None:
        raise Problem(409, "already_applied", "The change was already published.")
    entry = {
        **decision.model_dump(),
        "reviewer": reviewer,
        "role": role["role"],
        "timestamp": datetime.now(UTC).isoformat(),
    }
    preview["decisions"] = [*items(preview["decisions"]), entry]
    store.update_record("change", identity, preview)
    return entry


def publish_change(store: Store, identity: str, body: Apply) -> Document:
    """Require approval and publish the same output against its pinned parent."""
    preview = store.record("change", identity, lock=True)
    if body.preview_hash != preview["preview_hash"]:
        raise Problem(409, "stale_preview", "The preview hash does not match.")
    parameters = dict(fields(preview["parameters"]))
    kind = checked(preview["kind"], str)
    inputs = text_mapping(parameters["inputs"])
    mapping = fields(parameters["mapping"]) if parameters.get("mapping") else None
    target = checked(mapping["target"] if mapping else parameters["target"], str)
    parent = None if mapping else inputs[target]
    if body.expected_parent_id != parent:
        raise Problem(409, "stale_parent", "The parent version does not match the preview.")
    if preview["applied"] is not None:
        return dict(fields(preview["applied"]))
    decisions = [fields(item) for item in items(preview["decisions"])]
    approvals = {checked(item["scope"], str) for item in decisions if item["decision"] == "approve"}
    if (
        "technical" not in approvals
        or (preview["meaning"] and "meaning" not in approvals)
        or any(item["decision"] == "reject" for item in decisions)
    ):
        raise Problem(403, "approval_required", "The preview requires approval in all applicable scopes.")
    output, impact, _ = calculate_preview(store, kind, parameters)
    if output_hash(output) != preview["output_hash"]:
        raise Problem(409, "changed_output", "The output no longer matches the approved preview.")
    if any(
        store.version(identity)["sha256"] != fields(preview["input_hashes"])[role] for role, identity in inputs.items()
    ):
        raise Problem(409, "changed_input", "An input no longer matches the approved preview.")
    for step in map(fields, items(parameters.get("steps", []))):
        if step["operation"] in {"append", "replace_period"}:
            step_parameters = fields(step["parameters"])
            validation = store.record("validation", checked(step_parameters["validation_id"], str))
            validation_inputs = text_mapping(validation["inputs"])
            validation_settings = fields(validation["settings"])
            incoming = inputs["incoming"]
            if (
                validation["mode"] != step["operation"]
                or validation_inputs.get(target) != incoming
                or validation_inputs.get("history") != parent
                or validation["blocking"]
                or validation.get("preview_id")
                or validation.get("preview_output_hash")
            ):
                raise Problem(
                    422, "append_validation", "The validation must pass for the same incoming and prior versions."
                )
            if any(
                store.version(version)["sha256"] != fields(validation.get("input_hashes", {})).get(role)
                for role, version in validation_inputs.items()
            ):
                raise Problem(
                    422, "delivery_validation_inputs", "The validated input checksums must match the selected versions."
                )
            if target == "fact_sales_out":
                from .quality import delivery_unit_issues

                products = validation_inputs.get("dim_product")
                if not products or store.version(products)["manifest"]["raw"]:
                    raise Problem(
                        422,
                        "delivery_base_units",
                        "Validate against mapped product base units before applying the delivery.",
                    )
                unit_issues = delivery_unit_issues(
                    store.frame(checked(parent, str)), store.frame(incoming), store.frame(products)
                )
                if unit_issues:
                    raise Problem(
                        422,
                        "delivery_base_units",
                        "Both selected sales versions must use product base units.",
                        details=unit_issues[:20],
                    )
            if (
                target == "fact_sales_out"
                and step["operation"] == "append"
                and (
                    validation_settings.get("frequency", "month") != "month"
                    or validation_settings.get("group_by", ["customer_id", "product_id", "unit"])
                    != ["customer_id", "product_id", "unit"]
                )
            ):
                raise Problem(
                    422,
                    "delivery_validation_grain",
                    "Validate sales append by customer, product, base unit and calendar month.",
                )
            if step["operation"] == "replace_period" and any(
                validation_settings.get(name, default) != step_parameters.get(name, default)
                for name, default in (("start_date", None), ("end_date", None), ("predicate", {}))
            ):
                raise Problem(
                    422, "replacement_validation_scope", "The replacement scope must match its approved validation."
                )
            reconciliations = store.connection.execute(
                """SELECT document FROM record WHERE client_id = %s AND kind = 'reconciliation'
                   AND document->>'version_id' = %s AND document->>'status' = 'reconciled'""",
                (store.client_id, incoming),
            ).fetchall()
            if not any(
                all(validation_inputs.get(role) == version for role, version in fields(item["inputs"]).items())
                and item.get("normalization_product_version_id") in (None, validation_inputs.get("dim_product"))
                for item in (fields(row["document"]) for row in reconciliations)
            ):
                raise Problem(
                    422,
                    "append_reconciliation",
                    "Reconcile the incoming version against the same validated references.",
                )
    declared = (
        texts(mapping.get("keys", [])) if mapping else store.version(checked(parent, str))["manifest"].get("keys")
    )
    published = store.publish(
        output,
        target,
        kind,
        parent=parent,
        inputs=inputs,
        settings=json_document(parameters),
        name=optional(mapping.get("dataset_name"), str) if mapping else None,
        keys=list(version_keys(target, declared)),
    )
    result: Document = {**published, "impact": impact}
    preview["applied"] = result
    store.update_record("change", identity, preview)
    return result
