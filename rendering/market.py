from __future__ import annotations

import html

import numpy as np
import pandas as pd
import streamlit as st

from analytics.market_ledger import build_market_ledger
from analytics.sector_assessment import select_current_sector_assessment
from config.factor_config import FACTOR_DISPLAY_NAMES
from rendering.evidence_gateway import render_evidence_gateway
from rendering.visual_system import render_plotly_chart
from rendering.labels import sector_display_name
from rendering.charts_market import (
    concentration_history_chart,
    earnings_support_map,
    market_ownership_treemap,
    participation_history_chart,
    return_contribution_chart,
    sector_signal_anatomy_chart,
    speculative_load_matrix,
)
from rendering.common import _forward_multiple_text
from rendering.components import fmt_date, fmt_number, inject_panel_height_rules, render_domain_read, render_panel_heading, render_section, render_signal_rail, render_statline, render_tab_header
from rendering.sector_dossier import build_structure_interpretation, build_structure_snapshot
from rendering.observation_meta import latest_observation, source_through


def _inject_market_page_theme() -> None:
    """Apply a contained visual system to Market-tab panels and stat cards."""
    st.html(
        """
        <style>
        div[class*="st-key-market-panel-"] {
            border-color: rgba(148, 163, 184, 0.17) !important;
            background: rgba(17, 24, 39, 0.78) !important;
            box-shadow: inset 0 1px 0 rgba(167, 139, 250, 0.055) !important;
        }
        div[class*="st-key-market-panel-"] [data-testid="stPlotlyChart"] {
            margin-top: -0.12rem;
        }
        div[class*="st-key-statline-market-ledger-"],
        div[class*="st-key-statline-sector-cross-state-"],
        div[class*="st-key-statline-sector-dossier-"] {
            border-top-color: rgba(167, 139, 250, 0.86) !important;
        }
        .rm-sector-structure-grid {
            display: grid;
            grid-template-columns: repeat(2, minmax(0, 1fr));
            gap: 0.52rem;
            margin-top: 0.55rem;
        }
        .rm-sector-structure-item {
            border: 1px solid rgba(148, 163, 184, 0.13);
            border-radius: 0;
            background: rgba(15, 23, 42, 0.50);
            padding: 0.62rem 0.68rem;
            min-height: 67px;
        }
        .rm-sector-structure-label {
            color: #8591a5;
            font-size: 0.61rem;
            font-weight: 800;
            letter-spacing: 0.075em;
            text-transform: uppercase;
        }
        .rm-sector-structure-value {
            color: #eef2f7;
            font-size: 1.15rem;
            font-weight: 740;
            margin-top: 0.16rem;
        }
        .rm-sector-structure-note {
            border-top: 1px solid rgba(148, 163, 184, 0.13);
            color: #9ca8ba;
            font-size: 0.75rem;
            line-height: 1.45;
            margin-top: 0.72rem;
            padding-top: 0.68rem;
        }
        div[class*="st-key-market-panel-sector-structure"] {
            min-height: 505px;
        }
        </style>
        """,
    )


def _assessment_stats(macro_df, sector_data, observation_date=None):
    selections = select_current_sector_assessment(macro_df, sector_data=sector_data)
    rows = selections.get("rows", {})
    provenance = source_through("YFinance + EDGAR", observation_date)
    stats = []
    assessment_labels = (
        ("Most Crowded", "Highest Trading Pressure"),
        ("Fastest Mover", "Fastest Sector Movement"),
        ("Biggest Risk", "Broadest Deterioration"),
    )
    for source_label, display_label in assessment_labels:
        row = rows.get(source_label)
        if row is None:
            stats.append((display_label, "n/a", "insufficient eligible data"))
            continue
        sector = sector_display_name(row.get("Sector"))
        if source_label == "Most Crowded":
            note = f"Pressure {fmt_number(row.get('Pressure'), 0)}"
        elif source_label == "Fastest Mover":
            delta_score = pd.to_numeric(row.get('_Delta Sector Score'), errors='coerce')
            delta_pressure = pd.to_numeric(row.get('_Delta Pressure'), errors='coerce')
            movement = pd.to_numeric(row.get('_Abs Sector Movement'), errors='coerce')
            prior_date = fmt_date(row.get('_Movement Prior Date'))
            latest_date = fmt_date(row.get('_Movement Latest Date'))
            note = (
                f"Movement {fmt_number(movement, 1)} · "
                f"ΔAEI {fmt_number(delta_score, 1, signed=True)} · "
                f"ΔPressure {fmt_number(delta_pressure, 1, signed=True)} · "
                f"{prior_date}–{latest_date}"
            )
        else:
            note = f"Deterioration breadth {fmt_number(row.get('Risk Breadth Score'), 0)}%"
        stats.append((display_label, sector, provenance, note))

    concentration = None
    required = {
        "Sector", "Sector Basket Concentration", "Sector Raw HHI",
        "Sector Effective Firms", "Sector Concentration Company Count",
        "Sector Concentration Coverage",
    }
    if macro_df is not None and not macro_df.empty and required.issubset(macro_df.columns):
        frame = macro_df[list(required)].copy()
        for column in required - {"Sector"}:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        frame = frame.loc[
            frame["Sector Basket Concentration"].notna()
            & frame["Sector Concentration Company Count"].ge(3)
            & frame["Sector Concentration Coverage"].ge(0.60)
        ]
        if not frame.empty:
            concentration = frame.loc[frame["Sector Basket Concentration"].idxmax()]

    if concentration is None:
        stats.append(("Most Concentrated Basket", "n/a", "insufficient market-cap coverage"))
    else:
        note = f"Adjusted HHI {fmt_number(concentration.get('Sector Basket Concentration'), 1)}"
        stats.append((
            "Most Concentrated Basket",
            sector_display_name(concentration.get("Sector")),
            provenance,
            note,
        ))
    return stats

def _rank_text(macro_df: pd.DataFrame, sector: str, column: str, *, ascending=False) -> str:
    if macro_df is None or macro_df.empty or column not in macro_df.columns or 'Sector' not in macro_df.columns:
        return "Rank n/a"
    frame = macro_df[['Sector', column]].copy()
    frame[column] = pd.to_numeric(frame[column], errors='coerce')
    frame = frame.dropna(subset=[column])
    if frame.empty:
        return "Rank n/a"
    frame = frame.sort_values(column, ascending=ascending, kind='stable').reset_index(drop=True)
    frame['Rank'] = np.arange(1, len(frame) + 1)
    row = frame.loc[frame['Sector'].astype(str) == str(sector)]
    if row.empty:
        return f"Rank n/a/{len(frame)}"
    rank = int(row.iloc[0]['Rank'])
    return f"Rank {rank}/{len(frame)}"

def _pressure_movement_text(macro_df: pd.DataFrame, sector: str) -> str:
    movement_df = select_current_sector_assessment(macro_df, sector_data={}).get('movement', pd.DataFrame())
    if movement_df is None or movement_df.empty or 'Sector' not in movement_df.columns:
        return 'Static'
    row = movement_df.loc[movement_df['Sector'].astype(str) == str(sector)]
    if row.empty:
        return 'Static'
    delta = pd.to_numeric(row.iloc[0].get('Delta Pressure'), errors='coerce')
    if pd.isna(delta):
        return 'Static'
    if delta > 1.0:
        return 'Expanding'
    if delta < -1.0:
        return 'Shrinking'
    return 'Static'

def _render_structure_snapshot(metrics: dict, company_count: int) -> None:
    items = build_structure_snapshot(metrics, company_count)
    cells = "".join(
        (
            '<div class="rm-sector-structure-item">'
            f'<div class="rm-sector-structure-label">{html.escape(label)}</div>'
            f'<div class="rm-sector-structure-value">{html.escape(value)}</div>'
            '</div>'
        )
        for label, value in items
    )
    interpretation = build_structure_interpretation(metrics)
    st.markdown(
        (
            f'<div class="rm-sector-structure-grid">{cells}</div>'
            f'<div class="rm-sector-structure-note">{html.escape(interpretation)}</div>'
        ),
        unsafe_allow_html=True,
    )


def _render_sector_detail(sector_data, sector_metrics, macro_df, observation_date=None):
    sectors = [
        sector for sector in sector_metrics
        if sector in sector_data and sector_data[sector] is not None and not sector_data[sector].empty
    ]
    if not sectors:
        st.warning("No sector detail is available.")
        return None

    selected = st.selectbox(
        "Sector",
        sectors,
        format_func=sector_display_name,
        key="research-overlay-sector",
    )
    metrics = sector_metrics[selected]
    df = sector_data[selected]
    provenance = source_through("YFinance + EDGAR", latest_observation(df) or observation_date)
    company_count = int(df["Ticker"].nunique()) if "Ticker" in df.columns else int(len(df))
    strategy = metrics.get("Cycle Strategy", {}) or {}
    pressure_note = _pressure_movement_text(macro_df, selected)
    return_rank = _rank_text(macro_df, selected, "Avg Return", ascending=False)
    multiple_rank = _rank_text(macro_df, selected, "Forward EV/EBIT", ascending=False)

    render_statline(
        [
            ("Sector AEI", fmt_number(metrics.get("Sector Score"), 1), provenance, strategy.get("regime", "n/a")),
            ("Trading Pressure", fmt_number(metrics.get("Sector Pressure"), 1), provenance, pressure_note),
            (
                "1Y Return",
                fmt_number(
                    pd.to_numeric(metrics.get("Avg Return"), errors="coerce") * 100,
                    1,
                    signed=True,
                    suffix="%",
                ),
                provenance,
                return_rank,
            ),
            (
                "FWD EV/EBIT",
                _forward_multiple_text(
                    metrics.get("Forward EV/EBIT"),
                    metrics.get("Forward EV/EBIT Status"),
                ),
                provenance,
                multiple_rank,
            ),
        ],
        key_prefix="sector-dossier-summary-primary",
    )
    signal_col, structure_col = st.columns([1.65, 0.85])
    with signal_col:
        with st.container(border=True, key="market-panel-sector-signal-anatomy"):
            render_panel_heading(
                "Sector score components",
                provenance,
            )
            factor_frame = metrics.get("Scored Factors", pd.DataFrame()).copy()
            if not factor_frame.empty and "Factor" in factor_frame.columns:
                factor_frame["Factor"] = factor_frame["Factor"].map(
                    lambda name: FACTOR_DISPLAY_NAMES.get(
                        name,
                        str(name).replace("_", " ").title(),
                    )
                )
            render_plotly_chart(
                sector_signal_anatomy_chart(
                    factor_frame,
                    metrics.get("Pressure Components", pd.DataFrame()),
                ),
                width="stretch",
                config={"displayModeBar": False, "responsive": True},
                key="sector-detail-signal-anatomy",
            )

    with structure_col:
        with st.container(border=True, key="market-panel-sector-structure"):
            render_panel_heading(
                "Market structure",
                provenance,
            )
            _render_structure_snapshot(metrics, company_count)

    return {"sector": selected, "frame": df, "company_count": company_count}


def _market_ledger_stats(ledger, valuation_context=None):
    metrics = (ledger or {}).get("metrics", {}) or {}
    provenance = _one_year_return_label((ledger or {}).get("return_metadata"))
    company_count = int(metrics.get("company_count", 0) or 0)
    return_count = int(metrics.get("return_count", 0) or 0)
    positive_count = int(round(
        float(metrics.get("positive_breadth", 0.0) or 0.0) * return_count
    ))
    stats = [
        (
            "Top 6 Share",
            fmt_number(pd.to_numeric(metrics.get("top_6_share"), errors="coerce") * 100.0, 1, suffix="%"),
            provenance,
            f"6 of {company_count} companies",
        ),
        (
            "Top 10 Share",
            fmt_number(pd.to_numeric(metrics.get("top_10_share"), errors="coerce") * 100.0, 1, suffix="%"),
            provenance,
            f"10 of {company_count} companies",
        ),
        (
            "Effective Firms",
            fmt_number(metrics.get("effective_firms"), 1),
            provenance,
            (
                f"Raw HHI {fmt_number(metrics.get('raw_hhi'), 3)} · "
                f"normalized {fmt_number(metrics.get('normalized_hhi'), 1)}"
            ),
        ),
        (
            "Positive 1Y Breadth",
            fmt_number(pd.to_numeric(metrics.get("positive_breadth"), errors="coerce") * 100.0, 1, suffix="%"),
            provenance,
            f"{positive_count} of {return_count} companies",
        ),
    ]
    valuation = valuation_context or {}
    cape = pd.to_numeric(valuation.get("cape"), errors="coerce")
    if pd.notna(cape):
        source = str(valuation.get("source") or "Shiller")
        stats.append(("Shiller CAPE", fmt_number(cape, 1, suffix="×"), source_through(source, valuation.get("as_of_date"))))
    return stats


def _history_label(metadata):
    metadata = metadata or {}
    end = metadata.get("end_date")
    return source_through("YFinance archive", end)


def _one_year_return_label(metadata):
    metadata = metadata or {}
    as_of_date = metadata.get("as_of_date")
    return source_through("YFinance", as_of_date)


def _render_market_ledger_summary(ledger, valuation_context=None):
    metrics = (ledger or {}).get("metrics", {}) or {}
    company_count = int(metrics.get("company_count", 0) or 0)
    sector_count = int(metrics.get("sector_count", 0) or 0)
    coverage = pd.to_numeric(metrics.get("cap_coverage"), errors="coerce")
    coverage_text = fmt_number(coverage * 100.0, 0, suffix="%")
    render_section(
        "Market snapshot",
        (
            f"Current ownership concentration and participation across {sector_count} sectors and "
            f"{company_count} unique companies · {coverage_text} market-cap coverage."
        ),
        first=True,
    )
    render_statline(_market_ledger_stats(ledger, valuation_context), key_prefix="market-ledger")


def _render_market_structure(ledger):
    return_meta = (ledger or {}).get("return_metadata", {}) or {}

    render_section(
        "Market concentration and breadth",
        "Market-cap concentration, return contribution, and participation across the covered public-equity universe.",
    )
    with st.container(key="market-structure-signature"):
        left, right = st.columns(2, gap="large")
        with left:
            with st.container(border=True, key="market-panel-ownership"):
                render_panel_heading("Market value concentration", _one_year_return_label(return_meta))
                render_plotly_chart(
                    market_ownership_treemap((ledger or {}).get("companies", pd.DataFrame())),
                    width="stretch",
                    config={"displayModeBar": False, "responsive": True},
                    key="market-ownership-treemap-v3",
                )
        with right:
            with st.container(border=True, key="market-panel-return-contribution"):
                render_panel_heading("One-year adjusted return contribution", _one_year_return_label(return_meta))
                render_plotly_chart(
                    return_contribution_chart((ledger or {}).get("contributions", pd.DataFrame())),
                    width="stretch",
                    config={"displayModeBar": False, "responsive": True},
                    key="market-return-contribution-1y",
                )


def _render_market_history(ledger):
    history_meta = (ledger or {}).get("history_metadata", {}) or {}
    render_section(
        "Historical development",
        "How concentration and participation across the covered public-equity universe have changed through time.",
    )
    left, right = st.columns(2, gap="large")
    with left:
        with st.container(border=True, key="market-panel-concentration-history"):
            render_panel_heading("Market concentration", _history_label(history_meta))
            render_plotly_chart(
                concentration_history_chart((ledger or {}).get("history", pd.DataFrame())),
                width="stretch",
                config={"displayModeBar": False, "responsive": True},
                key="market-concentration-history",
            )
    with right:
        with st.container(border=True, key="market-panel-participation-history"):
            render_panel_heading("Largest companies and the rest of the market", _history_label(history_meta))
            render_plotly_chart(
                participation_history_chart((ledger or {}).get("history", pd.DataFrame())),
                width="stretch",
                config={"displayModeBar": False, "responsive": True},
                key="market-participation-history",
            )


def render_market_tab(sector_metrics, sector_data, regime_metrics, dashboard_data, market_universe_summary=None, tab_read=None):
    del regime_metrics
    macro_df = dashboard_data["macro_df"]
    market_ledger = build_market_ledger(sector_data)
    _inject_market_page_theme()
    inject_panel_height_rules({
        "market-panel-ownership": 575,
        "market-panel-return-contribution": 575,
        "market-panel-concentration-history": 405,
        "market-panel-participation-history": 405,
        "market-panel-earnings-support": 470,
        "market-panel-speculative-load": 470,
        "market-panel-sector-signal-anatomy": 505,
        "market-panel-sector-structure": 505,
    })
    render_tab_header(
        "Market",
        "Market value, returns, breadth, valuation, and company fundamentals across the AI equity universe.",
        "YFinance + SEC EDGAR",
        terms_key="market",
    )
    render_domain_read(tab_read, label="Read", domain="market")
    _render_market_ledger_summary(market_ledger, (market_universe_summary or {}).get("valuation_context"))
    observation_date = market_ledger.get("return_metadata", {}).get("as_of_date")
    render_signal_rail(_assessment_stats(macro_df, sector_data, observation_date), key_prefix="sector-cross-state")
    _render_market_structure(market_ledger)

    render_section("Sector valuation and trading", "Valuation, earnings, returns, and trading pressure by sector.")
    left, right = st.columns(2)
    with left:
        with st.container(border=True, key="market-panel-earnings-support"):
            render_panel_heading(
                "Earnings Support",
                _one_year_return_label(market_ledger.get("return_metadata")),
            )
            render_plotly_chart(
                earnings_support_map(macro_df),
                width="stretch",
                config={"responsive": True},
                key="sectors-earnings-support",
            )
    with right:
        with st.container(border=True, key="market-panel-speculative-load"):
            render_panel_heading(
                "Speculative Load",
                _one_year_return_label(market_ledger.get("return_metadata")),
            )
            render_plotly_chart(
                speculative_load_matrix(macro_df),
                width="stretch",
                config={"responsive": True},
                key="sectors-speculative-load",
            )


    render_section(
        "Sector detail",
        "Select a sector for factors, market structure, fundamentals, and trading pressure.",
    )
    _render_sector_detail(sector_data, sector_metrics, macro_df, observation_date)
    _render_market_history(market_ledger)
    render_evidence_gateway("market")
