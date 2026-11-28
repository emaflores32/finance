# -*- coding: utf-8 -*-
"""Value Argentine option series with the Black-Scholes-Merton model.

The script reuses :mod:`script_finance_improved` (the data912 client) to fetch
the live option chain and the underlying spot/volatility, then prices the most
active series with Black-Scholes-Merton and reports the market-implied
volatility and the Greeks.

Notes
-----
* BYMA options are *American*; BSM assumes European exercise. For the short
  maturities traded here the European price is a reasonable reference, but a
  dividend-paying underlying makes early exercise of calls slightly valuable.
  The difference is shown by comparing the BSM value with the market price.
* ``q_op`` is the only activity measure exposed by data912's live feed (``v``
  is zero for every instrument), so the "top" series are ranked by ``q_op``.
* The valuation date is taken from the last row of the underlying's historical
  series, so a holiday/weekend run still prices against the last traded close.

Examples
--------
    # Top 3 series by q_op, BSM with one-month realised volatility
    python opciones_bsm.py

    # Explicit series and a risk-free rate / volatility
    python opciones_bsm.py --symbols GFGV4600DI,GFGC4600DI --rate 0.25 --sigma 0.45

    # Save the table
    python opciones_bsm.py --top 10 --csv opciones_bsm.csv
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd
from scipy.optimize import brentq
from scipy.stats import norm

# The data client lives next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from script_finance_improved import ArgCorpClient  # noqa: E402

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

# Option-chain prefixes that differ from the underlying ticker on data912.
UNDERLYING_ALIASES = {
    "GFG": "GGAL",
    "PAM": "PAMP",
    "YPF": "YPFD",
    "ALU": "ALUA",
    "MET": "METR",
    "BBA": "BBAR",
    "COM": "COME",
    "TGS": "TGSU2",
    "TRA": "TRAN",
    "CEP": "CEPU",
    "CRE": "CRES",
    "BYM": "BYMA",
    "SUP": "SUPV",
    "TGN": "TGNO4",
    "TXA": "TXAR",
    "VAL": "VALO",
    "MIR": "MIRG",
    "HAR": "HARG",
    "LOM": "LOMA",
    "TEC": "TECO2",
    "EDN": "EDN",
    "FIP": "FIPL",
    "GAR": "GARO",
    "MOL": "MOLA",
    "PAN": "PATA",
    "RIG": "RIGO",
    "ROS": "ROSE",
    "SAM": "SAMI",
    "SEM": "SEMI",
}

# Expiry month codes used in BYMA option tickers.
EXPIRY_MONTHS = {
    "EN": 1, "FE": 2, "MZ": 3, "AB": 4, "MY": 5, "JN": 6,
    "JL": 7, "AG": 8, "SE": 9, "OC": 10, "NV": 11, "DI": 12,
    # Single-letter fallbacks seen in some series (e.g. "GFGC10300D").
    "E": 1, "F": 2, "M": 3, "A": 4, "Y": 5, "J": 6,
    "L": 7, "G": 8, "S": 9, "O": 10, "N": 11, "D": 12,
}

DEFAULT_RATE = 0.25
DEFAULT_DIV_YIELD = 0.0
DEFAULT_TOP = 3
DEFAULT_VOL_DAYS = 21  # one month of trading sessions
TRADING_DAYS = 252


# --------------------------------------------------------------------------- #
# Option symbol handling
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class OptionSpec:
    symbol: str
    underlying_code: str
    kind: str          # "C" or "P"
    strike: float
    expiry_code: str


def parse_option_symbol(symbol: str) -> OptionSpec:
    """Split a BYMA option ticker into underlying, kind, strike and expiry code.

    Handles the variants present in the data912 feed: ``GFGC4600DI``,
    ``ALUC700.DI`` and ``GFGC10300D``.
    """
    import re

    text = symbol.strip().upper()
    match = re.match(
        r"^(?P<under>[A-Z]+?)(?P<cp>[CV])(?P<strike>\d+(?:\.\d+)?)\.?(?P<exp>[A-Z]{1,2})$",
        text,
    )
    if not match:
        raise ValueError(f"Cannot parse option symbol: {symbol!r}")

    kind = "C" if match.group("cp") == "C" else "P"
    return OptionSpec(
        symbol=text,
        underlying_code=match.group("under"),
        kind=kind,
        strike=float(match.group("strike")),
        expiry_code=match.group("exp"),
    )


def third_friday(year: int, month: int) -> date:
    """Third Friday of ``month`` (the standard BYMA monthly expiry)."""
    first = date(year, month, 1)
    offset = (4 - first.weekday()) % 7  # Monday=0 ... Friday=4
    return first + timedelta(days=offset + 14)


def expiry_from_code(code: str, valuation_date: date) -> date:
    """Map an expiry code (``DI``, ``FE``, ...) to the next third Friday.

    If the current year's expiry has already passed, the following year is
    used (e.g. ``FE`` quoted in November refers to February of next year).
    """
    month = EXPIRY_MONTHS.get(code.upper())
    if month is None:
        raise ValueError(f"Unknown expiry code: {code!r}")

    candidate = third_friday(valuation_date.year, month)
    if candidate < valuation_date:
        candidate = third_friday(valuation_date.year + 1, month)
    return candidate


# --------------------------------------------------------------------------- #
# Black-Scholes-Merton
# --------------------------------------------------------------------------- #


def _d1_d2(S: float, K: float, T: float, r: float, q: float, sigma: float):
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
    return d1, d1 - sigma * sqrt_t


def bsm_price(S: float, K: float, T: float, r: float, q: float, sigma: float, kind: str) -> float:
    """European Black-Scholes-Merton price (no dividends unless ``q`` > 0)."""
    if T <= 0:
        return max(S - K, 0.0) if kind == "C" else max(K - S, 0.0)
    if sigma <= 0:
        forward = S * math.exp(-q * T)
        discounted_strike = K * math.exp(-r * T)
        return max(forward - discounted_strike, 0.0) if kind == "C" else max(discounted_strike - forward, 0.0)

    d1, d2 = _d1_d2(S, K, T, r, q, sigma)
    if kind == "C":
        return S * math.exp(-q * T) * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)
    return K * math.exp(-r * T) * norm.cdf(-d2) - S * math.exp(-q * T) * norm.cdf(-d1)


def bsm_greeks(S: float, K: float, T: float, r: float, q: float, sigma: float, kind: str) -> dict[str, float]:
    """Greeks scaled for reporting.

    ``vega`` and ``rho`` are per 1 percentage point, ``theta`` is per calendar
    day, ``gamma`` is per 1 unit of spot.
    """
    if T <= 0 or sigma <= 0:
        return {"delta": float("nan"), "gamma": 0.0, "vega": 0.0, "theta": 0.0, "rho": 0.0}

    d1, d2 = _d1_d2(S, K, T, r, q, sigma)
    sqrt_t = math.sqrt(T)
    disc_q = math.exp(-q * T)
    disc_r = math.exp(-r * T)
    pdf_d1 = norm.pdf(d1)

    gamma = disc_q * pdf_d1 / (S * sigma * sqrt_t)
    vega = S * disc_q * pdf_d1 * sqrt_t

    if kind == "C":
        delta = disc_q * norm.cdf(d1)
        theta = (
            -S * disc_q * pdf_d1 * sigma / (2 * sqrt_t)
            - r * K * disc_r * norm.cdf(d2)
            + q * S * disc_q * norm.cdf(d1)
        )
        rho = K * T * disc_r * norm.cdf(d2)
    else:
        delta = -disc_q * norm.cdf(-d1)
        theta = (
            -S * disc_q * pdf_d1 * sigma / (2 * sqrt_t)
            + r * K * disc_r * norm.cdf(-d2)
            - q * S * disc_q * norm.cdf(-d1)
        )
        rho = -K * T * disc_r * norm.cdf(-d2)

    return {
        "delta": delta,
        "gamma": gamma,
        "vega": vega / 100.0,
        "theta": theta / 365.0,
        "rho": rho / 100.0,
    }


def implied_vol(
    price: float,
    S: float,
    K: float,
    T: float,
    r: float,
    q: float,
    kind: str,
    lower: float = 1e-6,
    upper: float = 5.0,
) -> float:
    """Invert BSM to obtain the market-implied volatility."""
    if price <= 0 or T <= 0:
        return float("nan")

    def objective(sigma: float) -> float:
        return bsm_price(S, K, T, r, q, sigma, kind) - price

    try:
        return brentq(objective, lower, upper, maxiter=200, xtol=1e-10)
    except ValueError:
        return float("nan")


# --------------------------------------------------------------------------- #
# Market data helpers
# --------------------------------------------------------------------------- #


def _find_row(df: pd.DataFrame, ticker: str) -> pd.Series | None:
    if df is None or df.empty or "symbol" not in df.columns:
        return None
    match = df[df["symbol"].astype(str).str.upper() == ticker.upper()]
    return None if match.empty else match.iloc[0]


def resolve_underlying(
    code: str,
    stocks: pd.DataFrame,
    cedears: pd.DataFrame,
    explicit_ticker: str | None = None,
) -> tuple[str, float]:
    """Return ``(ticker, spot)`` for an option-chain prefix.

    Resolution order: explicit ticker, direct match on the prefix, alias map.
    """
    candidates: list[str] = []
    if explicit_ticker:
        candidates.append(explicit_ticker.upper())

    candidates.append(code.upper())
    alias = UNDERLYING_ALIASES.get(code.upper())
    if alias:
        candidates.append(alias)

    for ticker in candidates:
        for frame in (stocks, cedears):
            row = _find_row(frame, ticker)
            if row is not None:
                return ticker, float(row["c"])
    raise ValueError(
        f"Could not resolve underlying for {code!r}. "
        "Pass --underlying TICKER (and optionally --spot PRICE)."
    )


def _fetch_historical(client: ArgCorpClient, ticker: str) -> list | None:
    """Fetch ``/historical/stocks/{ticker}`` (the client only wraps ``/live``)."""
    url = f"{client.historical_url}stocks/{ticker}"
    response = client._session.get(url, timeout=client.timeout)
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, list) and payload else None


def underlying_stats(client: ArgCorpClient, ticker: str) -> tuple[date, float | None]:
    """Last historical date and annualised volatility of the underlying."""
    try:
        payload = _fetch_historical(client, ticker)
        if payload is None:
            return date.today(), None
        df = pd.DataFrame(payload)
        df["date"] = pd.to_datetime(df["date"]).dt.date
        last = df.iloc[-1]
        sigma = float(last["sa"]) if "sa" in df.columns and pd.notna(last["sa"]) else None
        return last["date"], sigma
    except Exception:  # network/shape issues: fall back to today and realised vol
        return date.today(), None


def realised_vol(client: ArgCorpClient, ticker: str, window: int = DEFAULT_VOL_DAYS) -> float | None:
    """Annualised volatility from the last ``window`` daily log returns (1 month by default)."""
    try:
        payload = _fetch_historical(client, ticker)
        if payload is None or len(payload) < 3:
            return None
        closes = pd.Series([row["c"] for row in payload], dtype=float)
        returns = np.log(closes / closes.shift(1)).dropna()
        if len(returns) < 5:
            return None
        return float(returns.tail(window).std(ddof=1) * math.sqrt(TRADING_DAYS))
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Valuation pipeline
# --------------------------------------------------------------------------- #


def select_series(options: pd.DataFrame, symbols: Iterable[str] | None, top: int) -> pd.DataFrame:
    """Pick explicit symbols or the most active series by ``q_op``."""
    if symbols:
        wanted = [s.strip().upper() for s in symbols if s.strip()]
        selected = options[options["symbol"].astype(str).str.upper().isin(wanted)].copy()
        missing = set(wanted) - set(selected["symbol"].astype(str).str.upper())
        if missing:
            raise ValueError(f"Series not found in arg_options: {sorted(missing)}")
        return selected

    ranked = options.copy()
    ranked["q_op"] = pd.to_numeric(ranked["q_op"], errors="coerce").fillna(0.0)
    ranked = ranked[ranked["q_op"] > 0].sort_values("q_op", ascending=False)
    return ranked.head(top).copy()


def value_series(
    options: pd.DataFrame,
    stocks: pd.DataFrame,
    cedears: pd.DataFrame,
    client: ArgCorpClient,
    rate: float,
    div_yield: float,
    sigma_override: float | None,
    spot_override: float | None,
    underlying_override: str | None,
    expiry_override: date | None,
    vol_days: int = DEFAULT_VOL_DAYS,
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []

    for _, row in options.iterrows():
        spec = parse_option_symbol(str(row["symbol"]))

        ticker, spot = resolve_underlying(
            spec.underlying_code, stocks, cedears, underlying_override
        )
        if spot_override is not None:
            spot = float(spot_override)

        valuation_date, sa = underlying_stats(client, ticker)
        sigma = float(sigma_override) if sigma_override is not None else realised_vol(client, ticker, vol_days)
        sigma_source = "override" if sigma_override is not None else f"realised {vol_days}d"
        if sigma is None or not math.isfinite(sigma) or sigma <= 0:
            sigma = sa
            sigma_source = "underlying sa"
        if sigma is None or not math.isfinite(sigma) or sigma <= 0:
            raise ValueError(
                f"No volatility available for {ticker}. Pass --sigma explicitly."
            )

        expiry = expiry_override or expiry_from_code(spec.expiry_code, valuation_date)
        days = (expiry - valuation_date).days
        T = days / 365.0

        market = float(row["c"]) if pd.notna(row["c"]) else float("nan")
        theoretical = bsm_price(spot, spec.strike, T, rate, div_yield, sigma, spec.kind)
        iv = implied_vol(market, spot, spec.strike, T, rate, div_yield, spec.kind)
        greeks = bsm_greeks(spot, spec.strike, T, rate, div_yield, sigma, spec.kind)

        rows.append(
            {
                "symbol": spec.symbol,
                "underlying": ticker,
                "type": "Call" if spec.kind == "C" else "Put",
                "strike": spec.strike,
                "expiry": expiry.isoformat(),
                "days": days,
                "T_years": round(T, 6),
                "spot": spot,
                "sigma": round(sigma, 6),
                "sigma_source": sigma_source,
                "rate": rate,
                "div_yield": div_yield,
                "market": market,
                "bsm": round(theoretical, 6),
                "diff": round(theoretical - market, 6) if math.isfinite(market) else float("nan"),
                "diff_pct": round((theoretical / market - 1.0) * 100.0, 2)
                if market and math.isfinite(market)
                else float("nan"),
                "implied_vol": round(iv * 100.0, 2) if math.isfinite(iv) else float("nan"),
                "q_op": float(row["q_op"]) if pd.notna(row["q_op"]) else float("nan"),
                "delta": round(greeks["delta"], 4),
                "gamma": round(greeks["gamma"], 8),
                "vega_1pct": round(greeks["vega"], 4),
                "theta_day": round(greeks["theta"], 4),
                "rho_1pct": round(greeks["rho"], 4),
            }
        )

    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Value BYMA options with Black-Scholes-Merton (data912 feed).",
    )
    parser.add_argument("--top", type=int, default=DEFAULT_TOP, help="number of series by q_op (default: 3)")
    parser.add_argument("--symbols", help="comma-separated option tickers instead of --top")
    parser.add_argument("--rate", type=float, default=DEFAULT_RATE, help="risk-free annual rate (default: 0.25)")
    parser.add_argument("--div-yield", type=float, default=DEFAULT_DIV_YIELD, help="continuous dividend yield (default: 0)")
    parser.add_argument("--sigma", type=float, default=None, help="annual volatility; default: last-month realised vol")
    parser.add_argument(
        "--vol-days",
        type=int,
        default=DEFAULT_VOL_DAYS,
        help=f"trading sessions used for realised vol (default: {DEFAULT_VOL_DAYS} ≈ 1 month)",
    )
    parser.add_argument("--spot", type=float, default=None, help="override underlying spot")
    parser.add_argument("--underlying", default=None, help="override underlying ticker (e.g. GGAL)")
    parser.add_argument("--expiry", default=None, help="override expiry date (YYYY-MM-DD)")
    parser.add_argument("--csv", default=None, help="write the result table to this CSV file")
    parser.add_argument("--verbose", action="store_true", help="log data912 requests")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    import logging

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    client = ArgCorpClient()
    options = client.fetch_dataframe("arg_options")
    stocks = client.fetch_dataframe("arg_stocks")
    cedears = client.fetch_dataframe("arg_cedears")

    symbols = args.symbols.split(",") if args.symbols else None
    selected = select_series(options, symbols, args.top)

    expiry_override = date.fromisoformat(args.expiry) if args.expiry else None

    table = value_series(
        options=selected,
        stocks=stocks,
        cedears=cedears,
        client=client,
        rate=args.rate,
        div_yield=args.div_yield,
        sigma_override=args.sigma,
        spot_override=args.spot,
        underlying_override=args.underlying,
        expiry_override=expiry_override,
        vol_days=args.vol_days,
    )

    display = table[
        [
            "symbol", "underlying", "type", "strike", "expiry", "days", "spot",
            "sigma", "sigma_source", "market", "bsm", "diff", "diff_pct", "implied_vol",
            "delta", "gamma", "vega_1pct", "theta_day", "q_op",
        ]
    ].copy()

    pd.set_option("display.width", 220)
    pd.set_option("display.max_columns", 40)
    print(display.to_string(index=False))
    print()
    print(
        f"Valuation date: last close | r={args.rate:.2%} | q={args.div_yield:.2%} | "
        f"sigma={'override' if args.sigma is not None else f'realised {args.vol_days}d'}"
    )
    print(
        "Ranked by q_op (data912 daily operations; the feed's v/volume is 0 for all series). "
        "BSM assumes European exercise; BYMA options are American."
    )

    if args.csv:
        table.to_csv(args.csv, index=False, encoding="utf-8-sig")
        print(f"Saved {len(table)} rows to {args.csv}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
