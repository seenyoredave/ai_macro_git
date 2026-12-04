from __future__ import annotations

import calendar
from io import BytesIO
import re
from pathlib import Path

import pandas as pd

from water.ledger import normalize_observations

PARSER_VERSION = "eia-thermoelectric-v2.0"

def source_id(year: int) -> str:
    return f"eia-thermoelectric-cooling-water-{year}-summary"

def reporting_year(raw: pd.DataFrame) -> int:
    years = raw["Year"].dropna().unique()
    if len(years) != 1 or raw["Year"].isna().any():
        raise ValueError("EIA summary must contain one complete reporting year")
    return int(years[0])

def active_eia_summary(summary: dict) -> dict:
    current = summary.get("eia_thermoelectric")
    if isinstance(current, dict) and current.get("year"):
        return current
    candidates = [v for k, v in summary.items() if re.fullmatch(r"eia_\d{4}_thermoelectric", k) and isinstance(v, dict) and v.get("year")]
    return max(candidates, key=lambda row: int(row["year"])) if candidates else {}

def _annual_divisor(raw: pd.DataFrame) -> float:
    return 1000.0 * (366 if calendar.isleap(reporting_year(raw)) else 365)
WITHDRAWAL_COLUMN = "Water Withdrawal Volume (Million Gallons)"
CONSUMPTION_COLUMN = "Water Consumption Volume (Million Gallons)"

SOURCE_MAP = {
    "Surface": "surface_water",
    "Ground": "groundwater",
    "Discharge": "reclaimed_wastewater",
    "Mixed": "mixed",
    "Other": "other",
}
QUALITY_MAP = {
    "Fresh": "fresh",
    "Saline": "saline",
    "Brackish": "brackish",
    "Reclaimed": "reclaimed",
    "Mixed": "mixed",
    "Other": "other",
}

def load_raw_frame(path: str | Path | bytes, *, expected_year: int | None = None) -> pd.DataFrame:
    required = {"Plant Code", "Plant Name", "State", "Year", "Month", "Generator ID", "Boiler ID", "Cooling ID", "Water Type", "Water Source", "Cooling System Type", WITHDRAWAL_COLUMN, CONSUMPTION_COLUMN}
    def clean(value):
        return " ".join(str(value).split()) if pd.notna(value) else ""
    source = BytesIO(path) if isinstance(path, bytes) else path
    with pd.ExcelFile(source, engine="openpyxl") as book:
        preferred = [name for name in book.sheet_names if name.strip().casefold() == "summary"]
        def find_headers(names):
            matches = []
            for name in names:
                sample = book.parse(name, header=None, nrows=32, dtype=object)
                for idx, row in sample.iterrows():
                    labels = [clean(value) for value in row]
                    if required.issubset(labels):
                        if any(labels.count(field) != 1 for field in required):
                            raise ValueError("EIA summary has duplicate required headers")
                        matches.append((name, idx))
            return matches
        candidates = find_headers(preferred) if preferred else []
        if not candidates:
            candidates = find_headers([name for name in book.sheet_names if name not in preferred])
        if len(candidates) != 1:
            raise ValueError("EIA cooling-water workbook has no unique summary table with the required units and columns")
        sheet, header = candidates[0]
        frame = book.parse(sheet, header=header, dtype=object)
    frame.columns = [clean(column) for column in frame.columns]
    if frame.empty:
        raise ValueError("EIA cooling-water summary is empty")
    for column in ("Year", "Month"):
        numeric = pd.to_numeric(frame[column], errors="coerce")
        if numeric.isna().any() or not (numeric % 1 == 0).all():
            raise ValueError(f"EIA summary has invalid {column} values")
        frame[column] = numeric.astype("Int64")
    year = reporting_year(frame)
    if expected_year is not None and year != expected_year:
        raise ValueError("EIA workbook reporting year does not match its publisher release")
    if set(frame["Month"].astype(int)) != set(range(1, 13)):
        raise ValueError("EIA summary does not cover all twelve months")
    plant = pd.to_numeric(frame["Plant Code"], errors="coerce")
    if plant.isna().any() or not (plant.gt(0) & (plant % 1 == 0)).all():
        raise ValueError("EIA summary contains invalid plant identifiers")
    if frame[["Plant Code", "Year", "Month", "Generator ID", "Boiler ID", "Cooling ID"]].duplicated().any():
        raise ValueError("EIA summary contains duplicate plant/month/cooling records")
    for column in (WITHDRAWAL_COLUMN, CONSUMPTION_COLUMN):
        original = frame[column]
        numeric = pd.to_numeric(original, errors="coerce")
        present = original.notna() & original.astype(str).str.strip().ne("")
        if (present & numeric.isna()).any() or numeric.isin([float("inf"), -float("inf")]).any() or not numeric.notna().any():
            raise ValueError(f"EIA summary contains invalid or absent reported values for {column}")
        frame[column] = numeric
    frame.attrs["source_row_start"] = int(header) + 2
    return frame

def _quality_flag(withdrawal, consumption) -> str:
    flags = []
    if pd.notna(withdrawal) and withdrawal < 0:
        flags.append("negative_withdrawal")
    if pd.notna(consumption) and consumption < 0:
        flags.append("negative_consumption")
    if pd.notna(withdrawal) and pd.notna(consumption) and consumption > withdrawal:
        flags.append("consumption_exceeds_withdrawal")
    return ";".join(flags)

def normalize_observation_ledger(raw: pd.DataFrame, *, retrieved_at: str | None = None) -> pd.DataFrame:
    rows = []
    identifier = source_id(reporting_year(raw))
    for row_number, (_, row) in enumerate(raw.iterrows(), start=raw.attrs.get("source_row_start", 4)):
        year = int(row["Year"])
        month = int(row["Month"])
        start = pd.Timestamp(year=year, month=month, day=1)
        end = pd.Timestamp(year=year, month=month, day=calendar.monthrange(year, month)[1])
        plant_numeric = pd.to_numeric(row.get("Plant Code"), errors="coerce")
        plant_code = str(int(plant_numeric)) if pd.notna(plant_numeric) else str(row.get("Plant Code") or "").strip()
        generator = str(row.get("Generator ID") or "").strip()
        boiler = str(row.get("Boiler ID") or "").strip()
        cooling = str(row.get("Cooling ID") or "").strip()
        source_category = SOURCE_MAP.get(str(row.get("Water Source") or "").strip(), "unknown")
        quality = QUALITY_MAP.get(str(row.get("Water Type") or "").strip(), "unknown")
        withdrawal = pd.to_numeric(row.get(WITHDRAWAL_COLUMN), errors="coerce")
        consumption = pd.to_numeric(row.get(CONSUMPTION_COLUMN), errors="coerce")
        flag = _quality_flag(withdrawal, consumption)
        for flow_type, value, column in [
            ("withdrawal", withdrawal, WITHDRAWAL_COLUMN),
            ("consumptive_use", consumption, CONSUMPTION_COLUMN),
        ]:
            if pd.isna(value):
                continue
            rows.append({
                "observation_id": f"{identifier}:{plant_code}:{year}-{month:02d}:{generator}:{boiler}:{cooling}:{flow_type}",
                "entity_id": f"eia:plant:{plant_code}",
                "site_id": f"eia:cooling:{plant_code}:{cooling}:{boiler}:{generator}",
                "geography_type": "power_plant",
                "geography_id": plant_code,
                "state": str(row.get("State") or "").strip(),
                "county": "",
                "period_start": start,
                "period_end": end,
                "temporal_resolution": "monthly",
                "flow_type": flow_type,
                "original_value": float(value),
                "original_unit": "million gallons",
                "volume_million_gallons": float(value),
                "average_mgd": float(value) / end.days_in_month,
                "source_category": source_category,
                "water_quality_class": quality,
                "use_category": "thermoelectric_power",
                "measurement_basis": "reported_estimate",
                "evidence_class": "reported",
                "source_id": identifier,
                "source_record_id": f"row-{row_number}:{column}",
                "retrieved_at": retrieved_at,
                "source_revision_date": pd.NaT,
                "method_version": PARSER_VERSION,
                "quality_flag": flag,
                "confidence_grade": "A" if not flag else "A-flagged",
                "missing_reason": "",
            })
    return normalize_observations(pd.DataFrame(rows))

def plant_summary(raw: pd.DataFrame) -> pd.DataFrame:
    frame = raw.copy()
    for column in [WITHDRAWAL_COLUMN, CONSUMPTION_COLUMN]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["Quality Flag"] = [
        _quality_flag(withdrawal, consumption)
        for withdrawal, consumption in zip(frame[WITHDRAWAL_COLUMN], frame[CONSUMPTION_COLUMN])
    ]
    def joined(series):
        values = sorted({str(value).strip() for value in series.dropna() if str(value).strip()})
        return " / ".join(values)
    output = frame.groupby(["Plant Code", "Plant Name", "State"], dropna=False).agg(
        **{
            "Withdrawal Million Gallons": (WITHDRAWAL_COLUMN, lambda x: x.sum(min_count=1)),
            "Consumption Million Gallons": (CONSUMPTION_COLUMN, lambda x: x.sum(min_count=1)),
            "Withdrawal Records": (WITHDRAWAL_COLUMN, "count"),
            "Consumption Records": (CONSUMPTION_COLUMN, "count"),
            "Water Type": ("Water Type", joined),
            "Water Source": ("Water Source", joined),
            "Cooling System": ("Cooling System Type", joined),
            "Quality Flags": ("Quality Flag", lambda x: joined(x[x.astype(str).str.len() > 0])),
        }
    ).reset_index()
    output["Withdrawal Bgal/day"] = output["Withdrawal Million Gallons"] / _annual_divisor(raw)
    output["Consumption Bgal/day"] = output["Consumption Million Gallons"] / _annual_divisor(raw)
    return output

def group_summary(raw: pd.DataFrame, field: str) -> pd.DataFrame:
    if field not in {"Water Type", "Water Source", "Cooling System Type", "State"}:
        raise ValueError(f"Unsupported EIA grouping: {field}")
    frame = raw.copy()
    frame[field] = frame[field].fillna("Unknown").replace("", "Unknown")
    output = frame.groupby(field, dropna=False).agg(
        **{
            "Withdrawal Million Gallons": (WITHDRAWAL_COLUMN, lambda x: pd.to_numeric(x, errors="coerce").sum(min_count=1)),
            "Consumption Million Gallons": (CONSUMPTION_COLUMN, lambda x: pd.to_numeric(x, errors="coerce").sum(min_count=1)),
            "Plants": ("Plant Code", "nunique"),
            "Records": ("Plant Code", "size"),
        }
    ).reset_index().rename(columns={field: "Group"})
    output["Grouping"] = field
    output["Withdrawal Bgal/day"] = output["Withdrawal Million Gallons"] / _annual_divisor(raw)
    output["Consumption Bgal/day"] = output["Consumption Million Gallons"] / _annual_divisor(raw)
    return output

def national_summary(raw: pd.DataFrame) -> dict:
    withdrawal = pd.to_numeric(raw[WITHDRAWAL_COLUMN], errors="coerce")
    consumption = pd.to_numeric(raw[CONSUMPTION_COLUMN], errors="coerce")
    flags = pd.Series([_quality_flag(w, c) for w, c in zip(withdrawal, consumption)])
    plant_withdrawal = raw.loc[withdrawal.notna(), "Plant Code"].nunique()
    plant_consumption = raw.loc[consumption.notna(), "Plant Code"].nunique()
    return {
        "year": reporting_year(raw),
        "records": int(len(raw)),
        "plants": int(raw["Plant Code"].nunique()),
        "plants_with_withdrawal": int(plant_withdrawal),
        "plants_with_consumption": int(plant_consumption),
        "withdrawal_million_gallons": float(withdrawal.sum(min_count=1)),
        "consumption_million_gallons": float(consumption.sum(min_count=1)),
        "withdrawal_bgal_day": float(withdrawal.sum(min_count=1) / _annual_divisor(raw)),
        "consumption_bgal_day": float(consumption.sum(min_count=1) / _annual_divisor(raw)),
        "flagged_records": int(flags.astype(bool).sum()),
        "consumption_exceeds_withdrawal_records": int(flags.str.contains("consumption_exceeds_withdrawal", na=False).sum()),
        "negative_consumption_records": int(flags.str.contains("negative_consumption", na=False).sum()),
    }
