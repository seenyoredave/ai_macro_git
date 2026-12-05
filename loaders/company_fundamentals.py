from __future__ import annotations

import numpy as np
import pandas as pd

CAPEX_ROW_NAMES = [
    "Capital Expenditure",
    "Capital Expenditures",
    "CapitalExpenditures",
    "Capital Expenditure Reported",
    "Purchase Of Property Plant Equipment",
    "Purchase Of PPE",
    "Purchase of Property Plant and Equipment",
]

REVENUE_ROW_NAMES = [
    "Total Revenue",
    "Operating Revenue",
    "Revenue",
]

OPERATING_INCOME_ROW_NAMES = [
    "Operating Income",
    "OperatingIncome",
    "EBIT",
]

def safe_float(value):
    try:
        if value is None or pd.isna(value):
            return np.nan
        return float(value)
    except Exception:
        return np.nan

def get_statement_row(statement_df, possible_names):
    if statement_df is None or statement_df.empty:
        return None

    index_lookup = {str(idx).lower().strip(): idx for idx in statement_df.index}

    for name in possible_names:
        key = name.lower().strip()
        if key in index_lookup:
            return statement_df.loc[index_lookup[key]]

    return None

def _statement(ticker_obj, attr):
    try:
        value = getattr(ticker_obj, attr)
    except Exception:
        return pd.DataFrame()
    return value if isinstance(value, pd.DataFrame) else pd.DataFrame()

def _record_period(periods, field, values):
    if periods is None or field is None:
        return
    # The actual source periods selected by the existing extraction logic.
    # A positional/integer index is not a fiscal date.
    from datetime import date
    labels = [v for v in values.index if isinstance(v, (str, pd.Timestamp, np.datetime64, date))]
    dates = pd.to_datetime(labels, errors="coerce")
    dates = dates[~pd.isna(dates)]
    periods[field] = max(dates).date().isoformat() if len(dates) else None


def calc_capex_metrics(ticker_obj, *, periods=None):
    quarterly = _statement(ticker_obj, "quarterly_cashflow")
    row = get_statement_row(quarterly, CAPEX_ROW_NAMES)

    if row is not None:
        values = pd.to_numeric(row, errors="coerce").dropna()
        if len(values) >= 8:
            _record_period(periods, "CapEx", values.iloc[:4])
            current = abs(float(values.iloc[:4].sum()))
            prior = abs(float(values.iloc[4:8].sum()))
            return current, (current / prior) - 1 if prior > 0 else np.nan

    annual = _statement(ticker_obj, "cashflow")
    row = get_statement_row(annual, CAPEX_ROW_NAMES)

    if row is not None:
        values = pd.to_numeric(row, errors="coerce").dropna()
        if len(values) >= 2:
            _record_period(periods, "CapEx", values.iloc[:1])
            current = abs(float(values.iloc[0]))
            prior = abs(float(values.iloc[1]))
            return current, (current / prior) - 1 if prior > 0 else np.nan

    return np.nan, np.nan

def calc_revenue_growth(ticker_obj, info):
    direct = safe_float((info or {}).get("revenueGrowth"))
    if pd.notna(direct):
        return direct

    row = get_statement_row(
        _statement(ticker_obj, "quarterly_income_stmt"),
        REVENUE_ROW_NAMES,
    )
    if row is None:
        return np.nan

    values = pd.to_numeric(row, errors="coerce").dropna()
    if len(values) < 8:
        return np.nan

    current = float(values.iloc[:4].sum())
    prior = float(values.iloc[4:8].sum())
    return (current / prior) - 1 if prior != 0 else np.nan

def _normalized_label(value):
    return "".join(ch for ch in str(value).lower().strip() if ch.isalnum() or ch == "+")

def calc_forward_revenue(ticker_obj, info, latest_revenue=np.nan, *, allow_absolute=True):
    try:
        estimate = getattr(ticker_obj, "revenue_estimate")
    except Exception:
        estimate = None

    if isinstance(estimate, pd.DataFrame) and not estimate.empty:
        frame = estimate.copy()
        row_lookup = {_normalized_label(index): index for index in frame.index}
        column_lookup = {_normalized_label(column): column for column in frame.columns}

        period_candidates = (
            "+1y",
            "1y",
            "nextyear",
            "nextfiscalyear",
            "nextyearestimate",
        )
        value_candidates = (
            "avg",
            "average",
            "avgestimate",
            "mean",
            "estimate",
        )

        for period in (period_candidates if allow_absolute else ()):
            normalized_period = _normalized_label(period)
            if normalized_period not in row_lookup:
                continue
            row_name = row_lookup[normalized_period]
            for value_name in value_candidates:
                normalized_value = _normalized_label(value_name)
                if normalized_value in column_lookup:
                    value = safe_float(frame.loc[row_name, column_lookup[normalized_value]])
                    if pd.notna(value) and value > 0:
                        return value

        for value_name in (value_candidates if allow_absolute else ()):
            normalized_value = _normalized_label(value_name)
            if normalized_value not in row_lookup:
                continue
            row_name = row_lookup[normalized_value]
            for period in period_candidates:
                normalized_period = _normalized_label(period)
                if normalized_period in column_lookup:
                    value = safe_float(frame.loc[row_name, column_lookup[normalized_period]])
                    if pd.notna(value) and value > 0:
                        return value

        growth_candidates = ("growth", "revenuegrowth", "growthestimate")
        latest_revenue_value = safe_float(latest_revenue)
        if pd.notna(latest_revenue_value) and latest_revenue_value > 0:
            for period in period_candidates:
                normalized_period = _normalized_label(period)
                if normalized_period not in row_lookup:
                    continue
                row_name = row_lookup[normalized_period]
                for growth_name in growth_candidates:
                    normalized_growth = _normalized_label(growth_name)
                    if normalized_growth in column_lookup:
                        growth_value = safe_float(frame.loc[row_name, column_lookup[normalized_growth]])
                        if pd.notna(growth_value) and growth_value > -0.95:
                            return latest_revenue_value * (1.0 + growth_value)

            for growth_name in growth_candidates:
                normalized_growth = _normalized_label(growth_name)
                if normalized_growth not in row_lookup:
                    continue
                row_name = row_lookup[normalized_growth]
                for period in period_candidates:
                    normalized_period = _normalized_label(period)
                    if normalized_period in column_lookup:
                        growth_value = safe_float(frame.loc[row_name, column_lookup[normalized_period]])
                        if pd.notna(growth_value) and growth_value > -0.95:
                            return latest_revenue_value * (1.0 + growth_value)

    growth = _safe_info_number(info, "revenueGrowth", "revenue_growth")
    latest_revenue = safe_float(latest_revenue)
    if pd.notna(growth) and pd.notna(latest_revenue) and latest_revenue > 0 and growth > -0.95:
        return latest_revenue * (1.0 + growth)

    return np.nan

def _safe_info_number(info, *keys):
    info = info or {}
    for key in keys:
        value = safe_float(info.get(key))
        if pd.notna(value):
            return value
    return np.nan

def _latest_statement_value(ticker_obj, statement_attrs, row_names, *, ttm=False, periods=None, field=None):
    for attr in statement_attrs:
        row = get_statement_row(_statement(ticker_obj, attr), row_names)
        if row is None:
            continue

        values = pd.to_numeric(row, errors="coerce").dropna()
        if values.empty:
            continue

        if ttm and attr.startswith("quarterly"):
            if len(values) >= 4:
                _record_period(periods, field, values.iloc[:4])
                return float(values.iloc[:4].sum())

            continue
        _record_period(periods, field, values.iloc[:1])
        return float(values.iloc[0])

    return np.nan

def _statement_flow_pair(ticker_obj, statement_attrs, row_names):
    for attr in statement_attrs:
        row = get_statement_row(_statement(ticker_obj, attr), row_names)
        if row is None:
            continue

        values = pd.to_numeric(row, errors="coerce").dropna()
        if attr.startswith("quarterly") and len(values) >= 8:
            return float(values.iloc[:4].sum()), float(values.iloc[4:8].sum())
        if not attr.startswith("quarterly") and len(values) >= 2:
            return float(values.iloc[0]), float(values.iloc[1])

    return np.nan, np.nan

def _statement_point_pair(ticker_obj, statement_attrs, row_names):
    for attr in statement_attrs:
        row = get_statement_row(_statement(ticker_obj, attr), row_names)
        if row is None:
            continue

        values = pd.to_numeric(row, errors="coerce").dropna()
        if attr.startswith("quarterly") and len(values) >= 5:
            return float(values.iloc[0]), float(values.iloc[4])
        if not attr.startswith("quarterly") and len(values) >= 2:
            return float(values.iloc[0]), float(values.iloc[1])

    return np.nan, np.nan

def _safe_ratio(numerator, denominator):
    numerator = safe_float(numerator)
    denominator = safe_float(denominator)
    if pd.isna(numerator) or pd.isna(denominator) or denominator <= 0:
        return np.nan
    return numerator / denominator

def calc_financial_deterioration_fields(ticker_obj):
    revenue_current, revenue_prior = _statement_flow_pair(
        ticker_obj,
        ["income_stmt"],
        ["Total Revenue", "Operating Revenue", "Revenue"],
    )
    ocf_current, ocf_prior = _statement_flow_pair(
        ticker_obj,
        ["cashflow"],
        [
            "Operating Cash Flow",
            "Total Cash From Operating Activities",
            "Net Cash Provided By Operating Activities",
            "Cash Flow From Continuing Operating Activities",
        ],
    )
    capex_current, capex_prior = _statement_flow_pair(
        ticker_obj,
        ["cashflow"],
        CAPEX_ROW_NAMES,
    )
    fcf_current, fcf_prior = _statement_flow_pair(
        ticker_obj,
        ["cashflow"],
        ["Free Cash Flow", "FreeCashFlow"],
    )
    ebitda_current, ebitda_prior = _statement_flow_pair(
        ticker_obj,
        ["income_stmt"],
        ["EBITDA", "Normalized EBITDA"],
    )
    debt_current, debt_prior = _statement_point_pair(
        ticker_obj,
        ["balance_sheet"],
        [
            "Total Debt",
            "TotalDebt",
            "Long Term Debt And Capital Lease Obligation",
            "Long Term Debt",
        ],
    )
    cash_current, cash_prior = _statement_point_pair(
        ticker_obj,
        ["balance_sheet"],
        [
            "Cash And Cash Equivalents",
            "Cash Cash Equivalents And Short Term Investments",
            "Cash Equivalents",
        ],
    )

    capex_current = abs(capex_current) if pd.notna(capex_current) else np.nan
    capex_prior = abs(capex_prior) if pd.notna(capex_prior) else np.nan

    if pd.isna(fcf_current) and pd.notna(ocf_current) and pd.notna(capex_current):
        fcf_current = ocf_current - capex_current
    if pd.isna(fcf_prior) and pd.notna(ocf_prior) and pd.notna(capex_prior):
        fcf_prior = ocf_prior - capex_prior

    net_debt_current = (
        debt_current - cash_current
        if pd.notna(debt_current) and pd.notna(cash_current)
        else np.nan
    )
    net_debt_prior = (
        debt_prior - cash_prior
        if pd.notna(debt_prior) and pd.notna(cash_prior)
        else np.nan
    )

    fcf_margin_current = _safe_ratio(fcf_current, revenue_current)
    fcf_margin_prior = _safe_ratio(fcf_prior, revenue_prior)
    leverage_current = _safe_ratio(net_debt_current, ebitda_current)
    leverage_prior = _safe_ratio(net_debt_prior, ebitda_prior)
    reinvestment_current = _safe_ratio(capex_current, ocf_current)
    reinvestment_prior = _safe_ratio(capex_prior, ocf_prior)

    return {
        "FCF Margin YoY Change": (
            fcf_margin_current - fcf_margin_prior
            if pd.notna(fcf_margin_current) and pd.notna(fcf_margin_prior)
            else np.nan
        ),
        "Net Debt / EBITDA YoY Change": (
            leverage_current - leverage_prior
            if pd.notna(leverage_current) and pd.notna(leverage_prior)
            else np.nan
        ),
        "CapEx / OCF YoY Change": (
            reinvestment_current - reinvestment_prior
            if pd.notna(reinvestment_current) and pd.notna(reinvestment_prior)
            else np.nan
        ),
    }

def calc_financial_condition_fields(ticker_obj, info, capex_value=np.nan, *, periods=None):
    info = info or {}

    operating_cash_flow = _safe_info_number(info, "operatingCashflow", "operating_cashflow")
    if pd.isna(operating_cash_flow):
        operating_cash_flow = _latest_statement_value(
            ticker_obj,
            ["quarterly_cashflow", "cashflow"],
            [
                "Operating Cash Flow",
                "Total Cash From Operating Activities",
                "Net Cash Provided By Operating Activities",
                "Cash Flow From Continuing Operating Activities",
            ],
            ttm=True, periods=periods, field="Operating Cash Flow",
        )

    free_cash_flow = _safe_info_number(info, "freeCashflow", "free_cashflow")
    if pd.isna(free_cash_flow):
        free_cash_flow = _latest_statement_value(
            ticker_obj,
            ["quarterly_cashflow", "cashflow"],
            ["Free Cash Flow", "FreeCashFlow"],
            ttm=True, periods=periods, field="Free Cash Flow",
        )
    if pd.isna(free_cash_flow) and pd.notna(operating_cash_flow) and pd.notna(capex_value):
        free_cash_flow = operating_cash_flow - abs(float(capex_value))
        if periods is not None:
            periods.setdefault("_derived", {})["Free Cash Flow"] = ["Operating Cash Flow", "CapEx"]

    net_income = _safe_info_number(info, "netIncomeToCommon", "netIncome")
    if pd.isna(net_income):
        net_income = _latest_statement_value(
            ticker_obj,
            ["quarterly_income_stmt", "income_stmt"],
            ["Net Income", "Net Income Common Stockholders"],
            ttm=True, periods=periods, field="Net Income",
        )

    ebitda = _safe_info_number(info, "ebitda")
    if pd.isna(ebitda):
        ebitda = _latest_statement_value(
            ticker_obj,
            ["quarterly_income_stmt", "income_stmt"],
            ["EBITDA", "Normalized EBITDA"],
            ttm=True, periods=periods, field="EBITDA",
        )

    total_debt = _safe_info_number(info, "totalDebt")
    if pd.isna(total_debt):
        total_debt = _latest_statement_value(
            ticker_obj,
            ["balance_sheet", "quarterly_balance_sheet"],
            [
                "Total Debt",
                "TotalDebt",
                "Long Term Debt And Capital Lease Obligation",
                "Long Term Debt",
            ],
            periods=periods, field="Total Debt",
        )

    cash = _safe_info_number(info, "totalCash")
    if pd.isna(cash):
        cash = _latest_statement_value(
            ticker_obj,
            ["balance_sheet", "quarterly_balance_sheet"],
            [
                "Cash And Cash Equivalents",
                "Cash Cash Equivalents And Short Term Investments",
                "Cash Equivalents",
            ],
            periods=periods, field="Cash",
        )

    net_debt = total_debt - cash if pd.notna(total_debt) and pd.notna(cash) else np.nan
    if periods is not None and pd.notna(net_debt):
        periods.setdefault("_derived", {})["Net Debt"] = ["Total Debt", "Cash"]

    return {
        "Operating Cash Flow": operating_cash_flow,
        "Free Cash Flow": free_cash_flow,
        "Net Income": net_income,
        "EBITDA": ebitda,
        "Total Debt": total_debt,
        "Cash": cash,
        "Net Debt": net_debt,
        **calc_financial_deterioration_fields(ticker_obj),
    }

class _FundamentalView:
    def __init__(self, ticker):
        self.ticker = ticker
        self.values = {}

    def __getattr__(self, name):
        if name not in self.values:
            try:
                self.values[name] = (getattr(self.ticker, name), None)
            except Exception as exc:
                self.values[name] = (None, exc)
        value, error = self.values[name]
        if error is not None:
            raise error
        return value


def extract_fundamental_fields(ticker_obj, info, *, periods=None):
    ticker_obj = _FundamentalView(ticker_obj)
    if periods is not None:
        # Summary fields identify the latest reported quarter, not a document.
        from loaders.market_currency import _quote_period_day
        day = _quote_period_day(info)
        for field in ("Revenue", "Operating Cash Flow", "Free Cash Flow", "Net Income", "EBITDA", "Total Debt", "Cash", "Net Debt"):
            periods[field] = day.isoformat() if day else None
    capex, capex_growth = calc_capex_metrics(ticker_obj, periods=periods)
    latest_revenue = _safe_info_number(info, "totalRevenue", "total_revenue")
    if pd.isna(latest_revenue):
        latest_revenue = _latest_statement_value(
            ticker_obj,
            ["quarterly_income_stmt", "income_stmt"],
            REVENUE_ROW_NAMES,
            ttm=True, periods=periods, field="Revenue",
        )

    operating_income = _latest_statement_value(
        ticker_obj,
        ["quarterly_income_stmt", "income_stmt"],
        OPERATING_INCOME_ROW_NAMES,
        ttm=True, periods=periods, field="Operating Income",
    )
    operating_margin = (
        operating_income / latest_revenue
        if pd.notna(operating_income)
        and pd.notna(latest_revenue)
        and latest_revenue > 0
        else np.nan
    )
    forward_revenue = calc_forward_revenue(
        ticker_obj,
        info,
        latest_revenue=latest_revenue,
        # Estimates lack currency provenance for cross-currency ADRs. Use
        # dimensionless growth against reported revenue in those cases.
        allow_absolute=(str((info or {}).get("financialCurrency") or "USD").upper() ==
                        str((info or {}).get("currency") or "USD").upper()),
    )
    forward_ebit = (
        forward_revenue * operating_margin
        if pd.notna(forward_revenue) and pd.notna(operating_margin)
        else np.nan
    )

    return {
        "Revenue": latest_revenue,
        "Revenue Growth": calc_revenue_growth(ticker_obj, info),
        "CapEx": capex,
        "CapEx Growth": capex_growth,
        "Forward Revenue": forward_revenue,
        "Operating Income": operating_income,
        "Operating Margin": operating_margin,
        "Forward EBIT": forward_ebit,
        **calc_financial_condition_fields(ticker_obj, info, capex_value=capex, periods=periods),
    }
