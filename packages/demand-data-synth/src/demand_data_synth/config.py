"""Working defaults for the clean Vietnamese beverage supply chain scenario."""

from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal, NamedTuple

_REFERENCE_DIR: Final = Path(__file__).resolve().parent / "reference"
VIETNAM_ADMIN_UNITS_PATH: Final = _REFERENCE_DIR / "vietnam_administrative_units.csv"
VIETNAM_PROVINCE_MAPPING_PATH: Final = _REFERENCE_DIR / "vietnam_province_mapping.csv"


class Province(StrEnum):
    """Province codes from vietnam_administrative_units.csv, including leading zeros."""

    HO_CHI_MINH = "79"
    DONG_NAI = "75"
    HA_NOI = "01"


class Distributor(NamedTuple):
    """Sales territory in order of priority, starting with the primary province."""

    code: str
    ownership: Literal["company-owned", "independent"]
    territories: tuple[Province, ...]


FACTORY_COUNT: Final = 1
CENTRAL_WAREHOUSE_COUNT: Final = 1
DISTRIBUTORS: Final = (
    Distributor("A", "company-owned", (Province.HO_CHI_MINH, Province.DONG_NAI)),
    Distributor("B", "independent", (Province.DONG_NAI, Province.HO_CHI_MINH)),
    Distributor("C", "company-owned", (Province.HA_NOI,)),
    Distributor("D", "independent", (Province.HA_NOI,)),
)

# A delivery location can source different SKUs from different sets of distributors.
DISTRIBUTORS_PER_LOCATION_SKU: Final = (1, 2)


class Locations(NamedTuple):
    """Number of delivery locations in each province."""

    ho_chi_minh: int
    dong_nai: int
    ha_noi: int


class CustomerGroup(NamedTuple):
    """A chain shares one account. With no chain, each location has its own account."""

    channel: Literal["MT", "GT", "HoReCa"]
    subchannel: str
    chain: str | None
    locations: Locations


CUSTOMER_GROUPS: Final = (
    CustomerGroup("MT", "Supermarket", "A", Locations(4, 3, 3)),
    CustomerGroup("MT", "Supermarket", "B", Locations(3, 2, 3)),
    CustomerGroup("MT", "Supermarket", "C", Locations(3, 2, 0)),
    CustomerGroup("MT", "Convenience store", "D", Locations(4, 2, 4)),
    CustomerGroup("GT", "Independent retailer", None, Locations(6, 5, 5)),
    CustomerGroup("HoReCa", "Restaurant", None, Locations(3, 2, 3)),
    CustomerGroup("HoReCa", "Hotel", None, Locations(2, 1, 2)),
)


class ProductRange(NamedTuple):
    """Each volume in milliliters defines one SKU within a branded range."""

    subcategory: str
    brand: str
    name: str
    volumes_ml: tuple[int, ...]


CATEGORY: Final = "Beverages"
PRODUCT_RANGES: Final = (
    ProductRange("Ready-to-drink tea", "A", "Green tea", (350, 500, 1000)),
    ProductRange("Ready-to-drink tea", "A", "Lemon tea", (350, 500)),
    ProductRange("Ready-to-drink tea", "B", "Green tea", (350, 500)),
    ProductRange("Ready-to-drink tea", "B", "Peach tea", (350, 500)),
    ProductRange("Fruit juice", "A", "Orange", (250, 1000)),
    ProductRange("Fruit juice", "C", "Orange", (250, 500, 1000)),
    ProductRange("Fruit juice", "C", "Apple", (250, 1000)),
    ProductRange("Fruit juice", "C", "Mango", (250, 1000)),
    ProductRange("Bottled water", "B", "Still water", (500, 1500)),
    ProductRange("Bottled water", "D", "Still water", (500, 1500)),
    ProductRange("Bottled water", "D", "Sparkling water", (330, 500)),
)

# These are options. Each SKU will need its own packaging and unit conversions.
CONTAINER_TYPES: Final = ("PET bottle", "Glass bottle", "Paper carton")
SELLING_UNITS: Final = ("unit", "multipack", "carton")
UNITS_PER_MULTIPACK: Final = (4, 6)
UNITS_PER_CARTON: Final = (6, 12, 24)
SHELF_LIFE_DAYS: Final = (180, 270, 365)

SKU_COUNTS_BY_DEMAND_PATTERN: Final = {
    "stable": 5,
    "seasonal": 5,
    "growing": 4,
    "declining": 3,
    "intermittent": 3,
    "new": 2,
    "discontinued": 2,
}

# Local business dates and deterministic historical inputs.
DEFAULT_SEED: Final = 42
START_DATE: Final = date(2022, 1, 1)
HISTORY_END_DATE: Final = date(2025, 12, 31)
INCOMING_START_DATE: Final = date(2026, 1, 1)
INCOMING_END_DATE: Final = date(2026, 3, 31)
END_DATE: Final = INCOMING_END_DATE
HOLDOUT_START: Final = date(2025, 1, 1)
LAUNCH_DATES: Final = (date(2023, 4, 1), date(2024, 7, 1))
LAST_SELLING_DATES: Final = (date(2023, 9, 30), date(2024, 9, 30))
TET_DATES: Final = (
    date(2022, 2, 1), date(2023, 1, 22), date(2024, 2, 10), date(2025, 1, 29), date(2026, 2, 17),
)
TET_WINDOW: Final = (-3, 2)
OTHER_HOLIDAYS: Final = ((1, 1), (4, 30), (5, 1), (9, 2))
WEEKDAY_FACTORS: Final = (0.9, 0.9, 1.0, 1.0, 1.15, 1.2, 0.8)
HOLIDAY_FACTORS: Final = {"Tet": 0.35, "Public holiday": 0.7, "": 1.0}
SEASONAL_FACTORS: Final = {
    Province.HO_CHI_MINH: (0.65, 0.7, 1.0, 1.6, 1.8, 1.65, 1.4, 1.1, 0.9, 0.8, 0.7, 0.65),
    Province.DONG_NAI: (0.7, 0.75, 1.1, 1.5, 1.75, 1.6, 1.3, 1.0, 0.9, 0.8, 0.75, 0.7),
    Province.HA_NOI: (0.45, 0.5, 0.65, 1.0, 1.5, 1.9, 2.0, 1.8, 1.3, 0.85, 0.6, 0.45),
}
CHANNEL_SIZE: Final = {"MT": 1.5, "GT": 0.8, "HoReCa": 1.0}
CHANNEL_PREFERENCE: Final = {
    "MT": {"Ready-to-drink tea": 1.2, "Fruit juice": 1.1, "Bottled water": 0.9},
    "GT": {"Ready-to-drink tea": 1.1, "Fruit juice": 0.8, "Bottled water": 1.1},
    "HoReCa": {"Ready-to-drink tea": 0.85, "Fruit juice": 1.2, "Bottled water": 1.25},
}
BASE_ORDER_PROBABILITY: Final = 0.11
POPULARITY_RANGE: Final = (0.75, 1.3)
LOCATION_SIZE_RANGE: Final = (0.75, 1.25)
ORDER_PACK_RANGE: Final = (1, 3)
SELLING_UNIT_WEIGHTS: Final = (1, 3, 6)
ASSORTMENT_PROBABILITY: Final = 0.68
SHARED_SOURCE_PROBABILITY: Final = 0.45
PRIMARY_SOURCE_SHARE: Final = 65
INTERMITTENT_FACTOR: Final = 0.18
ANNUAL_GROWTH: Final = 1.3
ANNUAL_DECLINE: Final = 0.76
PROMOTION_DAYS: Final = 10
PROMOTION_MONTHS: Final = (5, 8, 11)
PROMOTION_PROBABILITY: Final = 0.08
PROMOTION_UPLIFT_PCT: Final = 50
LOOKBACK_DAYS: Final = 28
DISTRIBUTOR_LEAD_DAYS: Final = (2, 2, 4, 4)
FACTORY_LEAD_DAYS: Final = 7


class InventorySettings(NamedTuple):
    """Periodic review settings and initial demand estimates in base units."""

    review_period_days: int
    safety_stock_days: int
    coverage_days: int
    minimum_order_quantity: int
    order_multiple: int
    initial_daily_demand: int
    initial_stock_days: int


DISTRIBUTOR_POLICY: Final = InventorySettings(5, 4, 12, 24, 24, 16, 16)
WAREHOUSE_POLICY: Final = InventorySettings(7, 5, 18, 120, 120, 64, 24)
