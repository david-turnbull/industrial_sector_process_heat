#!/usr/bin/env python3
from __future__ import annotations

import argparse
import math
from collections import defaultdict
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

DATA_ID = "AGG_INDUSTRY_HEAT_001"
DATASET_VERSION = "v3"
SOURCE_ID = "NRCAN_NEUD_AGG_INDUSTRY"
SECTOR_LABEL = "I"
SECTOR_NAME = "Industry"
DEFAULT_SHARE_OPERATOR = "e"
DEFAULT_EFFICIENCY = 1.0
USE_SPLIT_DEMAND_COMMODITIES = True

# The source CSV contains historical rows. For the model, only the 2023
# agg-sector industry values are used as the baseline.
BASELINE_YEAR = 2023
MODEL_PERIODS = [2025, 2030, 2035, 2040, 2045, 2050]
EXTRA_TIME_PERIODS: list[int] = []

# Existing capacity is calculated from the 2023 baseline demand split by PH/NPH.
# Example: existing capacity = 2023 PH demand / 0.8.
EXISTING_CAPACITY_UTILIZATION = 0.8
EXISTING_CAPACITY_VINTAGE = BASELINE_YEAR

# Edit these values to scale the 2023 demand into each model period.
# Example: 2030 demand = 2023 demand * DEMAND_MULTIPLIER_BY_PERIOD[2030].
#
# For v4, the model periods end at 2045, but the demand multipliers are shifted
# forward: 2025 uses the 2030 multiplier, 2030 uses the 2035 multiplier, etc.
DEMAND_MULTIPLIER_BY_PERIOD: dict[int, float] = {
    2025: 1.00,
    2030: 1.00,
    2035: 1.00,
    2040: 1.00,
    2045: 1.00,
    2050: 1.00,
}

# Maps output model period -> demand multiplier period.
# v3 keeps the current behaviour. v4 shifts demand forward by one model step.
DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD: dict[int, int] = {
    2025: 2025,
    2030: 2030,
    2035: 2035,
    2040: 2040,
    2045: 2045,
    2050: 2050,
}

MODEL_CONFIGS: dict[str, dict[str, Any]] = {
    "v3": {
        "model_periods": [2025, 2030, 2035, 2040, 2045, 2050],
        "extra_time_periods": [2055],
        "demand_multiplier_source_period_by_model_period": {
            2025: 2025,
            2030: 2030,
            2035: 2035,
            2040: 2040,
            2045: 2045,
            2050: 2050,
        },
    },
    "v4": {
        "model_periods": [2025, 2030, 2035, 2040, 2045],
        "extra_time_periods": [],
        "demand_multiplier_source_period_by_model_period": {
            2025: 2030,
            2030: 2035,
            2035: 2040,
            2040: 2045,
            2045: 2050,
        },
    },
}

# Region cleanup rules applied immediately after reading the source data.
# BCT is harmonized to BC in all output tables, and ATL/CA rows are removed.
REGION_RENAMES: dict[str, str] = {"BCT": "BC"}
REGIONS_TO_EXCLUDE: set[str] = {"ATL", "CA"}

INDUSTRIES: dict[str, dict[str, Any]] = {
    "Construction": {"code": "CONSTRUCTION", "ph_fraction": 0.0},
    "Pulp and Paper": {"code": "PULP", "ph_fraction": 1.0},
    "Smelting and Refining": {"code": "SMELTING", "ph_fraction": 1.0},
    "Petroleum Refining": {"code": "REFINING", "ph_fraction": 1.0},
    "Cement": {"code": "CEMENT", "ph_fraction": 1.0},
    "Chemicals": {"code": "CHEMICALS", "ph_fraction": 0.34},
    "Iron and Steel": {"code": "STEEL", "ph_fraction": 1.0},
    "Other Manufacturing": {"code": "OTHER_MANUFACTURING", "ph_fraction": 1.0},
    "Forestry": {"code": "FORESTRY", "ph_fraction": 0.0},
    "Mining, Quarrying, Oil and Gas Extraction": {
        "code": "MINING",
        "ph_fraction": 1.0,
    },
}

FUEL_COMMODITIES: dict[str, str] = {
    "Coal": "I_coal",
    "Coke and Coke Oven Gas": "I_coke",
    "Diesel Fuel Oil, Light Fuel Oil and Kerosene": "I_dsl",
    "Electricity": "I_elc",
    "Heavy Fuel Oil": "I_hfo",
    "LPG and Gas Plant NGL": "I_ngl",
    "Natural Gas": "I_ng",
    "Other1": "I_other",
    "Other2": "I_other",
    "Still Gas and Petroleum Coke": "I_pcoke",
    "Wood Waste and Pulping Liquor": "I_wood",
}

ELECTRICITY_FUELS = {"Electricity"}

GRADE_SPLIT_BY_REGION_INDUSTRY_FUEL: dict[tuple[str, str, str], dict[str, float]] = {
    ("*", "*", "*"): {"high": 1 / 3, "med": 1 / 3, "low": 1 / 3},
    ("AB", "Pulp and Paper", "*") : {"high": 0.06, "med": 0.57, "low": 0.37},
    ("*", "Pulp and Paper", "*") : {"high": 0.06, "med": 0.57, "low": 0.37},
    ("*", "Pulp and Paper", "Diesel Fuel Oil, Light Fuel Oil and Kerosene"):{"high": 0.63, "med": 0.0, "low": 0.37},
    ("*","Smelting and Refining", "Natural Gas"):{"high": 0.0, "med": 0.25, "low": 0.75},
    ("*","Smelting and Refining", "*"):{"high": 1.0, "med": 0.0, "low": 0.0},
    ("*", "Petroleum Refining", "Natural Gas"):{"high": 0.0, "med": 0.0, "low": 1},
    ("SK", "Petroleum Refining", "Natural Gas"):{"high": 0.0, "med": 0.042680051, "low": 0.957319949},
    ("*", "Petroleum Refining", "*"):{"high": 0.0, "med": 1.0, "low": 0.0},
    ("*", "Iron and Steel", "*"):{"high": 0.9, "med": 0.09, "low": 0.01},
    ("*", "Other Manufacturing", "*"):{"high": 0.35, "med": 0.45, "low": 0.2},
    ("*", "Mining, Quarrying, Oil and Gas Extraction", "Natural Gas") :{"high": 0.0, "med":0.0, "low": 1.0},
    ("*", "Mining, Quarrying, Oil and Gas Extraction", "*") :{"high": 1.0, "med":0.0, "low": 0.0},  
    ("AB","Cement","Natural Gas"):{"high": 0.0, "med":0.82581101, "low": 0.17418899},
    ("BCT","Cement","Natural Gas"):{"high": 0.0, "med":0.793198203, "low": 0.206801797},
    ("ON","Cement","Natural Gas"):{"high": 0.0, "med":0.0, "low": 1.0},
    ("QC","Cement","Natural Gas"):{"high": 0.0, "med":0.208229292, "low": 0.791770708},
    ("*","Cement","*"):{"high": 1.0, "med":0.0, "low": 0.0},
    ("ON", "Cement", "Still Gas and Petroleum Coke"): {"high": 0.793834688, "med":0.206165312, "low": 0.0},
    ("QC", "Cement", "Still Gas and Petroleum Coke"): {"high": 0.590180642, "med":0.409819358, "low": 0.0},
    ("AB", "Cement", "Other2"):{"high": 0.387731847, "med":0.612268153, "low": 0.0},
    ("ON", "Cement", "Other2"):{"high": 0.101802005, "med":0.898197995, "low": 0.0},
    ("QC", "Cement", "Other2"):{"high": 0.589319809, "med":0.410680191, "low": 0.0},
    ("AB", "Chemicals", "*"):{"high": 0.066536355, "med":0.455820188, "low": 0.477643457},
    ("AB", "Chemicals", "Diesel Fuel Oil, Light Fuel Oil and Kerosene"):{"high": 0.0, "med":0.522356543, "low": 0.477643457}, 
    ("BCT", "Chemicals", "*"):{"high": 0.2253, "med":0.0, "low": 0.7747},
    ("MB", "Chemicals", "*"):{"high": 0.0, "med":0.039105857, "low": 0.960894143},    
    ("ON", "Chemicals", "*"):{"high": 0.234951285, "med":0.181952276, "low": 0.583096439},    
    ("QC", "Chemicals", "*"):{"high": 0.337779574, "med":0.076385071, "low": 0.585835355},    
    ("SK", "Chemicals", "*"):{"high": 0.0, "med":0.042288602, "low": 0.957711398},    
    # Examples:
    # ("AB", "agg", "Natural Gas"): {"high": 0.50, "med": 0.30, "low": 0.20},
    # ("ON", "agg", "Coal"): {"high": 0.70, "med": 0.20, "low": 0.10},
}

low_temp_elc_boiler = 0.97
medium_temp_elc_boiler = 0.75
high_temp_elc_boiler = 0.75

Stage_1_electrification: dict[tuple[str, str], dict[str,float]]={
    #("AB", "Cement"):{"high":0 ,"medium":0.5,"low":1} is an example of how it should look
    ("*", "*"):{"high":0 ,"medium":0.5,"low":1,},
    ("*", "Chemicals"):{"high":0 ,"medium":0,"low":1,}
}
Stage_2_electrification: dict[tuple[str, str], dict[str,float]]={
    #("AB", "Cement"):{"high":0 ,"medium":0.5,"low":1} is an example of how it should look
    ("*", "*"):{"high":0 ,"medium":1,"low":1,},
    ("*", "Chemicals"):{"high":0 ,"medium":0.5,"low":1,}
}
Stage_3_electrification: dict[tuple[str, str], dict[str,float]]={
    #("AB", "Cement"):{"high":0 ,"medium":0.5,"low":1} is an example of how it should look
    ("*", "*"):{"high":1 ,"medium":1,"low":1,},
}

# Electrification schedule configuration.
# The stage dictionaries above define the TARGET electrification fraction once a
# stage is complete. The schedule below defines WHEN each target is reached.
# With ELECTRIFICATION_START_YEAR = 2020 and stage 1 completion = 2030,
# the 2025 period is 50% of the way to the stage 1 target.
ENABLE_ELECTRIFICATION = True

# Only one electrification stage is active for a given generated database.
# The selected stage uses its own target dictionary and ramps linearly from
# ELECTRIFICATION_START_YEAR to ELECTRIFICATION_STAGE_COMPLETION_YEARS[stage].
# Extra completion years can stay in ELECTRIFICATION_STAGE_COMPLETION_YEARS for
# scenario bookkeeping, even if the corresponding stage is not currently active.
ACTIVE_ELECTRIFICATION_STAGE = 1

ELECTRIFICATION_START_YEAR = 2025
ELECTRIFICATION_STAGE_COMPLETION_YEARS: dict[int, int] = {
    1: 2030,
    2: 2035,
    3: 2040,
    4: 2045,
    5: 2050,
}

# Boiler/input efficiencies used when converting displaced PH fuel-grade demand
# into electricity input. Example: converted electricity from low-temperature
# natural gas = ng_low_amount * low_electrification_fraction / 0.97.
ELECTRIC_BOILER_EFFICIENCY_BY_GRADE: dict[str, float] = {
    "high": high_temp_elc_boiler,
    "med": medium_temp_elc_boiler,
    "low": low_temp_elc_boiler,
}

# Small numerical tolerance used to skip zero/redundant rows.
EPS = 1e-12

# Test-mode helpers. When TEST_MODE is enabled, the script creates a minimal
# seasonal/time-of-day structure and unconstrained import technologies so the
# database can be solved/debugged without requiring a full upstream supply system.
TEST_MODE = False
TEST_SEASONS = ("1", "2")
TEST_TIME_OF_DAY = ("1", "2")
ETHOS_COMMODITY = "I_ethos"
IMPORT_TECH_PREFIX = "I_IMPORT"
IMPORT_TECH_LIFETIME = 5.0

# In normal/non-test mode, create explicit split technologies that convert a
# base fuel commodity such as I_ng into temperature-grade commodities such as
# I_ng_low, I_ng_med, and I_ng_high. Test mode skips these because the test
# import technologies can import the grade commodities directly.
ENABLE_NON_TEST_FUEL_SPLIT_TECHS = True


REGIONS_TO_INCLUDE: list[str] | None = None


def apply_test_mode(enabled: bool) -> None:
    global TEST_MODE
    TEST_MODE = bool(enabled)


def apply_model_config(model_version: str) -> None:
    """Apply period/multiplier settings for a named model version.

    v3 = current behaviour:
        2025 uses the 2025 demand multiplier, ..., 2050 uses the 2050 multiplier.

    v4 = shifted-demand behaviour:
        final period is 2045; 2025 uses the 2030 multiplier, 2030 uses 2035,
        and so on until 2045 uses the 2050 multiplier.
    """
    global DATASET_VERSION
    global MODEL_PERIODS
    global DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD
    global EXTRA_TIME_PERIODS

    version = str(model_version).strip().lower()
    if version not in MODEL_CONFIGS:
        valid = ", ".join(sorted(MODEL_CONFIGS))
        raise ValueError(f"Unknown model version {model_version!r}. Choose one of: {valid}")

    cfg = MODEL_CONFIGS[version]
    DATASET_VERSION = version
    MODEL_PERIODS = list(cfg["model_periods"])
    EXTRA_TIME_PERIODS = list(cfg.get("extra_time_periods", []))
    DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD = dict(
        cfg["demand_multiplier_source_period_by_model_period"]
    )
    EXISTING_CAPACITY_VINTAGE = BASELINE_YEAR


@dataclass(frozen=True)
class Industry:
    name: str
    code: str
    ph_fraction: float

    @property
    def nph_fraction(self) -> float:
        return 1.0 - self.ph_fraction

    @property
    def has_ph(self) -> bool:
        return self.ph_fraction > EPS

    @property
    def has_nph(self) -> bool:
        return self.nph_fraction > EPS

    @property
    def tech_base(self) -> str:
        return f"I_{self.code}"

    @property
    def tech_ph(self) -> str:
        return f"{self.tech_base}_PH"

    @property
    def tech_nph(self) -> str:
        return f"{self.tech_base}_NPH"

    @property
    def demand_base(self) -> str:
        return f"I_d_{self.code}"

    @property
    def demand_ph(self) -> str:
        return f"{self.demand_base}_ph"

    @property
    def demand_nph(self) -> str:
        return f"{self.demand_base}_nph"


def _norm_key(value: Any) -> str:
    return str(value).strip().upper()


def canonical_region(value: Any) -> str:
    """Return the model-region code used in the output database."""
    key = _norm_key(value)
    return REGION_RENAMES.get(key, key)


def _slug(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9]+", "_", value.strip())
    return re.sub(r"_+", "_", text).strip("_").upper()


def industry_from_title(title: Any) -> str | None:
    if not isinstance(title, str):
        return None
    suffix = " Secondary Energy Use and GHG Emissions"
    if title.endswith(suffix) and not title.startswith("Secondary Energy Use"):
        return title[: -len(suffix)]
    return None


def get_industries() -> dict[str, Industry]:
    out = {}
    for name, cfg in INDUSTRIES.items():
        ph = float(cfg["ph_fraction"])
        if ph < 0 or ph > 1:
            raise ValueError(f"ph_fraction must be between 0 and 1 for {name}: {ph}")
        out[name] = Industry(name=name, code=str(cfg["code"]).upper(), ph_fraction=ph)
    if len(out) != 10:
        raise ValueError(f"Expected exactly 10 industries, found {len(out)}.")
    return out


def fuel_comm(fuel: str, grade: str | None = None) -> str:
    base = FUEL_COMMODITIES.get(fuel, f"I_f_{_slug(fuel)}")
    if fuel in ELECTRICITY_FUELS or grade is None:
        return base
    return f"{base}_{grade}"


def import_tech_name(commodity: str) -> str:
    return f"{IMPORT_TECH_PREFIX}_{_slug(commodity)}"


def fuel_split_tech_name(base_comm: str, grade: str) -> str:
    return f"I_SPLIT_{_slug(base_comm)}_{normalize_temperature_grade(grade).upper()}"


def _grade_dict_is_valid(split: dict[str, float], label: str) -> dict[str, float]:
    keys = set(split)
    expected = {"high", "med", "low"}
    if keys != expected:
        raise ValueError(f"Grade split {label} must have exactly {expected}; found {keys}.")
    total = sum(float(v) for v in split.values())
    if not math.isclose(total, 1.0, rel_tol=0, abs_tol=1e-8):
        raise ValueError(f"Grade split {label} sums to {total}, not 1.0.")
    if any(float(v) < 0 for v in split.values()):
        raise ValueError(f"Grade split {label} contains a negative value.")
    return {k: float(v) for k, v in split.items()}


def get_grade_split(region: str, industry: str, fuel: str) -> dict[str, float]:
    if fuel in ELECTRICITY_FUELS:
        return {"electricity": 1.0}

    region = canonical_region(region)

    candidates = [
        (region, industry, fuel),
        (region, industry, "*"),
        (region, "*", fuel),
        ("*", industry, fuel),
        ("*", industry, "*"),
        ("*", "*", fuel),
        ("*", "*", "*"),
    ]

    normalized_lookup = {
        (canonical_region(r), _norm_key(i), _norm_key(f)): split
        for (r, i, f), split in GRADE_SPLIT_BY_REGION_INDUSTRY_FUEL.items()
    }

    for key in candidates:
        norm = tuple(_norm_key(x) for x in key)
        if norm in normalized_lookup:
            return _grade_dict_is_valid(normalized_lookup[norm], str(key))

    raise KeyError(
        f"No grade split found for region={region!r}, industry={industry!r}, fuel={fuel!r}. "
        "Add one to GRADE_SPLIT_BY_REGION_INDUSTRY_FUEL."
    )




def normalize_temperature_grade(value: Any) -> str:
    """Normalize grade names used by both grade-split and electrification configs."""
    key = _norm_key(value)
    aliases = {
        "HIGH": "high",
        "HI": "high",
        "MED": "med",
        "MEDIUM": "med",
        "MID": "med",
        "LOW": "low",
        "LO": "low",
    }
    if key not in aliases:
        raise ValueError(f"Unknown temperature grade {value!r}. Use high, med/medium, or low.")
    return aliases[key]


def _electrification_dict_is_valid(split: dict[str, float], label: str) -> dict[str, float]:
    normalized: dict[str, float] = {}
    for raw_grade, raw_value in split.items():
        grade = normalize_temperature_grade(raw_grade)
        if grade in normalized:
            raise ValueError(f"Electrification split {label} repeats grade {grade!r}.")
        value = float(raw_value)
        if value < 0 or value > 1:
            raise ValueError(
                f"Electrification split {label} has {grade}={value}; values must be between 0 and 1."
            )
        normalized[grade] = value

    expected = {"high", "med", "low"}
    missing = expected - set(normalized)
    extra = set(normalized) - expected
    if missing or extra:
        raise ValueError(
            f"Electrification split {label} must contain high, medium/med, and low. "
            f"Missing={sorted(missing)}; extra={sorted(extra)}"
        )
    return normalized


def _stage_config(stage: int) -> dict[tuple[str, str], dict[str, float]]:
    configs = {
        1: Stage_1_electrification,
        2: Stage_2_electrification,
        3: Stage_3_electrification,
    }
    if stage not in configs:
        raise ValueError(f"Unknown electrification stage {stage}; expected 1, 2, or 3.")
    return configs[stage]


def get_stage_electrification_target(region: str, industry: str, stage: int) -> dict[str, float]:
    """Return the completed-stage electrification target for a region/industry."""
    region = canonical_region(region)
    candidates = [
        (region, industry),
        (region, "*"),
        ("*", industry),
        ("*", "*"),
    ]
    lookup = {
        (canonical_region(r), _norm_key(i)): split
        for (r, i), split in _stage_config(stage).items()
    }
    for key in candidates:
        norm = (_norm_key(key[0]), _norm_key(key[1]))
        if norm in lookup:
            return _electrification_dict_is_valid(lookup[norm], f"stage {stage} {key}")
    return {"high": 0.0, "med": 0.0, "low": 0.0}


def _interp(period: int, start_year: int, end_year: int, start_value: float, end_value: float) -> float:
    if end_year <= start_year:
        return end_value
    x = (int(period) - int(start_year)) / (int(end_year) - int(start_year))
    x = max(0.0, min(1.0, x))
    return start_value + x * (end_value - start_value)


def validate_electrification_schedule() -> None:
    if not ENABLE_ELECTRIFICATION:
        return

    active_stage = int(ACTIVE_ELECTRIFICATION_STAGE)
    if active_stage not in ELECTRIFICATION_STAGE_COMPLETION_YEARS:
        raise ValueError(
            f"ACTIVE_ELECTRIFICATION_STAGE={active_stage} does not have a completion year in "
            f"ELECTRIFICATION_STAGE_COMPLETION_YEARS={ELECTRIFICATION_STAGE_COMPLETION_YEARS}."
        )

    # This also validates that the active stage has a target dictionary.
    _stage_config(active_stage)

    completion_year = int(ELECTRIFICATION_STAGE_COMPLETION_YEARS[active_stage])
    if completion_year <= int(ELECTRIFICATION_START_YEAR):
        raise ValueError(
            "The active electrification completion year must be greater than "
            f"ELECTRIFICATION_START_YEAR. Found stage={active_stage}, "
            f"start={ELECTRIFICATION_START_YEAR}, completion={completion_year}."
        )

    for grade, eff in ELECTRIC_BOILER_EFFICIENCY_BY_GRADE.items():
        normalize_temperature_grade(grade)
        if float(eff) <= 0:
            raise ValueError(f"Electric boiler efficiency for {grade} must be greater than zero; found {eff}.")


def get_electrification_fraction(region: str, industry: str, grade: str, period: int) -> float:
    """Return the active-stage electrification fraction for a grade/period.

    Only ACTIVE_ELECTRIFICATION_STAGE is used. The selected stage target ramps
    linearly from 0 at ELECTRIFICATION_START_YEAR to the chosen stage target at
    ELECTRIFICATION_STAGE_COMPLETION_YEARS[ACTIVE_ELECTRIFICATION_STAGE].
    Other stage completion years may remain in the configuration but do not
    affect this run.
    """
    if not ENABLE_ELECTRIFICATION:
        return 0.0

    validate_electrification_schedule()
    grade = normalize_temperature_grade(grade)
    active_stage = int(ACTIVE_ELECTRIFICATION_STAGE)
    start_year = int(ELECTRIFICATION_START_YEAR)
    completion_year = int(ELECTRIFICATION_STAGE_COMPLETION_YEARS[active_stage])
    target = get_stage_electrification_target(region, industry, active_stage)[grade]

    value = _interp(period, start_year, completion_year, 0.0, target)
    return max(0.0, min(1.0, float(value)))


def electric_boiler_efficiency_for_grade(grade: str) -> float:
    grade = normalize_temperature_grade(grade)
    return float(ELECTRIC_BOILER_EFFICIENCY_BY_GRADE[grade])


def apply_electrification_schedule(
    *,
    active_stage: int | None = None,
    start_year: int | None = None,
    stage_1_completion: int | None = None,
    stage_2_completion: int | None = None,
    stage_3_completion: int | None = None,
) -> None:
    """Optionally override the active electrification stage/schedule from CLI args."""
    global ACTIVE_ELECTRIFICATION_STAGE
    global ELECTRIFICATION_START_YEAR

    if active_stage is not None:
        ACTIVE_ELECTRIFICATION_STAGE = int(active_stage)

    if start_year is not None:
        ELECTRIFICATION_START_YEAR = int(start_year)

    updates = {
        1: stage_1_completion,
        2: stage_2_completion,
        3: stage_3_completion,
    }
    for stage, year in updates.items():
        if year is not None:
            ELECTRIFICATION_STAGE_COMPLETION_YEARS[stage] = int(year)

    validate_electrification_schedule()

def read_source(csv_path: Path) -> pd.DataFrame:
    required = {
        "source_system",
        "source_url",
        "source_type",
        "sector",
        "jurisdiction",
        "requested_year",
        "table_number",
        "page",
        "parser_name",
        "table_title",
        "section",
        "entity",
        "metric",
        "unit",
        "year",
        "value",
        "is_share",
    }
    df = pd.read_csv(csv_path)
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Input file is missing columns: {sorted(missing)}")

    df["jurisdiction"] = df["jurisdiction"].map(canonical_region)
    excluded_regions = {canonical_region(x) for x in REGIONS_TO_EXCLUDE}
    df = df[~df["jurisdiction"].map(canonical_region).isin(excluded_regions)].copy()

    df = df[df["sector"].astype(str).str.lower().eq("agg")].copy()
    df["industry"] = df["table_title"].map(industry_from_title)
    df = df[df["industry"].notna()].copy()

    industries = get_industries()
    df = df[df["industry"].isin(industries.keys())].copy()
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["value", "year", "jurisdiction", "industry", "entity", "metric", "section"])

    if REGIONS_TO_INCLUDE is not None:
        keep = {canonical_region(x) for x in REGIONS_TO_INCLUDE}
        df = df[df["jurisdiction"].map(canonical_region).isin(keep)].copy()

    found = sorted(df["industry"].unique())
    expected = sorted(industries)
    if found != expected:
        missing_ind = sorted(set(expected) - set(found))
        extra_ind = sorted(set(found) - set(expected))
        raise ValueError(f"Industry mismatch. Missing={missing_ind}; unexpected={extra_ind}")

    return df


def _validate_period_config() -> None:
    if sorted(MODEL_PERIODS) != list(MODEL_PERIODS):
        raise ValueError(f"MODEL_PERIODS must be sorted ascending: {MODEL_PERIODS}")

    missing_model_periods = sorted(
        set(MODEL_PERIODS) - set(DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD)
    )
    extra_model_periods = sorted(
        set(DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD) - set(MODEL_PERIODS)
    )
    if missing_model_periods or extra_model_periods:
        raise ValueError(
            "DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD must contain exactly the MODEL_PERIODS. "
            f"Missing model periods={missing_model_periods}; extra model periods={extra_model_periods}"
        )

    missing_multiplier_periods = sorted(
        set(DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD.values())
        - set(DEMAND_MULTIPLIER_BY_PERIOD)
    )
    if missing_multiplier_periods:
        raise ValueError(
            "DEMAND_MULTIPLIER_BY_PERIOD is missing multiplier source periods needed by the active model config: "
            f"{missing_multiplier_periods}"
        )

    used_multiplier_periods = set(DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD.values())
    if any(float(DEMAND_MULTIPLIER_BY_PERIOD[p]) < 0 for p in used_multiplier_periods):
        raise ValueError("Demand multipliers cannot be negative.")

    if EXISTING_CAPACITY_UTILIZATION <= 0:
        raise ValueError("EXISTING_CAPACITY_UTILIZATION must be greater than zero.")

    if int(EXISTING_CAPACITY_VINTAGE) != int(BASELINE_YEAR):
        raise ValueError(
            "EXISTING_CAPACITY_VINTAGE should be the baseline existing-vintage year "
            f"({BASELINE_YEAR}), found {EXISTING_CAPACITY_VINTAGE}."
        )


def build_model_frames(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Build future model-period demand/shares from the 2023 agg-sector baseline.

    Returns:
        demand: future Demand rows expanded to MODEL_PERIODS.
        shares: future fuel-share rows expanded to MODEL_PERIODS using 2023 fuel shares.
        baseline_demand: 2023 baseline rows used to calculate ExistingCapacity.
    """
    _validate_period_config()

    demand_2023 = df[
        (df["section"].eq("energy_use"))
        & (df["metric"].eq("energy_use_total"))
        & (df["entity"].eq("Total"))
        & (df["year"].astype(int).eq(BASELINE_YEAR))
    ].copy()

    demand_2023 = demand_2023[
        [
            "jurisdiction",
            "year",
            "industry",
            "value",
            "unit",
            "source_url",
            "table_title",
        ]
    ].rename(
        columns={
            "jurisdiction": "region",
            "year": "source_year",
            "value": "baseline_demand",
        }
    )
    demand_2023["source_year"] = demand_2023["source_year"].astype(int)

    dup_demand = demand_2023.duplicated(["region", "industry"], keep=False)
    if dup_demand.any():
        raise ValueError("Duplicate 2023 baseline demand rows found:\n" + demand_2023.loc[dup_demand].to_string(index=False))

    if demand_2023.empty:
        raise ValueError(f"No {BASELINE_YEAR} baseline demand rows found.")

    demand_rows: list[pd.DataFrame] = []
    for period in MODEL_PERIODS:
        period_df = demand_2023.copy()
        period_df["period"] = int(period)
        multiplier_source_period = int(DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD[period])
        period_df["demand_multiplier_period"] = multiplier_source_period
        period_df["demand_multiplier"] = float(DEMAND_MULTIPLIER_BY_PERIOD[multiplier_source_period])
        period_df["demand"] = period_df["baseline_demand"] * period_df["demand_multiplier"]
        demand_rows.append(period_df)
    demand = pd.concat(demand_rows, ignore_index=True)

    shares_2023 = df[
        (df["section"].eq("energy_use"))
        & (df["metric"].eq("energy_use_share"))
        & (~df["entity"].eq("Total"))
        & (df["year"].astype(int).eq(BASELINE_YEAR))
    ].copy()

    shares_2023 = shares_2023[
        [
            "jurisdiction",
            "year",
            "industry",
            "entity",
            "value",
            "source_url",
            "table_title",
        ]
    ].rename(
        columns={
            "jurisdiction": "region",
            "year": "source_year",
            "entity": "fuel",
            "value": "share_pct",
        }
    )
    shares_2023["source_year"] = shares_2023["source_year"].astype(int)
    shares_2023["share"] = pd.to_numeric(shares_2023["share_pct"], errors="coerce") / 100.0
    shares_2023 = shares_2023.dropna(subset=["share"])
    shares_2023 = shares_2023[shares_2023["share"] > 0].copy()

    keys = ["region", "industry"]
    totals = shares_2023.groupby(keys, as_index=False)["share"].sum().rename(columns={"share": "share_sum"})
    shares_2023 = shares_2023.merge(totals, on=keys, how="left")
    shares_2023["share"] = shares_2023["share"] / shares_2023["share_sum"]
    shares_2023 = shares_2023.drop(columns=["share_sum"])

    dup_shares = shares_2023.duplicated(["region", "industry", "fuel"], keep=False)
    if dup_shares.any():
        raise ValueError("Duplicate 2023 baseline share rows found:\n" + shares_2023.loc[dup_shares].to_string(index=False))

    share_rows: list[pd.DataFrame] = []
    for period in MODEL_PERIODS:
        period_df = shares_2023.copy()
        period_df["period"] = int(period)
        share_rows.append(period_df)
    shares = pd.concat(share_rows, ignore_index=True)

    return demand, shares, demand_2023


def insert_many(conn: sqlite3.Connection, sql: str, rows: list[tuple[Any, ...]]) -> None:
    if rows:
        conn.executemany(sql, rows)


def load_schema(conn: sqlite3.Connection, schema_path: Path) -> None:
    sql = schema_path.read_text(encoding="utf-8-sig")
    conn.executescript(sql)
    conn.execute("PRAGMA foreign_keys = ON")


def populate_database(conn: sqlite3.Connection, demand: pd.DataFrame, shares: pd.DataFrame, baseline_demand: pd.DataFrame) -> dict[str, int]:
    """Populate the SQLite database using fuel-specific PH technologies.

    PH structure:
      * One demand commodity per active industry PH side, e.g. I_d_CEMENT_ph.
      * One PH tech group per industry, e.g. I_CEMENT_ph_group.
      * One fuel-specific PH technology per original fuel, e.g. I_CEMENT_ph_ng.
      * One electricity PH technology per industry, e.g. I_CEMENT_ph_elc.
      * LimitActivityShare controls the useful-heat share of each fuel-specific
        technology within the industry PH group.
      * LimitTechInputSplitAnnual only splits inputs inside a fuel technology,
        e.g. I_ng_high/I_ng_med/I_ng_low inside I_CEMENT_ph_ng.

    This avoids one bundled PH technology where electricity efficiency changes
    the scale of unrelated non-electrified high-temperature fuels.
    """
    if not USE_SPLIT_DEMAND_COMMODITIES:
        raise ValueError(
            "This script now requires USE_SPLIT_DEMAND_COMMODITIES=True because "
            "only PH/NPH demand commodities should be created; aggregate/base "
            "industry demand commodities are not inserted."
        )

    industries = get_industries()
    regions = sorted(set(demand["region"]).union(set(shares["region"])))
    periods = list(MODEL_PERIODS)
    extra_time_periods = list(EXTRA_TIME_PERIODS)
    all_time_periods_for_table = sorted(set([int(EXISTING_CAPACITY_VINTAGE)] + [int(p) for p in periods] + [int(p) for p in extra_time_periods]))

    conn.execute(
        """
        REPLACE INTO DataSet
        (data_id, label, version, description, status, author, date, parent_id, changelog, notes)
        VALUES (?, ?, ?, ?, ?, ?, date('now'), ?, ?, ?)
        """,
        (
            DATA_ID,
            "Aggregated industry heat dataset",
            DATASET_VERSION,
            f"Generated from 2023 agg-sector industrial energy-use rows using model config {DATASET_VERSION}. Future demand is scaled by DEMAND_MULTIPLIER_BY_PERIOD through DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD; PH uses fuel-specific technologies, TechGroup/LimitActivityShare, temperature-grade LTISA, and staged electrification.",
            "draft",
            "Generated by build_agg_industry_sqlite.py",
            None,
            "Generated import with fuel-specific process-heat technologies and staged electrification",
            f"Fuel shares are normalized within each region-industry from 2023 energy_use_share rows and repeated across model periods. ExistingCapacity vintage={EXISTING_CAPACITY_VINTAGE}. Active periods={MODEL_PERIODS}; demand multiplier lookup={DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD}; electrification start={ELECTRIFICATION_START_YEAR}; active stage={ACTIVE_ELECTRIFICATION_STAGE}; electrification completions={ELECTRIFICATION_STAGE_COMPLETION_YEARS}.",
        ),
    )

    conn.execute(
        """
        REPLACE INTO DataSource (source_id, source, notes, data_id)
        VALUES (?, ?, ?, ?)
        """,
        (
            SOURCE_ID,
            "NRCan NEUD aggregated industry CSV",
            "Generated from master_tidy_agg CSV rows where sector='agg'.",
            DATA_ID,
        ),
    )

    insert_many(
        conn,
        "REPLACE INTO Region (region, notes) VALUES (?, ?)",
        [(r, "Imported from aggregated industry data") for r in regions],
    )
    conn.execute(
        "REPLACE INTO SectorLabel (sector, notes) VALUES (?, ?)",
        (SECTOR_LABEL, SECTOR_NAME),
    )

    time_period_rows = []
    for period in all_time_periods_for_table:
        flag = "e" if int(period) == int(EXISTING_CAPACITY_VINTAGE) else "f"
        sequence = 0 if flag == "e" else len(time_period_rows)
        time_period_rows.append((sequence, int(period), flag))
    insert_many(
        conn,
        "REPLACE INTO TimePeriod (sequence, period, flag) VALUES (?, ?, ?)",
        time_period_rows,
    )

    if TEST_MODE:
        insert_many(
            conn,
            "REPLACE INTO SeasonLabel (season, notes) VALUES (?, ?)",
            [(season, "Arbitrary test-mode season") for season in TEST_SEASONS],
        )
        insert_many(
            conn,
            "REPLACE INTO TimeOfDay (sequence, tod) VALUES (?, ?)",
            [(i + 1, tod) for i, tod in enumerate(TEST_TIME_OF_DAY)],
        )
        # QA rule: 2023 is only an existing-capacity/efficiency vintage and
        # must not receive test-mode TimeSeason or TimeSegmentFraction rows.
        # Extra no-data periods such as v3 2055 are also excluded here.
        test_time_periods = [int(period) for period in periods]
        insert_many(
            conn,
            "REPLACE INTO TimeSeason (period, sequence, season, notes) VALUES (?, ?, ?, ?)",
            [
                (period, i + 1, season, "Arbitrary test-mode season mapping")
                for period in test_time_periods
                for i, season in enumerate(TEST_SEASONS)
            ],
        )
        segfrac = 1.0 / (len(TEST_SEASONS) * len(TEST_TIME_OF_DAY))
        insert_many(
            conn,
            "REPLACE INTO TimeSegmentFraction (period, season, tod, segfrac, notes) VALUES (?, ?, ?, ?, ?)",
            [
                (period, season, tod, segfrac, "Arbitrary test-mode segment fraction")
                for period in test_time_periods
                for season in TEST_SEASONS
                for tod in TEST_TIME_OF_DAY
            ],
        )

    technology_rows: list[tuple[Any, ...]] = []
    demand_rows: list[tuple[Any, ...]] = []
    existing_capacity_rows: list[tuple[Any, ...]] = []
    efficiency_rows: list[tuple[Any, ...]] = []
    split_rows: list[tuple[Any, ...]] = []
    lifetime_tech_rows: list[tuple[Any, ...]] = []
    tech_group_rows: list[tuple[Any, ...]] = []
    tech_group_member_rows: list[tuple[Any, ...]] = []
    limit_activity_share_rows: list[tuple[Any, ...]] = []

    commodity_descriptions: dict[str, tuple[str, str, str, str]] = {}

    def add_commodity(name: str, flag: str, description: str) -> None:
        commodity_descriptions[name] = (name, flag, description, DATA_ID)

    def add_split_row(
        *,
        region: str,
        period: int,
        input_comm: str,
        tech: str,
        proportion: float,
        notes: str,
    ) -> None:
        if float(proportion) <= EPS:
            return
        split_rows.append(
            (
                region,
                int(period),
                input_comm,
                tech,
                DEFAULT_SHARE_OPERATOR,
                float(proportion),
                notes,
                SOURCE_ID,
                3,
                2,
                3,
                3,
                3,
                DATA_ID,
            )
        )

    def add_efficiency_row(
        *,
        region: str,
        input_comm: str,
        tech: str,
        vintage: int,
        output_comm: str,
        notes: str,
        efficiency: float = DEFAULT_EFFICIENCY,
    ) -> None:
        if float(efficiency) <= EPS:
            return
        row = (
            region,
            input_comm,
            tech,
            int(vintage),
            output_comm,
            float(efficiency),
            notes,
            SOURCE_ID,
            3,
            2,
            3,
            3,
            3,
            DATA_ID,
        )
        efficiency_rows.append(row)
        # Existing capacity uses 2023 as its vintage. Duplicate first-model-period
        # efficiency rows to the existing vintage so those existing capacities
        # have matching technology/input/output definitions. Do not create
        # 2023 rows in demand, LTISA, LAS, TimeSeason, or TimeSegmentFraction.
        if int(vintage) == int(MODEL_PERIODS[0]) and int(EXISTING_CAPACITY_VINTAGE) != int(vintage):
            efficiency_rows.append(
                (
                    region,
                    input_comm,
                    tech,
                    int(EXISTING_CAPACITY_VINTAGE),
                    output_comm,
                    float(efficiency),
                    notes + " Existing-vintage duplicate of first model-period efficiency row.",
                    SOURCE_ID,
                    3,
                    2,
                    3,
                    3,
                    3,
                    DATA_ID,
                )
            )

    def add_technology(*, tech: str, category: str, sub_category: str, description: str) -> None:
        technology_rows.append(
            (
                tech,
                "p",
                SECTOR_LABEL,
                category,
                sub_category,
                1,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                description,
                DATA_ID,
            )
        )

    def add_lifetime_tech_row(*, region: str, tech: str, lifetime: float, notes: str) -> None:
        lifetime_tech_rows.append(
            (
                region,
                tech,
                float(lifetime),
                notes,
                SOURCE_ID,
                3,
                2,
                3,
                3,
                3,
                DATA_ID,
            )
        )

    def ph_group_name(ind: Industry) -> str:
        return f"{ind.tech_base}_PH_GROUP"

    def ph_fuel_tech_name(ind: Industry, fuel: str) -> str:
        base = fuel_comm(fuel)
        suffix = _slug(base[2:] if base.startswith("I_") else base)
        return f"{ind.tech_base}_{suffix}_PH"

    def add_ph_group(ind: Industry) -> str:
        group = ph_group_name(ind)
        tech_group_rows.append((group, f"Process heat technology group for {ind.name}.", DATA_ID))
        return group

    def add_ph_tech_to_group(ind: Industry, fuel: str, tech: str) -> None:
        group = add_ph_group(ind)
        tech_group_member_rows.append((group, tech, DATA_ID))

    def add_limit_activity_share_row(
        *,
        region: str,
        period: int,
        sub_group: str,
        super_group: str,
        share: float,
        notes: str,
    ) -> None:
        if float(share) <= EPS:
            return
        limit_activity_share_rows.append(
            (
                region,
                int(period),
                sub_group,
                super_group,
                DEFAULT_SHARE_OPERATOR,
                float(share),
                notes,
                SOURCE_ID,
                3,
                2,
                3,
                3,
                3,
                DATA_ID,
            )
        )

    # Demand commodities and NPH technologies. PH technologies are added below
    # once the fuel-specific process-heat rows are known.
    for ind in industries.values():
        if ind.has_ph:
            add_commodity(ind.demand_ph, "d", f"Process heat demand for {ind.name}")
        if ind.has_nph:
            add_commodity(ind.demand_nph, "d", f"Non-process heat demand for {ind.name}")
            add_technology(
                tech=ind.tech_nph,
                category="industry",
                sub_category="non_process_heat",
                description=f"{ind.name} non-process heat technology",
            )

    # Future demand rows.
    for row in demand.itertuples(index=False):
        ind = industries[row.industry]
        if ind.has_ph:
            demand_value = float(row.demand) * ind.ph_fraction
            if demand_value > EPS:
                demand_rows.append(
                    (
                        row.region,
                        int(row.period),
                        ind.demand_ph,
                        demand_value,
                        row.unit,
                        f"{row.industry} process heat demand = {BASELINE_YEAR} demand * multiplier for {row.demand_multiplier_period} ({row.demand_multiplier}) * ph_fraction ({ind.ph_fraction}).",
                        SOURCE_ID,
                        3,
                        2,
                        3,
                        3,
                        3,
                        DATA_ID,
                    )
                )
        if ind.has_nph:
            demand_value = float(row.demand) * ind.nph_fraction
            if demand_value > EPS:
                demand_rows.append(
                    (
                        row.region,
                        int(row.period),
                        ind.demand_nph,
                        demand_value,
                        row.unit,
                        f"{row.industry} non-process heat demand = {BASELINE_YEAR} demand * multiplier for {row.demand_multiplier_period} ({row.demand_multiplier}) * nph_fraction ({ind.nph_fraction}).",
                        SOURCE_ID,
                        3,
                        2,
                        3,
                        3,
                        3,
                        DATA_ID,
                    )
                )

    # Lookups used below.
    aggregate_demand_by_key: dict[tuple[str, str, int], float] = {}
    demand_unit_by_key: dict[tuple[str, str, int], str] = {}
    for demand_row in demand.itertuples(index=False):
        key = (demand_row.region, demand_row.industry, int(demand_row.period))
        aggregate_demand_by_key[key] = float(demand_row.demand)
        demand_unit_by_key[key] = demand_row.unit

    baseline_demand_by_key: dict[tuple[str, str], tuple[float, str]] = {}
    for row in baseline_demand.itertuples(index=False):
        baseline_demand_by_key[(row.region, row.industry)] = (float(row.baseline_demand), row.unit)

    # Deduplicate 2023 share rows from the period-expanded shares frame.
    baseline_share_rows = shares.sort_values("period").drop_duplicates(["region", "industry", "fuel"])
    shares_by_region_industry: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for row in baseline_share_rows.itertuples(index=False):
        shares_by_region_industry[(row.region, row.industry)].append(row)

    # Existing capacity: NPH remains one technology per industry; PH is split by
    # original 2023 fuel shares across fuel-specific PH technologies.
    for row in baseline_demand.itertuples(index=False):
        ind = industries[row.industry]
        baseline_total = float(row.baseline_demand)
        if ind.has_nph:
            nph_capacity = baseline_total * ind.nph_fraction / EXISTING_CAPACITY_UTILIZATION
            if nph_capacity > EPS:
                existing_capacity_rows.append(
                    (
                        row.region,
                        ind.tech_nph,
                        EXISTING_CAPACITY_VINTAGE,
                        nph_capacity,
                        row.unit,
                        f"Existing NPH capacity = {BASELINE_YEAR} demand * nph_fraction ({ind.nph_fraction}) / utilization ({EXISTING_CAPACITY_UTILIZATION}).",
                        SOURCE_ID,
                        3,
                        2,
                        3,
                        3,
                        3,
                        DATA_ID,
                    )
                )
        if ind.has_ph:
            ph_baseline = baseline_total * ind.ph_fraction
            for share_row in shares_by_region_industry.get((row.region, row.industry), []):
                share = float(share_row.share)
                if share <= EPS:
                    continue
                tech = ph_fuel_tech_name(ind, share_row.fuel)
                capacity = ph_baseline * share / EXISTING_CAPACITY_UTILIZATION
                if capacity <= EPS:
                    continue
                existing_capacity_rows.append(
                    (
                        row.region,
                        tech,
                        EXISTING_CAPACITY_VINTAGE,
                        capacity,
                        row.unit,
                        f"Existing PH fuel-specific capacity = {BASELINE_YEAR} PH demand * {share_row.fuel} share ({share:.8f}) / utilization ({EXISTING_CAPACITY_UTILIZATION}).",
                        SOURCE_ID,
                        3,
                        2,
                        3,
                        3,
                        3,
                        DATA_ID,
                    )
                )

    # NPH input splits: same as before, one NPH technology per active NPH industry.
    for row in shares.itertuples(index=False):
        ind = industries[row.industry]
        if not ind.has_nph:
            continue
        period = int(row.period)
        share = float(row.share)
        aggregate_demand_amount = aggregate_demand_by_key.get((row.region, row.industry, period), 0.0)
        nph_demand_amount = aggregate_demand_amount * ind.nph_fraction
        if nph_demand_amount <= EPS or share <= EPS:
            continue
        nph_input = fuel_comm(row.fuel)
        add_commodity(nph_input, "p", f"Industrial input fuel: {row.fuel}")
        add_efficiency_row(
            region=row.region,
            input_comm=nph_input,
            tech=ind.tech_nph,
            vintage=period,
            output_comm=ind.demand_nph,
            efficiency=DEFAULT_EFFICIENCY,
            notes=f"NPH efficiency row for {row.industry}; input split is calculated from 2023 fuel share.",
        )
        add_split_row(
            region=row.region,
            period=period,
            input_comm=nph_input,
            tech=ind.tech_nph,
            proportion=share,
            notes=f"NPH LTISA equals normalized 2023 fuel share for {row.industry} / {row.fuel}: {share:.8f}.",
        )

    # Process heat: use one fuel-specific PH technology per fuel and a separate
    # electricity PH technology per industry. LimitActivityShare controls how
    # much useful PH demand each fuel/electricity technology serves.
    ph_records: dict[tuple[str, int, str], dict[str, Any]] = {}

    def ph_record(region: str, period: int, industry: str) -> dict[str, Any]:
        key = (region, int(period), industry)
        if key not in ph_records:
            ind = industries[industry]
            aggregate_demand_amount = aggregate_demand_by_key.get((region, industry, int(period)), 0.0)
            ph_demand_amount = aggregate_demand_amount * ind.ph_fraction
            ph_records[key] = {
                "region": region,
                "period": int(period),
                "industry": industry,
                "ind": ind,
                "ph_demand": ph_demand_amount,
                "fuel_grade_heat": defaultdict(lambda: defaultdict(float)),  # tech -> input_comm -> heat/input amount
                "fuel_total_heat": defaultdict(float),      # tech -> useful heat served by remaining fuel
                "fuel_names": {},                          # tech -> source fuel label
                "electric_heat": 0.0,                      # useful PH heat served by electricity tech
                "electric_input": 0.0,                     # electricity input amount needed
                "electric_notes": [],
            }
        return ph_records[key]

    for row in shares.itertuples(index=False):
        ind = industries[row.industry]
        if not ind.has_ph:
            continue
        period = int(row.period)
        share = float(row.share)
        aggregate_demand_amount = aggregate_demand_by_key.get((row.region, row.industry, period), 0.0)
        ph_demand_amount = aggregate_demand_amount * ind.ph_fraction
        if ph_demand_amount <= EPS or share <= EPS:
            continue

        rec = ph_record(row.region, period, row.industry)

        if row.fuel in ELECTRICITY_FUELS:
            existing_electricity_heat = ph_demand_amount * share
            rec["electric_heat"] += existing_electricity_heat
            rec["electric_input"] += existing_electricity_heat
            rec["electric_notes"].append(
                f"existing electricity useful heat = PH demand ({ph_demand_amount:.8f}) * electricity share ({share:.8f}) = {existing_electricity_heat:.8f}"
            )
            continue

        fuel_tech = ph_fuel_tech_name(ind, row.fuel)
        rec["fuel_names"][fuel_tech] = row.fuel
        grade_split = get_grade_split(row.region, row.industry, row.fuel)
        for raw_grade, grade_fraction in grade_split.items():
            grade = normalize_temperature_grade(raw_grade)
            base_grade_heat = ph_demand_amount * share * float(grade_fraction)
            if base_grade_heat <= EPS:
                continue
            electrification_fraction = get_electrification_fraction(row.region, row.industry, grade, period)
            remaining_heat = base_grade_heat * (1.0 - electrification_fraction)
            electrified_heat = base_grade_heat * electrification_fraction

            if remaining_heat > EPS:
                input_comm = fuel_comm(row.fuel, grade)
                rec["fuel_grade_heat"][fuel_tech][input_comm] += remaining_heat
                rec["fuel_total_heat"][fuel_tech] += remaining_heat
                add_commodity(
                    input_comm,
                    "p",
                    f"Industrial process heat input fuel: {row.fuel}, temperature grade {grade}",
                )

            if electrified_heat > EPS:
                boiler_eff = electric_boiler_efficiency_for_grade(grade)
                electricity_input = electrified_heat / boiler_eff
                rec["electric_heat"] += electrified_heat
                rec["electric_input"] += electricity_input
                rec["electric_notes"].append(
                    f"{row.fuel}/{grade}: electrified useful heat {electrified_heat:.8f}; electricity input = heat / boiler efficiency {boiler_eff:.8f} = {electricity_input:.8f}"
                )

    for rec in ph_records.values():
        region = rec["region"]
        period = int(rec["period"])
        ind: Industry = rec["ind"]
        ph_demand_amount = float(rec["ph_demand"])
        if ph_demand_amount <= EPS:
            continue
        output_comm = ind.demand_ph
        group = add_ph_group(ind)

        # Non-electric fuel-specific PH technologies.
        for tech, total_heat in sorted(rec["fuel_total_heat"].items()):
            total_heat = float(total_heat)
            if total_heat <= EPS:
                continue
            fuel_name = rec["fuel_names"].get(tech, tech)
            add_technology(
                tech=tech,
                category="industry",
                sub_category="process_heat_fuel_specific",
                description=f"{ind.name} process heat technology using {fuel_name} temperature-grade inputs.",
            )
            add_ph_tech_to_group(ind, fuel_name, tech)
            add_limit_activity_share_row(
                region=region,
                period=period,
                sub_group=tech,
                super_group=group,
                share=total_heat / ph_demand_amount,
                notes=(
                    f"Fuel-specific PH activity share for {ind.name}/{fuel_name}: "
                    f"remaining useful heat served ({total_heat:.8f}) / PH demand ({ph_demand_amount:.8f})."
                ),
            )

            grade_inputs: dict[str, float] = rec["fuel_grade_heat"][tech]
            for input_comm, amount in sorted(grade_inputs.items()):
                amount = float(amount)
                if amount <= EPS:
                    continue
                add_efficiency_row(
                    region=region,
                    input_comm=input_comm,
                    tech=tech,
                    vintage=period,
                    output_comm=output_comm,
                    efficiency=DEFAULT_EFFICIENCY,
                    notes=(
                        f"Fuel-specific PH efficiency for {ind.name}/{fuel_name}. "
                        "Remaining non-electric fuel input amount equals useful heat served."
                    ),
                )
                add_split_row(
                    region=region,
                    period=period,
                    input_comm=input_comm,
                    tech=tech,
                    proportion=amount / total_heat,
                    notes=(
                        f"Temperature-grade LTISA inside {tech}: grade amount ({amount:.8f}) "
                        f"/ total remaining {fuel_name} PH useful heat ({total_heat:.8f})."
                    ),
                )

        # Single electricity PH technology per industry. This receives original
        # PH electricity heat plus heat displaced from electrified fuel grades.
        electric_heat = float(rec["electric_heat"])
        electric_input = float(rec["electric_input"])
        if electric_heat > EPS and electric_input > EPS:
            elc_tech = ph_fuel_tech_name(ind, "Electricity")
            add_commodity(fuel_comm("Electricity"), "p", "Industrial input fuel: Electricity")
            add_technology(
                tech=elc_tech,
                category="industry",
                sub_category="process_heat_electricity",
                description=f"{ind.name} process heat electricity technology.",
            )
            add_ph_tech_to_group(ind, "Electricity", elc_tech)
            add_limit_activity_share_row(
                region=region,
                period=period,
                sub_group=elc_tech,
                super_group=group,
                share=electric_heat / ph_demand_amount,
                notes=(
                    f"Electric PH activity share for {ind.name}: electricity useful heat served "
                    f"({electric_heat:.8f}) / PH demand ({ph_demand_amount:.8f})."
                ),
            )
            # Keep the electricity convention from the prior script: efficiency is
            # electricity input required per unit useful heat served.
            elc_efficiency = electric_input / electric_heat
            add_efficiency_row(
                region=region,
                input_comm=fuel_comm("Electricity"),
                tech=elc_tech,
                vintage=period,
                output_comm=output_comm,
                efficiency=elc_efficiency,
                notes=(
                    f"Electric PH efficiency for {ind.name}: electricity input ({electric_input:.8f}) "
                    f"/ electricity useful heat served ({electric_heat:.8f}) = {elc_efficiency:.8f}. "
                    + "; ".join(rec["electric_notes"][:6])
                    + ("; ..." if len(rec["electric_notes"]) > 6 else "")
                ),
            )
            add_split_row(
                region=region,
                period=period,
                input_comm=fuel_comm("Electricity"),
                tech=elc_tech,
                proportion=1.0,
                notes=f"Electricity PH technology has a single electricity input, so LTISA = 1.0.",
            )

    # In normal mode, add explicit fuel-grade split technologies. These convert
    # base physical fuels such as I_ng into grade commodities such as I_ng_low.
    if ENABLE_NON_TEST_FUEL_SPLIT_TECHS and not TEST_MODE:
        for fuel in sorted(set(shares["fuel"].unique())):
            if fuel in ELECTRICITY_FUELS:
                continue
            base_comm = fuel_comm(fuel)
            add_commodity(base_comm, "p", f"Industrial input fuel: {fuel}")
            for grade in ("high", "med", "low"):
                grade_comm = fuel_comm(fuel, grade)
                if grade_comm not in commodity_descriptions:
                    continue
                split_tech = fuel_split_tech_name(base_comm, grade)
                add_technology(
                    tech=split_tech,
                    category="industry",
                    sub_category="fuel_grade_split",
                    description=f"Splits {base_comm} into {grade_comm} for industrial process heat.",
                )
                for region in regions:
                    for period in periods:
                        add_efficiency_row(
                            region=region,
                            input_comm=base_comm,
                            tech=split_tech,
                            vintage=period,
                            output_comm=grade_comm,
                            efficiency=DEFAULT_EFFICIENCY,
                            notes=f"Non-test fuel-grade split technology: {base_comm} -> {grade_comm}.",
                        )

    # In test mode, add a minimal ethos source and import technology for every
    # non-demand commodity currently in the database.
    if TEST_MODE:
        add_commodity(ETHOS_COMMODITY, "s", "Test-mode infinite source/ethos commodity.")
        import_targets = sorted(
            name
            for name, commodity_row in commodity_descriptions.items()
            if name != ETHOS_COMMODITY and commodity_row[1] != "d"
        )
        for commodity in import_targets:
            tech = import_tech_name(commodity)
            add_technology(
                tech=tech,
                category="import",
                sub_category="test_import",
                description=f"Test-mode import technology for {commodity}.",
            )
            for region in regions:
                add_lifetime_tech_row(
                    region=region,
                    tech=tech,
                    lifetime=IMPORT_TECH_LIFETIME,
                    notes=f"Test-mode import technology lifetime = {IMPORT_TECH_LIFETIME:g} years.",
                )
                for period in periods:
                    add_efficiency_row(
                        region=region,
                        input_comm=ETHOS_COMMODITY,
                        tech=tech,
                        vintage=period,
                        output_comm=commodity,
                        efficiency=DEFAULT_EFFICIENCY,
                        notes=f"Test-mode import from {ETHOS_COMMODITY} to {commodity}.",
                    )

    commodity_rows = sorted(set(commodity_descriptions.values()))
    technology_rows = sorted(set(technology_rows))
    demand_rows = sorted(set(demand_rows))
    existing_capacity_rows = sorted(set(existing_capacity_rows))
    efficiency_rows = sorted(set(efficiency_rows))
    split_rows = sorted(set(split_rows))
    lifetime_tech_rows = sorted(set(lifetime_tech_rows))
    tech_group_rows = sorted(set(tech_group_rows))
    tech_group_member_rows = sorted(set(tech_group_member_rows))
    limit_activity_share_rows = sorted(set(limit_activity_share_rows))

    insert_many(
        conn,
        "REPLACE INTO Commodity (name, flag, description, data_id) VALUES (?, ?, ?, ?)",
        commodity_rows,
    )

    insert_many(
        conn,
        """
        REPLACE INTO Technology
        (tech, flag, sector, category, sub_category, unlim_cap, annual, reserve, curtail,
         retire, flex, exchange, seas_stor, description, data_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        technology_rows,
    )

    insert_many(
        conn,
        "REPLACE INTO TechGroup (group_name, notes, data_id) VALUES (?, ?, ?)",
        tech_group_rows,
    )

    insert_many(
        conn,
        "REPLACE INTO TechGroupMember (group_name, tech, data_id) VALUES (?, ?, ?)",
        tech_group_member_rows,
    )

    insert_many(
        conn,
        """
        REPLACE INTO Demand
        (region, period, commodity, demand, units, notes, data_source,
         dq_cred, dq_geog, dq_struc, dq_tech, dq_time, data_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        demand_rows,
    )

    insert_many(
        conn,
        """
        REPLACE INTO ExistingCapacity
        (region, tech, vintage, capacity, units, notes, data_source,
         dq_cred, dq_geog, dq_struc, dq_tech, dq_time, data_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        existing_capacity_rows,
    )

    insert_many(
        conn,
        """
        REPLACE INTO LifetimeTech
        (region, tech, lifetime, notes, data_source,
         dq_cred, dq_geog, dq_struc, dq_tech, dq_time, data_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        lifetime_tech_rows,
    )

    insert_many(
        conn,
        """
        REPLACE INTO Efficiency
        (region, input_comm, tech, vintage, output_comm, efficiency, notes, data_source,
         dq_cred, dq_geog, dq_struc, dq_tech, dq_time, data_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        efficiency_rows,
    )

    insert_many(
        conn,
        """
        REPLACE INTO LimitTechInputSplitAnnual
        (region, period, input_comm, tech, operator, proportion, notes, data_source,
         dq_cred, dq_geog, dq_struc, dq_tech, dq_time, data_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        split_rows,
    )

    insert_many(
        conn,
        """
        REPLACE INTO LimitActivityShare
        (region, period, sub_group, super_group, operator, share, notes, data_source,
         dq_cred, dq_geog, dq_struc, dq_tech, dq_time, data_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        limit_activity_share_rows,
    )

    conn.commit()

    return {
        "Region": len(regions),
        "TimePeriod": len(time_period_rows),
        "Commodity_inserted": len(commodity_rows),
        "Technology_inserted": len(technology_rows),
        "TechGroup_inserted": len(tech_group_rows),
        "TechGroupMember_inserted": len(tech_group_member_rows),
        "Demand_inserted": len(demand_rows),
        "ExistingCapacity_inserted": len(existing_capacity_rows),
        "Efficiency_inserted": len(efficiency_rows),
        "LimitTechInputSplitAnnual_inserted": len(split_rows),
        "LimitActivityShare_inserted": len(limit_activity_share_rows),
        "LifetimeTech_inserted": len(lifetime_tech_rows),
    }

def validate_database(conn: sqlite3.Connection) -> str:
    lines = []

    table_counts = [
        "Region",
        "SeasonLabel",
        "TimeOfDay",
        "TimeSeason",
        "TimeSegmentFraction",
        "TimePeriod",
        "Commodity",
        "Technology",
        "Demand",
        "ExistingCapacity",
        "LifetimeTech",
        "TechGroup",
        "TechGroupMember",
        "Efficiency",
        "LimitTechInputSplitAnnual",
        "LimitActivityShare",
    ]
    lines.append("Row counts")
    for table in table_counts:
        count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        lines.append(f"  {table}: {count}")

    tech_count = conn.execute("SELECT COUNT(*) FROM Technology WHERE tech LIKE 'I_%'").fetchone()[0]
    lines.append(f"Industrial technologies: {tech_count}")

    base_demand_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM Commodity
        WHERE flag = 'd'
          AND name LIKE 'I_d_%'
          AND name NOT LIKE '%_ph'
          AND name NOT LIKE '%_nph'
        """
    ).fetchone()[0]
    if base_demand_count:
        lines.append(f"WARNING: Found {base_demand_count} aggregate/base demand commodities; expected zero.")
    else:
        lines.append("No aggregate/base demand commodities were inserted; demand commodities are PH/NPH only.")

    import_to_demand_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM Efficiency e
        JOIN Technology t ON t.tech = e.tech
        JOIN Commodity c ON c.name = e.output_comm
        WHERE t.tech LIKE ? AND c.flag = 'd'
        """,
        (f"{IMPORT_TECH_PREFIX}_%",),
    ).fetchone()[0]
    if import_to_demand_count:
        lines.append(f"WARNING: Found {import_to_demand_count} import-efficiency rows outputting demand commodities; expected zero.")
    else:
        lines.append("No import technologies output demand commodities.")

    split_bad = conn.execute(
        """
        SELECT region, period, tech, operator, SUM(proportion) AS total
        FROM LimitTechInputSplitAnnual
        GROUP BY region, period, tech, operator
        HAVING ABS(SUM(proportion) - 1.0) > 0.000001
        ORDER BY ABS(SUM(proportion) - 1.0) DESC
        LIMIT 20
        """
    ).fetchall()
    if split_bad:
        lines.append("WARNING: Split proportions not summing to 1.0:")
        for row in split_bad:
            lines.append(f"  {row}")
    else:
        lines.append("All LimitTechInputSplitAnnual proportions sum to 1.0 by region/period/tech/operator.")

    las_bad = conn.execute(
        """
        SELECT region, period, super_group, operator, SUM(share) AS total
        FROM LimitActivityShare
        GROUP BY region, period, super_group, operator
        HAVING ABS(SUM(share) - 1.0) > 0.000001
        ORDER BY ABS(SUM(share) - 1.0) DESC
        LIMIT 20
        """
    ).fetchall()
    if las_bad:
        lines.append("WARNING: LimitActivityShare values not summing to 1.0:")
        for row in las_bad:
            lines.append(f"  {row}")
    else:
        lines.append("All LimitActivityShare values sum to 1.0 by region/period/super_group/operator.")

    lower_techs = conn.execute(
        "SELECT tech FROM Technology WHERE tech != UPPER(tech) ORDER BY tech LIMIT 10"
    ).fetchall()
    if lower_techs:
        lines.append("WARNING: Found technology names that are not all caps:")
        for row in lower_techs:
            lines.append(f"  {row[0]}")
    else:
        lines.append("All technology names are uppercase.")

    existing_ts_count = conn.execute(
        "SELECT COUNT(*) FROM TimeSeason WHERE period = ?",
        (int(EXISTING_CAPACITY_VINTAGE),),
    ).fetchone()[0]
    existing_tsf_count = conn.execute(
        "SELECT COUNT(*) FROM TimeSegmentFraction WHERE period = ?",
        (int(EXISTING_CAPACITY_VINTAGE),),
    ).fetchone()[0]
    if existing_ts_count or existing_tsf_count:
        lines.append(
            f"WARNING: Existing vintage {EXISTING_CAPACITY_VINTAGE} appears in TimeSeason ({existing_ts_count}) "
            f"or TimeSegmentFraction ({existing_tsf_count}); expected zero."
        )
    else:
        lines.append(f"Existing vintage {EXISTING_CAPACITY_VINTAGE} is excluded from TimeSeason and TimeSegmentFraction.")

    for extra_period in EXTRA_TIME_PERIODS:
        demand_extra = conn.execute("SELECT COUNT(*) FROM Demand WHERE period = ?", (int(extra_period),)).fetchone()[0]
        ltisa_extra = conn.execute("SELECT COUNT(*) FROM LimitTechInputSplitAnnual WHERE period = ?", (int(extra_period),)).fetchone()[0]
        las_extra = conn.execute("SELECT COUNT(*) FROM LimitActivityShare WHERE period = ?", (int(extra_period),)).fetchone()[0]
        ts_extra = conn.execute("SELECT COUNT(*) FROM TimeSeason WHERE period = ?", (int(extra_period),)).fetchone()[0]
        tsf_extra = conn.execute("SELECT COUNT(*) FROM TimeSegmentFraction WHERE period = ?", (int(extra_period),)).fetchone()[0]
        if any([demand_extra, ltisa_extra, las_extra, ts_extra, tsf_extra]):
            lines.append(
                f"WARNING: Extra TimePeriod-only period {extra_period} has data rows: "
                f"Demand={demand_extra}, LTISA={ltisa_extra}, LAS={las_extra}, "
                f"TimeSeason={ts_extra}, TimeSegmentFraction={tsf_extra}."
            )
        else:
            lines.append(f"Extra TimePeriod-only period {extra_period} has no demand/LTISA/LAS/time-segment rows.")

    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk:
        lines.append("WARNING: Foreign-key issues:")
        for row in fk[:20]:
            lines.append(f"  {row}")
    else:
        lines.append("Foreign-key check passed.")

    return "\n".join(lines)


def build_database(csv_path: Path, schema_path: Path, out_path: Path, report_path: Path | None = None, overwrite: bool = False) -> None:
    if out_path.exists() and not overwrite:
        raise FileExistsError(f"{out_path} already exists. Use --overwrite to replace it.")

    if out_path.exists():
        out_path.unlink()

    df = read_source(csv_path)
    demand, shares, baseline_demand = build_model_frames(df)

    conn = sqlite3.connect(out_path)
    try:
        load_schema(conn, schema_path)
        counts = populate_database(conn, demand, shares, baseline_demand)
        report = validate_database(conn)
        config_report = (
            f"Model config: {DATASET_VERSION}\n"
            f"Model periods with generated data: {MODEL_PERIODS}\n"
            f"Extra TimePeriod-only periods: {EXTRA_TIME_PERIODS}\n"
            f"Demand multiplier source periods: {DEMAND_MULTIPLIER_SOURCE_PERIOD_BY_MODEL_PERIOD}\n"
            f"Existing capacity vintage: {EXISTING_CAPACITY_VINTAGE}\n"
            f"Test mode: {TEST_MODE}\n"
            f"Test seasons: {TEST_SEASONS}\n"
            f"Test time-of-day labels: {TEST_TIME_OF_DAY}\n"
            f"Test import technology lifetime: {IMPORT_TECH_LIFETIME:g}\n"
            "Test import targets: non-demand commodities only; demand commodities are excluded from import technologies.\n"
            f"Non-test fuel split technologies enabled: {ENABLE_NON_TEST_FUEL_SPLIT_TECHS}\n"
            f"Excluded regions: {sorted(REGIONS_TO_EXCLUDE)}\n"
            f"Electrification enabled: {ENABLE_ELECTRIFICATION}\n"
            f"Active electrification stage: {ACTIVE_ELECTRIFICATION_STAGE}\n"
            f"Electrification start year: {ELECTRIFICATION_START_YEAR}\n"
            f"Electrification completion years: {ELECTRIFICATION_STAGE_COMPLETION_YEARS}\n"
            f"Electric boiler efficiencies: {ELECTRIC_BOILER_EFFICIENCY_BY_GRADE}\n\n"
        )
        report = config_report + "Inserted rows\n" + "\n".join(f"  {k}: {v}" for k, v in counts.items()) + "\n\n" + report
    finally:
        conn.close()

    if report_path:
        report_path.write_text(report + "\n", encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build an industrial heat SQLite database from 2023 agg-sector NRCan tidy CSV data, scaling future periods by configured multipliers.")
    parser.add_argument("--csv", default="master_tidy_agg.csv", help="Input tidy CSV path.")
    parser.add_argument("--schema", default="schema.sql", help="Input schema.sql path.")
    parser.add_argument("--out", default="agg_industry_heat.sqlite", help="Output SQLite database path.")
    parser.add_argument("--report", default="agg_industry_heat_validation.txt", help="Validation report path.")
    parser.add_argument("--overwrite", action="store_true", help="Replace the output database if it already exists.")
    parser.add_argument(
        "--model-version",
        choices=sorted(MODEL_CONFIGS),
        default="v3",
        help="Model configuration to use. v3 keeps the current periods. v4 ends in 2045 and shifts demand multipliers forward one period.",
    )
    parser.add_argument(
        "--electrification-stage",
        type=int,
        default=None,
        help="Select the single active electrification stage to apply for this run. Defaults to ACTIVE_ELECTRIFICATION_STAGE in the script.",
    )
    parser.add_argument("--electrification-start-year", type=int, default=None, help="Override ELECTRIFICATION_START_YEAR.")
    parser.add_argument("--stage-1-completion", type=int, default=None, help="Override stage 1 electrification completion year.")
    parser.add_argument("--stage-2-completion", type=int, default=None, help="Override stage 2 electrification completion year.")
    parser.add_argument("--stage-3-completion", type=int, default=None, help="Override stage 3 electrification completion year.")
    parser.add_argument(
        "--test-mode",
        action="store_true",
        help=(
            "Create arbitrary season/time-of-day rows plus ethos/import technologies "
            "for non-demand commodities only. Import technologies receive a 5-year LifetimeTech value."
        ),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    apply_model_config(args.model_version)
    apply_test_mode(args.test_mode)
    apply_electrification_schedule(
        active_stage=args.electrification_stage,
        start_year=args.electrification_start_year,
        stage_1_completion=args.stage_1_completion,
        stage_2_completion=args.stage_2_completion,
        stage_3_completion=args.stage_3_completion,
    )
    build_database(
        csv_path=Path(args.csv),
        schema_path=Path(args.schema),
        out_path=Path(args.out),
        report_path=Path(args.report) if args.report else None,
        overwrite=args.overwrite,
    )
    print(f"Created {args.out} using model version {DATASET_VERSION}; test_mode={TEST_MODE}")
    if args.report:
        print(f"Wrote {args.report}")


if __name__ == "__main__":
    main()
