"""
US Market EOD & True Intraday VWAP Screener Data Generator
==========================================================
Fetches All US Equities (NYSE, NASDAQ, NYSE American/AMEX, CBOE, OTC & ADRs),
evaluates your breakout scan across the last 2 years (504 trading days),
computes TRUE intraday VWAP from 5-minute bars, Daily/Weekly/Monthly Moving
Averages (EMA & SMA), Weekly/Monthly Wilder RSI(14), resolves true GICS
sectors, and exports `us_eod_data.json` for the web dashboard.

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


# Map Yahoo Finance GICS sector names & sectorKey slugs to the exact 11 keys in the web dashboard
SECTOR_MAP = {
    "Technology": "technology",
    "technology": "technology",
    "Healthcare": "healthcare",
    "healthcare": "healthcare",
    "Financial Services": "financials",
    "financial-services": "financials",
    "Financial": "financials",
    "financials": "financials",
    "Consumer Cyclical": "consumer discretionary",
    "consumer-cyclical": "consumer discretionary",
    "Consumer Discretionary": "consumer discretionary",
    "consumer discretionary": "consumer discretionary",
    "Industrials": "industrials",
    "industrials": "industrials",
    "Communication Services": "communication services",
    "communication-services": "communication services",
    "communication services": "communication services",
    "Energy": "energy",
    "energy": "energy",
    "Consumer Defensive": "consumer staples",
    "consumer-defensive": "consumer staples",
    "Consumer Staples": "consumer staples",
    "consumer staples": "consumer staples",
    "Basic Materials": "materials",
    "basic-materials": "materials",
    "Materials": "materials",
    "materials": "materials",
    "Real Estate": "real estate",
    "real-estate": "real estate",
    "real estate": "real estate",
    "Utilities": "utilities",
    "utilities": "utilities",
}

# Standard Moving Average periods computed for both EMA and SMA
MA_PERIODS = (5, 9, 10, 20, 21, 50, 100, 150, 200)

SEC_HEADERS = {
    "User-Agent": "KokoTradesUSScreener research@kokotrades.local",
    "Accept-Encoding": "gzip, deflate",
}

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}


class YahooCrumbSession:
    """
    Maintains an authenticated Yahoo Finance cookie + crumb session for
    v7 batch quotes and v10 quoteSummary assetProfile sector lookups.
    """

    def __init__(self) -> None:
        self.crumb: Optional[str] = None
        if cffi_requests is not None:
            self.session = cffi_requests.Session(impersonate="chrome")
            self._is_cffi = True
        else:
            self.session = requests.Session()
            self.session.headers.update(BROWSER_HEADERS)
            self._is_cffi = False

    def refresh(self) -> bool:
        for cookie_url, crumb_url in (
            ("https://fc.yahoo.com", "https://query1.finance.yahoo.com/v1/test/getcrumb"),
            ("https://finance.yahoo.com/quote/AAPL", "https://query2.finance.yahoo.com/v1/test/getcrumb"),
        ):
            try:
                if self._is_cffi:
                    self.session.get(cookie_url, timeout=12)
                    r = self.session.get(crumb_url, timeout=12)
                else:
                    self.session.get(cookie_url, headers=BROWSER_HEADERS, timeout=12)
                    r = self.session.get(crumb_url, headers=BROWSER_HEADERS, timeout=12)
                txt = (r.text or "").strip()
                if r.status_code == 200 and txt and "Too Many Requests" not in txt and "<html" not in txt.lower():
                    self.crumb = txt
                    return True
            except Exception:
                continue
        self.crumb = None
        return False

    def get_json(self, url: str, params: Optional[dict] = None, max_retries: int = 3) -> Optional[dict]:
        base_params = dict(params or {})
        for attempt in range(max_retries):
            req_params = dict(base_params)
            if self.crumb:
                req_params["crumb"] = self.crumb
            try:
                if self._is_cffi:
                    resp = self.session.get(url, params=req_params, timeout=15)
                else:
                    resp = self.session.get(url, params=req_params, headers=BROWSER_HEADERS, timeout=15)

                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code in (401, 403):
                    self.refresh()
                elif resp.status_code == 429:
                    time.sleep(1.5 * (attempt + 1) + random.uniform(0.2, 0.8))
                    self.refresh()
            except Exception:
                time.sleep(0.6 * (attempt + 1))
        return None


def _safe_float(val: Any, digits: int = 2, default: Optional[float] = 0.0) -> Optional[float]:
    try:
        if val is None or pd.isna(val):
            return default
        f = float(val)
        if not math.isfinite(f):
            return default
        return round(f, digits)
    except Exception:
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or pd.isna(val):
            return default
        f = float(val)
        if not math.isfinite(f):
            return default
        return int(round(f))
    except Exception:
        return default


def _normalize_exchange(raw_exch: str) -> str:
    ex = str(raw_exch or "").strip().upper()
    if ex in ("NYQ", "NYSE"):
        return "NYSE"
    if ex in ("NMS", "NGM", "NCM", "NAS", "NASDAQ"):
        return "NASDAQ"
    if ex in ("ASE", "AMEX", "NYSE AMERICAN", "NYSE MKT"):
        return "AMEX"
    if ex in ("BATS", "CBOE", "CBOE BZX"):
        return "CBOE"
    if "OTC" in ex or ex in ("PNK", "OQX", "OQB"):
        return "OTC"
    return ex if ex else "OTC"


def _is_valid_us_ticker(sym: str) -> bool:
    if not sym or len(sym) > 6:
        return False
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ-")
    return all(ch in allowed for ch in sym)


def fetch_us_common_stocks(max_symbols: int = 0) -> pd.DataFrame:
    """
    [1/5] Pulls the complete active US equity symbol directory (NYSE, NASDAQ,
    NYSE American/AMEX, CBOE, OTC & ADRs) from SEC EDGAR, with NASDAQ Trader
    symbol directories as automatic backup.
    """
    print("[1/5] Fetching All US Equities & ADRs directory (NYSE, NASDAQ, AMEX, CBOE, OTC)...")
    records: List[dict] = []
    seen_syms = set()

    # Primary source: SEC EDGAR company_tickers_exchange.json
    try:
        resp = requests.get(
            "https://www.sec.gov/files/company_tickers_exchange.json",
            headers=SEC_HEADERS,
            timeout=25,
        )
        resp.raise_for_status()
        payload = resp.json()
        fields = payload.get("fields", [])
        rows = payload.get("data", [])
        idx_ticker = fields.index("ticker") if "ticker" in fields else 2
        idx_name = fields.index("name") if "name" in fields else 1
        idx_exch = fields.index("exchange") if "exchange" in fields else 3

        for r in rows:
            sym = str(r[idx_ticker] or "").strip().upper().replace(".", "-")
            if not _is_valid_us_ticker(sym) or sym in seen_syms:
                continue
            exch = _normalize_exchange(r[idx_exch])
            if exch not in ("NYSE", "NASDAQ", "AMEX", "CBOE", "OTC"):
                continue
            clean_name = str(r[idx_name] or sym).strip()
            seen_syms.add(sym)
            records.append({"Symbol": sym, "CleanName": clean_name, "Exchange": exch})
    except Exception as exc:
        print(f"      Warning: SEC EDGAR directory lookup failed ({exc}); using NASDAQ Trader backup...")

    # Supplement / Backup: NASDAQ Trader nasdaqlisted.txt & otherlisted.txt
    nasdaq_urls = [
        ("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt", True),
        ("https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt", False),
    ]
    exch_code_map = {"N": "NYSE", "A": "AMEX", "P": "NYSE", "Z": "CBOE", "V": "IEX"}

    for url, is_nasdaq in nasdaq_urls:
        try:
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=20)
            r.raise_for_status()
            df_dir = pd.read_csv(io.StringIO(r.text), sep="|")
            sym_col = "Symbol" if is_nasdaq else "ACT Symbol"
            if sym_col not in df_dir.columns:
                continue
            for _, row in df_dir.iterrows():
                if str(row.get("Test Issue", "N")).strip().upper() == "Y":
                    continue
                sym = str(row.get(sym_col, "")).strip().upper().replace(".", "-")
                if not _is_valid_us_ticker(sym) or sym in seen_syms:
                    continue
                if is_nasdaq:
                    exch = "NASDAQ"
                else:
                    exch = exch_code_map.get(str(row.get("Exchange", "")).strip().upper(), "NYSE")
                clean_name = str(row.get("Security Name", sym)).split(" - ")[0].strip()
                seen_syms.add(sym)
                records.append({"Symbol": sym, "CleanName": clean_name or sym, "Exchange": exch})
        except Exception:
            continue

    universe = pd.DataFrame(records)
    if universe.empty:
        raise RuntimeError("Unable to retrieve US stock ticker universe from SEC EDGAR or NASDAQ Trader.")

    if max_symbols and max_symbols > 0:
        universe = universe.head(max_symbols).copy()

    exch_summary = universe["Exchange"].value_counts().to_dict()
    print(f"      Loaded {len(universe):,} US symbols ({exch_summary}).")
    return universe


def _download_yf_with_retry(
    tickers: List[str],
    period: str = "5y",
    interval: str = "1d",
    max_retries: int = 3,
) -> pd.DataFrame:
    for attempt in range(max_retries):
        try:
            df = yf.download(
                tickers=tickers,
                period=period,
                interval=interval,
                group_by="ticker",
                auto_adjust=False,
                prepost=False,
                threads=True,
                progress=False,
            )
            if df is not None and not df.empty:
                return df
        except Exception:
            pass
        time.sleep(1.2 * (attempt + 1) + random.uniform(0.2, 0.8))
    return pd.DataFrame()


def download_daily_ohlcv_batched(symbols: List[str], batch_size: int = 200) -> Dict[str, pd.DataFrame]:
    """
    [2/5] Downloads 5 years of daily OHLCV bars in batches so Daily, Weekly,
    and Monthly Moving Averages + Wilder RSI(14) have full warmup across 2 years.
    """
    total_batches = math.ceil(len(symbols) / batch_size)
    print(f"[2/5] Downloading 5-year daily OHLCV in {total_batches} batches ({len(symbols):,} symbols)...")
    daily_map: Dict[str, pd.DataFrame] = {}

    for b_idx in range(total_batches):
        chunk = symbols[b_idx * batch_size : (b_idx + 1) * batch_size]
        raw = _download_yf_with_retry(chunk, period="5y", interval="1d", max_retries=3)
        if raw.empty:
            continue

        is_multi = isinstance(raw.columns, pd.MultiIndex)
        for sym in chunk:
            try:
                if is_multi:
                    if sym in raw.columns.get_level_values(0):
                        sdf = raw[sym].copy()
                    elif sym in raw.columns.get_level_values(1):
                        sdf = raw.xs(sym, axis=1, level=1).copy()
                    else:
                        continue
                else:
                    sdf = raw.copy()

                req_cols = ["Open", "High", "Low", "Close", "Volume"]
                if not all(c in sdf.columns for c in req_cols):
                    continue
                sdf = sdf[req_cols].dropna(subset=["Close", "Volume"])
                sdf = sdf[(sdf["Close"] > 0) & (sdf["Volume"] > 0)]
                sdf = sdf[~sdf.index.duplicated(keep="last")].sort_index()
                if len(sdf) >= 25:
                    daily_map[sym] = sdf
            except Exception:
                continue

        if (b_idx + 1) % 10 == 0 or (b_idx + 1) == total_batches:
            print(f"      Batch {b_idx + 1}/{total_batches} complete ({len(daily_map):,} active stocks)...")
        time.sleep(0.45)

    return daily_map


def _compute_wilder_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = rsi.where(avg_loss > 0, 100.0)
    return rsi.fillna(50.0)


def _compute_point_in_time_mtf_mas(df: pd.DataFrame) -> pd.DataFrame:
    """
    Computes Daily (1D), Weekly (1W), and Monthly (1M) EMA & SMA values
    (plus prior bar values for crossovers) point-in-time with zero look-ahead bias.
    """
    close_s = df["Close"]
    df["prev_close"] = close_s.shift(1).fillna(close_s)

    # Daily (1D) EMA & SMA
    for p in MA_PERIODS:
        ema_s = close_s.ewm(span=p, adjust=False).mean()
        sma_s = close_s.rolling(window=p, min_periods=p).mean()
        df[f"ema_{p}"] = ema_s
        df[f"sma_{p}"] = sma_s
        df[f"prev_ema_{p}"] = ema_s.shift(1).fillna(ema_s)
        df[f"prev_sma_{p}"] = sma_s.shift(1)

    # Weekly (1W) resampled Friday closes -> mapped back point-in-time to daily rows
    dt_idx = pd.to_datetime(df.index)
    if getattr(dt_idx, "tz", None) is not None:
        dt_idx = dt_idx.tz_localize(None)
    work = pd.DataFrame({"Close": close_s.values}, index=dt_idx)

    weekly_close = work["Close"].resample("W-FRI").last().dropna()
    w_frame = pd.DataFrame(index=weekly_close.index)
    w_frame["w_prev_close"] = weekly_close.shift(1).fillna(weekly_close)
    w_frame["rsi_14_w"] = _compute_wilder_rsi(weekly_close, period=14)
    for p in MA_PERIODS:
        w_ema = weekly_close.ewm(span=p, adjust=False).mean()
        w_sma = weekly_close.rolling(window=p, min_periods=p).mean()
        w_frame[f"w_ema_{p}"] = w_ema
        w_frame[f"w_sma_{p}"] = w_sma
        w_frame[f"w_prev_ema_{p}"] = w_ema.shift(1).fillna(w_ema)
        w_frame[f"w_prev_sma_{p}"] = w_sma.shift(1)

    # Monthly (1M) resampled month-end closes -> mapped back point-in-time to daily rows
    try:
        monthly_close = work["Close"].resample("ME").last().dropna()
    except ValueError:
        monthly_close = work["Close"].resample("M").last().dropna()
    m_frame = pd.DataFrame(index=monthly_close.index)
    m_frame["m_prev_close"] = monthly_close.shift(1).fillna(monthly_close)
    m_frame["rsi_14_m"] = _compute_wilder_rsi(monthly_close, period=14)
    for p in MA_PERIODS:
        m_ema = monthly_close.ewm(span=p, adjust=False).mean()
        m_sma = monthly_close.rolling(window=p, min_periods=p).mean()
        m_frame[f"m_ema_{p}"] = m_ema
        m_frame[f"m_sma_{p}"] = m_sma
        m_frame[f"m_prev_ema_{p}"] = m_ema.shift(1).fillna(m_ema)
        m_frame[f"m_prev_sma_{p}"] = m_sma.shift(1)

    # Align completed/current weekly & monthly indicators onto daily index via forward-fill
    aligned_w = w_frame.reindex(work.index, method="ffill")
    aligned_m = m_frame.reindex(work.index, method="ffill")

    for col in aligned_w.columns:
        df[col] = aligned_w[col].values
    for col in aligned_m.columns:
        df[col] = aligned_m[col].values

    return df


def prefilter_candidates(
    daily_data: Dict[str, pd.DataFrame],
    backtest_days: int = 504,
    vol_mult_min: float = 1.15,
    ema_vol30_min: float = 10000.0,
    pct_gain_min: float = 1.5,
    close_min: float = 1.0,
    turnover_min: float = 2_000_000.0,
) -> Dict[str, pd.DataFrame]:
    """
    [3/5] Computes technical indicators across the full history and keeps only
    symbols that triggered at least once within the last `backtest_days` window.
    """
    print(f"[3/5] Evaluating breakout rules & indicators across last {backtest_days} trading days...")
    candidates: Dict[str, pd.DataFrame] = {}
    sample_err: Optional[str] = None

    for sym, raw_df in daily_data.items():
        try:
            df = raw_df.copy()
            prev_c = df["Close"].shift(1)
            df["pct_chg"] = ((df["Close"] - prev_c) / prev_c) * 100.0
            df["ema_vol_20"] = df["Volume"].ewm(span=20, adjust=False).mean()
            df["ema_vol_30"] = df["Volume"].ewm(span=30, adjust=False).mean()
            df["sma_vol_20"] = df["Volume"].rolling(window=20, min_periods=1).mean()
            df["vol_mult"] = df["Volume"] / df["ema_vol_20"].replace(0.0, np.nan)
            df["vwap"] = (df["High"] + df["Low"] + df["Close"]) / 3.0
            df["proxy_turnover"] = df["vwap"] * df["Volume"]

            df = _compute_point_in_time_mtf_mas(df)

            recent = df.tail(backtest_days).copy()
            recent["pre_pass"] = (
                (recent["vol_mult"] >= vol_mult_min)
                & (recent["ema_vol_30"] >= ema_vol30_min)
                & (recent["pct_chg"] >= pct_gain_min)
                & (recent["Close"] > close_min)
                & (recent["proxy_turnover"] >= turnover_min * 0.75)
            )

            if recent["pre_pass"].any():
                candidates[sym] = recent
        except Exception as exc:
            if sample_err is None:
                sample_err = f"{sym}: {exc}"
            continue

    if sample_err:
        print(f"      Note: skipped some symbols during indicator calc (e.g. {sample_err})")
    print(f"      Found {len(candidates):,} candidate symbols with at least 1 breakout trigger.")
    return candidates


def _extract_raw_num(val: Any) -> Optional[float]:
    if isinstance(val, dict):
        val = val.get("raw")
    try:
        if val is None or pd.isna(val):
            return None
        f = float(val)
        return f if math.isfinite(f) and f > 0 else None
    except Exception:
        return None


def _fetch_missing_mkt_cap(yf_session: YahooCrumbSession, sym: str) -> Optional[float]:
    """
    Lightweight fallback to resolve Market Cap only when v7 batch quote
    omitted it for a ticker.
    """
    time.sleep(random.uniform(0.08, 0.22))
    try:
        fi = getattr(yf.Ticker(sym), "fast_info", None)
        if fi is not None:
            cap = _extract_raw_num(getattr(fi, "market_cap", None))
            if cap is not None:
                return cap
    except Exception:
        pass

    payload = yf_session.get_json(
        f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{sym}",
        params={"modules": "price,summaryDetail"},
        max_retries=1,
    )
    res_list = (payload or {}).get("quoteSummary", {}).get("result", []) or []
    if res_list and isinstance(res_list[0], dict):
        res0 = res_list[0]
        return _extract_raw_num((res0.get("price") or {}).get("marketCap")) or _extract_raw_num(
            (res0.get("summaryDetail") or {}).get("marketCap")
        )
    return None


def _fetch_gics_sector_fast(yf_session: YahooCrumbSession, sym: str) -> str:
    """
    Resolves a qualified stock's true GICS sector using Yahoo's fast
    v1/finance/search endpoint first, falling back to assetProfile / get_info().
    """
    time.sleep(random.uniform(0.08, 0.22))
    try:
        search_url = "https://query1.finance.yahoo.com/v1/finance/search"
        search_params = {"q": sym, "quotesCount": 3, "newsCount": 0, "listsCount": 0}
        if yf_session._is_cffi:
            resp = yf_session.session.get(search_url, params=search_params, timeout=10)
        else:
            resp = yf_session.session.get(search_url, params=search_params, headers=BROWSER_HEADERS, timeout=10)
        if resp.status_code == 200:
            quotes = (resp.json() or {}).get("quotes", []) or []
            for q in quotes:
                if str(q.get("symbol", "")).upper() == sym:
                    sec_raw = str(q.get("sector") or q.get("sectorDisp") or q.get("sectorKey") or "").strip()
                    mapped = SECTOR_MAP.get(sec_raw, "")
                    if mapped:
                        return mapped
    except Exception:
        pass

    payload = yf_session.get_json(
        f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{sym}",
        params={"modules": "assetProfile"},
        max_retries=1,
    )
    res_list = (payload or {}).get("quoteSummary", {}).get("result", []) or []
    if res_list and isinstance(res_list[0], dict):
        prof = res_list[0].get("assetProfile") or {}
        sec_raw = str(prof.get("sector") or prof.get("sectorDisp") or prof.get("sectorKey") or "").strip()
        mapped = SECTOR_MAP.get(sec_raw, "")
        if mapped:
            return mapped

    try:
        info = yf.Ticker(sym).get_info() or {}
        sec_raw = str(info.get("sector") or info.get("sectorDisp") or info.get("sectorKey") or "").strip()
        mapped = SECTOR_MAP.get(sec_raw, "")
        if mapped:
            return mapped
    except Exception:
        pass

    return "technology"


def fetch_fundamentals_and_true_intraday_vwap(
    candidates: Dict[str, pd.DataFrame],
    min_mkt_cap_m: float = 150.0,
) -> Tuple[Dict[str, dict], Dict[str, Dict[str, float]]]:
    """
    [4/5 & 5/5] Resolves Market Cap first (discarding micro-caps immediately),
    then looks up true GICS Sectors only for stocks passing Market Cap > $150M,
    and computes true intraday VWAP from 5-minute bars.
    """
    cand_syms = list(candidates.keys())
    print(f"[4/5] Fetching Market Cap & Sector metadata for {len(cand_syms):,} pre-filtered symbols...")
    qualified_meta: Dict[str, dict] = {}
    if not cand_syms:
        return qualified_meta, {}

    yf_session = YahooCrumbSession()
    yf_session.refresh()
    resolved_quotes: Dict[str, dict] = {}

    # Stage 4A: Fast batch v7/quote lookup (100 tickers per call)
    batch_size = 100
    for b_idx in range(math.ceil(len(cand_syms) / batch_size)):
        chunk = cand_syms[b_idx * batch_size : (b_idx + 1) * batch_size]
        payload = yf_session.get_json(
            "https://query1.finance.yahoo.com/v7/finance/quote",
            params={
                "symbols": ",".join(chunk),
                "fields": "symbol,marketCap,sector,sectorDisp,sectorKey",
            },
            max_retries=2,
        )
        if not payload:
            payload = yf_session.get_json(
                "https://query2.finance.yahoo.com/v7/finance/quote",
                params={
                    "symbols": ",".join(chunk),
                    "fields": "symbol,marketCap,sector,sectorDisp,sectorKey",
                },
                max_retries=2,
            )
        results = (payload or {}).get("quoteResponse", {}).get("result", []) or []
        for item in results:
            sym = str(item.get("symbol", "")).upper()
            if sym:
                resolved_quotes[sym] = item
        time.sleep(0.3)

    need_cap_syms: List[str] = []
    need_sector_syms: List[str] = []

    for sym in cand_syms:
        q_item = resolved_quotes.get(sym, {})
        raw_cap = _extract_raw_num(q_item.get("marketCap"))
        raw_sector = str(
            q_item.get("sector")
            or q_item.get("sectorDisp")
            or q_item.get("sectorKey")
            or ""
        ).strip()
        sector_key = SECTOR_MAP.get(raw_sector, "")

        if raw_cap is not None:
            mkt_cap_m = _safe_float(raw_cap / 1_000_000.0, digits=1, default=0.0) or 0.0
            if mkt_cap_m <= min_mkt_cap_m:
                continue  # Immediately skip micro-caps without extra API calls
            qualified_meta[sym] = {"mktCapM": mkt_cap_m, "sector": sector_key}
            if not sector_key:
                need_sector_syms.append(sym)
        else:
            need_cap_syms.append(sym)

    # Stage 4B: Resolve missing Market Cap only for tickers omitted by v7/quote
    if need_cap_syms:
        print(f"      Checking Market Cap for {len(need_cap_syms):,} tickers omitted by batch quote...")
        session_pool = [yf_session]
        for _ in range(3):
            s_extra = YahooCrumbSession()
            s_extra.refresh()
            session_pool.append(s_extra)

        def _cap_worker(idx_and_sym: Tuple[int, str]) -> Tuple[str, Optional[float]]:
            idx_i, t_sym = idx_and_sym
            return t_sym, _fetch_missing_mkt_cap(session_pool[idx_i % len(session_pool)], t_sym)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(_cap_worker, (i, s)) for i, s in enumerate(need_cap_syms)]
            for fut in as_completed(futures):
                try:
                    t_sym, cap_val = fut.result()
                    if cap_val is not None:
                        mkt_cap_m = _safe_float(cap_val / 1_000_000.0, digits=1, default=0.0) or 0.0
                        if mkt_cap_m > min_mkt_cap_m:
                            qualified_meta[t_sym] = {"mktCapM": mkt_cap_m, "sector": ""}
                            need_sector_syms.append(t_sym)
                except Exception:
                    continue

    # Stage 4C: Resolve GICS Sector ONLY for stocks that passed Market Cap > $150M
    if need_sector_syms:
        print(f"      Resolving GICS Sector for {len(need_sector_syms):,} qualified stocks...")
        session_pool = [yf_session]
        for _ in range(3):
            s_extra = YahooCrumbSession()
            s_extra.refresh()
            session_pool.append(s_extra)

        def _sec_worker(idx_and_sym: Tuple[int, str]) -> Tuple[str, str]:
            idx_i, t_sym = idx_and_sym
            return t_sym, _fetch_gics_sector_fast(session_pool[idx_i % len(session_pool)], t_sym)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(_sec_worker, (i, s)) for i, s in enumerate(need_sector_syms)]
            for fut in as_completed(futures):
                try:
                    t_sym, sec_val = fut.result()
                    if t_sym in qualified_meta:
                        qualified_meta[t_sym]["sector"] = sec_val or "technology"
                except Exception:
                    continue

    for sym, meta in qualified_meta.items():
        if not meta.get("sector"):
            meta["sector"] = "technology"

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
            close_val = _safe_float(row["Close"], digits=2, default=0.0) or 0.0
            prev_close_val = _safe_float(row.get("prev_close", close_val), digits=2, default=close_val) or close_val
            w_prev_close_val = _safe_float(row.get("w_prev_close", prev_close_val), digits=2, default=prev_close_val) or prev_close_val
            m_prev_close_val = _safe_float(row.get("m_prev_close", prev_close_val), digits=2, default=prev_close_val) or prev_close_val

            # Pack [ema_5..200, sma_5..200, prevClose, prev_ema_5..200, prev_sma_5..200]
            # Note: SMA uses default=None when a newer IPO lacks full window history
            m1d = (
                [_safe_float(row.get(f"ema_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"sma_{p}"), digits=2, default=None) for p in MA_PERIODS]
                + [prev_close_val]
                + [_safe_float(row.get(f"prev_ema_{p}", prev_close_val), digits=2, default=prev_close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"prev_sma_{p}"), digits=2, default=None) for p in MA_PERIODS]
            )
            m1w = (
                [_safe_float(row.get(f"w_ema_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"w_sma_{p}"), digits=2, default=None) for p in MA_PERIODS]
                + [w_prev_close_val]
                + [_safe_float(row.get(f"w_prev_ema_{p}", w_prev_close_val), digits=2, default=w_prev_close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"w_prev_sma_{p}"), digits=2, default=None) for p in MA_PERIODS]
            )
            m1m = (
                [_safe_float(row.get(f"m_ema_{p}", close_val), digits=2, default=close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"m_sma_{p}"), digits=2, default=None) for p in MA_PERIODS]
                + [m_prev_close_val]
                + [_safe_float(row.get(f"m_prev_ema_{p}", m_prev_close_val), digits=2, default=m_prev_close_val) for p in MA_PERIODS]
                + [_safe_float(row.get(f"m_prev_sma_{p}"), digits=2, default=None) for p in MA_PERIODS]
            )

            history_by_date[d_str].append(
                {
                    "symbol": sym,
                    "name": name_lookup.get(sym, sym),
                    "exchange": exch_lookup.get(sym, "NASDAQ"),
                    "sector": meta["sector"],
                    "price": close_val,
                    "intradayVwap": _safe_float(row["final_vwap"], digits=2, default=0.0) or 0.0,
                    "pctChange": _safe_float(row["pct_chg"], digits=2, default=0.0) or 0.0,
                    "volume": _safe_int(row["Volume"], default=0),
                    "emaVol30": _safe_int(row["ema_vol_30"], default=0),
                    "volMult": _safe_float(row["vol_mult"], digits=2, default=0.0) or 0.0,
                    "mktCapM": _safe_float(meta["mktCapM"], digits=1, default=0.0) or 0.0,
                    "turnover": day_turnover,
                    "turnover20d": avg_turnover_20d,
                    "rsi14W": _safe_float(row.get("rsi_14_w", 50.0), digits=1, default=50.0) or 50.0,
                    "rsi14M": _safe_float(row.get("rsi_14_m", 50.0), digits=1, default=50.0) or 50.0,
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
                        "o": _safe_float(r["Open"], digits=2, default=0.0) or 0.0,
                        "h": _safe_float(r["High"], digits=2, default=0.0) or 0.0,
                        "l": _safe_float(r["Low"], digits=2, default=0.0) or 0.0,
                        "c": _safe_float(r["Close"], digits=2, default=0.0) or 0.0,
                        "v": _safe_int(r["Volume"], default=0),
                        "vwap": _safe_float(v_val, digits=2, default=0.0) or 0.0,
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

    total_matches = sum(len(d.get("stocks", [])) for d in payload.get("history", []))
    if not payload.get("history") or total_matches == 0:
        raise RuntimeError(
            f"Aborting write: generated 0 backtest records "
            f"(universe={len(universe)}, daily={len(daily_data)}, "
            f"candidates={len(candidates)}, qualified={len(qualified_meta)}). "
            f"Existing {args.output} was left untouched."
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
