from __future__ import annotations

import numpy as np
import pandas as pd

from config.market_clock import market_date
from loaders.edgar_archive import (
    EDGAR_MAX_ANNUAL_AGE_DAYS,
    EDGAR_PERIOD_ALIGNMENT_DAYS,
    EDGAR_PRIOR_PERIOD_MAX_DAYS,
    EDGAR_PRIOR_PERIOD_MIN_DAYS,
)

ANNUAL_FORMS = {
    "10-K",
    "10-K/A",
    "20-F",
    "20-F/A",
    "40-F",
    "40-F/A",
}


US_GAAP_REVENUE_CONCEPTS = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
]


US_GAAP_CAPEX_CONCEPTS = [
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
    "PaymentsToAcquirePropertyPlantAndEquipmentIntangibleAssetsAndOtherLongLivedAssets",
    "PaymentsToAcquirePropertyPlantAndEquipmentAndOtherProductiveAssets",
    "PaymentsToAcquireOtherPropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
    "PropertyPlantAndEquipmentAdditions",
    "AdditionsToPropertyPlantAndEquipment",
    "CapitalExpenditures",
    "CapitalExpenditure",
]


IFRS_REVENUE_CONCEPTS = [
    "Revenue",
    "RevenueFromContractsWithCustomers",
]


IFRS_CAPEX_CONCEPTS = [
    "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
    "PurchaseOfPropertyPlantAndEquipment",
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "AdditionsToPropertyPlantAndEquipment",
    "CapitalExpenditures",
]


def get_taxonomy_facts(company_facts, taxonomy):
    return company_facts.get("facts", {}).get(taxonomy, {})


def get_usd_unit_facts(taxonomy_facts, concept):
    concept_payload = taxonomy_facts.get(concept, {})
    units = concept_payload.get("units", {})

    for unit_name, rows in units.items():
        if str(unit_name).upper().strip() == "USD":
            return rows

    return []


def _all_monetary_unit_facts(taxonomy_facts, concept):
    concept_payload = taxonomy_facts.get(concept, {})
    units = concept_payload.get("units", {})

    return {
        str(unit_name): rows
        for unit_name, rows in units.items()
        if isinstance(rows, list)
    }


def _fact_period_days(fact):
    try:
        start = pd.to_datetime(fact.get("start"), errors="coerce")
        end = pd.to_datetime(fact.get("end"), errors="coerce")

        if pd.isna(start) or pd.isna(end):
            return None

        return int((end - start).days)
    except Exception:
        return None


def _fact_end_date(fact):
    try:
        parsed = pd.to_datetime(fact.get("end"), errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.date()
    except Exception:
        return None


def _fact_fiscal_year(fact):
    end_date = _fact_end_date(fact)
    end_year = end_date.year if end_date is not None else None
    fy = fact.get("fy", None)

    try:
        if fy is not None and not pd.isna(fy):
            fy = int(fy)

            if end_year is None or abs(fy - end_year) <= 1:
                return fy
    except Exception:
        pass

    return end_year


def _is_annual_fact(fact):
    form = str(fact.get("form", "")).upper().strip()

    if form not in ANNUAL_FORMS:
        return False

    period_days = _fact_period_days(fact)

    if period_days is None:
        return False

    return 300 <= period_days <= 380


def _annual_fact_rows(taxonomy_facts, concepts, *, unit="USD", prefer_concept=False):
    rows = []

    for concept_priority, concept in enumerate(concepts):
        if unit == "USD":
            facts = get_usd_unit_facts(taxonomy_facts, concept)
        else:
            facts = _all_monetary_unit_facts(taxonomy_facts, concept).get(unit, [])

        for fact in facts:
            if not _is_annual_fact(fact):
                continue

            end_date = _fact_end_date(fact)
            fiscal_year = _fact_fiscal_year(fact)

            if end_date is None or fiscal_year is None or end_date > market_date():
                continue

            try:
                value = float(fact.get("val", np.nan))
            except Exception:
                continue

            if not np.isfinite(value):
                continue

            filed = pd.to_datetime(fact.get("filed"), errors="coerce")
            fp = str(fact.get("fp", "")).upper().strip()

            rows.append({
                "Concept": concept,
                "ConceptPriority": int(concept_priority),
                "FY": int(fiscal_year),
                "FP": fp,
                "Form": str(fact.get("form", "")).upper().strip(),
                "Filed": filed,
                "StartDate": pd.Timestamp(fact["start"]).date(),
                "End": end_date.isoformat(),
                "EndDate": end_date,
                "Value": value,
                "Accession": fact.get("accn", None),
                "AnnualConfidence": 0 if fp == "FY" else 1,
                "Unit": unit,
            })

    if not rows:
        return pd.DataFrame()

    raw = pd.DataFrame(rows)

    selected = []

    for _, group in raw.groupby("EndDate", sort=True):
        group = group.copy()
        group["FiledSort"] = group["Filed"].fillna(pd.Timestamp.min)
        # Consolidated total revenue must not be displaced by a more
        # recently filed narrower revenue concept for the same period.
        columns = (["ConceptPriority", "FiledSort", "AnnualConfidence"]
                   if prefer_concept else ["FiledSort", "AnnualConfidence", "ConceptPriority"])
        directions = [True, False, True] if prefer_concept else [False, True, True]
        group = group.sort_values(columns, ascending=directions, kind="stable")
        selected.append(group.iloc[0])

    result = pd.DataFrame(selected)
    result = result.drop(columns=["FiledSort"], errors="ignore")
    result = result.sort_values("EndDate", kind="stable").reset_index(drop=True)
    return result


def annual_fact_series(taxonomy_facts, concepts):
    return _annual_fact_rows(taxonomy_facts, concepts, unit="USD")


def _row_for_end(series_df, target_end, tolerance_days=0):
    if series_df is None or series_df.empty or target_end is None:
        return None

    df = series_df.copy()
    df["EndDate"] = pd.to_datetime(df["EndDate"], errors="coerce").dt.date
    df = df.dropna(subset=["EndDate", "Value"])

    if df.empty:
        return None

    df["Distance"] = df["EndDate"].map(lambda value: abs((value - target_end).days))
    df = df[df["Distance"] <= int(tolerance_days)].copy()

    if df.empty:
        return None

    return df.sort_values(["Distance", "EndDate"], ascending=[True, False]).iloc[0]


def _value_and_growth_for_period(series_df, target_end, *, use_abs=False, same_concept=False):
    selected = _row_for_end(series_df, target_end, tolerance_days=EDGAR_PERIOD_ALIGNMENT_DAYS)

    if selected is None:
        return np.nan, np.nan, None, None

    value = float(selected["Value"])
    if use_abs:
        value = abs(value)

    selected_end = selected["EndDate"]
    selected_fy = int(selected["FY"])

    candidates = series_df.copy()
    candidates["EndDate"] = pd.to_datetime(candidates["EndDate"], errors="coerce").dt.date
    candidates["DaysBefore"] = candidates["EndDate"].map(
        lambda end: (selected_end - end).days if end is not None else np.nan
    )
    candidates = candidates[
        candidates["DaysBefore"].between(
            EDGAR_PRIOR_PERIOD_MIN_DAYS,
            EDGAR_PRIOR_PERIOD_MAX_DAYS,
            inclusive="both",
        )
    ].copy()

    if same_concept:
        candidates = candidates[candidates["Concept"].eq(selected["Concept"])]

    growth = np.nan

    if not candidates.empty:
        candidates["DistanceFromYear"] = (candidates["DaysBefore"] - 365).abs()
        prior = candidates.sort_values(
            ["DistanceFromYear", "EndDate"],
            ascending=[True, False],
        ).iloc[0]
        prior_value = float(prior["Value"])

        if use_abs:
            prior_value = abs(prior_value)

        if prior_value != 0 and not pd.isna(prior_value):
            growth = (value / prior_value) - 1

    return value, growth, selected_fy, selected_end


def discover_capex_concepts(taxonomy_facts, *, unit="USD"):
    discovered = []
    include_markers = [
        "PROPERTYPLANTANDEQUIPMENT",
        "PRODUCTIVEASSETS",
        "CAPITALEXPENDITURE",
    ]
    action_markers = [
        "PAYMENT",
        "PURCHASE",
        "ACQUIRE",
        "ADDITION",
        "EXPENDITURE",
    ]
    exclude_markers = [
        "INVESTMENT",
        "SECURITIES",
        "BUSINESS",
        "BUSINESSES",
        "ACQUISITION",
        "ACQUISITIONS",
        "DISPOSAL",
        "PROCEEDS",
    ]

    for concept in taxonomy_facts.keys():
        normalized = str(concept).upper().replace("_", "")

        if not any(marker in normalized for marker in include_markers):
            continue
        if not any(marker in normalized for marker in action_markers):
            continue
        if any(marker in normalized for marker in exclude_markers):
            continue
        if _annual_fact_rows(taxonomy_facts, [concept], unit=unit).empty:
            continue

        discovered.append(concept)

    return discovered


def _has_non_usd_annual_facts(taxonomy_facts, concepts):
    for concept in concepts:
        for unit_name, facts in _all_monetary_unit_facts(taxonomy_facts, concept).items():
            if str(unit_name).upper().strip() == "USD":
                continue

            if any(_is_annual_fact(fact) for fact in facts):
                return True

    return False


def _extract_taxonomy_metrics(company_facts, taxonomy, revenue_concepts, capex_concepts, *, unit="USD", cad_rates=None):
    taxonomy_facts = get_taxonomy_facts(company_facts, taxonomy)

    if not taxonomy_facts:
        return {
            "Taxonomy": taxonomy,
            "Status": "Unavailable: taxonomy absent",
            "Revenue": np.nan,
            "Revenue Growth": np.nan,
            "CapEx": np.nan,
            "CapEx Growth": np.nan,
            "Revenue FY": None,
            "CapEx FY": None,
            "Revenue Period End": None,
            "CapEx Period End": None,
            "CapEx Concept": None,
            "NonUSDAnnualFacts": False,
        }

    revenue_series = _annual_fact_rows(taxonomy_facts, revenue_concepts, unit=unit, prefer_concept=True)

    curated_capex = list(capex_concepts)
    discovered_capex = [
        concept
        for concept in discover_capex_concepts(taxonomy_facts, unit=unit)
        if concept not in curated_capex
    ]
    capex_series = _annual_fact_rows(taxonomy_facts, curated_capex + discovered_capex, unit=unit, prefer_concept=True)

    non_usd = _has_non_usd_annual_facts(taxonomy_facts, revenue_concepts)

    if revenue_series is None or revenue_series.empty:
        status = (
            "Unsupported: standardized annual revenue facts are not reported in USD"
            if non_usd
            else "Unavailable: standardized annual revenue fact not found"
        )
        return {
            "Taxonomy": taxonomy,
            "Status": status,
            "Revenue": np.nan,
            "Revenue Growth": np.nan,
            "CapEx": np.nan,
            "CapEx Growth": np.nan,
            "Revenue FY": None,
            "CapEx FY": None,
            "Revenue Period End": None,
            "CapEx Period End": None,
            "CapEx Concept": None,
            "NonUSDAnnualFacts": non_usd,
        }

    latest_revenue_end = max(revenue_series["EndDate"])
    age_days = (market_date() - latest_revenue_end).days

    if age_days > EDGAR_MAX_ANNUAL_AGE_DAYS:
        return {
            "Taxonomy": taxonomy,
            "Status": f"Stale: latest annual revenue period ended {latest_revenue_end.isoformat()}",
            "Revenue": np.nan,
            "Revenue Growth": np.nan,
            "CapEx": np.nan,
            "CapEx Growth": np.nan,
            "Revenue FY": None,
            "CapEx FY": None,
            "Revenue Period End": latest_revenue_end,
            "CapEx Period End": None,
            "CapEx Concept": None,
            "NonUSDAnnualFacts": non_usd,
        }

    if unit == "CAD":
        revenue_series = _translate_cad_series(revenue_series, cad_rates)
        capex_series = _translate_cad_series(capex_series, cad_rates)
        if _row_for_end(revenue_series, latest_revenue_end) is None:
            raise ValueError("CAD revenue fiscal-period exchange-rate coverage incomplete")

    revenue, revenue_growth, revenue_fy, revenue_end = _value_and_growth_for_period(
        revenue_series,
        latest_revenue_end,
        use_abs=False,
        same_concept=True,
    )
    capex, capex_growth, capex_fy, capex_end = _value_and_growth_for_period(
        capex_series,
        latest_revenue_end,
        use_abs=True,
        same_concept=True,
    )

    capex_concept = None
    capex_row = _row_for_end(capex_series, latest_revenue_end, EDGAR_PERIOD_ALIGNMENT_DAYS)
    if capex_row is not None:
        capex_concept = str(capex_row.get("Concept", "")) or None

    if pd.notna(capex) and capex_end is not None:
        status = "OK"
    elif capex_series is not None and not capex_series.empty:
        latest_capex_end = max(capex_series["EndDate"])
        status = (
            "Partial: CapEx not aligned to latest annual revenue period "
            f"(Revenue {revenue_end.isoformat()}, CapEx {latest_capex_end.isoformat()})"
        )
    else:
        status = "Partial: CapEx unavailable for latest annual revenue period"

    return {
        "Taxonomy": taxonomy,
        "Status": status,
        "Revenue": revenue,
        "Revenue Growth": revenue_growth,
        "CapEx": capex,
        "CapEx Growth": capex_growth,
        "Revenue FY": revenue_fy,
        "CapEx FY": capex_fy,
        "Revenue Period End": revenue_end,
        "CapEx Period End": capex_end,
        "CapEx Concept": capex_concept,
        "NonUSDAnnualFacts": non_usd,
    }


def _taxonomy_result_rank(result):
    revenue_end = result.get("Revenue Period End")
    ordinal = revenue_end.toordinal() if hasattr(revenue_end, "toordinal") else -1
    status = str(result.get("Status", "")).upper()

    if status.startswith("OK"):
        status_rank = 5
    elif status.startswith("PARTIAL"):
        status_rank = 4
    elif status.startswith("UNSUPPORTED"):
        status_rank = 3
    elif status.startswith("STALE"):
        status_rank = 2
    elif status.startswith("UNAVAILABLE") and "TAXONOMY ABSENT" not in status:
        status_rank = 1
    else:
        status_rank = 0

    return ordinal, status_rank


# ATS Corporation reports in CAD. Only this verified reporting-currency case
# is enabled; a missing USD fact is not a license to assume another currency.
ATS_CIK = 1394832


def ats_cad_fx_start(company_facts):
    """Earliest start date of current/prior CAD annual facts, if eligible."""
    if str(company_facts.get("cik", "")).lstrip("0") != str(ATS_CIK):
        return None
    dates = []
    for taxonomy, concepts in (("us-gaap", US_GAAP_REVENUE_CONCEPTS),
                               ("ifrs-full", IFRS_REVENUE_CONCEPTS)):
        rows = _annual_fact_rows(get_taxonomy_facts(company_facts, taxonomy),
                                 concepts, unit="CAD", prefer_concept=True)
        if rows.empty:
            continue
        latest = max(rows["EndDate"])
        if not 0 <= (market_date() - latest).days <= EDGAR_MAX_ANNUAL_AGE_DAYS:
            continue
        window = rows[rows["EndDate"].map(lambda end: 0 <= (latest - end).days <= EDGAR_PRIOR_PERIOD_MAX_DAYS)]
        dates.extend(window["StartDate"].tolist())
    return (pd.Timestamp(min(dates)) - pd.Timedelta(days=EDGAR_PERIOD_ALIGNMENT_DAYS)).date().isoformat() if dates else None


def _translate_cad_series(rows, rates):
    """Translate annual flows using the mean daily USD-per-CAD rate.

    DEXCAUS is CAD per USD; invert each daily observation before averaging.
    Reject incomplete fiscal-year FX windows instead of extrapolating a rate.
    """
    if rows is None or rows.empty:
        return pd.DataFrame()
    if not isinstance(rates, pd.DataFrame) or not {"Date", "Value"}.issubset(rates):
        raise ValueError("CAD exchange-rate observations unavailable")
    fx = rates[["Date", "Value"]].copy()
    fx["Date"] = pd.to_datetime(fx["Date"], errors="coerce").dt.normalize()
    fx["Value"] = pd.to_numeric(fx["Value"], errors="coerce")
    fx = fx.dropna().sort_values("Date")
    if fx["Date"].duplicated().any() or not np.isfinite(fx["Value"]).all() or (fx["Value"] <= 0).any():
        raise ValueError("Invalid CAD exchange-rate observations")
    translated = []
    for _, row in rows.iterrows():
        start, end = pd.Timestamp(row["StartDate"]), pd.Timestamp(row["EndDate"])
        window = fx.loc[fx["Date"].between(start, end)]
        expected = len(pd.bdate_range(start, end))
        if (window.empty or len(window) < expected * .9
                or window["Date"].min() > start + pd.Timedelta(days=7)
                or window["Date"].max() < end - pd.Timedelta(days=7)):
            continue
        converted = row.copy()
        converted["Value"] = float(row["Value"]) * float((1 / window["Value"]).mean())
        converted["Unit"] = "USD"
        translated.append(converted)
    return pd.DataFrame(translated, columns=rows.columns).reset_index(drop=True)


def extract_company_metrics(company_facts, *, cad_rates=None):
    candidates = [
        _extract_taxonomy_metrics(
            company_facts,
            "us-gaap",
            US_GAAP_REVENUE_CONCEPTS,
            US_GAAP_CAPEX_CONCEPTS,
        ),
        _extract_taxonomy_metrics(
            company_facts,
            "ifrs-full",
            IFRS_REVENUE_CONCEPTS,
            IFRS_CAPEX_CONCEPTS,
        ),
    ]

    selected = max(candidates, key=_taxonomy_result_rank)
    if cad_rates is not None and ats_cad_fx_start(company_facts):
        for taxonomy, revenue_concepts, capex_concepts in (
            ("us-gaap", US_GAAP_REVENUE_CONCEPTS, US_GAAP_CAPEX_CONCEPTS),
            ("ifrs-full", IFRS_REVENUE_CONCEPTS, IFRS_CAPEX_CONCEPTS),
        ):
            raw = _annual_fact_rows(get_taxonomy_facts(company_facts, taxonomy), revenue_concepts,
                                    unit="CAD", prefer_concept=True)
            if raw.empty:
                continue
            candidate = _extract_taxonomy_metrics(company_facts, taxonomy, revenue_concepts,
                                                  capex_concepts, unit="CAD", cad_rates=cad_rates)
            if _taxonomy_result_rank(candidate) > _taxonomy_result_rank(selected):
                selected = candidate
                selected["Status"] += "; CAD flows translated using fiscal-period mean daily USD/CAD (FRED DEXCAUS)"

    return {
        "Revenue": selected["Revenue"],
        "Revenue Growth": selected["Revenue Growth"],
        "CapEx": selected["CapEx"],
        "CapEx Growth": selected["CapEx Growth"],
        "Revenue FY": selected["Revenue FY"],
        "CapEx FY": selected["CapEx FY"],
        "EDGAR Status": selected["Status"],
        "EDGAR Taxonomy": selected["Taxonomy"],
        "Revenue Period End": selected["Revenue Period End"],
        "CapEx Period End": selected["CapEx Period End"],
        "CapEx Concept": selected["CapEx Concept"],
    }
