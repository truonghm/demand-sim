"""Typed parameters for registered planning data changes."""

from datetime import date
from typing import Literal

from pydantic import Field

from .storage import JsonDocument, JsonValue
from .transport import RequestModel


class SetValue(RequestModel):
    """Set selected fields to a supplied value."""

    value: JsonValue


class Units(RequestModel):
    """Convert into base units or an explicitly selected unit."""

    target_unit: str


class Currency(RequestModel):
    """Convert selected monetary amounts into a named currency."""

    target_currency: str


class Delivery(RequestModel):
    """Pin the validation of the exact incoming delivery."""

    validation_id: str


class ReplacementPeriod(Delivery):
    """Declare the dates and additional filters for replacement."""

    start_date: date
    end_date: date
    predicate: JsonDocument = Field(default_factory=dict)


class Replacements(RequestModel):
    """Select a planning date for effective product replacements."""

    as_of: date


class Aggregation(RequestModel):
    """Group measures by explicit target keys."""

    group_by: list[str] = Field(min_length=1)


class Split(RequestModel):
    """Split text at a separator into the named columns."""

    separator: str = Field(min_length=1)
    targets: list[str] = Field(min_length=1)


class Combine(RequestModel):
    """Join ordered text columns using a separator."""

    separator: str
    target: str


class Dialect(RequestModel):
    """Validated parser parameters for date and number conversions."""

    type: Literal["string", "integer", "decimal", "date", "boolean", "json", "string_list"] | None = None
    format: str | None = None
    thousands: str | None = None
    decimal: str = "."


class Rename(RequestModel):
    """Explicit source to target names."""

    names: dict[str, str]


class EmptyTokens(RequestModel):
    """The exact tokens to interpret as missing."""

    tokens: list[str] = Field(min_length=1)


class ValueDerivation(RequestModel):
    """Use the effective price for one specific amount column."""

    amount_column: Literal["gross_value", "net_value"]
    operation: Literal["quantity_from_value", "value_from_quantity"]
    facility_column: str = "facility_id"


PARAMETERS = {
    "set_value": SetValue,
    "convert_units": Units,
    "convert_currency": Currency,
    "append": Delivery,
    "replace_period": ReplacementPeriod,
    "replace_products": Replacements,
    "aggregate": Aggregation,
    "split": Split,
    "combine": Combine,
    "cast": Dialect,
    "parse_date": Dialect,
    "parse_number": Dialect,
    "rename": Rename,
    "normalize_empty": EmptyTokens,
    "derive_value": ValueDerivation,
    "trim": RequestModel,
    "filter": RequestModel,
    "deduplicate": RequestModel,
    "fill_down": RequestModel,
}
