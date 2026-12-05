"""Field-level SEC monetary observations and reconciliation.

Original SEC facts are not overwritten. USD is the analytic denomination;
original currency/amount, filing accession/date, rate and source survive in
field provenance. Growth is calculated in native reporting currency from
comparable observations, not from FX movements.
"""
from __future__ import annotations

import json
import math
from datetime import date
import numpy as np
import pandas as pd

METRICS = ("Revenue", "CapEx")
METADATA = ("EDGAR Taxonomy", "Revenue Period End", "CapEx Period End",
            "Revenue Concept", "CapEx Concept", "EDGAR Field Provenance")


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def present(value):
    try:
        return value is not None and not pd.isna(value) and str(value).strip() != ""
    except (TypeError, ValueError):
        return False


def day(value):
    try:
        v = pd.Timestamp(value)
        return None if pd.isna(v) else v.date()
    except (TypeError, ValueError, OverflowError):
        return None


def fy(value):
    n = number(value)
    return int(n) if n is not None and n.is_integer() and 1900 <= n <= date.today().year + 1 else None


def provenance(payload):
    raw = payload.get("EDGAR Field Provenance")
    if isinstance(raw, dict):
        return dict(raw)
    try:
        result = json.loads(raw) if isinstance(raw, str) else {}
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def encode(entries):
    return json.dumps(entries, sort_keys=True, allow_nan=False)


def _cik(value):
    n = number(value)
    return str(int(n)) if n is not None and n.is_integer() and n > 0 else ""


def _has_amount(payload, metric):
    return number(payload.get(metric)) is not None and fy(payload.get(metric + " FY")) is not None


def _date_text(value):
    d = day(value)
    return d.isoformat() if d else None


def _entry(payload, metric):
    source = provenance(payload).get(metric)
    if isinstance(source, dict):
        return dict(source)
    return {"source": str(payload.get("EDGAR Source") or "SEC archive"),
            "status": "legacy_retained" if _has_amount(payload, metric) else "unavailable",
            "usd_amount": number(payload.get(metric)),
            "period_end": _date_text(payload.get(metric + " Period End")),
            "fiscal_year": fy(payload.get(metric + " FY")),
            "concept": str(payload.get(metric + " Concept")) if present(payload.get(metric + " Concept")) else None,
            "archive_date": _date_text(payload.get("EDGAR Archive Date", payload.get("Date")))}


def _same_observation(a, b, metric):
    """A missing growth figure may use retained growth for the same amount/period.

    Legacy archive rows sometimes carry FY but no exact period or concept.
    Matching issuer, FY and amount gives an explicitly approximate compatibility
    bridge, not proof that the original facts were identical.
    """
    if not _has_amount(a, metric) or not _has_amount(b, metric):
        return False
    ae, be = day(a.get(metric + " Period End")), day(b.get(metric + " Period End"))
    if ae and be:
        if ae != be:
            return False
    elif fy(a.get(metric + " FY")) != fy(b.get(metric + " FY")):
        return False
    aa, bb = _entry(a, metric), _entry(b, metric)
    ac = aa.get("concept") or a.get(metric + " Concept")
    bc = bb.get("concept") or b.get(metric + " Concept")
    if present(ac) and present(bc) and ac != bc:
        return False
    au, bu = aa.get("native_currency"), bb.get("native_currency")
    if present(au) and present(bu) and au != bu:
        return False
    an, bn = number(aa.get("native_amount")), number(bb.get("native_amount"))
    if present(au) and au == bu and an is not None and bn is not None:
        return math.isclose(an, bn, rel_tol=1e-10, abs_tol=1e-6)
    return math.isclose(float(a[metric]), float(b[metric]), rel_tol=1e-10, abs_tol=1e-6)


def _is_newer(a, b, metric):
    """Compare known financial periods, not acquisition dates."""
    ae, be = day(a.get(metric + " Period End")), day(b.get(metric + " Period End"))
    if ae and be:
        return ae > be
    af, bf = fy(a.get(metric + " FY")), fy(b.get(metric + " FY"))
    return af is not None and bf is not None and af > bf


def reconcile_edgar_payload(current, retained):
    """Reconcile monetary observations independently; return result and audit.

    The current record wins for valid equal/newer periods. Retained amounts
    can fill gaps independently, with their own dates. Growth is attached to
    the selected amount only if its period and monetary basis are compatible.
    """
    current, retained = dict(current or {}), dict(retained or {})
    result = dict(current)
    entries = provenance(current)
    actions = []
    if _cik(current.get("CIK")) and _cik(retained.get("CIK")) and _cik(current.get("CIK")) != _cik(retained.get("CIK")):
        retained = {}
        actions.append({"field": "CIK", "action": "retained_identity_mismatch"})
    if not _cik(result.get("CIK")) and _cik(retained.get("CIK")):
        result["CIK"] = retained["CIK"]
    used_current = 0
    used_retained = 0
    for metric in METRICS:
        cvalid, rvalid = _has_amount(current, metric), _has_amount(retained, metric)
        chosen = current if cvalid and (not rvalid or not _is_newer(retained, current, metric)) else retained if rvalid else None
        if chosen is None:
            # Preserve diagnostic native observations from the live attempt;
            # never confuse those with normalized analytical USD values.
            continue
        other = retained if chosen is current else current
        selected_entry = _entry(chosen, metric)
        if chosen is retained:
            used_retained += 1
            selected_entry.setdefault("original_status", selected_entry.get("status"))
            selected_entry["status"] = "retained"
            selected_entry.setdefault("archive_date", _date_text(retained.get("EDGAR Archive Date", retained.get("Date"))))
            attempted = entries.get(metric)
            if isinstance(attempted, dict) and attempted.get("status") == "unavailable":
                selected_entry["live_attempt"] = attempted
            actions.append({"field": metric, "action": "retained_newer_period" if cvalid else "retained_missing_live"})
        else:
            used_current += 1
        for suffix in ("", " FY", " Period End", " Concept", " Growth"):
            key = metric + suffix
            result[key] = chosen.get(key, np.nan)
        growth = number(result.get(metric + " Growth"))
        if growth is None and number(other.get(metric + " Growth")) is not None and _same_observation(chosen, other, metric):
            result[metric + " Growth"] = float(other[metric + " Growth"])
            growth_entry = _entry(other, metric).get("growth", {})
            selected_entry["growth"] = {
                **(growth_entry if isinstance(growth_entry, dict) else {}),
                "status": "retained" if other is retained else "compatible_live",
                "basis": "same_issuer_period_and_amount",
                "archive_date": _date_text(other.get("EDGAR Archive Date", other.get("Date"))),
                "legacy_period_or_concept_proxy": not all((day(chosen.get(metric + " Period End")), day(other.get(metric + " Period End")),
                    present(chosen.get(metric + " Concept")), present(other.get(metric + " Concept"))))}
            actions.append({"field": metric + " Growth", "action": "compatible_growth_recovered"})
        elif growth is None:
            result[metric + " Growth"] = np.nan
        entries[metric] = selected_entry
    if used_current or used_retained:
        valid = [_has_amount(result, metric) for metric in METRICS]
        status = "OK" if all(valid) else "Partial: " + ("revenue unavailable" if not valid[0] else "CapEx unavailable")
        if all(valid):
            re, ce = day(result.get("Revenue Period End")), day(result.get("CapEx Period End"))
            if (re and ce and re != ce) or fy(result.get("Revenue FY")) != fy(result.get("CapEx FY")):
                status = "Partial: independently retained financial periods differ"
        if used_retained:
            status += "; retained observations used"
        result["EDGAR Status"] = status
        if not used_current:
            result["EDGAR Source"] = "Archive Fallback"
            result["EDGAR Archive Date"] = retained.get("EDGAR Archive Date", retained.get("Date"))
        # A live accepted amount remains a live acquisition even if an unrelated
        # observation was filled from the archive. Provenance is field-specific.
        entries["reconciliation"] = {"live_status": str(current.get("EDGAR Status") or ""),
                                      "actions": actions, "live_amounts": used_current,
                                      "retained_amounts": used_retained}
    if entries:
        result["EDGAR Field Provenance"] = encode(entries)
    return result, actions, used_current


def _growth_for_selected(api, taxonomy_facts, concept, unit, selected, *, use_abs):
    rows = api._annual_fact_rows(taxonomy_facts, [concept], unit=unit, prefer_concept=True)
    if rows.empty:
        return np.nan, {"status": "unavailable", "basis": "no_comparable_prior"}
    current = float(selected["Value"])
    if use_abs:
        current = abs(current)
    end = selected["EndDate"]
    candidates = rows.loc[rows["EndDate"].map(lambda d: api.EDGAR_PRIOR_PERIOD_MIN_DAYS <= (end-d).days <= api.EDGAR_PRIOR_PERIOD_MAX_DAYS)].copy()
    if candidates.empty:
        return np.nan, {"status": "unavailable", "basis": "no_comparable_prior"}
    candidates["distance"] = candidates["EndDate"].map(lambda d: abs((end-d).days-365))
    prior = candidates.sort_values(["distance", "EndDate"], ascending=[True, False]).iloc[0]
    amount = float(prior["Value"])
    if use_abs:
        amount = abs(amount)
    if not math.isfinite(amount) or amount == 0:
        return np.nan, {"status": "unavailable", "basis": "prior_zero_or_invalid"}
    return current / amount - 1, {"status": "observed", "basis": "same_concept_native_currency",
                                  "prior_native_amount": amount, "prior_period_end": prior["EndDate"].isoformat(),
                                  "prior_filed": _date_text(prior.get("Filed"))}


def extract_observations(company_facts, *, api, normalize, fx_currencies, cad_rates=None):
    """Select the newest usable standardized annual amount for each metric.

    Both annual filings and full-year earnings-release facts can qualify.
    A source-currency amount is never published as USD without translation.
    """
    candidates = {metric: [] for metric in METRICS}
    for taxonomy, revenues, capex in (
        ("us-gaap", api.US_GAAP_REVENUE_CONCEPTS, api.US_GAAP_CAPEX_CONCEPTS),
        ("ifrs-full", api.IFRS_REVENUE_CONCEPTS, api.IFRS_CAPEX_CONCEPTS),
    ):
        tf = api.get_taxonomy_facts(company_facts, taxonomy)
        if not tf:
            continue
        # Known monetary units from recognized source concepts, not ticker guesses.
        units = set()
        for concept in list(revenues) + list(capex):
            for unit in api._all_monetary_unit_facts(tf, concept):
                if unit == "USD" or unit in fx_currencies or (len(unit) == 3 and unit.isalpha() and unit.isupper()):
                    units.add(unit)
        for unit in sorted(units):
            discovered = api.discover_capex_concepts(tf, unit=unit)
            concepts = {"Revenue": list(revenues), "CapEx": list(capex) + [c for c in discovered if c not in capex]}
            for metric in METRICS:
                rows = api._annual_fact_rows(tf, concepts[metric], unit=unit, prefer_concept=True)
                if rows.empty:
                    continue
                # Keep previous valid amounts as alternatives if the latest
                # source unit has no usable FX observation.
                for _, row in rows.sort_values("EndDate", ascending=False).iterrows():
                    candidates[metric].append((row, taxonomy, tf, unit))
    result = {"EDGAR Status": "Unavailable: no standardized annual monetary facts", "EDGAR Taxonomy": None}
    entries = {}
    as_of = api.market_date()
    for metric in METRICS:
        result.update({metric: np.nan, metric + " Growth": np.nan, metric + " FY": None,
                       metric + " Period End": None, metric + " Concept": None})
        options = sorted(candidates[metric], key=lambda item: (item[0]["EndDate"], -int(item[0]["ConceptPriority"]),
                     item[3] == "USD", item[1] == "us-gaap"), reverse=True)
        unavailable = []
        for row, taxonomy, tf, unit in options:
            raw = abs(float(row["Value"])) if metric == "CapEx" else float(row["Value"])
            period = row["EndDate"]
            filed = day(row.get("Filed"))
            try:
                normalized = normalize(metric, raw, unit, period, filed, as_of, cad_rates)
                value = number(normalized.get("value"))
                entry = dict(normalized.get("provenance") or {})
            except Exception as exc:
                value = None
                entry = {"status": "unavailable", "errors": [type(exc).__name__]}
            entry.update({"native_amount": raw, "native_currency": unit, "period_end": period.isoformat(),
                          "fiscal_year": int(row["FY"]), "filing_date": filed.isoformat() if filed else None,
                          "accession": str(row.get("Accession")) if present(row.get("Accession")) else None,
                          "form": str(row.get("Form")), "taxonomy": taxonomy, "concept": str(row["Concept"]),
                          "source": "SEC Company Facts", "period_age_days": (as_of-period).days})
            if value is None:
                if not unavailable:
                    unavailable.append(entry)
                continue
            growth, growth_provenance = _growth_for_selected(api, tf, row["Concept"], unit, row, use_abs=(metric == "CapEx"))
            # A second standardized revenue concept may describe exactly the
            # same current consolidated amount and have a valid prior series.
            # Do not compare the current fact to a different concept's prior.
            if metric == "Revenue" and number(growth) is None:
                alternatives = api.US_GAAP_REVENUE_CONCEPTS if taxonomy == "us-gaap" else api.IFRS_REVENUE_CONCEPTS
                for alternate_concept in alternatives:
                    if alternate_concept == row["Concept"]:
                        continue
                    alternate_rows = api._annual_fact_rows(tf, [alternate_concept], unit=unit, prefer_concept=True)
                    if alternate_rows.empty:
                        continue
                    alternate_rows = alternate_rows.loc[alternate_rows["EndDate"].eq(period)]
                    if alternate_rows.empty:
                        continue
                    alternative = alternate_rows.iloc[-1]
                    if not math.isclose(float(alternative["Value"]), raw, rel_tol=1e-10, abs_tol=1e-6):
                        continue
                    candidate_growth, candidate_basis = _growth_for_selected(api, tf, alternate_concept, unit, alternative, use_abs=False)
                    if number(candidate_growth) is not None:
                        growth = candidate_growth
                        growth_provenance = {**candidate_basis, "basis": "same_native_amount_alternate_revenue_concept",
                                             "concept": str(alternative["Concept"])}
                        break
            entry["growth"] = growth_provenance
            entry["usd_amount"] = value
            if unavailable:
                entry["unavailable_newer_observation"] = unavailable[0]
            entries[metric] = entry
            result.update({metric: value, metric + " Growth": growth, metric + " FY": int(row["FY"]),
                           metric + " Period End": period, metric + " Concept": str(row["Concept"])})
            if metric == "Revenue" or result["EDGAR Taxonomy"] is None:
                result["EDGAR Taxonomy"] = taxonomy
            break
        if metric not in entries and unavailable:
            entries[metric] = unavailable[0]
    valid = [_has_amount(result, metric) for metric in METRICS]
    if any(valid):
        result["EDGAR Status"] = "OK" if all(valid) else "Partial: " + ("CapEx unavailable" if valid[0] else "Revenue unavailable")
        if all(valid) and (result["Revenue Period End"] != result["CapEx Period End"]):
            result["EDGAR Status"] = "Partial: independently selected annual financial periods differ"
    elif entries:
        result["EDGAR Status"] = "Unavailable: standardized native amounts present; USD conversion unavailable"
    result["EDGAR Field Provenance"] = encode(entries)
    return result
