"""
US Market EOD & True Intraday VWAP Screener Data Generator
==========================================================
Fetches All US Equities (NYSE, NASDAQ, NYSE American/AMEX, CBOE, OTC & ADRs),
evaluates your breakout scan across the last 2 years (504 trading days),
computes TRUE intraday VWAP from 5-minute bars, Moving Averages (EMA & SMA),
Weekly/Monthly Wilder RSI(14), and exports `us_eod_data.json` for the web dashboard.

Requirements:
    pip install yfinance pandas numpy requests

Usage:
    python fetch_us_eod.py
    python fetch_us_eod.py --output us_eod_data.json --days 504
"""

import argparse
import io
import json
import math
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
import yfinance as yf

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None


# Map Yahoo Finance GICS sector names to the exact 11 keys in the web dashboard
SECTOR_MAP = {
    "Technology": "technology",
    "Healthcare": "healthcare",
    "Financial Services": "financials",
    "Financial": "financials",
    "Consumer Cyclical": "consumer discretionary",
    "Consumer Discretionary": "consumer discretionary",
    "Industrials": "industrials",
    "Communication Services": "communication services",
    "Energy": "energy",
    "Consumer Defensive": "consumer staples",
    "Consumer Staples": "consumer staples",
    "Basic Materials": "materials",
    "Materials": "materials",
    "Real Estate": "real estate",
    "Utilities": "utilities",
}

# Standard Moving Average periods computed for both EMA and SMA
MA_PERIODS = (5, 9, 10, 20, 21, 50, 100, 150, 200)

def _fetch_asset_profile_sector(yf_session: YahooCrumbSession, sym: str) -> str:
    """
    Fetches the true GICS sector for a single ticker from Yahoo Finance's
    quoteSummary (assetProfile) endpoint, with yf.Ticker.get_info() fallback.
    """
    payload = yf_session.get_json(
        f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{sym}",
        params={"modules": "assetProfile"},
        max_retries=2,
    )
    res_list = (payload or {}).get("quoteSummary", {}).get("result", []) or []
    if res_list and isinstance(res_list[0], dict):
        profile = res_list[0].get("assetProfile") or {}
        sec = str(profile.get("sector") or profile.get("sectorDisp") or "").strip()
        if sec:
            return sec

    try:
        info = yf.Ticker(sym).get_info() or {}
        sec = str(info.get("sector") or info.get("sectorDisp") or "").strip()
        if sec:
            return sec
    except Exception:
        pass

    return ""


def fetch_fundamentals_and_true_intraday_vwap(
    candidates: Dict[str, pd.DataFrame],
    min_mkt_cap_m: float = 150.0,
) -> Tuple[Dict[str, dict], Dict[str, Dict[str, float]]]:
    """
    Fetches Market Cap and GICS Sector via authenticated batch quote requests
    (with fast_info fallback for Market Cap and quoteSummary assetProfile lookup
    for true GICS Sector) and computes true intraday VWAP from 5-minute bars
    across the last 60 trading days.
    """
    cand_syms = list(candidates.keys())
    print(f"[4/5] Fetching Market Cap & Sector metadata for {len(cand_syms):,} pre-filtered symbols...")
    qualified_meta: Dict[str, dict] = {}
    if not cand_syms:
        return qualified_meta, {}

    yf_session = YahooCrumbSession()
    yf_session.refresh()
    resolved_quotes: Dict[str, dict] = {}

    batch_size = 100
    for b_idx in range(math.ceil(len(cand_syms) / batch_size)):
        chunk = cand_syms[b_idx * batch_size : (b_idx + 1) * batch_size]
        payload = yf_session.get_json(
            "https://query1.finance.yahoo.com/v7/finance/quote",
            params={
                "symbols": ",".join(chunk),
                "fields": "symbol,marketCap,sector,sectorDisp,industry",
            },
        )
        results = (payload or {}).get("quoteResponse", {}).get("result", []) or []
        for item in results:
            sym = str(item.get("symbol", "")).upper()
            if sym:
                resolved_quotes[sym] = item
        time.sleep(0.35)

    missing_sector_syms: List[str] = []
    for sym in cand_syms:
        q_item = resolved_quotes.get(sym, {})
        raw_cap = q_item.get("marketCap")
        raw_sector = str(q_item.get("sector") or q_item.get("sectorDisp") or "").strip()

        if raw_cap is None:
            try:
                fi = yf.Ticker(sym).fast_info
                raw_cap = getattr(fi, "market_cap", None) if fi is not None else None
            except Exception:
                raw_cap = None

        mkt_cap_m = _safe_float((float(raw_cap) / 1_000_000.0) if raw_cap else 0.0, digits=1, default=0.0)
        if mkt_cap_m > min_mkt_cap_m:
            sector_key = SECTOR_MAP.get(raw_sector, "")
            if not sector_key:
                missing_sector_syms.append(sym)
                sector_key = "technology"
            qualified_meta[sym] = {
                "mktCapM": mkt_cap_m,
                "sector": sector_key,
            }

    if missing_sector_syms:
        print(f"      Resolving true GICS sectors via assetProfile for {len(missing_sector_syms):,} stocks...")
        session_pool = [yf_session]
        for _ in range(3):
            s_extra = YahooCrumbSession()
            s_extra.refresh()
            session_pool.append(s_extra)

        def _worker(idx_and_sym: Tuple[int, str]) -> Tuple[str, str]:
            idx_i, ticker_sym = idx_and_sym
            sess = session_pool[idx_i % len(session_pool)]
            sec_str = _fetch_asset_profile_sector(sess, ticker_sym)
            return ticker_sym, sec_str

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(_worker, (i, s)) for i, s in enumerate(missing_sector_syms)]
            for fut in as_completed(futures):
                try:
                    t_sym, sec_raw = fut.result()
                    mapped = SECTOR_MAP.get(sec_raw, "")
                    if mapped and t_sym in qualified_meta:
                        qualified_meta[t_sym]["sector"] = mapped
                except Exception:
                    continue

    sector_counts: Dict[str, int] = {}
    for meta in qualified_meta.values():
        sec_k = meta["sector"]
        sector_counts[sec_k] = sector_counts.get(sec_k, 0) + 1

    print(f"      {len(qualified_meta):,} stocks passed Market Cap > ${min_mkt_cap_m:.0f}M (Sectors: {sector_counts}).")

    # Compute TRUE Intraday VWAP from 5-minute bars (available for last 60 trading days)
    qual_syms = list(qualified_meta.keys())
    true_vwap_map: Dict[str, Dict[str, float]] = {s: {} for s in qual_syms}
    if not qual_syms:
        return qualified_meta, true_vwap_map

    print("[5/5] Computing TRUE Intraday VWAP from 5-minute bars (last 60 trading days)...")
    batch_size = 75
    for b_idx in range(math.ceil(len(qual_syms) / batch_size)):
        chunk = qual_syms[b_idx * batch_size : (b_idx + 1) * batch_size]
        intra = _download_yf_with_retry(chunk, period="60d", interval="5m", max_retries=3)

        if intra.empty:
            continue

        is_multi = isinstance(intra.columns, pd.MultiIndex)
        for sym in chunk:
            try:
                if is_multi:
                    if sym in intra.columns.get_level_values(0):
                        idf = intra[sym].copy()
                    elif sym in intra.columns.get_level_values(1):
                        idf = intra.xs(sym, axis=1, level=1).copy()
                    else:
                        continue
                else:
                    idf = intra.copy()
                idf = idf.dropna(subset=["High", "Low", "Close", "Volume"])
                idf = idf[idf["Volume"] > 0]
                if idf.empty:
                    continue

                idf["tp"] = (idf["High"] + idf["Low"] + idf["Close"]) / 3.0
                idf["pv"] = idf["tp"] * idf["Volume"]
                dt_idx = pd.to_datetime(idf.index)
                if getattr(dt_idx, "tz", None) is not None:
                    dt_idx = dt_idx.tz_convert("America/New_York").tz_localize(None)
                idf["trade_date"] = dt_idx.strftime("%Y-%m-%d")

                grouped = idf.groupby("trade_date", as_index=True).agg(
                    pv_sum=("pv", "sum"),
                    vol_sum=("Volume", "sum"),
                )
                grouped = grouped[grouped["vol_sum"] > 0]
                grouped["true_vwap"] = grouped["pv_sum"] / grouped["vol_sum"]

                for d_str, v_val in grouped["true_vwap"].items():
                    if pd.notna(v_val) and math.isfinite(float(v_val)):
                        true_vwap_map[sym][str(d_str)] = round(float(v_val), 4)
            except Exception:
                continue

        time.sleep(0.75)

    return qualified_meta, true_vwap_map


def build_json_payload(
    universe: pd.DataFrame,
    candidates: Dict[str, pd.DataFrame],
    qualified_meta: Dict[str, dict],
    true_vwap_map: Dict[str, Dict[str, float]],
    turnover_min: float = 2_000_000.0,
    capture_floor: Optional[dict] = None,
) -> dict:
    """
    Assembles the final JSON structure consumed by us_backtest_screener.html,
    encoding Daily/Weekly/Monthly Moving Averages as compact numeric arrays
    so the 2-year file stays well below GitHub's 100 MB push limit.
    """
    name_lookup = dict(zip(universe["Symbol"], universe["CleanName"]))
    exch_lookup = dict(zip(universe["Symbol"], universe["Exchange"]))

    all_dates_set = set()
    for sym in qualified_meta:
        df = candidates[sym]
        for dt in df.index:
            all_dates_set.add(pd.Timestamp(dt).strftime("%Y-%m-%d"))

    sorted_dates = sorted(all_dates_set)
    history_by_date: Dict[str, List[dict]] = {d: [] for d in sorted_dates}

    for sym, meta in qualified_meta.items():
        df = candidates[sym].copy()
        date_strs = [pd.Timestamp(dt).strftime("%Y-%m-%d") for dt in df.index]
        df["date_str"] = date_strs

        # Replace proxy VWAP with true intraday 5m VWAP wherever available
        df["final_vwap"] = [
            true_vwap_map.get(sym, {}).get(d_str, _safe_float(proxy_v, digits=4, default=0.0))
            for d_str, proxy_v in zip(df["date_str"], df["vwap"])
        ]
        df["final_vwap"] = pd.to_numeric(df["final_vwap"], errors="coerce").replace([np.inf, -np.inf], np.nan)
        df["final_vwap"] = df["final_vwap"].fillna(df["Close"]).fillna(0.0)

        df["final_ema_vwap_20"] = df["final_vwap"].ewm(span=20, adjust=False).mean().fillna(df["final_vwap"])
        sma_vol_safe = df["sma_vol_20"].fillna(df["Volume"]).fillna(0.0)

        df["final_turnover_day"] = (
            (df["final_vwap"] * df["Volume"])
            .replace([np.inf, -np.inf], np.nan)
            .fillna(0.0)
        )
        df["final_turnover_20d"] = (
            (df["final_ema_vwap_20"] * sma_vol_safe)
            .replace([np.inf, -np.inf], np.nan)
            .fillna(df["final_turnover_day"])
            .fillna(0.0)
        )

        # Re-verify exact VWAP turnover rule using true intraday VWAP
        final_pass = (
            df["pre_pass"].fillna(False)
            & df["Close"].notna()
            & (df["Close"] > 0)
            & df["Volume"].notna()
            & (df["Volume"] > 0)
            & ((df["final_turnover_day"] >= turnover_min) | (df["final_turnover_20d"] >= turnover_min))
        )

        passed_rows = df[final_pass]
        for _, row in passed_rows.iterrows():
            d_str = row["date_str"]
            day_turnover = _safe_int(row["final_turnover_day"], default=0)
            avg_turnover_20d = _safe_int(row["final_turnover_20d"], default=day_turnover)
            close_val = _safe_float(row["Close"], digits=2, default=0.0)
            prev_close_val = _safe_float(row.get("prev_close", close_val), digits=2, default=close_val)
            w_prev_close_val = _safe_float(row.get("w_prev_close", prev_close_val), digits=2, default=prev_close_val)
            m_prev_close_val = _safe_float(row.get("m_prev_close", prev_close_val), digits=2, default=prev_close_val)

            # Pack [ema_5..200, sma_5..200, prevClose, prev_ema_5..200, prev_sma_5..200]
            m1d = (
                [_safe_float(row.get(f"ema_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"sma_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [prev_close_val]
                + [_safe_float(row.get(f"prev_ema_{p}", prev_close_val), digits=2, default=prev_close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"prev_sma_{p}", prev_close_val), digits=2, default=prev_close_val) for p in MA_PERIODS]
            )
            m1w = (
                [_safe_float(row.get(f"w_ema_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"w_sma_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [w_prev_close_val]
                + [_safe_float(row.get(f"w_prev_ema_{p}", w_prev_close_val), digits=2, default=w_prev_close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"w_prev_sma_{p}", w_prev_close_val), digits=2, default=w_prev_close_val) for p in MA_PERIODS]
            )
            m1m = (
                [_safe_float(row.get(f"m_ema_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"m_sma_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [m_prev_close_val]
                + [_safe_float(row.get(f"m_prev_ema_{p}", m_prev_close_val), digits=2, default=m_prev_close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"m_prev_sma_{p}", m_prev_close_val), digits=2, default=m_prev_close_val) for p in MA_PERIODS]
            )

            history_by_date[d_str].append(
                {
                    "symbol": sym,
                    "name": name_lookup.get(sym, sym),
                    "exchange": exch_lookup.get(sym, "NASDAQ"),
                    "sector": meta["sector"],
                    "price": close_val,
                    "intradayVwap": _safe_float(row["final_vwap"], digits=2, default=0.0),
                    "pctChange": _safe_float(row["pct_chg"], digits=2, default=0.0),
                    "volume": _safe_int(row["Volume"], default=0),
                    "emaVol30": _safe_int(row["ema_vol_30"], default=0),
                    "volMult": _safe_float(row["vol_mult"], digits=2, default=0.0),
                    "mktCapM": _safe_float(meta["mktCapM"], digits=1, default=0.0),
                    "turnover": day_turnover,
                    "turnover20d": avg_turnover_20d,
                    "rsi14W": _safe_float(row.get("rsi_14_w", 50.0), digits=1, default=50.0),
                    "rsi14M": _safe_float(row.get("rsi_14_m", 50.0), digits=1, default=50.0),
                    "m1d": m1d,
                    "m1w": m1w,
                    "m1m": m1m,
                }
            )

    history_list = []
    for d_str in sorted_dates:
        stocks_sorted = sorted(history_by_date[d_str], key=lambda x: x["pctChange"], reverse=True)
        history_list.append({"date": d_str, "stocks": stocks_sorted})

    # Include last 60 days of real OHLCV candles for latest triggered stocks
    latest_stocks = history_list[-1]["stocks"] if history_list else []
    candles_dict: Dict[str, List[dict]] = {}
    for st in latest_stocks[:60]:
        sym = st["symbol"]
        if sym in candidates:
            sub = candidates[sym].tail(60)
            c_list = []
            for dt, r in sub.iterrows():
                d_str = pd.Timestamp(dt).strftime("%Y-%m-%d")
                v_val = true_vwap_map.get(sym, {}).get(d_str, _safe_float(r["vwap"], digits=2, default=0.0))
                c_list.append(
                    {
                        "date": d_str,
                        "o": _safe_float(r["Open"], digits=2, default=0.0),
                        "h": _safe_float(r["High"], digits=2, default=0.0),
                        "l": _safe_float(r["Low"], digits=2, default=0.0),
                        "c": _safe_float(r["Close"], digits=2, default=0.0),
                        "v": _safe_int(r["Volume"], default=0),
                        "vwap": _safe_float(v_val, digits=2, default=0.0),
                    }
                )
            candles_dict[sym] = c_list

    latest_date_str = history_list[-1]["date"] if history_list else datetime.now().strftime("%Y-%m-%d")
    floor_meta = capture_floor or {
        "minTurnoverM": round(turnover_min / 1_000_000.0, 2),
        "minGain": 1.5,
        "volMult": 1.15,
        "minEmaVol": 10000.0,
        "minPrice": 1.0,
        "minMktCapM": 150.0,
    }
    return {
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "latestTradingDate": latest_date_str,
        "backtestDays": len(history_list),
        "universe": "All US (NYSE, NASDAQ, AMEX, CBOE, OTC & ADRs)",
        "source": "Yahoo Finance EOD + 5m Intraday VWAP",
        "maPeriods": list(MA_PERIODS),
        "captureFloor": floor_meta,
        "history": history_list,
        "candles": candles_dict,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch US EOD + True Intraday VWAP Screener JSON")
    parser.add_argument("--output", default="us_eod_data.json", help="Output JSON path (default: us_eod_data.json)")
    parser.add_argument("--days", type=int, default=504, help="Backtest history trading days (default: 504 = 2 years)")
    parser.add_argument("--max-symbols", type=int, default=0, help="Optional symbol limit for quick testing (0 = all)")
    parser.add_argument("--min-turnover", type=float, default=2.0, help="Min VWAP turnover in $M (default: 2.0)")
    parser.add_argument("--min-gain", type=float, default=1.5, help="Min daily %% gain (default: 1.5)")
    parser.add_argument("--min-vol-mult", type=float, default=1.15, help="Min volume multiplier vs 20d EMA (default: 1.15)")
    parser.add_argument("--min-ema-vol", type=float, default=10000.0, help="Min 30-day EMA volume (default: 10000)")
    parser.add_argument("--min-price", type=float, default=1.0, help="Min closing price in USD (default: 1.0)")
    parser.add_argument("--min-mkt-cap", type=float, default=150.0, help="Min market cap in $M (default: 150.0)")
    args = parser.parse_args()

    turnover_dollars = args.min_turnover * 1_000_000.0
    capture_floor = {
        "minTurnoverM": args.min_turnover,
        "minGain": args.min_gain,
        "volMult": args.min_vol_mult,
        "minEmaVol": args.min_ema_vol,
        "minPrice": args.min_price,
        "minMktCapM": args.min_mkt_cap,
    }

    universe = fetch_us_common_stocks(max_symbols=args.max_symbols)
    daily_data = download_daily_ohlcv_batched(universe["Symbol"].tolist(), batch_size=200)
    candidates = prefilter_candidates(
        daily_data,
        backtest_days=args.days,
        vol_mult_min=args.min_vol_mult,
        ema_vol30_min=args.min_ema_vol,
        pct_gain_min=args.min_gain,
        close_min=args.min_price,
        turnover_min=turnover_dollars,
    )
    qualified_meta, true_vwap_map = fetch_fundamentals_and_true_intraday_vwap(
        candidates,
        min_mkt_cap_m=args.min_mkt_cap,
    )
    payload = build_json_payload(
        universe,
        candidates,
        qualified_meta,
        true_vwap_map,
        turnover_min=turnover_dollars,
        capture_floor=capture_floor,
    )

    # Safety guard: keep us_eod_data.json safely under GitHub's 100 MB push limit
    max_bytes = 85 * 1024 * 1024
    serialized = json.dumps(payload, separators=(",", ":"))
    while len(serialized.encode("utf-8")) > max_bytes and len(payload["history"]) > 63:
        drop_n = max(10, int(len(payload["history"]) * 0.1))
        payload["history"] = payload["history"][drop_n:]
        payload["backtestDays"] = len(payload["history"])
        serialized = json.dumps(payload, separators=(",", ":"))

    with open(args.output, "w", encoding="utf-8") as f:
        f.write(serialized)

    size_mb = len(serialized.encode("utf-8")) / (1024.0 * 1024.0)
    latest_count = len(payload["history"][-1]["stocks"]) if payload["history"] else 0
    print("\n========================================================")
    print(f"SUCCESS! Saved real US EOD backtest data to: {args.output}")
    print(f"Latest Session Date : {payload['latestTradingDate']}")
    print(f"Latest Matches      : {latest_count} stocks")
    print(f"Total Backtest Days : {len(payload['history'])} trading days")
    print(f"Output JSON Size    : {size_mb:.2f} MB")
    print("========================================================")


if __name__ == "__main__":
    main()
