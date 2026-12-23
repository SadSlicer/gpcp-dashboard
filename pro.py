"""GPCP Dashboard — V2 'Pro' tab.

Contains 8 sub-tabs of pro-grade analytics. This module is intentionally
isolated from app.py so it can be deleted / disabled without touching V1
features. Rendering is driven by `render(static, price_history, snapshot,
palette)` where `palette` carries the theme colors so charts match dark
or light mode.

Sub-tabs implemented in this iteration:
  1. Risk Metrics
  2. Calendar Heatmap (monthly returns)
  3. Correlation Matrix

Stubbed placeholders (built in a follow-up iteration):
  4. Performance Attribution
  5. Benchmark Comparison
  6. Monte Carlo Simulator
  7. Sector / Geographic Exposure
  8. PDF / Excel Export
"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

import data
import prices

COMPOSITIONS_PATH = Path(__file__).parent / "etf_compositions.json"

# VA1 v4 — colors centralized in theme.py. ETF_COLORS kept as a legacy
# alias for any direct .get() lookups; color_for_asset() is the canonical
# helper that handles fallback for custom assets (Coca, Nvidia, AAPL…).
import theme as va1theme
ETF_COLORS = va1theme.ETF_COLORS
color_for_asset = va1theme.color_for_asset

# Trading days in a year — used to annualize daily stats
TRADING_DAYS = 252
# Risk-free rate proxy for Sharpe — €STR ~ 3 % is a reasonable Euro default
DEFAULT_RF = 0.03

# Benchmark presets — well-known € or EUR-hedged ETFs trading on Euronext / Xetra
BENCHMARKS = {
    "MSCI World (IWDA.AS)":   {"ticker": "IWDA.AS", "label": "MSCI World"},
    "MSCI ACWI (IUSQ.DE)":    {"ticker": "IUSQ.DE", "label": "MSCI ACWI"},
    "FTSE Developed (VWCE.DE)": {"ticker": "VWCE.DE", "label": "FTSE All-World"},
    "60/40 mix (custom)":     {"ticker": None,     "label": "60% World / 40% AGG"},
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _portfolio_nav_series(static, price_history: pd.DataFrame) -> pd.Series:
    """Return a single time-series of portfolio NAV (€) indexed by date.

    Uses data.nav_series() so it reflects TIME-VARYING shares + the cash balance
    (PEA liquidity), consistent with the Overview NAV and the snapshot.
    """
    nv = data.nav_series(price_history)
    if nv.empty:
        return pd.Series(dtype=float)
    return nv.set_index("date")["nav"].rename("NAV")


def _daily_returns(series: pd.Series) -> pd.Series:
    return series.pct_change().dropna()


def _held_assets() -> list[str]:
    """Assets CURRENTLY held (shares > 0 today). A fully-sold asset keeps its
    ledger + realized P&L but must vanish from the holdings views (correlation,
    attribution, per-asset detail, PDF positions)."""
    try:
        cur = data.current_shares()
        return [a for a in data.ASSETS if cur.get(a, 0) > 1e-9]
    except Exception:
        return list(data.ASSETS)


def _portfolio_vl_series(price_history: pd.DataFrame) -> pd.Series:
    """VA6: VL (unitized, base 100) series indexed by date.

    Used for ALL performance / risk metrics so external flows (deposits,
    withdraws, implicit deposits on buys) don't contaminate the daily
    returns with fake "performance" spikes. VL is built so that only
    market moves change it.
    """
    vl = data.compute_vl_series(price_history)
    if vl.empty:
        return pd.Series(dtype=float)
    return vl.set_index("date")["vl"].rename("VL")


def position_ledger() -> dict[str, dict]:
    """Average-cost ledger per asset, in the PORTFOLIO currency.

    Every BUY / SELL is converted at the FX rate of its own trade date — the
    euros actually paid or received, the same conversion the cash walk (net
    invested) uses. Per asset:
      shares / cost      — open position and its remaining cost
      capital_in         — everything ever paid for it
      realized           — Σ (sale proceeds − average cost of the shares sold)
      proceeds, cost_sold, sold_shares, last_sale, first_buy
    Because costs and proceeds use the same FX as the cash walk, the identity
    Σ(value − cost) + Σ realized = NAV − net invested holds exactly.
    """
    pf_ccy = data.current_portfolio_currency()
    try:
        tx = data.load_transactions()
    except Exception:
        return {}
    if tx is None or tx.empty:
        return {}
    keys = ["Date", "Id"] if "Id" in tx.columns else ["Date"]
    tx = tx.sort_values(keys)
    out: dict[str, dict] = {}
    for _, t in tx.iterrows():
        typ = str(t.get("Type") or "").upper()
        if typ not in ("BUY", "SELL"):
            continue
        asset = t.get("Asset")
        when = pd.Timestamp(t.get("Date")).date()
        shares = float(t.get("Shares") or 0.0)
        amt = t.get("Total")
        if amt is None or pd.isna(amt):
            amt = float(t.get("Price") or 0.0) * shares
        ccy = str(t.get("Currency") or pf_ccy).upper()
        rate = 1.0 if ccy == pf_ccy else data.fx_rate(ccy, pf_ccy, when)
        amt_pf = float(amt) * rate
        L = out.setdefault(asset, {"shares": 0.0, "cost": 0.0, "capital_in": 0.0,
                                   "realized": 0.0, "proceeds": 0.0, "cost_sold": 0.0,
                                   "sold_shares": 0.0, "last_sale": None,
                                   "first_buy": None})
        if typ == "BUY":
            L["shares"] += shares
            L["cost"] += amt_pf
            L["capital_in"] += amt_pf
            L["first_buy"] = L["first_buy"] or when
        else:
            avg = (L["cost"] / L["shares"]) if L["shares"] > 1e-12 else 0.0
            cs = avg * shares
            L["realized"] += amt_pf - cs
            L["proceeds"] += amt_pf
            L["cost_sold"] += cs
            L["sold_shares"] += shares
            L["last_sale"] = when
            L["cost"] -= cs
            L["shares"] -= shares
            if L["shares"] <= 1e-9:
                L["shares"], L["cost"] = 0.0, 0.0
    return out


def headline_stats(price_history: pd.DataFrame) -> dict[str, float | None]:
    """Annualized return + max drawdown, for the Dashboard KPI strip.

    Lives here, beside the Risk Metrics tab, so both screens share ONE
    implementation: same series (the unitized VL, so flows aren't mistaken for
    performance), same formulas — EAR on the mean daily return, drawdown off
    the running peak. Duplicating them in app.py would let the Dashboard and
    the Analytics tab drift apart.

    Returns None for a field rather than 0.0 when there isn't enough history,
    so the caller can render "—" instead of a confident wrong number.
    """
    out: dict[str, float | None] = {"ann_return": None, "max_dd": None}
    try:
        vl = _portfolio_vl_series(price_history)
    except Exception:
        return out
    if vl is None or len(vl) < 2:
        return out
    rets = _daily_returns(vl)
    if rets is not None and len(rets) > 0:
        mean_d = rets.mean()
        if pd.notna(mean_d):
            out["ann_return"] = float((1.0 + mean_d) ** TRADING_DAYS - 1.0)
    dd = vl / vl.cummax() - 1.0
    if not dd.empty and pd.notna(dd.min()):
        out["max_dd"] = float(dd.min())
    return out


def _style_fig(fig: go.Figure, palette: dict, *, height: int = 380, showlegend: bool = True) -> go.Figure:
    fig.update_layout(
        paper_bgcolor=palette["BG"],
        plot_bgcolor=palette["BG"],
        font=dict(color=palette["TEXT"], family="SF Mono, JetBrains Mono, Menlo, monospace", size=12),
        margin=dict(l=10, r=10, t=30, b=10),
        height=height,
        showlegend=showlegend,
        legend=dict(bgcolor="rgba(0,0,0,0)", font=dict(color=palette["MUTED"]),
                    orientation="h", y=-0.18),
        hoverlabel=dict(bgcolor=palette["PANEL"], bordercolor=palette["GRID"],
                        font=dict(color=palette["TEXT"])),
    )
    fig.update_xaxes(gridcolor=palette["GRID"], zeroline=False,
                     linecolor=palette["GRID"], tickcolor=palette["GRID"])
    fig.update_yaxes(gridcolor=palette["GRID"], zeroline=False,
                     linecolor=palette["GRID"], tickcolor=palette["GRID"])
    return fig


def _kpi(label: str, value: str, delta: str | None = None, *, palette: dict, tone: str = "") -> str:
    color = palette["TEXT"]
    if tone == "up":
        color = palette["GREEN"]
    elif tone == "down":
        color = palette["RED"]
    delta_html = f'<div style="font-size:13px;color:{color};margin-top:4px">{delta}</div>' if delta else ""
    return (
        f'<div style="background:{palette["PANEL"]};border:1px solid {palette["GRID"]};'
        f'border-radius:10px;padding:16px 20px;height:100%">'
        f'<div style="color:{palette["MUTED"]};font-size:11px;letter-spacing:1.2px;'
        f'text-transform:uppercase;margin-bottom:6px">{label}</div>'
        f'<div style="color:{palette["TEXT"]};font-size:24px;font-weight:600;'
        f'font-variant-numeric:tabular-nums">{value}</div>'
        f'{delta_html}</div>'
    )


def _expl(palette: dict, text: str) -> str:
    """Tiny discrete explanatory caption rendered under a KPI card."""
    return (f'<div style="color:{palette["MUTED"]};font-size:10px;line-height:1.35;'
            f'font-style:italic;margin:4px 2px 10px 2px">{text}</div>')


def _section(palette: dict, title: str, subtitle: str = "") -> None:
    # Route through the shared theme markup so every Analytics section renders
    # as the same panel-header bar the rest of the app uses (page CSS vars are
    # already injected by app.build_css). Keeps Analytics visually in step with
    # the Dashboard instead of its own ad-hoc header style.
    import theme as _va1theme
    st.markdown(_va1theme.section_head(title, subtitle or None),
                unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Sub-tab 1 — Risk Metrics
# ---------------------------------------------------------------------------

def _render_risk_metrics(static, price_history: pd.DataFrame, palette: dict) -> None:
    # VA6: use VL (unitized) instead of raw NAV — deposits/buys don't
    # contaminate returns with fake spikes that inflate vol & skew Sharpe.
    nav = _portfolio_vl_series(price_history)
    if len(nav) < 3:
        st.info(
            "Not enough history to compute meaningful risk metrics. "
            "At least ten or so days of data are needed. Wait for a few more "
            "sessions to be recorded and come back here."
        )
        st.metric("Days of history available", len(nav))
        return

    rets = _daily_returns(nav)

    # --- Inputs row ---
    c1, c2 = st.columns([1, 3])
    with c1:
        rf_pct = st.number_input(
            "Annual risk-free rate (%)",
            min_value=0.0, max_value=10.0,
            value=DEFAULT_RF * 100, step=0.25,
            help="Used for the Sharpe / Sortino calculation. Default ≈ €STR ~ 3%.",
            key="pro_rf",
        )
    rf = rf_pct / 100.0

    # --- Core stats ---
    n = len(rets)
    mean_d = rets.mean()
    std_d = rets.std(ddof=1)
    # Annualized return via EAR on the mean daily return: (1 + r̄)^252 − 1.
    # Compounds the average daily return over a trading year (the effective
    # annual rate), consistent with the EDR used for the risk-free rate below.
    ann_return = ((1.0 + mean_d) ** TRADING_DAYS - 1.0) if (n > 0 and pd.notna(mean_d)) else 0.0
    ann_vol = std_d * math.sqrt(TRADING_DAYS) if std_d > 0 else 0.0
    # EDR — effective DAILY risk-free rate via geometric compounding,
    # (1+rf)^(1/252) − 1, NOT the naive rf/252 (which ignores compounding).
    rf_d = (1.0 + rf) ** (1.0 / TRADING_DAYS) - 1.0
    excess_d = rets - rf_d
    # Sharpe / Sortino: annualize the MEAN daily excess return via EAR
    # (geometric), (1+r̄)^252 − 1, then divide by annualized risk. Volatility
    # always annualizes as σ·√252 — variance is additive in time, there is no
    # "EAR" for a standard deviation.
    ann_excess = (1.0 + excess_d.mean()) ** TRADING_DAYS - 1.0
    sharpe = (ann_excess / ann_vol) if ann_vol > 0 else float("nan")
    # Sortino: same EAR numerator, denominator = annualized DOWNSIDE DEVIATION
    # = sqrt(mean(min(r - rf_d, 0)^2)) · √252 (penalises only downside).
    below = np.minimum(excess_d.values, 0.0)
    downside_dev = math.sqrt(float(np.mean(below ** 2))) if len(excess_d) else 0.0
    ann_downside = downside_dev * math.sqrt(TRADING_DAYS)
    sortino = (ann_excess / ann_downside) if ann_downside > 0 else float("nan")

    # Drawdown
    cum_max = nav.cummax()
    drawdown = nav / cum_max - 1.0
    max_dd = drawdown.min()
    # Find the date of max drawdown trough and duration to recovery
    trough_date = drawdown.idxmin() if not drawdown.empty else None
    if trough_date is not None and pd.notna(max_dd) and max_dd < 0:
        peak_before = nav.loc[:trough_date].idxmax()
        # Recovery: first date AFTER trough where NAV >= peak_before's NAV
        after = nav.loc[trough_date:]
        peak_value = nav.loc[peak_before]
        rec = after[after >= peak_value]
        rec_date = rec.index[0] if not rec.empty else None
        dd_duration_days = ((rec_date or nav.index[-1]) - peak_before).days
        recovered = rec_date is not None
    else:
        peak_before = trough_date
        rec_date = None
        dd_duration_days = 0
        recovered = True

    # VaR — historical method (no normality assumption). Computable from ≥2
    # returns; noisy until there are more, but no longer left blank.
    var95 = float(np.quantile(rets, 0.05)) if n >= 2 else float("nan")
    var99 = float(np.quantile(rets, 0.01)) if n >= 2 else float("nan")
    # Conditional VaR (expected shortfall) at 95
    tail = rets[rets <= var95] if not np.isnan(var95) else rets.iloc[0:0]
    cvar95 = float(tail.mean()) if len(tail) else var95

    # Calmar (annualized return / |max DD|)
    calmar = (ann_return / abs(max_dd)) if max_dd and abs(max_dd) > 1e-9 else float("nan")

    # Small-sample caution: annualization (×√252, ^(252/n)) extrapolates a few
    # days to a full year, so with little history the annualized figures are
    # mathematically correct but statistically very noisy / inflated.
    if n < 20:
        st.warning(
            f"Only {n} days of returns available. The **annualized** figures "
            "(return, volatility, Sharpe, Sortino) are unreliable extrapolations "
            "while history is short — they will stabilize after a few weeks of "
            "data. Max Drawdown, VaR and CVaR (not annualized) are already "
            "meaningful."
        )

    # --- KPI grid (2 rows of 4 cards each) ---
    def fmt_pct(v, d=2):
        if v is None or pd.isna(v) or (isinstance(v, float) and math.isinf(v)):
            return "—"
        return f"{v * 100:+.{d}f} %"

    def fmt_num(v, d=2):
        if v is None or pd.isna(v) or (isinstance(v, float) and math.isinf(v)):
            return "—"
        return f"{v:.{d}f}"

    _section(palette, "Risk Metrics",
             f"Computed over {n} daily returns ({nav.index[0].date()} → {nav.index[-1].date()}).")

    if n < 20:
        st.markdown(
            f"<div style='color:{palette['ACCENT']};font-size:11px;font-style:italic;"
            f"margin-bottom:8px'>⚠ Only {n} returns: the ratios below are "
            f"very noisy while history is short (reliable from ~30-60 days).</div>",
            unsafe_allow_html=True,
        )

    r1c1, r1c2, r1c3, r1c4 = st.columns(4)
    r1c1.markdown(_kpi("Annualized Return", fmt_pct(ann_return),
                       tone="up" if ann_return >= 0 else "down",
                       delta=f"mean daily {fmt_pct(mean_d, 4)}", palette=palette),
                  unsafe_allow_html=True)
    r1c1.markdown(_expl(palette, "Return extrapolated to 1 year. Equity benchmark: "
                        "<0 = loss · 0-7% = modest · 7-12% = good · >12% = very good."),
                  unsafe_allow_html=True)
    r1c2.markdown(_kpi("Annualized Volatility", fmt_pct(ann_vol),
                       delta=f"σ daily {fmt_pct(std_d, 4)}", palette=palette),
                  unsafe_allow_html=True)
    r1c2.markdown(_expl(palette, "Size of the swings (risk). "
                        "<10% = low · 10-20% = moderate · >20% = high."),
                  unsafe_allow_html=True)
    r1c3.markdown(_kpi("Sharpe Ratio", fmt_num(sharpe),
                       delta=f"vs rf {rf_pct:.2f} %",
                       tone="up" if (not pd.isna(sharpe) and sharpe > 1) else
                            ("down" if (not pd.isna(sharpe) and sharpe < 0) else ""),
                       palette=palette),
                  unsafe_allow_html=True)
    r1c3.markdown(_expl(palette, "Return per unit of total risk. "
                        "<0 = poor · 0-1 = average · 1-2 = good · >2 = excellent."),
                  unsafe_allow_html=True)
    r1c4.markdown(_kpi("Sortino Ratio", fmt_num(sortino),
                       delta="downside-only σ",
                       tone="up" if (not pd.isna(sortino) and sortino > 1) else "",
                       palette=palette),
                  unsafe_allow_html=True)
    r1c4.markdown(_expl(palette, "Like the Sharpe but penalizes only the downside "
                        "(ignores upside volatility). >1 = good · >2 = very good."),
                  unsafe_allow_html=True)

    r2c1, r2c2, r2c3, r2c4 = st.columns(4)
    r2c1.markdown(_kpi("Max Drawdown", fmt_pct(max_dd),
                       delta=(f"{dd_duration_days} d "
                              f"{'(recovered)' if recovered else '(unrecovered)'}"),
                       tone="down" if max_dd and max_dd < 0 else "",
                       palette=palette),
                  unsafe_allow_html=True)
    r2c1.markdown(_expl(palette, "Worst drop from a peak. "
                        ">-10% = comfortable · -10 to -30% = normal for equities · <-40% = severe."),
                  unsafe_allow_html=True)
    r2c2.markdown(_kpi("Calmar Ratio", fmt_num(calmar),
                       delta="return / |max DD|", palette=palette),
                  unsafe_allow_html=True)
    r2c2.markdown(_expl(palette, "Annualized return / worst drop. "
                        "<1 = weak · 1-3 = good · >3 = excellent."),
                  unsafe_allow_html=True)
    r2c3.markdown(_kpi("VaR 95 % (1d)", fmt_pct(var95),
                       delta=f"CVaR 95 {fmt_pct(cvar95)}",
                       tone="down" if var95 and var95 < 0 else "",
                       palette=palette),
                  unsafe_allow_html=True)
    r2c3.markdown(_expl(palette, "Daily loss exceeded ~1 day in 20 (adverse case). "
                        "Closer to 0 = better. CVaR = average loss beyond that threshold."),
                  unsafe_allow_html=True)
    r2c4.markdown(_kpi("VaR 99 % (1d)", fmt_pct(var99),
                       delta="historical quantile",
                       tone="down" if var99 and var99 < 0 else "",
                       palette=palette),
                  unsafe_allow_html=True)
    r2c4.markdown(_expl(palette, "Daily loss exceeded ~1 day in 100 "
                        "(extreme scenario). Measures tail risk."),
                  unsafe_allow_html=True)

    # --- Drawdown curve ---
    _section(palette, "Drawdown Curve",
             "Underperformance vs the previous peak, in %. The deeper the curve, the more the portfolio bled.")
    fig_dd = go.Figure()
    fig_dd.add_trace(go.Scatter(
        x=drawdown.index, y=drawdown.values * 100,
        mode="lines", line=dict(color=palette["RED"], width=1.5),
        fill="tozeroy", fillcolor="rgba(239,83,80,0.18)",
        hovertemplate="%{x|%d %b %Y}<br>%{y:.2f}%<extra></extra>",
    ))
    if trough_date is not None and max_dd < 0:
        # add_vline's annotation positioner can't handle date axes under
        # plotly+pandas 3.0, so draw the line bare and add a separate
        # annotation with explicit coordinates.
        td = pd.Timestamp(trough_date).isoformat()
        fig_dd.add_shape(type="line", x0=td, x1=td, yref="paper", y0=0, y1=1,
                         line=dict(color=palette["MUTED"], width=1, dash="dot"))
        fig_dd.add_annotation(x=td, yref="paper", y=1.0,
                              text=f"Trough {pd.Timestamp(trough_date).date()}",
                              showarrow=False, yshift=8,
                              font=dict(color=palette["MUTED"], size=10))
    _style_fig(fig_dd, palette, height=320, showlegend=False)
    fig_dd.update_yaxes(title="Drawdown (%)", ticksuffix="%")
    fig_dd.update_xaxes(rangebreaks=data.trading_day_rangebreaks(
        pd.DataFrame({"date": drawdown.index})))
    st.plotly_chart(fig_dd, width="stretch")

    # --- Returns distribution histogram ---
    _section(palette, "Distribution of Daily Returns",
             "Histogram of daily returns. Fat tails reveal non-Gaussian risk.")
    fig_hist = go.Figure()
    fig_hist.add_trace(go.Histogram(
        x=rets.values * 100,
        nbinsx=max(20, int(math.sqrt(n))),
        marker=dict(color=palette["ACCENT"], line=dict(color=palette["BG"], width=1)),
        hovertemplate="%{x:.2f} %<br>count %{y}<extra></extra>",
        name="Daily returns",
    ))
    # Markers for VaR
    if not pd.isna(var95):
        fig_hist.add_vline(x=var95 * 100,
                           line=dict(color=palette["RED"], width=1, dash="dash"),
                           annotation_text=f"VaR 95 {var95*100:.2f}%",
                           annotation_position="top",
                           annotation_font_color=palette["RED"])
    if not pd.isna(var99):
        fig_hist.add_vline(x=var99 * 100,
                           line=dict(color=palette["RED"], width=1.5, dash="dot"),
                           annotation_text=f"VaR 99 {var99*100:.2f}%",
                           annotation_position="bottom",
                           annotation_font_color=palette["RED"])
    _style_fig(fig_hist, palette, height=300, showlegend=False)
    fig_hist.update_xaxes(title="Daily return (%)", ticksuffix="%")
    fig_hist.update_yaxes(title="Count")
    st.plotly_chart(fig_hist, width="stretch")

    st.caption(
        "ℹ️ Beta vs benchmark is available in the “Benchmark Comparison” sub-tab. "
        "All other metrics are ready to use."
    )


# ---------------------------------------------------------------------------
# Sub-tab 2 — Calendar heatmap of monthly returns
# ---------------------------------------------------------------------------

def _render_calendar_heatmap(static, price_history: pd.DataFrame, palette: dict) -> None:
    # VA6: VL so monthly returns reflect market perf, not flows
    nav = _portfolio_vl_series(price_history)
    if len(nav) < 2:
        st.info("Not enough history yet to compute monthly returns.")
        return

    # Monthly return = last business day of the month vs last business day of the
    # PREVIOUS month. A month is computed ONLY when BOTH real month-end closes
    # exist in the data: resample("ME").last() takes each month's last available
    # close, and pct_change() requires the previous month-end too — so the
    # inception month (no real prior month-end) is correctly dropped, never
    # fabricated from a synthetic base-100 anchor.
    monthly = nav.resample("ME").last()
    m_ret = monthly.pct_change().dropna()
    if m_ret.empty:
        st.info(
            "No closed month in the history yet. The first full month will appear here "
            "as soon as the DB covers two consecutive month-ends."
        )
        return

    df = m_ret.to_frame("ret")
    df["Year"] = df.index.year
    df["Month"] = df.index.month

    pivot = df.pivot(index="Year", columns="Month", values="ret").sort_index(ascending=False)
    # Ensure all 12 month columns exist
    for m in range(1, 13):
        if m not in pivot.columns:
            pivot[m] = np.nan
    pivot = pivot[list(range(1, 13))]

    month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                   "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    _section(palette, "Calendar Heatmap — Monthly Returns",
             "Returns computed on end-of-month NAV. Green = positive month, red = negative month.")

    # Build text annotations
    text = pivot.map(lambda v: "" if pd.isna(v) else f"{v*100:+.2f}%").values

    fig = go.Figure(data=go.Heatmap(
        z=pivot.values * 100,
        x=month_names,
        y=[str(y) for y in pivot.index],
        colorscale=[[0.0, palette["RED"]], [0.5, palette["PANEL"]], [1.0, palette["GREEN"]]],
        zmid=0,
        text=text,
        texttemplate="%{text}",
        textfont=dict(size=13, color=palette["TEXT"]),
        hovertemplate="%{y} %{x}<br><b>%{z:+.2f}%</b><extra></extra>",
        colorbar=dict(title="%", tickfont=dict(color=palette["MUTED"])),
    ))
    _style_fig(fig, palette, height=max(220, 60 * len(pivot)), showlegend=False)
    fig.update_xaxes(side="top")
    st.plotly_chart(fig, width="stretch")

    # Year-level summary — the TRUE calendar-year return, read close-to-close off
    # the VL history, NOT the product of the heatmap's monthly cells.
    #
    # Compounding the monthly cells understates the year: the heatmap drops the
    # inception month (no prior month-end to price against) and the current,
    # still-open month (no month-end yet), so a year that started or is running
    # mid-month loses that stub. Here each year is last VL of the year over the
    # last VL of the PREVIOUS year (the inception base for the first year) — so
    # January counts, the partial first/last months count, and the current year
    # is the real YTD.
    years = sorted({int(y) for y in nav.index.year}, reverse=True)
    yearly_rows: list[tuple[int, float, bool]] = []
    this_year = dt.date.today().year
    for y in years:
        in_year = nav[nav.index.year == y]
        if in_year.empty:
            continue
        end_val = float(in_year.iloc[-1])
        prev = nav[nav.index.year == (y - 1)]
        base = float(prev.iloc[-1]) if len(prev) else float(in_year.iloc[0])
        if base and base > 0:
            yearly_rows.append((y, end_val / base - 1.0, y == this_year))

    if yearly_rows:
        _section(palette, "Yearly Returns",
                 "Calendar-year performance from the unit-value history "
                 "(close-to-close). The current year is year-to-date.")
        cols = st.columns(min(len(yearly_rows), 6))
        for i, (year, val, is_ytd) in enumerate(yearly_rows):
            tone = "up" if val >= 0 else "down"
            label = f"{year} · YTD" if is_ytd else str(year)
            cols[i % len(cols)].markdown(
                _kpi(label, f"{val*100:+.2f} %", tone=tone, palette=palette),
                unsafe_allow_html=True,
            )

    # Best / worst month
    if len(m_ret) >= 1:
        best = m_ret.idxmax()
        worst = m_ret.idxmin()
        b1, b2 = st.columns(2)
        b1.markdown(_kpi("Best Month", f"{m_ret.max()*100:+.2f} %",
                         delta=best.strftime("%B %Y"), tone="up", palette=palette),
                    unsafe_allow_html=True)
        b2.markdown(_kpi("Worst Month", f"{m_ret.min()*100:+.2f} %",
                         delta=worst.strftime("%B %Y"), tone="down", palette=palette),
                    unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Sub-tab 4 — Correlation matrix
# ---------------------------------------------------------------------------

def _render_correlation(static, price_history: pd.DataFrame, snapshot: dict, palette: dict) -> None:
    if len(price_history) < 3:
        st.info("Not enough history to compute meaningful correlations.")
        return

    # Pct_change with NaN preserved (no global dropna) → pandas.corr() does
    # PAIRWISE-complete-obs by default: each (i,j) cell uses the rows where
    # both i AND j have valid data, independent of the other assets.
    # → Asset A bought in 2020 vs Asset B bought in 2025 : the (A,B) cell
    #   uses their ~1 year of common dates, while (A, longstanding_etf)
    #   keeps using all 6 years.
    _held = _held_assets() or list(data.ASSETS)
    # Start at the effective inception (Settings date, else 1st transaction).
    try:
        _inc = data.get_inception_date()
        price_history = price_history[price_history["date"].dt.date >= _inc]
    except Exception:
        pass
    df = price_history.sort_values("date").set_index("date")[_held]
    rets = df.pct_change()
    if rets.dropna(how="all").empty:
        st.info("Returns unavailable.")
        return

    # Pairwise correlation + observation count per pair (for hover tooltip)
    corr = rets.corr()
    valid = rets.notna().astype(int)
    n_obs = valid.T.dot(valid)   # symmetric N×N matrix of common observation counts

    max_obs = int(n_obs.values.max())
    _section(palette, "Correlation Matrix",
             f"Daily-return correlation — computed pairwise over each pair's "
             f"common dates (up to {max_obs} sessions). "
             f"+1 = perfectly linked (green), 0 = independent (yellow), "
             f"-1 = inversely linked (red).")

    # Text labels (NaN → em-dash for unavailable pairs)
    text = corr.map(lambda v: f"{v:.2f}" if pd.notna(v) else "—").values

    # VA3 — Excel-style red → yellow → green colorscale (matches user's reference)
    corr_colorscale = [
        [0.0,  "#B3261E"],   # z=-1.0 → negative
        [0.25, "#D98E7A"],   # z=-0.5
        [0.5,  "#E8D9A8"],   # z= 0.0 → neutral
        [0.75, "#7FB9A6"],   # z=+0.5
        [1.0,  "#0F766E"],   # z=+1.0 → positive
    ]
    fig = go.Figure(data=go.Heatmap(
        z=corr.values,
        x=list(corr.columns),
        y=list(corr.index),
        colorscale=corr_colorscale,
        zmid=0, zmin=-1, zmax=1,
        text=text,
        texttemplate="%{text}",
        textfont=dict(size=13, color="#0B1220"),
        customdata=n_obs.values,
        hovertemplate=(
            "<b>%{y} ↔ %{x}</b><br>"
            "ρ = %{z:.3f}<br>"
            "n = %{customdata} obs<extra></extra>"
        ),
        colorbar=dict(title="ρ", tickfont=dict(color=palette["MUTED"])),
    ))
    _style_fig(fig, palette, height=520, showlegend=False)
    st.plotly_chart(fig, width="stretch")

    # Highlight notable pairs
    pairs = []
    for i, a in enumerate(corr.index):
        for j, b in enumerate(corr.columns):
            if j > i:
                pairs.append((a, b, float(corr.iloc[i, j])))
    pairs.sort(key=lambda x: -x[2])

    if pairs:
        top_pos = pairs[:3]
        top_neg = sorted(pairs, key=lambda x: x[2])[:3]

        # Pre-extract colors to avoid escaping inside f-strings
        p_panel = palette["PANEL"]
        p_grid = palette["GRID"]
        p_text = palette["TEXT"]
        p_muted = palette["MUTED"]
        p_green = palette["GREEN"]
        p_red = palette["RED"]

        c1, c2 = st.columns(2)
        with c1:
            _section(palette, "Most correlated pairs",
                     "These assets move together — limited diversification between them.")
            for a, b, v in top_pos:
                st.markdown(
                    f"<div style='background:{p_panel};border:1px solid {p_grid};"
                    f"border-radius:8px;padding:10px 14px;margin-bottom:6px;"
                    f"font-variant-numeric:tabular-nums'>"
                    f"<b style='color:{p_text}'>{a}</b> "
                    f"<span style='color:{p_muted}'> ↔ </span>"
                    f"<b style='color:{p_text}'>{b}</b>"
                    f"<span style='float:right;color:{p_green};font-weight:600'>"
                    f"ρ = {v:.3f}</span></div>",
                    unsafe_allow_html=True,
                )
        with c2:
            _section(palette, "Least correlated pairs",
                     "These assets genuinely add diversification to the portfolio.")
            for a, b, v in top_neg:
                color = p_red if v < 0 else p_text
                st.markdown(
                    f"<div style='background:{p_panel};border:1px solid {p_grid};"
                    f"border-radius:8px;padding:10px 14px;margin-bottom:6px;"
                    f"font-variant-numeric:tabular-nums'>"
                    f"<b style='color:{p_text}'>{a}</b> "
                    f"<span style='color:{p_muted}'> ↔ </span>"
                    f"<b style='color:{p_text}'>{b}</b>"
                    f"<span style='float:right;color:{color};font-weight:600'>"
                    f"ρ = {v:.3f}</span></div>",
                    unsafe_allow_html=True,
                )

    # Diversification score = (1 − weighted average pairwise correlation) × 100.
    # The average is WEIGHTED by each pair's portfolio weights (wᵢ·wⱼ): a big
    # position's co-movements matter more than a tiny one's. ρ̄ = Σ wᵢwⱼρᵢⱼ / Σ wᵢwⱼ
    # over distinct pairs (a simple unweighted mean would be meaningless here).
    _w = {a: float((snapshot.get("positions", {}).get(a, {}) or {}).get("allocation", 0.0) or 0.0)
          for a in corr.index}
    _num = _den = 0.0
    for a, b, rho in pairs:
        if pd.notna(rho):
            wab = _w.get(a, 0.0) * _w.get(b, 0.0)
            _num += wab * rho
            _den += wab
    if _den > 0:
        avg = _num / _den
    else:   # no weights available (e.g. snapshot empty) → fall back to plain mean
        valid = [v for _, _, v in pairs if pd.notna(v)]
        avg = (sum(valid) / len(valid)) if valid else float("nan")
    score = (1 - avg) * 100  # 0 = all moves together, 100 = all uncorrelated
    st.markdown(
        f"<div style='margin-top:14px;background:{palette['PANEL']};"
        f"border:1px solid {palette['GRID']};border-radius:10px;padding:14px 18px'>"
        f"<div style='color:{palette['MUTED']};font-size:11px;letter-spacing:1.2px;"
        f"text-transform:uppercase'>Diversification Score</div>"
        f"<div style='color:{palette['TEXT']};font-size:24px;font-weight:600;"
        f"font-variant-numeric:tabular-nums'>{score:.1f} / 100</div>"
        f"<div style='color:{palette['MUTED']};font-size:11px;font-style:italic'>"
        f"= (1 − weight-weighted ρ̄) × 100. Above 60 = good diversification, "
        f"below 30 = highly correlated portfolio.</div>"
        f"</div>",
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------------------
# Sub-tab 3 — Performance Attribution
# ---------------------------------------------------------------------------

def money_attribution(price_history: pd.DataFrame, d_from: dt.date,
                      d_to: dt.date) -> dict | None:
    """Money-weighted attribution over [d_from, d_to], sold assets included.

    Per asset, in the portfolio currency (trades at their trade-date FX):
        capital_in = value held at the start  +  purchases in the window
        P&L        = value at the end  +  sale proceeds in the window − capital_in
        return     = P&L / capital_in
    Portfolio:
        capital at stake = NAV the day before d_from  +  net deposits in the window
        money return     = Σ P&L / capital at stake
        contribution_i   = P&L_i / capital at stake      (Σ = money return)
    Over the whole history this is exactly the Dashboard's money-weighted
    Total return ((NAV − net invested) / net invested), and assets sold in the
    window count with their realized P&L instead of vanishing.
    Returns None when there is nothing to attribute.
    """
    pf_ccy = data.current_portfolio_currency()
    hist = data.price_history_in_portfolio_currency(price_history)
    if hist is None or hist.empty:
        return None
    hist = hist.sort_values("date")
    hist_idx = hist.set_index(pd.to_datetime(hist["date"]).dt.normalize())
    try:
        tx = data.load_transactions()
    except Exception:
        tx = None
    if tx is None or tx.empty:
        return None
    tx = tx.sort_values(["Date", "Id"] if "Id" in tx.columns else ["Date"])
    day_before = d_from - dt.timedelta(days=1)

    def price_on(asset: str, when: dt.date) -> float | None:
        if asset not in hist_idx.columns:
            return None
        col = hist_idx[asset].loc[:pd.Timestamp(when)].dropna()
        return float(col.iloc[-1]) if not col.empty else None

    agg: dict[str, dict] = {}
    for _, t in tx.iterrows():
        typ = str(t.get("Type") or "").upper()
        if typ not in ("BUY", "SELL"):
            continue
        when = pd.Timestamp(t.get("Date")).date()
        if when > d_to:
            continue
        asset = t.get("Asset")
        sh = float(t.get("Shares") or 0.0)
        A = agg.setdefault(asset, {"sh_start": 0.0, "sh_end": 0.0, "buys": 0.0,
                                   "proceeds": 0.0, "sold": False})
        sign = 1.0 if typ == "BUY" else -1.0
        A["sh_end"] += sign * sh
        if when <= day_before:
            A["sh_start"] += sign * sh
            continue
        amt = t.get("Total")
        if amt is None or pd.isna(amt):
            amt = float(t.get("Price") or 0.0) * sh
        ccy = str(t.get("Currency") or pf_ccy).upper()
        amt_pf = float(amt) * (1.0 if ccy == pf_ccy else data.fx_rate(ccy, pf_ccy, when))
        if typ == "BUY":
            A["buys"] += amt_pf
        else:
            A["proceeds"] += amt_pf
            A["sold"] = True

    rows = []
    for asset, A in agg.items():
        sh0 = A["sh_start"] if A["sh_start"] > 1e-9 else 0.0
        sh1 = A["sh_end"] if A["sh_end"] > 1e-9 else 0.0
        if sh0 == 0 and A["buys"] == 0 and A["proceeds"] == 0:
            continue                      # not held / traded in the window
        p0 = price_on(asset, day_before) if sh0 else 0.0
        p1 = price_on(asset, d_to) if sh1 else 0.0
        v0 = sh0 * (p0 or 0.0)
        v1 = sh1 * (p1 or 0.0)
        cap = v0 + A["buys"]
        pnl = v1 + A["proceeds"] - cap
        status = ("Sold" if sh1 == 0 else "Partially sold") if A["sold"] else "Held"
        rows.append({"Asset": asset, "Status": status, "Capital in": cap,
                     "End value": v1, "Proceeds": A["proceeds"], "P&L": pnl,
                     "Return": (pnl / cap) if cap else 0.0})
    if not rows:
        return None
    try:
        cash0 = float(data.cash_balance_as_of(day_before))
        dep = (float(data.external_deposits_as_of(d_to))
               - float(data.external_deposits_as_of(day_before)))
    except Exception:
        cash0, dep = 0.0, 0.0
    nav0 = cash0 + sum(
        (A["sh_start"] if A["sh_start"] > 1e-9 else 0.0)
        * (price_on(a, day_before) or 0.0) for a, A in agg.items())
    stake = nav0 + dep
    df = pd.DataFrame(rows)
    df["Contribution"] = df["P&L"] / stake if stake else 0.0
    total_pnl = float(df["P&L"].sum())
    return {"table": df.sort_values("Contribution", ascending=False).reset_index(drop=True),
            "nav_start": nav0, "deposits": dep, "stake": stake,
            "pnl": total_pnl, "ret": (total_pnl / stake) if stake else None}


def _render_attribution(static, price_history: pd.DataFrame, palette: dict) -> None:
    if len(price_history) < 2:
        st.info("Not enough history to compute an attribution.")
        return
    pf_ccy = data.current_portfolio_currency()
    sym = data.CURRENCY_SYMBOL.get(pf_ccy, pf_ccy)
    hist = price_history.sort_values("date")
    try:
        _inc = data.get_inception_date()
        hist = hist[hist["date"].dt.date >= _inc]
    except Exception:
        pass
    if hist.empty:
        st.info("Not enough history from the inception date.")
        return
    min_d = hist["date"].min().date()
    max_d = hist["date"].max().date()

    _section(palette, "Performance Attribution",
             "Where the money came from: each asset's P&L over the window — sold "
             "assets included with their realized P&L — as a share of the capital "
             "at stake. Over the full history this is your money-weighted return.")

    c1, c2 = st.columns(2)
    with c1:
        att_from = st.date_input("From", min_d, min_value=min_d, max_value=max_d, key="att_from")
    with c2:
        att_to = st.date_input("To", max_d, min_value=min_d, max_value=max_d, key="att_to")
    if att_from >= att_to:
        st.warning("The end date must be strictly after the start date.")
        return

    res = money_attribution(price_history, att_from, att_to)
    if res is None or not res["stake"]:
        st.info("No asset held or traded over this period — add transactions "
                "or widen the date range.")
        return
    att = res["table"]

    days_in_period = (att_to - att_from).days
    k1, k2, k3 = st.columns(3)
    k1.markdown(_kpi("Money return (period)", f"{res['ret']*100:+.2f} %",
                     delta=f"{days_in_period} days calendar",
                     tone="up" if res["ret"] >= 0 else "down", palette=palette),
                unsafe_allow_html=True)
    k2.markdown(_kpi("P&L (period)", f"{res['pnl']:+,.2f} {sym}",
                     delta="unrealized + realized on sales",
                     tone="up" if res["pnl"] >= 0 else "down", palette=palette),
                unsafe_allow_html=True)
    k3.markdown(_kpi("Capital at stake", f"{res['stake']:,.2f} {sym}",
                     delta=f"start {res['nav_start']:,.0f} {sym} + net deposits "
                           f"{res['deposits']:,.0f} {sym}", palette=palette),
                unsafe_allow_html=True)

    def _label(r):
        return r["Asset"] + (" (sold)" if r["Status"] == "Sold" else
                             " (part. sold)" if r["Status"] == "Partially sold" else "")

    bars = att.sort_values("Contribution", ascending=True)
    fig = go.Figure()
    fig.add_bar(
        x=bars["Contribution"] * 100,
        y=[_label(r) for _, r in bars.iterrows()],
        orientation="h",
        marker=dict(
            color=[palette["GREEN"] if v >= 0 else palette["RED"] for v in bars["Contribution"]],
            line=dict(color=palette["BG"], width=1),
        ),
        customdata=np.column_stack([bars["P&L"].values, bars["Return"].values * 100]),
        hovertemplate=(
            "<b>%{y}</b><br>"
            "P&L : %{customdata[0]:+,.2f} " + sym + "<br>"
            "Asset return : %{customdata[1]:+.2f} %<br>"
            "Contribution : %{x:+.3f} pts<extra></extra>"
        ),
        text=[f"{v*100:+.3f} pts" for v in bars["Contribution"]],
        textposition="outside",
        textfont=dict(color=palette["TEXT"], size=11),
        cliponaxis=False,
    )
    fig.add_vline(x=0, line=dict(color=palette["MUTED"], width=1, dash="dot"))
    _h = max(280, 44 * len(bars) + 130)
    _style_fig(fig, palette, height=_h, showlegend=False)
    _vals = (bars["Contribution"] * 100).tolist()
    _lo, _hi = min(min(_vals), 0.0), max(max(_vals), 0.0)
    _pad = max((_hi - _lo) * 0.22, 0.05)
    fig.update_xaxes(title="Contribution to the money return (percentage points)",
                     ticksuffix=" pts", range=[_lo - _pad, _hi + _pad])
    fig.update_yaxes(title=None)
    st.plotly_chart(fig, width="stretch")

    _section(palette, "Per-asset return over the period",
             f"P&L of each asset between {att_from} and {att_to} over the capital put "
             f"into it (value held at the start + purchases) — sales included.")
    perf = att.sort_values("Return", ascending=False)
    fig_perf = go.Figure()
    fig_perf.add_bar(
        x=[_label(r) for _, r in perf.iterrows()],
        y=perf["Return"] * 100,
        marker=dict(
            color=[color_for_asset(a, i) for i, a in enumerate(perf["Asset"])],
            line=dict(color=palette["BG"], width=1),
        ),
        text=[f"{v*100:+.2f}%" for v in perf["Return"]],
        textposition="outside",
        textfont=dict(color=palette["TEXT"], size=12),
        hovertemplate="<b>%{x}</b><br>Return: %{y:+.2f}%<extra></extra>",
        cliponaxis=False,
    )
    fig_perf.add_hline(y=0, line=dict(color=palette["MUTED"], width=1, dash="dot"))
    _style_fig(fig_perf, palette, height=420, showlegend=False)
    fig_perf.update_xaxes(title=None, tickangle=-30)
    fig_perf.update_yaxes(title="Return (%)", ticksuffix="%")
    lo = min(0.0, float((perf["Return"] * 100).min()))
    hi = max(0.0, float((perf["Return"] * 100).max()))
    pad = max((hi - lo) * 0.30, 1.0)
    fig_perf.update_yaxes(range=[lo - pad, hi + pad])
    st.plotly_chart(fig_perf, width="stretch")

    _section(palette, "Detail table")
    tbl = att[["Asset", "Status", "Capital in", "End value", "Proceeds", "P&L",
               "Return", "Contribution"]].copy()
    total = {"Asset": "TOTAL", "Status": "",
             "Capital in": float(tbl["Capital in"].sum()),
             "End value": float(tbl["End value"].sum()),
             "Proceeds": float(tbl["Proceeds"].sum()), "P&L": res["pnl"],
             "Return": None, "Contribution": res["ret"]}
    tbl = pd.concat([pd.DataFrame([total]), tbl], ignore_index=True)
    m = "{:,.2f} " + sym
    import theme as _va1theme
    st.markdown(
        _va1theme.df_table(
            tbl,
            fmt={"Capital in": m, "End value": m, "Proceeds": m,
                 "P&L": "{:+,.2f} " + sym,
                 "Return": lambda v: f"{v*100:+.2f} %",
                 "Contribution": lambda v: f"{v*100:+.3f} pts"},
            right_cols=["Capital in", "End value", "Proceeds", "P&L", "Return",
                        "Contribution"],
            signed_cols=["P&L", "Return", "Contribution"]),
        unsafe_allow_html=True,
    )
    st.caption(
        f"Σ contributions = {att['Contribution'].sum()*100:+.4f} % = money return. "
        f"Capital at stake = portfolio value the day before {att_from} (incl. cash) "
        "+ net deposits in the window. Trades are converted at their own trade-date "
        "FX rate; values at the end use the last stored close."
    )


# ---------------------------------------------------------------------------
# Sub-tab 5 — Benchmark Comparison
# ---------------------------------------------------------------------------

@st.cache_data(show_spinner=False, ttl=3600)
def _fetch_benchmark_raw(ticker: str, start: dt.date, end: dt.date) -> pd.Series:
    """Benchmark closes in the ticker's OWN quote currency, cached for an hour.
    Never imports yfinance in-process (curl_cffi crash isolation)."""
    if not prices.YAHOO_ENABLED:
        return pd.Series(dtype=float)
    series = prices.fetch_benchmark_series(ticker, start, end)
    if not series:
        return pd.Series(dtype=float)
    idx = pd.to_datetime([d for d, _ in series])
    return pd.Series([p for _, p in series], index=idx)


@st.cache_data(show_spinner=False, ttl=86400)
def _benchmark_currency(ticker: str) -> str | None:
    """Quote currency of a benchmark ticker (cached a day — it never changes)."""
    return prices.fetch_ticker_currency(ticker)


@st.cache_data(show_spinner=False, ttl=3600)
def _fx_series(from_ccy: str, to_ccy: str, start: dt.date, end: dt.date) -> pd.Series:
    """Daily `1 from_ccy = X to_ccy` from Yahoo (inverse pair as fallback) —
    the same source the portfolio's own FX conversion uses."""
    rows = prices._yahoo_chart(f"{from_ccy}{to_ccy}=X", start, end)
    if not rows:
        inv = prices._yahoo_chart(f"{to_ccy}{from_ccy}=X", start, end)
        rows = [(d, 1.0 / v) for d, v in inv if v]
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series([v for _, v in rows], index=pd.to_datetime([d for d, _ in rows]))


def _benchmark_fx_label(ticker: str, to_ccy: str | None) -> str | None:
    """"USD → EUR" when the benchmark is converted, else None."""
    if not to_ccy:
        return None
    ccy = _benchmark_currency(ticker)
    to_ccy = to_ccy.upper()
    return f"{ccy} → {to_ccy}" if (ccy and ccy != to_ccy) else None


def _fetch_benchmark(ticker: str, start: dt.date, end: dt.date,
                     to_ccy: str | None = None) -> pd.Series:
    """Benchmark closes, converted into `to_ccy` (the portfolio currency).

    The portfolio's unit value is built from prices converted at each day's FX
    rate, so its return INCLUDES the currency move. Comparing it with a
    benchmark left in another currency would credit / charge the FX move to one
    side only (a USD index looks ~5 pts better to a EUR investor when the dollar
    falls 5 %) and pollute alpha, tracking error, beta and correlation. Each
    close is therefore multiplied by that day's rate — the standard unhedged
    benchmark, i.e. what an investor in `to_ccy` actually got. Days without an
    FX quote reuse the last known rate. Returns an empty series when the FX
    history can't be fetched, rather than silently mixing currencies.
    """
    raw = _fetch_benchmark_raw(ticker, start, end)
    if raw.empty or not to_ccy:
        return raw
    ccy = _benchmark_currency(ticker)
    to_ccy = to_ccy.upper()
    if not ccy or ccy == to_ccy:
        return raw
    fx = _fx_series(ccy, to_ccy, raw.index.min().date() - dt.timedelta(days=10),
                    raw.index.max().date())
    if fx.empty:
        return pd.Series(dtype=float)
    fx = fx[~fx.index.duplicated(keep="last")]
    rate = fx.reindex(fx.index.union(raw.index)).sort_index().ffill().bfill()
    return (raw * rate.reindex(raw.index)).dropna()


def _render_benchmark(static, price_history: pd.DataFrame, palette: dict) -> None:
    if len(price_history) < 2:
        st.info("Not enough history to compare against a benchmark.")
        return

    if not prices.YAHOO_ENABLED:
        _section(palette, "Benchmark Comparison",
                 "Compare your NAV against a reference benchmark.")
        st.info("Benchmark comparison needs live prices from Yahoo Finance, which "
                "is temporarily disabled while the data provider is stabilised.")
        return

    # Label the user's own line with the CURRENT portfolio's name — never a
    # hardcoded "GPCP" (that leaked another portfolio's name into every view).
    try:
        pf_label = (data.current_portfolio().get("name") or "").strip() or "Portfolio"
    except Exception:
        pf_label = "Portfolio"

    _section(palette, "Benchmark Comparison",
             "Compare your NAV against a reference benchmark. Both indexed to 100 on "
             "the first history date for a direct read.")

    _CUSTOM_BM = "Custom — enter a Yahoo ticker"
    bm_choice = st.selectbox(
        "Benchmark",
        options=[*BENCHMARKS.keys(), _CUSTOM_BM],
        index=0,
        help="Choose a preset benchmark, or Custom to enter any Yahoo ticker.",
        key="bm_choice",
    )

    if bm_choice == _CUSTOM_BM:
        custom_tk = st.text_input(
            "Yahoo ticker", key="bm_custom_ticker",
            placeholder="e.g. SPY, ^GSPC, VWCE.DE, BTC-EUR",
            help="Any Yahoo Finance ticker — index (^GSPC), ETF (SPY), FX or "
                 "crypto pair. Compared on total return, indexed to 100.")
        custom_tk = (custom_tk or "").strip()
        if not custom_tk:
            st.info("Enter a Yahoo ticker to compare against.")
            return
        bm_info = {"ticker": custom_tk, "label": custom_tk.upper()}
    else:
        bm_info = BENCHMARKS[bm_choice]

    # VA6: VL = fair comparison vs benchmark (both reflect pure perf)
    nav = _portfolio_vl_series(price_history)
    if nav.empty:
        st.info("NAV unavailable.")
        return

    start_d = nav.index[0].date()
    end_d = nav.index[-1].date()

    # Benchmark converted into the portfolio currency (see _fetch_benchmark).
    pf_ccy = data.current_portfolio_currency()
    fx_note = _benchmark_fx_label(bm_info["ticker"] or "IWDA.AS", pf_ccy)
    if fx_note:
        bm_info = {**bm_info, "label": f"{bm_info['label']} ({fx_note})"}

    if bm_info["ticker"] is None:
        # 60/40 custom mix — World 60% + Bond AGG 40%
        with st.spinner("Fetching benchmark components…"):
            world = _fetch_benchmark("IWDA.AS", start_d, end_d, pf_ccy)
            bond = _fetch_benchmark("AGGH.AS", start_d, end_d, pf_ccy)
        if world.empty or bond.empty:
            st.error("Could not fetch the 60/40 benchmark components.")
            return
        # Align both series, normalize to 100 at start, then weighted
        joined = pd.concat([world, bond], axis=1, keys=["world", "bond"]).ffill().dropna()
        joined = joined / joined.iloc[0] * 100
        bm = (0.6 * joined["world"] + 0.4 * joined["bond"]).rename(bm_info["label"])
    else:
        with st.spinner(f"Fetching {bm_info['ticker']}…"):
            bm = _fetch_benchmark(bm_info["ticker"], start_d, end_d, pf_ccy)
        if bm.empty:
            st.error(f"No data for {bm_info['ticker']}"
                     + (f" (or no {fx_note} FX history to convert it)." if fx_note else "."))
            return

    # Normalize BOTH indices to naive midnight before intersecting. The VL dates
    # come from the DB (they can carry a time or tz on the cloud); the benchmark
    # dates are naive midnight. Without this, the intersection silently drops
    # dates that differ only by time/tz, shrinking or shifting the window — and
    # every metric below would then run on a different (wrong) set of dates.
    def _to_days(s: pd.Series) -> pd.Series:
        idx = pd.DatetimeIndex(s.index)
        if idx.tz is not None:
            idx = idx.tz_localize(None)
        s = s.copy()
        s.index = idx.normalize()
        return s[~s.index.duplicated(keep="last")]

    nav = _to_days(nav)
    bm = _to_days(bm)

    # ALL stats use this single window: the intersection of the two series,
    # from the first common date to the LAST common date. Both are sliced to it
    # before any return / alpha / beta / correlation is computed.
    common = nav.index.intersection(bm.index).sort_values()
    if len(common) < 2:
        st.warning(
            f"Too few common dates between your NAV ({len(nav)} days) and the benchmark "
            f"({len(bm)} days). Try again when the history is longer."
        )
        return

    # The comparison can only run over dates BOTH series cover. When either the
    # benchmark's fetched history or your stored prices don't reach back to your
    # inception, the window silently starts late — and the benchmark's return
    # then looks wrong because it's measured from a later, higher starting point
    # (this is what made PSP5.PA read +12.76% instead of ~+16% from a 31-Dec
    # inception). Surface it: show the exact window, and flag a late start.
    try:
        _inception = data.get_inception_date()
    except Exception:
        _inception = None
    win_start = common.min().date()
    win_end = common.max().date()
    _bm_first = bm.index.min().date() if len(bm.index) else win_start
    _nav_first = nav.index.min().date()
    if _inception and win_start > _inception + dt.timedelta(days=4):
        # Which side is short? Blame the one whose data starts later.
        if _bm_first > _nav_first + dt.timedelta(days=4):
            culprit = (f"the benchmark's Yahoo history only starts "
                       f"{_bm_first.strftime('%d %b %Y')}")
        else:
            culprit = (f"your stored price history only starts "
                       f"{_nav_first.strftime('%d %b %Y')} — "
                       f"**Settings → Re-download ALL prices** backfills it")
        st.warning(
            f"Comparison runs from **{win_start.strftime('%d %b %Y')}**, later than "
            f"your **{_inception.strftime('%d %b %Y')}** inception, because {culprit}. "
            "Returns below are for that shorter window, so they won't match the "
            "full-period figures on the Dashboard."
        )

    nav_a = nav.loc[common]
    bm_a = bm.loc[common]

    # Normalize both to 100 at start
    nav_idx = nav_a / nav_a.iloc[0] * 100
    bm_idx = bm_a / bm_a.iloc[0] * 100

    # ---- Indexed performance chart ----
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=nav_idx.index, y=nav_idx.values, mode="lines",
        line=dict(color=palette["ACCENT"], width=2.5),
        name=pf_label, hovertemplate="%{x|%d %b %Y}<br><b>%{y:.2f}</b><extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=bm_idx.index, y=bm_idx.values, mode="lines",
        line=dict(color=palette["MUTED"], width=2, dash="dot"),
        name=bm_info["label"], hovertemplate="%{x|%d %b %Y}<br><b>%{y:.2f}</b><extra></extra>",
    ))
    _style_fig(fig, palette, height=380)
    fig.update_yaxes(title="Indexed (100 = start)")
    fig.update_xaxes(rangebreaks=data.trading_day_rangebreaks(
        pd.DataFrame({"date": nav_idx.index})))
    st.plotly_chart(fig, width="stretch")
    if fx_note:
        st.caption(f"The benchmark is quoted in {fx_note.split(' → ')[0]} and converted "
                   f"to {pf_ccy} at each day's FX rate (unhedged) — the same basis as "
                   f"your portfolio, so the currency move counts on both sides.")

    # ---- Stats ----
    nav_rets = nav_a.pct_change().dropna()
    bm_rets = bm_a.pct_change().dropna()
    common_rets = nav_rets.index.intersection(bm_rets.index)
    nav_rets = nav_rets.loc[common_rets]
    bm_rets = bm_rets.loc[common_rets]
    excess = nav_rets - bm_rets

    # Annualized alpha = mean(excess) * 252
    alpha = excess.mean() * TRADING_DAYS if len(excess) else float("nan")
    # Tracking error = std(excess) * sqrt(252)
    te = excess.std(ddof=1) * math.sqrt(TRADING_DAYS) if len(excess) > 1 else float("nan")
    ir = (alpha / te) if te and te > 0 else float("nan")
    # Beta vs benchmark
    if len(common_rets) >= 2 and bm_rets.var() > 0:
        beta = float(np.cov(nav_rets, bm_rets, ddof=1)[0, 1] / bm_rets.var(ddof=1))
    else:
        beta = float("nan")
    # Correlation
    corr = float(nav_rets.corr(bm_rets)) if len(common_rets) >= 2 else float("nan")

    # Total returns over the common window
    nav_tot = nav_a.iloc[-1] / nav_a.iloc[0] - 1
    bm_tot = bm_a.iloc[-1] / bm_a.iloc[0] - 1
    outperf = nav_tot - bm_tot

    def fmt_pct(v, d=2):
        if v is None or pd.isna(v) or (isinstance(v, float) and math.isinf(v)):
            return "—"
        return f"{v*100:+.{d}f} %"

    def fmt_num(v, d=2):
        if v is None or pd.isna(v) or (isinstance(v, float) and math.isinf(v)):
            return "—"
        return f"{v:.{d}f}"

    _section(palette, "Relative performance statistics",
             f"Window: {win_start.strftime('%d %b %Y')} → "
             f"{win_end.strftime('%d %b %Y')} · {len(common)} common trading days.")
    c1, c2, c3, c4 = st.columns(4)
    tone = "up" if outperf >= 0 else "down"
    c1.markdown(_kpi("Outperformance", fmt_pct(outperf),
                     delta=f"{pf_label} {fmt_pct(nav_tot)} vs BM {fmt_pct(bm_tot)}",
                     tone=tone, palette=palette), unsafe_allow_html=True)
    c2.markdown(_kpi("Alpha (annualized)", fmt_pct(alpha),
                     delta="mean(excess) × 252",
                     tone="up" if alpha > 0 else "down", palette=palette),
                unsafe_allow_html=True)
    c3.markdown(_kpi("Tracking Error", fmt_pct(te),
                     delta="σ(excess) × √252", palette=palette),
                unsafe_allow_html=True)
    c4.markdown(_kpi("Information Ratio", fmt_num(ir),
                     delta="alpha / TE",
                     tone="up" if (not pd.isna(ir) and ir > 0.5) else "",
                     palette=palette), unsafe_allow_html=True)

    c5, c6 = st.columns(2)
    c5.markdown(_kpi("Beta", fmt_num(beta),
                     delta=f"sensitivity to {bm_info['label']}",
                     palette=palette), unsafe_allow_html=True)
    c6.markdown(_kpi("Correlation", fmt_num(corr),
                     delta=f"over {len(common_rets)} daily returns",
                     palette=palette), unsafe_allow_html=True)

    # ---- Relative outperformance chart ----
    rel = (nav_idx - bm_idx)
    _section(palette, "Cumulative outperformance (index points)",
             f"{pf_label} − Benchmark. Above zero = you beat the market, below = you underperform.")
    fig_rel = go.Figure()
    fig_rel.add_trace(go.Scatter(
        x=rel.index, y=rel.values, mode="lines",
        line=dict(color=palette["ACCENT"], width=1.8),
        fill="tozeroy",
        fillcolor=("rgba(38,166,154,0.18)" if rel.iloc[-1] >= 0 else "rgba(239,83,80,0.18)"),
        hovertemplate="%{x|%d %b %Y}<br><b>%{y:+.2f}</b> pts<extra></extra>",
    ))
    fig_rel.add_hline(y=0, line=dict(color=palette["MUTED"], width=1, dash="dot"))
    _style_fig(fig_rel, palette, height=280, showlegend=False)
    fig_rel.update_yaxes(title="Cumulative gap (index pts)")
    fig_rel.update_xaxes(rangebreaks=data.trading_day_rangebreaks(
        pd.DataFrame({"date": rel.index})))
    st.plotly_chart(fig_rel, width="stretch")


# ---------------------------------------------------------------------------
# Sub-tab 6 — Monte Carlo Simulator
# ---------------------------------------------------------------------------

@st.cache_data(show_spinner=False)
def _mc_simulate(nav0: float, mu_d: float, sigma_d: float, n_steps: int,
                 n_sims: int, contrib_daily: float, n_sample: int = 40):
    """Vectorized GBM Monte Carlo — the heavy part of the simulator.

    Fixed seed → deterministic, so it's safe to cache: identical inputs return
    the identical result instead of re-running tens of millions of draws on every
    Streamlit rerun (st.tabs re-executes this whole tab each time). Returns the
    P10/P50/P90 bands, terminal NAVs, and a small sample of paths (fan chart)."""
    rng = np.random.default_rng(42)
    drift = mu_d - 0.5 * sigma_d ** 2
    shocks = rng.normal(drift, sigma_d, size=(n_steps, n_sims))
    growth = np.exp(np.cumsum(shocks, axis=0))
    paths = nav0 * growth
    if contrib_daily > 0:
        paths = paths + np.cumsum(np.ones((n_steps, 1)) * contrib_daily * growth, axis=0)
    terminal = paths[-1, :]
    p10 = np.percentile(paths, 10, axis=1)
    p50 = np.percentile(paths, 50, axis=1)
    p90 = np.percentile(paths, 90, axis=1)
    sample_idx = rng.choice(n_sims, size=min(n_sample, n_sims), replace=False)
    return p10, p50, p90, terminal, paths[:, sample_idx]


def _render_monte_carlo(static, price_history: pd.DataFrame,
                          snapshot: dict, palette: dict) -> None:
    # VA6: calibrate GBM on VL returns (pure market perf, no flow contamination)
    # but START the simulation at the REAL CURRENT NAV in the portfolio currency so projected paths
    # are in real money. Otherwise "NAV de départ" would show ~100 (VL base).
    nav = _portfolio_vl_series(price_history)
    if len(nav) < 3:
        st.info(
            "Monte Carlo needs at least ten or so sessions to calibrate historical "
            "volatility and return. Come back in 2-3 weeks."
        )
        return

    rets = _daily_returns(nav)
    mu_d = rets.mean()
    sigma_d = rets.std(ddof=1)
    mu_a = mu_d * TRADING_DAYS
    sigma_a = sigma_d * math.sqrt(TRADING_DAYS) if sigma_d > 0 else 0.0

    # Real-money starting point — current portfolio NAV in pf_ccy
    nav_eur_now = float(snapshot.get("total_value") or 0.0)
    if nav_eur_now <= 0:
        # Fallback if snapshot empty: use VL last value (rare edge case)
        nav_eur_now = float(nav.iloc[-1])

    pf_ccy = data.current_portfolio_currency()
    sym = data.CURRENCY_SYMBOL.get(pf_ccy, pf_ccy)

    _section(palette, "Monte Carlo Simulator",
             f"Simulation of N GBM paths calibrated on your history: μ = "
             f"{mu_a*100:.2f} %/yr, σ = {sigma_a*100:.2f} %/yr. "
             f"Start: current NAV = {nav_eur_now:,.0f} {sym}. "
             f"P10 / P50 / P90 percentiles and probability of reaching a target.")

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        horizon_y = st.selectbox("Horizon", options=[1, 3, 5, 10, 20], index=2,
                                  format_func=lambda x: f"{x} year" + ("s" if x > 1 else ""),
                                  key="mc_horizon")
    with c2:
        n_sims = st.selectbox("Simulations", options=[1000, 5000, 10000, 25000], index=2,
                              key="mc_n")
    with c3:
        contrib_monthly = st.number_input(f"Monthly contribution ({sym})", min_value=0, value=0, step=100,
                                          key="mc_contrib", help="Optional — simulates DCA.")
    with c4:
        target = st.number_input(f"NAV target ({sym})", min_value=0,
                                 value=int(nav_eur_now * 2), step=1000,
                                 key="mc_target",
                                 help="Probability of reaching this amount at the horizon.")

    n_steps = horizon_y * TRADING_DAYS

    # Vectorized GBM simulation — starts at current NAV (portfolio currency) (not VL ~100)
    nav0 = nav_eur_now
    contrib_daily = contrib_monthly * 12 / TRADING_DAYS  # smoothed daily

    # Heavy GBM sim is cached (fixed seed → deterministic) so it doesn't re-run
    # on every Streamlit rerun. Contributions smoothed daily (DCA approximation).
    p10, p50, p90, terminal, samples = _mc_simulate(
        nav0, mu_d, sigma_d, n_steps, n_sims, contrib_daily)

    # Build x-axis as future dates
    last_date = nav.index[-1]
    future_dates = pd.bdate_range(last_date + pd.Timedelta(days=1), periods=n_steps)

    # Money put in along the way: today's net invested + the planned monthly
    # contributions, accrued with the same daily smoothing as the simulation —
    # so the gap between a path and this line is the projected profit.
    invested_now = float(snapshot.get("net_invested") or 0.0)
    if invested_now <= 0:
        invested_now = nav0
    invested_path = invested_now + contrib_daily * np.arange(1, n_steps + 1)
    invested_end = float(invested_path[-1])

    fig = go.Figure()
    # Sample a few individual paths (faint) to give texture
    for i in range(samples.shape[1]):
        fig.add_trace(go.Scatter(
            x=future_dates, y=samples[:, i],
            mode="lines", line=dict(color=palette["MUTED"], width=0.5),
            opacity=0.15, hoverinfo="skip", showlegend=False,
        ))
    # P10 / P90 fan
    fig.add_trace(go.Scatter(
        x=future_dates, y=p90, mode="lines", line=dict(width=0),
        name="P90", hovertemplate="%{x|%d %b %Y}<br>P90: %{y:,.0f} " + sym + "<extra></extra>",
        showlegend=False,
    ))
    fig.add_trace(go.Scatter(
        x=future_dates, y=p10, mode="lines", line=dict(width=0),
        fill="tonexty", fillcolor="rgba(61, 111, 168, 0.16)",
        name="P10–P90 range",
        hovertemplate="%{x|%d %b %Y}<br>P10: %{y:,.0f} " + sym + "<extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=future_dates, y=p50, mode="lines",
        line=dict(color=palette["ACCENT"], width=2.5),
        name="Median (P50)",
        hovertemplate="%{x|%d %b %Y}<br>P50: %{y:,.0f} " + sym + "<extra></extra>",
    ))
    fig.add_trace(go.Scatter(
        x=future_dates, y=invested_path, mode="lines",
        line=dict(color=palette["TEXT"], width=1.6, dash="dash"),
        name="Invested capital",
        hovertemplate="%{x|%d %b %Y}<br>Invested: %{y:,.0f} " + sym + "<extra></extra>",
    ))
    # Starting point
    fig.add_hline(y=nav0, line=dict(color=palette["MUTED"], width=1, dash="dot"),
                  annotation_text=f"NAV today {nav0:,.0f} {sym}",
                  annotation_position="bottom left",
                  annotation_font_color=palette["MUTED"])
    if target > 0:
        fig.add_hline(y=target, line=dict(color=palette["GREEN"], width=1.2, dash="dash"),
                      annotation_text=f"Target {target:,.0f} {sym}",
                      annotation_position="top left",
                      annotation_font_color=palette["GREEN"])
    _style_fig(fig, palette, height=480)
    fig.update_yaxes(title=f"Simulated NAV ({sym})", tickformat=",.0f", ticksuffix=f" {sym}")
    st.plotly_chart(fig, width="stretch")

    # KPI cards
    prob_target = float((terminal >= target).mean() * 100) if target > 0 else float("nan")
    prob_loss = float((terminal < nav0).mean() * 100)
    c1, c2, c3, c4 = st.columns(4)
    c1.markdown(_kpi(f"Median (P50) at {horizon_y}y",
                     f"{np.median(terminal):,.0f} {sym}",
                     delta=f"× {np.median(terminal)/nav0:.2f}",
                     palette=palette), unsafe_allow_html=True)
    c2.markdown(_kpi("P10 (pessimistic)",
                     f"{np.percentile(terminal, 10):,.0f} {sym}",
                     delta=f"× {np.percentile(terminal,10)/nav0:.2f}",
                     tone="down", palette=palette), unsafe_allow_html=True)
    c3.markdown(_kpi("P90 (optimistic)",
                     f"{np.percentile(terminal, 90):,.0f} {sym}",
                     delta=f"× {np.percentile(terminal,90)/nav0:.2f}",
                     tone="up", palette=palette), unsafe_allow_html=True)
    c4.markdown(_kpi("P(target reached)",
                     f"{prob_target:.1f} %" if not pd.isna(prob_target) else "—",
                     delta=f"P(loss vs today) {prob_loss:.1f} %",
                     tone="up" if (not pd.isna(prob_target) and prob_target > 50) else "",
                     palette=palette), unsafe_allow_html=True)

    # NAV / total cost / profit at the horizon — what the money turns into.
    p10_end = float(np.percentile(terminal, 10))
    p50_end = float(np.median(terminal))
    p90_end = float(np.percentile(terminal, 90))
    contrib_total = invested_end - invested_now
    _section(palette, f"At the horizon — {horizon_y} year" + ("s" if horizon_y > 1 else ""),
             "Median scenario: projected NAV, total amount invested (today's net "
             "invested + planned contributions) and the resulting profit.")
    profit_med = p50_end - invested_end
    k1, k2, k3 = st.columns(3)
    k1.markdown(_kpi("Projected NAV (median)", f"{p50_end:,.0f} {sym}",
                     delta=f"P10 {p10_end:,.0f} {sym} · P90 {p90_end:,.0f} {sym}",
                     palette=palette), unsafe_allow_html=True)
    k2.markdown(_kpi("Total cost (invested)", f"{invested_end:,.0f} {sym}",
                     delta=f"today {invested_now:,.0f} {sym} + contributions {contrib_total:,.0f} {sym}",
                     palette=palette), unsafe_allow_html=True)
    k3.markdown(_kpi("Profit (median)", f"{profit_med:+,.0f} {sym}",
                     delta=(f"{profit_med / invested_end * 100:+.1f} % on cost"
                            if invested_end > 0 else None),
                     tone="up" if profit_med >= 0 else "down",
                     palette=palette), unsafe_allow_html=True)

    import theme as _va1theme
    scen = pd.DataFrame([
        {"Scenario": name, "Projected NAV": v, "Total cost": invested_end,
         "Profit": v - invested_end,
         "Return on cost": ((v / invested_end - 1.0) if invested_end > 0 else float("nan"))}
        for name, v in (("Pessimistic (P10)", p10_end), ("Median (P50)", p50_end),
                        ("Optimistic (P90)", p90_end))
    ])
    st.markdown(
        _va1theme.df_table(
            scen,
            fmt={"Projected NAV": "{:,.0f} " + sym, "Total cost": "{:,.0f} " + sym,
                 "Profit": "{:+,.0f} " + sym, "Return on cost": lambda v: f"{v * 100:+.1f} %"},
            signed_cols=["Profit", "Return on cost"]),
        unsafe_allow_html=True,
    )

    # Terminal distribution histogram
    _section(palette, "Terminal distribution", f"NAV after {horizon_y} year(s)")
    fig_hist = go.Figure()
    fig_hist.add_trace(go.Histogram(
        x=terminal, nbinsx=60,
        marker=dict(color=palette["ACCENT"], line=dict(color=palette["BG"], width=1)),
        hovertemplate="%{x:,.0f} " + sym + "<br>count %{y}<extra></extra>",
    ))
    fig_hist.add_vline(x=nav0, line=dict(color=palette["MUTED"], width=1, dash="dot"),
                      annotation_text="NAV today", annotation_font_color=palette["MUTED"])
    if target > 0:
        fig_hist.add_vline(x=target, line=dict(color=palette["GREEN"], width=1.2, dash="dash"),
                          annotation_text="Target", annotation_font_color=palette["GREEN"])
    _style_fig(fig_hist, palette, height=300, showlegend=False)
    fig_hist.update_xaxes(title=f"Terminal NAV ({sym})", tickformat=",.0f", ticksuffix=f" {sym}")
    st.plotly_chart(fig_hist, width="stretch")

    st.caption(
        "ℹ️ The model assumes i.i.d. log-normal returns — reliable around the center but "
        "underestimates extreme crashes (thin tails). It's an order of magnitude, not a prediction."
    )

    # ---- Pedagogical explainer (collapsible) ----
    med = float(np.median(terminal))
    with st.expander("How does it work? (data used + method explained)"):
        st.markdown(
            f"""
**In one sentence:** we replay the next {horizon_y} year(s) of your portfolio
**{n_sims:,}** times, drawing a random daily return each day *calibrated on your
real history*, then we look at the distribution of outcomes.

---

**1. The data used (measured on your history)**

| Data | Value | Where it comes from |
|---|---|---|
| Mean daily return (μ) | {mu_d*100:.4f} % /day | average of your daily returns |
| Daily volatility (σ) | {sigma_d*100:.4f} % /day | standard deviation of your daily returns |
| → annualized | μ ≈ {mu_a*100:.2f} % /yr · σ ≈ {sigma_a*100:.2f} % /yr | × 252 (and √252 for σ) |
| Starting NAV | {nav0:,.0f} {sym} | your current value |
| Simulated monthly contribution | {contrib_monthly:,} {sym} | your setting (DCA) |
| Horizon | {horizon_y} year(s) = {n_steps} trading days | your setting |

**2. The method: "Geometric Brownian Motion" (GBM)**

It's finance's standard model for simulating a price. Each day:

```
daily_return  =  (μ − ½σ²)  +  σ × (random Gaussian draw)
                  └─ drift ─┘   └──── market randomness ────┘
```

- The **drift** nudges gently upward (if μ>0).
- The **random draw** (a "normal distribution") adds the daily noise: some days
  go up, others down, with a magnitude set by σ.
- We chain {n_steps} days → **one path**. We repeat {n_sims:,} times →
  **{n_sims:,} paths**, all different.

**3. Reading the result**

Over the {n_sims:,} path endings, we rank the final NAVs and take:
- **P10** = the 10th percentile → only 10% of scenarios do worse (pessimistic case).
- **P50** (median) = half do better, half worse → **{med:,.0f} {sym}**.
- **P90** = optimistic case (10% do better).
- **P(target reached)** = share of paths ending ≥ your target.

**4. Limitations to keep in mind**
- The model assumes future μ and σ resemble the past — wrong during a regime change.
- It **underestimates extreme crashes** (real markets have "fat tails").
- With little history, μ and σ are poorly estimated → take results with a pinch of salt.

**It's a range of possibilities, not a prediction.** The point: to visualize
*risk* (P10↔P90 spread), not to guess an exact figure.
            """
        )


# ---------------------------------------------------------------------------
# Sub-tab 8 — Sector / Geographic Exposure
# ---------------------------------------------------------------------------

def _load_compositions() -> dict:
    """Read etf_compositions.json — the per-ETF geo + sector breakdowns — and
    layer any user-entered manual geography on top.

    On the cloud backend the JSON file is ephemeral, so manual geo is persisted
    per-user in Postgres (`data.get_all_manual_geo`) and overlaid here so it
    survives reboots and wins over the automatic geography (sector stays auto)."""
    comps: dict = {}
    if COMPOSITIONS_PATH.exists():
        with open(COMPOSITIONS_PATH, "r", encoding="utf-8") as f:
            comps = json.load(f)
    getter = getattr(data, "get_all_manual_geo", None)
    if getter is not None:
        try:
            for asset, g in (getter() or {}).items():
                if g:
                    entry = dict(comps.get(asset) or {})
                    entry["geo"] = g
                    entry["geo_manual"] = True
                    comps[asset] = entry
        except Exception:
            pass
    return comps


@st.cache_data(ttl=86400, show_spinner=False)
def _live_geo_sector(ticker: str, isin: str = ""):
    """Geography + sector for an asset, cached a day.

    Source priority:
      1. FUND → the official issuer factsheet located by ISIN (JustETF profile
         → fundinfo Monthly-Report PDF, parsed by compositions_scraper). This is
         the accurate holdings-weighted breakdown.
      2. STOCK → its single sector + country from Yahoo `.info` (only for an
         EQUITY; a fund's `.info` country is its domicile, not its holdings'
         geography, so Yahoo is never used for funds).
    Falls back to {"Unknown": 100.0} when neither yields data. Returns
    (geo_dict, sector_dict)."""
    isin = (isin or "").strip()
    ticker = (ticker or "").strip()
    import compositions_scraper as _cs
    geo: dict[str, float] = {}
    sec: dict[str, float] = {}

    # 1) FUND → official factsheet located by ISIN (JustETF → fundinfo PDF),
    #    then the JustETF profile-page HTML tables when the PDF renders its
    #    breakdowns as chart images (iShares / Vanguard / SPDR / Xtrackers).
    if isin:
        try:
            url = _cs.find_monthly_report_url(isin)
            if url:
                g, s = _cs.parse_factsheet_pdf(_cs._http_get(url, timeout=20))
                if _cs._validate(g, "geo")[0]:
                    geo = _cs._normalize_100(g)
                if _cs._validate(s, "sector")[0]:
                    sec = _cs._normalize_100(s)
        except Exception:
            pass
        if not geo or not sec:
            try:
                jg, js = _cs.find_justetf_exposure(isin)
                if not geo and _cs._validate(jg, "geo")[0]:
                    geo = _cs._normalize_100(jg)
                if not sec and _cs._validate(js, "sector")[0]:
                    sec = _cs._normalize_100(js)
            except Exception:
                pass

    # 1b) FUND SECTOR fallback → Yahoo `funds_data.sector_weightings` (the fund's
    #     "Summary" sector split) when the ISIN factsheet + JustETF gave NO sector.
    #     Geo stays factsheet-only for funds (Yahoo has no holdings geography).
    #     Naturally a no-op for a plain stock (funds_data is empty) → step 2 below.
    if not sec and (ticker or isin) and prices.YAHOO_ENABLED:
        try:
            fb = _cs._yfinance_sector_fallback(isin, ticker=ticker)
            if fb and _cs._validate(fb, "sector")[0]:
                sec = _cs._normalize_100(fb)
        except Exception:
            pass

    # 2) STOCK → best available single sector + country from Yahoo .info. Only
    #    for an EQUITY (never a fund: a fund's .info country is its domicile,
    #    not its holdings' geography). Used when the ISIN factsheet gave nothing
    #    (missing geo AND sector) — i.e. an individual stock.
    if not geo and not sec and ticker and prices.YAHOO_ENABLED:
        try:
            info = _cs.lookup_yfinance_info(ticker)
            if info.get("quote_type") == "EQUITY":
                if info.get("sector"):
                    sec = {_canon_cat(info["sector"], "sector"): 100.0}
                if info.get("country"):
                    geo = {_canon_cat(info["country"], "geo"): 100.0}
        except Exception:
            pass

    if not geo:
        geo = {"Unknown": 100.0}
    if not sec:
        sec = {"Unknown": 100.0}
    return geo, sec


# Canonical bucket names — different data sources label the same country/sector
# differently (Yahoo stock .info "Technology" / "United States" vs curated ETF
# factsheets "Tech" / "USA" vs Yahoo fund keys). Collapse them so the aggregate
# look-through never shows one thing twice (e.g. "USA" AND "United States").
_SECTOR_CANON = {
    "tech": "Tech", "technology": "Tech", "information technology": "Tech", "it": "Tech",
    "financials": "Financials", "financial services": "Financials",
    "financial": "Financials", "finance": "Financials",
    "healthcare": "Healthcare", "health care": "Healthcare", "health": "Healthcare",
    "consumer disc.": "Consumer Disc.", "consumer disc": "Consumer Disc.",
    "consumer discretionary": "Consumer Disc.", "consumer cyclical": "Consumer Disc.",
    "consumer staples": "Consumer Staples", "consumer defensive": "Consumer Staples",
    "communication": "Communication", "communication services": "Communication",
    "communications": "Communication",
    "industrials": "Industrials", "industrial": "Industrials",
    "materials": "Materials", "basic materials": "Materials",
    "energy": "Energy", "utilities": "Utilities",
    "real estate": "Real Estate", "realestate": "Real Estate",
}
_GEO_CANON = {
    "usa": "USA", "us": "USA", "u.s.": "USA", "u.s.a.": "USA", "america": "USA",
    "united states": "USA", "united states of america": "USA",
    "uk": "United Kingdom", "u.k.": "United Kingdom", "great britain": "United Kingdom",
    "britain": "United Kingdom", "united kingdom": "United Kingdom",
    "south korea": "South Korea", "korea": "South Korea",
    "republic of korea": "South Korea", "korea, south": "South Korea",
    "korea (south)": "South Korea", "taiwan": "Taiwan", "chinese taipei": "Taiwan",
    "hong kong": "Hong Kong", "hong kong sar": "Hong Kong",
    "china": "China", "people's republic of china": "China", "mainland china": "China",
    "uae": "UAE", "united arab emirates": "UAE",
    "russia": "Russia", "russian federation": "Russia",
    "czech republic": "Czech Republic", "czechia": "Czech Republic",
    "netherlands": "Netherlands", "the netherlands": "Netherlands",
}


def _canon_cat(name: str, kind: str) -> str:
    """Canonical bucket name for a geo/sector category so the same country or
    sector from different sources always merges into ONE bucket. Idempotent;
    unknown values are returned trimmed (never dropped)."""
    raw = (name or "").strip()
    if not raw:
        return "Unknown"
    table = _GEO_CANON if kind == "geo" else _SECTOR_CANON
    return table.get(raw.lower()) or raw


def _render_sector_geo(static, price_history: pd.DataFrame, snapshot: dict, palette: dict) -> None:
    compositions = _load_compositions()

    _section(palette, "Sector / Geographic Exposure",
             "Look-through: breakdown of your positions through the public "
             "compositions of each asset. Funds are sourced from the official "
             "issuer factsheet located by ISIN (JustETF → issuer PDF); individual "
             "stocks use their single sector + country. Click ↗ factsheet to "
             "cross-check.")

    # Build the aggregated exposures
    total_value = sum(p["value"] for p in snapshot["positions"].values())
    if total_value <= 0:
        st.info("NAV is zero — no exposure to display.")
        return

    def _eff_comp(asset: str) -> dict:
        """Effective geo/sector for an asset: the curated ETF JSON breakdown
        when available, otherwise a live Yahoo lookup — so stocks (and ETFs not
        in the JSON) get a sector/country too."""
        entry = compositions.get(asset, {}) or {}
        geo = entry.get("geo") or {}
        sec = entry.get("sector") or {}
        _isin = entry.get("isin") or data.ISIN_BY_ASSET.get(asset) or ""
        if geo and sec:
            out = dict(entry)
        else:
            tk = data.TICKER_BY_ASSET.get(asset) or entry.get("ticker") or ""
            lg, ls = _live_geo_sector(tk, _isin)
            out = {**entry, "geo": (geo or lg), "sector": (sec or ls)}
        # A newly-added ETF isn't in the curated JSON — surface its ISIN and a
        # JustETF factsheet link (built from the ISIN) so it shows a clickable
        # "↗ factsheet" exactly like the curated ETFs, to verify the numbers.
        if _isin:
            out.setdefault("isin", _isin)
            if not out.get("factsheet_url"):
                out["factsheet_url"] = (
                    f"https://www.justetf.com/fr/etf-profile.html?isin={_isin}")
        return out

    def aggregate(key: str) -> dict:
        """Weight per-asset breakdowns by current portfolio value."""
        agg: dict[str, float] = {}
        for asset, p in snapshot["positions"].items():
            value = p["value"]   # = current_price × shares — drifts daily with the market
            weights = _eff_comp(asset).get(key, {})
            for cat, pct in weights.items():
                c = _canon_cat(cat, key)
                agg[c] = agg.get(c, 0.0) + value * pct / 100.0
        return agg

    geo = aggregate("geo")
    sec = aggregate("sector")

    # Still nothing (e.g. Yahoo unreachable for every holding). Bail cleanly.
    if not geo and not sec:
        st.info("No composition data for the held assets "
                "(sector/country unavailable on Yahoo for these tickers).")
        return

    def to_df(agg: dict, total: float, col_name: str) -> pd.DataFrame:
        if not agg:
            return pd.DataFrame(columns=[col_name, "€", "%"])
        df = pd.DataFrame(
            [{col_name: k, "€": v, "%": v / total * 100} for k, v in agg.items()]
        )
        return df.sort_values("€", ascending=False).reset_index(drop=True)

    geo_df = to_df(geo, total_value, "Country / Region")
    sec_df = to_df(sec, total_value, "Sector")

    # Plot side-by-side
    col_g, col_s = st.columns(2)
    with col_g:
        st.markdown(
            f"<div style='color:{palette['ACCENT']};font-size:13px;font-weight:600;"
            f"letter-spacing:1.5px;text-transform:uppercase;margin-bottom:8px'>"
            f"Geographic exposure</div>", unsafe_allow_html=True,
        )
        fig_g = go.Figure(go.Bar(
            x=geo_df["%"], y=geo_df["Country / Region"], orientation="h",
            marker=dict(color=palette["ACCENT"], line=dict(color=palette["BG"], width=1)),
            customdata=geo_df["€"].values,
            hovertemplate="<b>%{y}</b><br>%{x:.2f} %<br>%{customdata:,.2f} €<extra></extra>",
            text=[f"{v:.1f}%" for v in geo_df["%"]],
            textposition="outside",
            textfont=dict(color=palette["TEXT"], size=11),
            cliponaxis=False,
        ))
        _style_fig(fig_g, palette, height=460, showlegend=False)
        _max_g = float(geo_df["%"].max()) if not geo_df.empty else 100
        fig_g.update_xaxes(ticksuffix=" %", title=None,
                            range=[0, _max_g * 1.20])
        fig_g.update_yaxes(title=None, autorange="reversed")
        st.plotly_chart(fig_g, width="stretch")

    with col_s:
        st.markdown(
            f"<div style='color:{palette['ACCENT']};font-size:13px;font-weight:600;"
            f"letter-spacing:1.5px;text-transform:uppercase;margin-bottom:8px'>"
            f"Sector exposure</div>", unsafe_allow_html=True,
        )
        fig_s = go.Figure(go.Bar(
            x=sec_df["%"], y=sec_df["Sector"], orientation="h",
            marker=dict(color=palette["GREEN"], line=dict(color=palette["BG"], width=1)),
            customdata=sec_df["€"].values,
            hovertemplate="<b>%{y}</b><br>%{x:.2f} %<br>%{customdata:,.2f} €<extra></extra>",
            text=[f"{v:.1f}%" for v in sec_df["%"]],
            textposition="outside",
            textfont=dict(color=palette["TEXT"], size=11),
            cliponaxis=False,
        ))
        _style_fig(fig_s, palette, height=460, showlegend=False)
        _max_s = float(sec_df["%"].max()) if not sec_df.empty else 100
        fig_s.update_xaxes(ticksuffix=" %", title=None,
                            range=[0, _max_s * 1.20])
        fig_s.update_yaxes(title=None, autorange="reversed")
        st.plotly_chart(fig_s, width="stretch")

    # Concentration warnings
    _section(palette, "Concentration & insights")
    insights = []
    if not geo_df.empty and geo_df.iloc[0]["%"] > 50:
        insights.append(
            f"High geographic concentration: **{geo_df.iloc[0]['Country / Region']}** = "
            f"**{geo_df.iloc[0]['%']:.1f} %** of the portfolio."
        )
    if not sec_df.empty and sec_df.iloc[0]["%"] > 30:
        insights.append(
            f"Sector concentration: **{sec_df.iloc[0]['Sector']}** = "
            f"**{sec_df.iloc[0]['%']:.1f} %**."
        )
    # Currency proxy: USA + UK + most of EM is USD-denominated for the underlyings
    usd_share = geo.get("USA", 0) / total_value * 100
    if usd_share > 30:
        insights.append(
            f"USD exposure (US underlyings): **{usd_share:.1f} %**. "
            f"You carry this FX risk even if your assets are EUR-denominated."
        )

    if not insights:
        insights.append("✓ No excessive concentration detected.")
    for ins in insights:
        st.markdown(ins)

    # Aggregated tables (always visible)
    _section(palette, "Aggregated tables (portfolio look-through)")
    c1, c2 = st.columns(2)
    with c1:
        st.markdown(f"<div style='color:{palette['MUTED']};font-size:11px;"
                    f"letter-spacing:1px;text-transform:uppercase'>Geographic</div>",
                    unsafe_allow_html=True)
        tbl_g = geo_df.copy()
        tbl_g["€"] = tbl_g["€"].map(lambda v: f"{v:,.2f} €")
        tbl_g["%"] = tbl_g["%"].map(lambda v: f"{v:.2f} %")
        import theme as _va1theme
        st.markdown(_va1theme.df_table(tbl_g, right_cols=["€", "%"]),
                    unsafe_allow_html=True)
    with c2:
        st.markdown(f"<div style='color:{palette['MUTED']};font-size:11px;"
                    f"letter-spacing:1px;text-transform:uppercase'>Sector</div>",
                    unsafe_allow_html=True)
        tbl_s = sec_df.copy()
        tbl_s["€"] = tbl_s["€"].map(lambda v: f"{v:,.2f} €")
        tbl_s["%"] = tbl_s["%"].map(lambda v: f"{v:.2f} %")
        import theme as _va1theme
        st.markdown(_va1theme.df_table(tbl_s, right_cols=["€", "%"]),
                    unsafe_allow_html=True)

    # Per-ETF tables — one block per ETF showing its own geo + sector breakdown
    _section(palette, "Detail per asset",
             "Public composition of each asset (issuer factsheet). "
             "The dot on the right shows how fresh the data is. "
             "The portfolio weight is automatically applied to the aggregate above.")

    # Extract once to avoid f-string escape headaches
    p_panel = palette["PANEL"]; p_grid = palette["GRID"]
    p_text = palette["TEXT"]; p_muted = palette["MUTED"]; p_accent = palette["ACCENT"]

    for asset in (_held_assets() or list(data.ASSETS)):
        comp = _eff_comp(asset)
        if not (comp.get("geo") or comp.get("sector")):
            continue
        p = snapshot["positions"].get(asset, {})
        weight_pct = p.get("allocation", 0) * 100

        isin = comp.get("isin", "—")
        issuer = comp.get("issuer", "—")
        url = comp.get("factsheet_url", "")
        link = (f'<a href="{url}" target="_blank" '
                f'style="color:{p_accent};text-decoration:none">↗ factsheet</a>'
                if url else "")
        # Plain data-provenance line (no color logic) — when + from where
        auto_ts = comp.get("last_auto_refresh", "")
        auto_src = comp.get("last_auto_refresh_source", "")
        prov = ""
        if auto_ts:
            prov = (f"<span style='color:{p_muted};font-size:10px;margin-left:8px;"
                    f"font-style:italic'>Updated {auto_ts} · {auto_src}</span>")

        st.markdown(
            f"<div style='background:{p_panel};border:1px solid {p_grid};"
            f"border-radius:10px;padding:14px 18px;margin-top:14px;margin-bottom:6px'>"
            f"<div style='display:flex;justify-content:space-between;align-items:baseline'>"
            f"<div><b style='color:{p_text};font-size:14px'>{asset}</b>"
            f" <span style='color:{p_muted};font-size:11px;font-family:monospace'>"
            f"{isin} · {issuer}</span>{prov}</div>"
            f"<div style='font-size:11px'>"
            f"<span style='color:{p_muted}'>weight: "
            f"<b style='color:{p_text}'>{weight_pct:.2f} %</b></span>"
            f" &nbsp;|&nbsp; {link}"
            f"</div></div></div>",
            unsafe_allow_html=True,
        )

        geo_e = comp.get("geo", {})
        sec_e = comp.get("sector", {})

        def _comp_df(d: dict, col: str) -> pd.DataFrame:
            # Single-stock entries (AAPL, CAT, …) may have an empty geo or
            # sector dict — guard so sort_values doesn't KeyError on no columns.
            if not d:
                return pd.DataFrame(columns=[col, "%"])
            return (pd.DataFrame([{col: k, "%": v} for k, v in d.items()])
                    .sort_values("%", ascending=False).reset_index(drop=True))

        geo_e_df = _comp_df(geo_e, "Country / Region")
        sec_e_df = _comp_df(sec_e, "Sector")

        # Add "Contribution portefeuille" column = weight_etf × pct_in_etf / 100
        geo_e_df["Contribution portfolio"] = geo_e_df["%"] * weight_pct / 100
        sec_e_df["Contribution portfolio"] = sec_e_df["%"] * weight_pct / 100

        geo_e_df["%"] = geo_e_df["%"].map(lambda v: f"{v:.2f} %")
        geo_e_df["Contribution portfolio"] = geo_e_df["Contribution portfolio"].map(lambda v: f"{v:.3f} pp")
        sec_e_df["%"] = sec_e_df["%"].map(lambda v: f"{v:.2f} %")
        sec_e_df["Contribution portfolio"] = sec_e_df["Contribution portfolio"].map(lambda v: f"{v:.3f} pp")

        import theme as _va1theme
        cge, cse = st.columns(2)
        with cge:
            st.markdown(_va1theme.df_table(
                geo_e_df, right_cols=["%", "Contribution portfolio"]),
                unsafe_allow_html=True)
        with cse:
            st.markdown(_va1theme.df_table(
                sec_e_df, right_cols=["%", "Contribution portfolio"]),
                unsafe_allow_html=True)

    # Footer note
    sum_check = sum(p.get("allocation", 0) for p in snapshot["positions"].values()) * 100
    st.caption(
        f"ℹ️ Aggregate calculation: for each ETF, its geo/sector % are multiplied by "
        f"its **current € value** in the portfolio (= today's price×shares), then "
        f"summed. When an asset outperforms, its influence on the aggregate exposures "
        f"rises automatically. Σ weights = {sum_check:.2f} %."
    )


def _lookthrough_exposure(positions: dict) -> tuple[dict, dict, float]:
    """Value-weighted geographic + sector look-through of the held assets.

    Returns (geo_agg, sec_agg, invested_total): bucket → value in portfolio
    currency, and the invested (non-cash) total to turn them into weights.
    Shared by the PDF and Excel exports so both report the same breakdown:
    curated compositions JSON first, live factsheet / Yahoo fallback otherwise.
    """
    try:
        _comp = _load_compositions()
    except Exception:
        _comp = {}

    def _eff(asset):
        e = _comp.get(asset, {}) or {}
        geo, sec = e.get("geo") or {}, e.get("sector") or {}
        if geo and sec:
            return geo, sec
        isin = e.get("isin") or data.ISIN_BY_ASSET.get(asset) or ""
        tk = data.TICKER_BY_ASSET.get(asset) or e.get("ticker") or ""
        try:
            lg, ls = _live_geo_sector(tk, isin)
        except Exception:
            lg, ls = {}, {}
        return (geo or lg), (sec or ls)

    geo_agg, sec_agg = {}, {}
    inv_total = sum(p.get("value", 0) for a, p in positions.items() if a != "Cash") or 1.0
    for a, p in positions.items():
        if a == "Cash":
            continue
        g, s = _eff(a)
        for k, v in (g or {}).items():
            ck = _canon_cat(k, "geo")
            geo_agg[ck] = geo_agg.get(ck, 0.0) + p.get("value", 0) * v / 100.0
        for k, v in (s or {}).items():
            ck = _canon_cat(k, "sector")
            sec_agg[ck] = sec_agg.get(ck, 0.0) + p.get("value", 0) * v / 100.0
    return geo_agg, sec_agg, inv_total


# ---------------------------------------------------------------------------
# Sub-tab 8 — PDF / Excel export
# ---------------------------------------------------------------------------

def _pf_name() -> str:
    try:
        return (data.current_portfolio().get("name") or "").strip() or "Portfolio"
    except Exception:
        return "Portfolio"


def _export_settings() -> dict:
    """The user's current Analytics inputs, so the Excel matches the screens:
    risk-free rate, benchmark, attribution window, Monte Carlo parameters."""
    ss = st.session_state
    return {
        "rf": float(ss.get("pro_rf", DEFAULT_RF * 100)) / 100.0,
        "bm_choice": ss.get("bm_choice"),
        "bm_custom": ss.get("bm_custom_ticker"),
        "att_from": ss.get("att_from"),
        "att_to": ss.get("att_to"),
        "mc_horizon": ss.get("mc_horizon", 5),
        "mc_n": ss.get("mc_n", 10000),
        "mc_contrib": ss.get("mc_contrib", 0),
        "mc_target": ss.get("mc_target"),
    }


def _render_exports(static, price_history: pd.DataFrame, snapshot: dict, palette: dict) -> None:
    """PDF report + Excel workbook, both built in memory and handed to the
    browser as a download — never written to the server's (shared) disk.

    Two steps per format: "Generate" builds the file into session_state, then
    a download button (on_click="ignore", so no rerun) serves it. Streamlit's
    deferred download callable is not an option: it runs outside the script
    context, where the per-user data layer can't resolve the session's user.
    """
    _section(palette, "PDF / Excel Export",
             "Download a styled PDF report or a full Excel workbook of the portfolio. "
             "Files are generated on demand and go straight to your browser.")

    c_pdf, c_xls = st.columns(2, gap="large")

    with c_pdf:
        st.markdown("**PDF report**")
        st.caption("Multi-page report: key figures, multi-period performance vs "
                   "MSCI World, unit-value chart, risk, exposure, positions.")
        period = st.selectbox("Period", options=["This month", "Last month", "YTD", "All-time"],
                              key="pdf_period")
        if st.button("Generate PDF report", type="primary", key="gen_pdf"):
            try:
                with st.spinner("Generating PDF…"):
                    st.session_state["_export_pdf"] = _generate_pdf_report(
                        static, price_history, snapshot, period)
            except Exception as exc:
                st.session_state.pop("_export_pdf", None)
                st.error(f"PDF generation error: {exc}")
        got = st.session_state.get("_export_pdf")
        if got:
            pdf_bytes, pdf_name = got
            st.download_button(f"Download {pdf_name} ({len(pdf_bytes) / 1024:.0f} KB)",
                               data=pdf_bytes, file_name=pdf_name,
                               mime="application/pdf", on_click="ignore",
                               key="dl_pdf")

    with c_xls:
        st.markdown("**Excel workbook**")
        st.caption("Everything in the app: summary, holdings, transactions, daily "
                   "performance and every Analytics sub-tab (risk, calendar, "
                   "attribution, correlation, benchmark, Monte Carlo, exposure) — with "
                   "charts, using your current Analytics settings. Sort- and "
                   "filter-safe formulas.")
        if st.button("Generate Excel report", type="primary", key="gen_xlsx"):
            try:
                import excel_report
                with st.spinner("Generating Excel workbook…"):
                    xls = excel_report.build_excel_report(
                        static, price_history, snapshot, _export_settings())
                st.session_state["_export_xlsx"] = (
                    xls, f"{excel_report.safe_filename(_pf_name())}_"
                         f"{dt.date.today():%Y-%m-%d}.xlsx")
            except Exception as exc:
                st.session_state.pop("_export_xlsx", None)
                st.error(f"Excel generation error: {exc}")
        got = st.session_state.get("_export_xlsx")
        if got:
            xls_bytes, xls_name = got
            st.download_button(
                f"Download {xls_name} ({len(xls_bytes) / 1024:.0f} KB)",
                data=xls_bytes, file_name=xls_name,
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                on_click="ignore", key="dl_xlsx")


def _generate_pdf_report(static, price_history: pd.DataFrame, snapshot: dict, period: str):
    """Generate a professional, multi-section PDF report → (pdf bytes, filename).

    Sections: cover + key data · multi-period performance (MTD / YTD / 1Y /
    since inception / annualized) vs an MSCI World benchmark · unit-value chart
    (base 100, portfolio vs benchmark) · risk indicators (vol, Sharpe, Sortino,
    max drawdown, VaR, tracking error, beta, information ratio) · sector & geo
    look-through · top positions · per-asset detail · realized P&L · disclaimer.
    Charts are drawn natively with reportlab.graphics (no image backend needed).
    """
    import math
    import numpy as np
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak,
        HRFlowable, KeepTogether
    )
    from reportlab.graphics.shapes import Drawing, String, Rect
    from reportlab.graphics.charts.lineplots import LinePlot

    today = dt.date.today()
    pf_ccy = data.current_portfolio_currency()
    sym = data.CURRENCY_SYMBOL.get(pf_ccy, pf_ccy)
    inception = snapshot.get("inception_date")
    positions = snapshot.get("positions", {})

    # ---- palette (premium fintech: monochrome ink + institutional blue accent,
    #      zinc neutrals — ui-ux-pro-max "Accessible & Ethical" / fintech) ----
    ACC = colors.HexColor("#0F2547")    # trust navy (accent / portfolio line)
    DARK = colors.HexColor("#0B1220")   # near-black navy ink (headers, bands)
    INK = colors.HexColor("#1E2C3F")    # primary body text
    GREY = colors.HexColor("#64748B")   # muted captions / labels
    GRID = colors.HexColor("#E2E8F0")   # hairline borders
    ZEBRA = colors.HexColor("#F7FAFC")  # table zebra
    SOFT = colors.HexColor("#F1F5F9")   # soft surface
    POS = colors.HexColor("#0F766E")    # teal-green (deutan-safe)
    NEG = colors.HexColor("#B3261E")    # crimson
    WHITE = colors.white

    # ---- formatters ----
    def _bad(v):
        return v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v)))

    def mny(v, signed=False):
        return "—" if _bad(v) else f"{v:{'+' if signed else ''},.2f} {sym}"

    def pct(v, d=2):
        return "—" if _bad(v) else f"{v * 100:+.{d}f} %"

    def num(v, d=2):
        return "—" if _bad(v) else f"{v:.{d}f}"

    # ---- portfolio unit-value series (base 100) ----
    try:
        vlf = data.compute_vl_series(price_history)
    except Exception:
        vlf = None
    if vlf is not None and not vlf.empty:
        vser = pd.Series(vlf["vl"].astype(float).values,
                         index=pd.to_datetime(vlf["date"])).sort_index()
    else:
        vser = pd.Series(dtype=float)

    # ---- MSCI World benchmark, indexed to 100 over the common dates ----
    bench_label = "MSCI World"
    _bfx = _benchmark_fx_label("IWDA.AS", pf_ccy)
    if _bfx:
        bench_label = f"MSCI World ({_bfx})"
    bser = pd.Series(dtype=float)
    if not vser.empty:
        try:
            raw = _fetch_benchmark("IWDA.AS", vser.index[0].date(), vser.index[-1].date(),
                                   pf_ccy)
            if raw is not None and not raw.empty:
                common = vser.index.intersection(raw.index)
                if len(common) >= 2:
                    bser = raw.loc[common] / float(raw.loc[common].iloc[0]) * 100.0
        except Exception:
            bser = pd.Series(dtype=float)

    # ---- multi-period returns from an indexed (base-100) series ----
    def _asof_ret(series, ref_ts):
        if series.empty:
            return None
        s = series[series.index <= ref_ts]
        if s.empty:
            return None
        base = float(s.iloc[-1])
        return (float(series.iloc[-1]) / base - 1.0) if base else None

    def _periods(series):
        if series.empty:
            return {}
        last, first = series.index[-1], series.index[0]
        si = float(series.iloc[-1]) / float(series.iloc[0]) - 1.0
        ndays = max((last - first).days, 1)
        ann = (float(series.iloc[-1]) / float(series.iloc[0])) ** (365.25 / ndays) - 1.0
        mtd_ref = pd.Timestamp(last.year, last.month, 1) - pd.Timedelta(days=1)
        ytd_ref = pd.Timestamp(last.year - 1, 12, 31)
        y1_ref = last - pd.DateOffset(years=1)
        return {
            "MTD": _asof_ret(series, mtd_ref) if mtd_ref >= first else si,
            "YTD": _asof_ret(series, ytd_ref) if ytd_ref >= first else si,
            "1Y": _asof_ret(series, y1_ref) if y1_ref >= first else None,
            "SI": si,
            "ANN": ann,
        }

    pp = _periods(vser)
    bp = _periods(bser) if not bser.empty else {}

    # ---- risk indicators ----
    rr = vser.pct_change().dropna() if not vser.empty else pd.Series(dtype=float)
    nret = len(rr)
    vol = float(rr.std(ddof=1) * math.sqrt(252)) if nret > 1 else None
    rf_d = (1.03) ** (1 / 252) - 1
    ann_ex = (1 + (rr - rf_d).mean()) ** 252 - 1 if nret else None
    sharpe = (ann_ex / vol) if (vol and vol > 0 and ann_ex is not None) else None
    downside = math.sqrt(float((np.minimum(rr.values - rf_d, 0) ** 2).mean())) if nret else 0.0
    sortino = (ann_ex / (downside * math.sqrt(252))) if (downside > 0 and ann_ex is not None) else None
    if not vser.empty:
        dd = vser / vser.cummax() - 1.0
        maxdd = float(dd.min())
    else:
        maxdd = None
    var95 = float(np.quantile(rr, 0.05)) if nret >= 2 else None
    te = beta = ir = None
    if not bser.empty:
        br = bser.pct_change().dropna()
        cidx = rr.index.intersection(br.index)
        if len(cidx) >= 2:
            ex = rr.loc[cidx] - br.loc[cidx]
            te = float(ex.std(ddof=1) * math.sqrt(252))
            alpha = float(ex.mean() * 252)
            ir = (alpha / te) if (te and te > 0) else None
            bvar = float(br.loc[cidx].var(ddof=1))
            if bvar > 0:
                beta = float(np.cov(rr.loc[cidx], br.loc[cidx], ddof=1)[0, 1] / bvar)

    # ---- sector / geo look-through (same logic as the Pro tab) ----
    geo_agg, sec_agg, inv_total = _lookthrough_exposure(positions)

    # ====================================================================
    # Build the document
    # ====================================================================
    # Built in memory, never written to the server's disk: the container is
    # shared by every user, so a reports/ folder would expose one user's
    # report to the others. The browser download is the only copy.
    import io
    import excel_report as _xr
    from xml.sax.saxutils import escape as _xml_escape
    pf_name = _pf_name()
    fname = (f"{_xr.safe_filename(pf_name)}_{today.strftime('%Y-%m')}_"
             f"{period.replace(' ', '_').lower()}.pdf")
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=15 * mm, rightMargin=15 * mm,
        topMargin=14 * mm, bottomMargin=14 * mm,
        title=f"{pf_name} — Portfolio Report",
    )
    CONTENT_W = 180 * mm   # A4 width (210) − 2×15 margins
    styles = getSampleStyleSheet()
    h2 = ParagraphStyle("H2", parent=styles["Heading2"], fontSize=10.5, leading=13,
                        fontName="Helvetica-Bold", textColor=DARK,
                        spaceBefore=2, spaceAfter=1)
    body = ParagraphStyle("B", parent=styles["Normal"], fontSize=8.5, leading=12,
                          textColor=INK)
    foot = ParagraphStyle("F", parent=body, fontSize=7, textColor=GREY, alignment=1,
                          leading=9)

    def _sec(title):
        """Section header: bold uppercase ink title + thin accent rule."""
        story.append(Spacer(1, 3.5 * mm))
        story.append(Paragraph(title.upper(), h2))
        story.append(HRFlowable(width="100%", thickness=1.1, color=ACC,
                                spaceBefore=1.5, spaceAfter=5, lineCap="round"))

    def _table(rows, widths, *, total_row=False, right_from=1, color_cells=None):
        """Generic premium table: dark ink header, hairline grid, zebra body."""
        t = Table(rows, colWidths=widths)
        st_ = [
            ("BACKGROUND", (0, 0), (-1, 0), DARK),
            ("TEXTCOLOR", (0, 0), (-1, 0), WHITE),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 7.5),
            ("FONTSIZE", (0, 1), (-1, -1), 8),
            ("TEXTCOLOR", (0, 1), (-1, -1), INK),
            ("LINEBELOW", (0, 0), (-1, -2), 0.25, GRID),
            ("LINEAFTER", (0, 0), (-2, -1), 0.25, GRID),
            ("BOX", (0, 0), (-1, -1), 0.4, GRID),
            ("ALIGN", (right_from, 0), (-1, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1 if not total_row else -2), [WHITE, ZEBRA]),
        ]
        if total_row:
            st_ += [("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                    ("BACKGROUND", (0, -1), (-1, -1), SOFT),
                    ("LINEABOVE", (0, -1), (-1, -1), 0.6, DARK)]
        for (c, r, v) in (color_cells or []):
            if not _bad(v) and v != 0:
                st_.append(("TEXTCOLOR", (c, r), (c, r), POS if v > 0 else NEG))
        t.setStyle(TableStyle(st_))
        return t

    story = []

    # ---------- Header band (dark, full-width) ----------
    inc_str = inception.strftime("%d %b %Y") if inception else "—"
    band_cell = Paragraph(
        f"<font size=8 color='#C9D8EC'><b>{_xml_escape(pf_name.upper())} &nbsp;·&nbsp; "
        f"PORTFOLIO REPORTING</b></font>"
        "<br/><font size=21 color='#FFFFFF'><b>Portfolio Report</b></font>",
        ParagraphStyle("band", parent=body, leading=24, textColor=WHITE))
    band_meta = Paragraph(
        f"<font size=8 color='#94A3B8'>{today.strftime('%d %B %Y')}<br/>"
        f"Period · {period}</font>",
        ParagraphStyle("bm", parent=body, leading=12, alignment=2))
    band = Table([[band_cell, band_meta]], colWidths=[CONTENT_W * 0.66, CONTENT_W * 0.34])
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), DARK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (0, 0), 11), ("RIGHTPADDING", (-1, 0), (-1, 0), 11),
        ("TOPPADDING", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    story.append(band)
    # meta strip
    meta = Table([[Paragraph(
        f"<font color='#64748B' size=8>Inception <b>{inc_str}</b> &nbsp;&nbsp;|&nbsp;&nbsp; "
        f"Base currency <b>{pf_ccy}</b> &nbsp;&nbsp;|&nbsp;&nbsp; "
        f"Benchmark <b>{bench_label}</b> &nbsp;&nbsp;|&nbsp;&nbsp; "
        f"Source <b>Yahoo Finance (adjusted close)</b></font>", body)]],
        colWidths=[CONTENT_W])
    meta.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SOFT), ("LEFTPADDING", (0, 0), (-1, -1), 11),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, GRID),
    ]))
    story.append(meta)
    story.append(Spacer(1, 4 * mm))

    # ---------- Headline KPI tiles ----------
    cash = 0.0
    try:
        cash = float(data.cash_balance_as_of(today))
    except Exception:
        cash = float(positions.get("Cash", {}).get("value", 0) or 0)
    n_pos = len([a for a in positions if a != "Cash"])

    def _tile(label, value, hexcol="#1E2C3F"):
        return Paragraph(
            f"<font size=6.5 color='#64748B'><b>{label.upper()}</b></font><br/>"
            f"<font size=13.5 color='{hexcol}'><b>{value}</b></font>",
            ParagraphStyle("tile", parent=body, leading=17))

    def _sign_hex(v):
        return "#1E2C3F" if _bad(v) else ("#0F766E" if v >= 0 else "#B3261E")

    # Total return = money-weighted real gain (NAV − invested) / invested.
    # Computed here from snapshot fields so it's identical on every backend
    # (the VL / unit value is the separate time-weighted metric).
    _ni = snapshot.get("net_invested") or 0.0
    mwr = ((snapshot.get("total_value", 0.0) - _ni) / _ni) if _ni > 0 else 0.0
    tiles = [
        _tile("Net asset value", mny(snapshot.get("total_value"))),
        _tile("Total return", pct(mwr), _sign_hex(mwr)),
        _tile("1-Year", pct(pp.get("1Y")), _sign_hex(pp.get("1Y"))),
        _tile("Sharpe ratio", num(sharpe)),
        _tile("Max drawdown", pct(maxdd), "#B3261E" if not _bad(maxdd) else "#1E2C3F"),
    ]
    tw = CONTENT_W / 5.0
    tile_tbl = Table([tiles], colWidths=[tw] * 5)
    tile_tbl.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.5, GRID),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, GRID),
        ("BACKGROUND", (0, 0), (-1, -1), WHITE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(tile_tbl)

    # ---------- Key data ----------
    _sec("Key data")
    kd = [
        ["Net invested capital", mny(snapshot.get("net_invested")),
         "Unit value (base 100)", num(snapshot.get("vl"), 4)],
        ["Total P&L", f"{mny(snapshot.get('total_return_eur'), True)} ({pct(mwr)})",
         "Daily P&L", f"{mny(snapshot.get('daily_pnl_eur'), True)} "
                      f"({pct(snapshot.get('daily_pnl_pct'))})"],
        ["Cash", mny(cash), "Number of positions", str(n_pos)],
    ]
    kt = Table(kd, colWidths=[42 * mm, 48 * mm, 42 * mm, 48 * mm])
    kt.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("FONTNAME", (1, 0), (1, -1), "Helvetica-Bold"),
        ("FONTNAME", (3, 0), (3, -1), "Helvetica-Bold"),
        ("TEXTCOLOR", (0, 0), (0, -1), GREY), ("TEXTCOLOR", (2, 0), (2, -1), GREY),
        ("TEXTCOLOR", (1, 0), (1, -1), INK), ("TEXTCOLOR", (3, 0), (3, -1), INK),
        ("LINEBELOW", (0, 0), (-1, -2), 0.25, GRID),
        ("BOX", (0, 0), (-1, -1), 0.4, GRID),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(kt)

    # ---------- Performance (multi-period) ----------
    _sec("Performance")
    perf_rows = [["", "MTD", "YTD", "1 Year", "Since incept.", "Annualized"]]
    color_cells = []
    keys = ["MTD", "YTD", "1Y", "SI", "ANN"]
    perf_rows.append(["Portfolio"] + [pct(pp.get(k)) for k in keys])
    for j, k in enumerate(keys, start=1):
        color_cells.append((j, 1, pp.get(k)))
    if bp:
        perf_rows.append([bench_label] + [pct(bp.get(k)) for k in keys])
        exc = ["Excess vs benchmark"]
        for k in keys:
            a, b = pp.get(k), bp.get(k)
            exc.append(pct(a - b) if (not _bad(a) and not _bad(b)) else "—")
        perf_rows.append(exc)
        for j, k in enumerate(keys, start=1):
            a, b = pp.get(k), bp.get(k)
            color_cells.append((j, 3, (a - b) if (not _bad(a) and not _bad(b)) else None))
    story.append(_table(perf_rows, [40 * mm, 26 * mm, 26 * mm, 26 * mm, 28 * mm, 26 * mm],
                        color_cells=color_cells))
    story.append(Spacer(1, 3 * mm))

    # ---------- Unit-value chart (base 100, portfolio vs benchmark) ----------
    if not vser.empty:
        try:
            xs = list(range(len(vser)))
            port_pts = list(zip(xs, [float(v) for v in vser.values]))
            series_data = [port_pts]
            bench_pts = []
            if not bser.empty:
                bb = bser.reindex(vser.index).ffill().bfill()
                bench_pts = list(zip(xs, [float(v) for v in bb.values]))
                series_data.append(bench_pts)
            allv = [y for _, y in port_pts] + [y for _, y in bench_pts]
            lo, hi = min(allv), max(allv)
            dw = Drawing(500, 200)
            lp = LinePlot()
            lp.x, lp.y, lp.width, lp.height = 34, 26, 452, 158
            lp.data = series_data
            lp.lines[0].strokeColor = ACC; lp.lines[0].strokeWidth = 1.8
            if bench_pts:
                lp.lines[1].strokeColor = colors.HexColor("#94A3B8")
                lp.lines[1].strokeWidth = 1.1
                lp.lines[1].strokeDashArray = (3, 2)
            lp.xValueAxis.valueMin = 0
            lp.xValueAxis.valueMax = max(len(xs) - 1, 1)
            lp.xValueAxis.visibleLabels = 0
            lp.xValueAxis.visibleTicks = 0
            lp.xValueAxis.strokeColor = GRID
            pad = max((hi - lo) * 0.08, 1.0)
            lp.yValueAxis.valueMin = math.floor((lo - pad) / 5) * 5
            lp.yValueAxis.valueMax = math.ceil((hi + pad) / 5) * 5
            lp.yValueAxis.strokeColor = GRID
            lp.yValueAxis.gridStrokeColor = GRID
            lp.yValueAxis.visibleGrid = 1
            dw.add(lp)
            dw.add(String(34, 12, vser.index[0].strftime("%d %b %Y"),
                          fontSize=7, fillColor=GREY))
            dw.add(String(486, 12, vser.index[-1].strftime("%d %b %Y"),
                          fontSize=7, fillColor=GREY, textAnchor="end"))
            legend = "<font color='#0F2547'><b>—— Portfolio</b></font>"
            if bench_pts:
                legend += f" &nbsp;&nbsp;&nbsp; <font color='#94A3B8'><b>- - {bench_label}</b></font>"
            story.append(Paragraph(
                "<font color='#64748B' size=8>UNIT VALUE — base 100 at inception "
                "(total return)</font>", body))
            story.append(Spacer(1, 1 * mm))
            story.append(dw)
            story.append(Paragraph(legend, ParagraphStyle(
                "lg", parent=body, fontSize=8, alignment=1)))
        except Exception:
            pass

    # ---------- Risk indicators ----------
    _sec("Risk indicators")
    risk_rows = [
        ["Volatility (annualized)", pct(vol), "Max drawdown", pct(maxdd)],
        ["Sharpe ratio", num(sharpe), "VaR 95% (1d)", pct(var95)],
        ["Sortino ratio", num(sortino), "Tracking error vs bench.", pct(te)],
        ["Beta vs benchmark", num(beta), "Information ratio", num(ir)],
    ]
    rt = Table(risk_rows, colWidths=[48 * mm, 42 * mm, 48 * mm, 42 * mm])
    rt.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica"),
        ("FONTNAME", (2, 0), (2, -1), "Helvetica"),
        ("FONTNAME", (1, 0), (1, -1), "Helvetica-Bold"),
        ("FONTNAME", (3, 0), (3, -1), "Helvetica-Bold"),
        ("TEXTCOLOR", (0, 0), (0, -1), GREY), ("TEXTCOLOR", (2, 0), (2, -1), GREY),
        ("TEXTCOLOR", (1, 0), (1, -1), INK), ("TEXTCOLOR", (3, 0), (3, -1), INK),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"), ("ALIGN", (3, 0), (3, -1), "RIGHT"),
        ("LINEBELOW", (0, 0), (-1, -2), 0.25, GRID),
        ("BOX", (0, 0), (-1, -1), 0.4, GRID),
        ("ROWBACKGROUNDS", (0, 0), (-1, -1), [WHITE, ZEBRA]),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(rt)
    story.append(Paragraph(
        f"Risk computed on {nret} daily unit-value returns · risk-free 3.00% · "
        f"benchmark: {bench_label} (IWDA). Annualized figures are noisy on short "
        f"histories.", foot))

    # ====================== Page 2 — allocations & positions ============
    story.append(PageBreak())

    def _bar(frac):
        """Thin horizontal progress bar (reportlab Drawing) for a table cell."""
        w, h = 40 * mm, 4.5
        d = Drawing(w, h + 3)
        d.add(Rect(0, 1.5, w, h, fillColor=SOFT, strokeColor=None, rx=1.5, ry=1.5))
        fw = max(min(frac, 1.0), 0.0) * w
        if fw > 0:
            d.add(Rect(0, 1.5, max(fw, 1.0), h, fillColor=ACC, strokeColor=None, rx=1.5, ry=1.5))
        return d

    def _expo_table(title, agg):
        _sec(title)
        if not agg:
            story.append(Paragraph("No breakdown available.", body))
            return
        items = sorted(agg.items(), key=lambda kv: -kv[1])
        vmax = items[0][1] if items else 1.0
        rows = [["Bucket", "", "Weight", sym]]
        for k, v in items:
            share = v / inv_total * 100
            rows.append([k, _bar(v / vmax if vmax else 0), f"{share:.2f} %", f"{v:,.0f} {sym}"])
        t = Table(rows, colWidths=[52 * mm, 44 * mm, 34 * mm, 40 * mm])
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), DARK),
            ("TEXTCOLOR", (0, 0), (-1, 0), WHITE),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 7.5), ("FONTSIZE", (0, 1), (-1, -1), 8),
            ("TEXTCOLOR", (0, 1), (-1, -1), INK),
            ("ALIGN", (2, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LINEBELOW", (0, 0), (-1, -2), 0.25, GRID), ("BOX", (0, 0), (-1, -1), 0.4, GRID),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [WHITE, ZEBRA]),
            ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ]))
        story.append(t)
        story.append(Spacer(1, 3 * mm))

    _expo_table("Geographic exposure (look-through)", geo_agg)
    _expo_table("Sector exposure (look-through)", sec_agg)

    # ---------- Top positions ----------
    _sec("Top positions")
    held = [(a, p) for a, p in positions.items()
            if a != "Cash" and p.get("value", 0) > 0]
    held.sort(key=lambda kv: kv[1].get("value", 0), reverse=True)
    tp_rows = [["Asset", "Ticker", "Weight", f"Value ({sym})", "Total return"]]
    tp_colors = []
    for i, (a, p) in enumerate(held[:12], start=1):
        tk = (getattr(data, "TICKER_BY_ASSET", {}) or {}).get(a, "—") or "—"
        tr = p.get("total_return")
        tp_rows.append([a, tk, f"{p.get('allocation', 0) * 100:.2f} %",
                        f"{p.get('value', 0):,.2f}", pct(tr)])
        tp_colors.append((4, i, tr))
    story.append(_table(tp_rows, [46 * mm, 24 * mm, 24 * mm, 40 * mm, 32 * mm],
                        right_from=2, color_cells=tp_colors))

    # ====================== Page 3 — detail & realized P&L ==============
    story.append(PageBreak())
    _sec("Per-asset detail")
    det_rows = [["Asset", "Shares", f"Price ({sym})", f"Value ({sym})",
                 "Weight", "Daily", "Total ret."]]
    det_colors = []
    for i, asset in enumerate(_held_assets() or list(data.ASSETS), start=1):
        p = positions.get(asset, {})
        dr_ = p.get("daily_return"); tr = p.get("total_return")
        det_rows.append([
            asset, f"{static.shares.get(asset, 0):g}",
            f"{p.get('price', 0):,.4f}", f"{p.get('value', 0):,.2f}",
            f"{p.get('allocation', 0) * 100:.2f} %", pct(dr_), pct(tr),
        ])
        det_colors.append((5, i, dr_)); det_colors.append((6, i, tr))
    det_rows.append(["TOTAL", "", "", f"{snapshot.get('total_value', 0):,.2f}", "100.00 %",
                     pct(snapshot.get("daily_pnl_pct")), pct(mwr)])
    story.append(_table(det_rows,
                        [38 * mm, 18 * mm, 24 * mm, 28 * mm, 20 * mm, 22 * mm, 22 * mm],
                        total_row=True, color_cells=det_colors))
    story.append(Spacer(1, 5 * mm))

    # ---------- Realized P&L ----------
    _sec("Realized sells — P&L")
    sells = []
    try:
        _sfn = getattr(data, "sell_pnl_rows", None)
        sells = _sfn() if _sfn else []
    except Exception:
        sells = []
    if sells:
        sp_rows = [["Date", "Asset", "Shares", "Sell price", "Avg cost", "Return", "Realized P&L"]]
        sp_colors = []
        for i, s in enumerate(sells, start=1):
            csym = data.CURRENCY_SYMBOL.get(s.get("currency", pf_ccy), s.get("currency", ""))
            d_ = s["date"].strftime("%d %b %Y") if hasattr(s.get("date"), "strftime") else str(s.get("date"))
            sp_rows.append([
                d_, s.get("asset", ""), f"{s.get('shares', 0):g}",
                f"{s.get('sell_price', 0):,.2f} {csym}",
                (f"{s['avg_cost']:,.2f} {csym}" if s.get("avg_cost") is not None else "—"),
                pct(s.get("return_pct")),
                (f"{s['pnl']:+,.2f} {csym}" if s.get("pnl") is not None else "—"),
            ])
            sp_colors.append((5, i, s.get("return_pct"))); sp_colors.append((6, i, s.get("pnl")))
        story.append(_table(sp_rows,
                            [24 * mm, 30 * mm, 18 * mm, 28 * mm, 28 * mm, 22 * mm, 30 * mm],
                            right_from=2, color_cells=sp_colors))
    else:
        story.append(Paragraph("No realized sell over the period.", body))

    # ---------- Disclaimer / footer ----------
    story.append(Spacer(1, 8 * mm))
    story.append(Paragraph(
        "<i>This report is generated automatically by GPCP Dashboard for "
        "information only. Prices are sourced from Yahoo Finance (adjusted "
        "close — split- and dividend-adjusted total return); figures may differ "
        "from a custodian statement. Past performance does not guarantee future "
        "results. This is not investment advice.</i>", foot))

    doc.build(story)
    return buf.getvalue(), fname


# ---------------------------------------------------------------------------
# Main render entry point
# ---------------------------------------------------------------------------

def render(static, price_history: pd.DataFrame, snapshot: dict, palette: dict) -> None:
    """Render the entire Pro tab. Called from app.py."""
    # Skip the (heavy: Monte Carlo numpy, correlation, benchmark/sector fetches)
    # Pro compute during Streamlit Cloud's bare-mode health-check reruns — running
    # it concurrently with a real session on the small free-tier container is what
    # segfaults a native lib. Real user runs have a ScriptRunContext.
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        if get_script_run_ctx() is None:
            return
    except Exception:
        pass
    sub_labels = [
        "Risk Metrics",
        "Calendar Heatmap",
        "Performance Attribution",
        "Correlation Matrix",
        "Benchmark Comparison",
        "Monte Carlo",
        "Sector / Geo Exposure",
        "PDF/Excel Export",
    ]
    subs = st.tabs(sub_labels)

    with subs[0]:
        _render_risk_metrics(static, price_history, palette)
    with subs[1]:
        _render_calendar_heatmap(static, price_history, palette)
    with subs[2]:
        _render_attribution(static, price_history, palette)
    with subs[3]:
        _render_correlation(static, price_history, snapshot, palette)
    with subs[4]:
        _render_benchmark(static, price_history, palette)
    with subs[5]:
        _render_monte_carlo(static, price_history, snapshot, palette)
    with subs[6]:
        _render_sector_geo(static, price_history, snapshot, palette)
    with subs[7]:
        _render_exports(static, price_history, snapshot, palette)
