# Aggregated Industry Heat SQLite Builder

This project builds a SQLite database for aggregated Canadian industrial heat demand from a tidy aggregated-industry CSV and a `schema.sql` file. The script is designed for Temoa/CANOE-style modelling where industry process heat is split by fuel, temperature grade, and staged electrification assumptions.

The main script is:

```text
build_agg_industry_sqlite_fueltech_groups_qa.py
```

## What the script does

The script reads the tidy CSV, keeps only the `agg` sector industrial tables, extracts the 10 configured industries, and writes a SQLite database using `schema.sql`.

Key behaviour:

- Uses 2023 as the baseline year.
- Removes national/aggregate regions that should not be modelled, including `CA` and `ATL`.
- Converts `BCT` to `BC` in all output tables.
- Creates `TimePeriod` rows for 2023 as an existing period and future model periods as future periods.
- Creates `ExistingCapacity` using 2023 demand divided by `EXISTING_CAPACITY_UTILIZATION`.
- Splits industry demand into process heat (`PH`) and non-process heat (`NPH`) using the configured `ph_fraction` values.
- Removes redundant PH or NPH technologies, demand commodities, efficiencies, and split rows when `ph_fraction` is exactly `0.0` or `1.0`.
- Uses all-caps technology names, for example `I_CEMENT_NG_PH` and `I_CONSTRUCTION_NPH`.
- Does not create base aggregate demand commodities such as `I_d_CEMENT`; only active split demand commodities such as `I_d_CEMENT_ph` or `I_d_CONSTRUCTION_nph` are created.

## Inputs

The script expects:

```text
master_tidy_agg.csv
schema.sql
```

The CSV must contain at least these columns:

```text
source_system, source_url, source_type, sector, jurisdiction, requested_year,
table_number, page, parser_name, table_title, section, entity, metric, unit,
year, value, is_share
```

The script keeps rows where:

```text
sector = agg
```

and then identifies industry tables from titles ending with:

```text
Secondary Energy Use and GHG Emissions
```

## Requirements

Python packages:

```bash
pip install pandas
```

SQLite support is provided by Python's built-in `sqlite3` module.

## Basic usage

### Windows PowerShell or Command Prompt

```bat
python build_agg_industry_sqlite_fueltech_groups_qa.py ^
  --csv "master_tidy_agg.csv" ^
  --schema "schema.sql" ^
  --out agg_industry_heat.sqlite ^
  --report agg_industry_heat_validation.txt ^
  --model-version v3 ^
  --electrification-stage 1 ^
  --overwrite
```

### macOS/Linux

```bash
python build_agg_industry_sqlite_fueltech_groups_qa.py \
  --csv "master_tidy_agg.csv" \
  --schema "schema.sql" \
  --out agg_industry_heat.sqlite \
  --report agg_industry_heat_validation.txt \
  --model-version v3 \
  --electrification-stage 1 \
  --overwrite
```

## Command-line options

| Option | Purpose |
|---|---|
| `--csv` | Path to the tidy aggregated-industry CSV. |
| `--schema` | Path to `schema.sql`. |
| `--out` | Output SQLite database path. |
| `--report` | Output validation report path. |
| `--overwrite` | Replace the output database if it already exists. |
| `--model-version v3` | Uses periods 2025–2050, plus an extra 2055 row in `TimePeriod` only. |
| `--model-version v4` | Uses periods 2025–2045 and shifts demand multipliers forward by one period. |
| `--electrification-stage` | Selects the single active electrification stage dictionary to use. |
| `--electrification-start-year` | Optional override for the start of the linear electrification ramp. |
| `--stage-1-completion` | Optional override for the Stage 1 completion year. |
| `--stage-2-completion` | Optional override for the Stage 2 completion year. |
| `--stage-3-completion` | Optional override for the Stage 3 completion year. |
| `--test-mode` | Adds simple seasons/time-of-day rows and import technologies for QA/testing. |

## Model versions

### `v3`

`v3` uses these model periods for data-bearing model rows:

```text
2025, 2030, 2035, 2040, 2045, 2050
```

It also adds an extra future period to `TimePeriod` only:

```text
2055
```

No demand, `LimitTechInputSplitAnnual`, `LimitActivityShare`, `TimeSeason`, or `TimeSegmentFraction` rows are created for 2055.

### `v4`

`v4` uses:

```text
2025, 2030, 2035, 2040, 2045
```

and shifts demand multipliers forward:

```text
2025 uses the 2030 multiplier
2030 uses the 2035 multiplier
2035 uses the 2040 multiplier
2040 uses the 2045 multiplier
2045 uses the 2050 multiplier
```

## Time periods

The 2023 baseline period is inserted as an existing period:

```text
period = 2023
flag   = e
```

Future periods are inserted with:

```text
flag = f
```

## Industry configuration

Industries are configured in the `INDUSTRIES` dictionary. Each entry has a model code and a process-heat fraction:

```python
INDUSTRIES = {
    "Cement": {"code": "CEMENT", "ph_fraction": 1.0},
    "Chemicals": {"code": "CHEMICALS", "ph_fraction": 0.34},
    ...
}
```

The `ph_fraction` controls whether PH and/or NPH demand is created:

```text
ph_fraction = 1.0  -> PH only
ph_fraction = 0.0  -> NPH only
0 < ph_fraction < 1 -> both PH and NPH
```

## Process heat technology structure

Process heat uses fuel-specific technologies instead of one bundled technology. For Cement, examples include:

```text
I_CEMENT_COAL_PH
I_CEMENT_DSL_PH
I_CEMENT_ELC_PH
I_CEMENT_NG_PH
I_CEMENT_PCOKE_PH
```

All of these output directly to the process-heat demand commodity:

```text
I_d_CEMENT_ph
```

Each process-heat industry also has a technology group, for example:

```text
I_CEMENT_PH_GROUP
```

`TechGroupMember` links the fuel-specific process-heat technologies into that group. `LimitActivityShare` controls the useful-heat share assigned to each technology in the group.

This structure avoids the earlier issue where changing electricity efficiency inside one bundled process-heat technology changed the scaling of unrelated fuels.

## Process heat fuel-grade splits

Non-electric process-heat fuels are split into temperature grades using:

```python
GRADE_SPLIT_BY_REGION_INDUSTRY_FUEL
```

The lookup supports specific and wildcard rules. More specific rules override broader ones.

Example:

```python
GRADE_SPLIT_BY_REGION_INDUSTRY_FUEL = {
    ("*", "*", "*"): {"high": 1/3, "med": 1/3, "low": 1/3},
    ("AB", "Cement", "Natural Gas"): {"high": 0.0, "med": 0.82581101, "low": 0.17418899},
}
```

Lookup priority is:

```text
(region, industry, fuel)
(region, industry, *)
(region, *, fuel)
(*, industry, fuel)
(*, industry, *)
(*, *, fuel)
(*, *, *)
```

## Electrification

Only one electrification stage is active per generated database.

The active stage is selected by:

```bash
--electrification-stage 1
```

or by editing:

```python
ACTIVE_ELECTRIFICATION_STAGE = 1
```

Stage targets are configured in:

```python
Stage_1_electrification
Stage_2_electrification
Stage_3_electrification
```

Each stage dictionary maps `(region, industry)` to electrification fractions by temperature grade:

```python
Stage_1_electrification = {
    ("*", "*"): {"high": 0, "medium": 0.5, "low": 1},
    ("*", "Chemicals"): {"high": 0, "medium": 0, "low": 1},
}
```

The schedule is configured with:

```python
ELECTRIFICATION_START_YEAR = 2025
ELECTRIFICATION_STAGE_COMPLETION_YEARS = {
    1: 2030,
    2: 2035,
    3: 2040,
    4: 2045,
    5: 2050,
}
```

Only stages with matching stage dictionaries can currently be selected. The extra stage completion years are retained for scenario bookkeeping.

The first model period uses the original 2023 fuel shares. After that, the selected electrification stage ramps linearly between the start year and the selected stage completion year.

## Non-process heat structure

NPH remains simpler than PH. Each active NPH industry has one technology, for example:

```text
I_CONSTRUCTION_NPH
```

It outputs to:

```text
I_d_CONSTRUCTION_nph
```

`LimitTechInputSplitAnnual` uses the normalized 2023 fuel shares for that region and industry.

## Test mode

Test mode is intended for quick QA/debugging without requiring a full upstream supply system.

Enable it with:

```bash
--test-mode
```

Test mode creates:

```text
SeasonLabel: 1, 2
TimeOfDay: 1, 2
TimeSeason
TimeSegmentFraction
I_ethos
import technologies for non-demand commodities
LifetimeTech = 5 years for import technologies
```

`TimeSeason` and `TimeSegmentFraction` are created only for future data-bearing model periods. They are not created for 2023, and v3's extra 2055 period is also excluded.

Import technologies are not created for demand commodities. This prevents imports from directly satisfying demands without passing through the industrial technologies.

## Non-test fuel split technologies

In non-test mode, the script creates fuel split technologies that convert base commodities into temperature-grade commodities. For example:

```text
I_ng -> I_ng_high
I_ng -> I_ng_med
I_ng -> I_ng_low
```

These split technologies are skipped in test mode because test-mode imports can import the grade commodities directly.

## Main output tables populated

Depending on mode and schema support, the script populates tables such as:

```text
DataSet
DataSource
Region
SectorLabel
TimePeriod
Commodity
Technology
Demand
ExistingCapacity
Efficiency
LimitTechInputSplitAnnual
TechGroup
TechGroupMember
LimitActivityShare
LifetimeTech
SeasonLabel
TimeOfDay
TimeSeason
TimeSegmentFraction
```

## QA checks

The validation report checks for issues such as:

- Foreign-key violations.
- `LimitTechInputSplitAnnual` values not summing to 1.0 by region, period, technology, and operator.
- `LimitActivityShare` values not summing to 1.0 by region, period, group, and operator.
- Lowercase technology names.
- Base aggregate demand commodities such as `I_d_CEMENT` being inserted.
- Test-mode import technologies outputting demand commodities.
- `2023` appearing in `TimeSeason` or `TimeSegmentFraction`.
- v3's extra `2055` period receiving model data rows.

A successful validation report should include messages similar to:

```text
All technology names are uppercase.
All LimitTechInputSplitAnnual proportions sum to 1.0.
All LimitActivityShare values sum to 1.0.
Foreign-key check passed.
No aggregate/base demand commodities were inserted; demand commodities are PH/NPH only.
No import technologies output demand commodities.
Existing vintage 2023 is excluded from TimeSeason and TimeSegmentFraction.
```

## Useful SQLite inspection queries

After generating a database, useful checks include:

```sql
SELECT period, flag FROM TimePeriod ORDER BY period;
```

```sql
SELECT DISTINCT tech FROM Technology WHERE tech LIKE 'I_CEMENT%' ORDER BY tech;
```

```sql
SELECT region, period, super_group, SUM(proportion) AS total
FROM LimitActivityShare
GROUP BY region, period, super_group
HAVING ABS(SUM(proportion) - 1.0) > 0.000001;
```

```sql
SELECT region, period, tech, SUM(proportion) AS total
FROM LimitTechInputSplitAnnual
GROUP BY region, period, tech
HAVING ABS(SUM(proportion) - 1.0) > 0.000001;
```

```sql
SELECT *
FROM ExistingCapacity
WHERE vintage = 2023
ORDER BY region, tech;
```

## Recommended generated files

A typical run produces:

```text
agg_industry_heat.sqlite
agg_industry_heat_validation.txt
```

Keep the validation report with the database so QA decisions can be reproduced later.

## Notes

This script is a generated data-preparation utility for modelling and QA. Review the industry fractions, grade splits, electrification targets, and demand multipliers before using the output database in production modelling runs.
