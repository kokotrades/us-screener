"""
US Market EOD & Dollar Turnover (Price x Volume) Screener Data Generator
========================================================================
Fetches All US Equities & ADRs (NYSE, NASDAQ, NYSE American/AMEX, CBOE & OTC),
filters out ETFs, closed-end funds, mutual funds, SPAC warrants/units/rights
& preferreds, resolves Market Cap & true GICS Sectors in bulk FIRST (before
downloading OHLCV bars so GitHub cloud IPs do not get rate-limited with
HTTP 429), validates latest-session bar completeness with spot-check health
logs, computes Dollar Turnover (Close x Volume), Daily/Weekly/Monthly Moving
Averages (EMA & SMA) with zero look-ahead bias, Weekly/Monthly Wilder RSI(14),
and exports `us_eod_data.json` for the web dashboard.

Requirements:
    pip install --upgrade yfinance curl_cffi pandas numpy requests

Usage:
    python fetch_us_eod.py
    python fetch_us_eod.py --output us_eod_data.json --days 504
"""

import argparse
import io
import json
import math
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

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
    "Health Care": "healthcare",
    "Financial Services": "financials",
    "financial-services": "financials",
    "Financial": "financials",
    "Finance": "financials",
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
    "Telecommunications": "communication services",
    "Energy": "energy",
    "energy": "energy",
    "Consumer Defensive": "consumer staples",
    "consumer-defensive": "consumer staples",
    "Consumer Staples": "consumer staples",
    "consumer staples": "consumer staples",
    "Consumer Services": "consumer discretionary",
    "Consumer Non-Durables": "consumer staples",
    "Consumer Durables": "consumer discretionary",
    "Capital Goods": "industrials",
    "Transportation": "industrials",
    "Public Utilities": "utilities",
    "Basic Industries": "materials",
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

# Exact Yahoo Finance EquityQuery sector names mapped to dashboard sector keys.
# Querying one sector at a time guarantees true GICS sector assignment even when
# screener quote objects omit the "sector" field.
YAHOO_SECTOR_QUERIES: List[Tuple[str, str]] = [
    ("Basic Materials", "materials"),
    ("Communication Services", "communication services"),
    ("Consumer Cyclical", "consumer discretionary"),
    ("Consumer Defensive", "consumer staples"),
    ("Energy", "energy"),
    ("Financial Services", "financials"),
    ("Healthcare", "healthcare"),
    ("Industrials", "industrials"),
    ("Real Estate", "real estate"),
    ("Technology", "technology"),
    ("Utilities", "utilities"),
]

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

# Explicit hyphenated derivative suffixes (keeps common share classes -A, -B, -C, -D like BRK-B)
DERIVATIVE_SUFFIX_RE = re.compile(
    r"-(?:WT|WTA|WTB|WS|W|UN|U|RT|R|PR|P|P[A-Z]|PR[A-Z])$"
)

# Word-boundary regex for non-common-stock listings in NASDAQ Trader Security Name
# (safely preserves operating companies like "United Rentals", "Realty Income", REITs, and ADRs)
NON_EQUITY_NAME_RE = re.compile(
    r"\b(warrants?|rights?|units?|preferred|preference|debentures?|etns?|"
    r"exchange[\s-]traded|subordinated notes|senior notes|notes due|"
    r"depositary shares? representing|closed[\s-]end|income fund|bond fund|"
    r"equity income fund|buy[\s-]write|dividend income fund)\b",
    re.IGNORECASE,
)


def _log(msg: str) -> None:
    """Prints progress immediately so GitHub Actions logs stream live."""
    print(msg, flush=True)


class YahooCrumbSession:
    """
    Maintains an authenticated Yahoo Finance cookie + crumb session for
    v1 screener POST requests and v1 search lookups using Chrome TLS impersonation.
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
                if (
                    r.status_code == 200
                    and txt
                    and "Too Many Requests" not in txt
                    and "<html" not in txt.lower()
                ):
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
                    time.sleep(2.0 * (attempt + 1) + random.uniform(0.3, 1.0))
                    self.refresh()
            except Exception:
                time.sleep(0.8 * (attempt + 1))
        return None

    def post_json(
        self,
        url: str,
        body: dict,
        params: Optional[dict] = None,
        max_retries: int = 3,
    ) -> Optional[dict]:
        if not self.crumb:
            self.refresh()
        base_params = dict(params or {})
        for attempt in range(max_retries):
            req_params = dict(base_params)
            if self.crumb:
                req_params["crumb"] = self.crumb
            try:
                if self._is_cffi:
                    resp = self.session.post(url, params=req_params, json=body, timeout=15)
                else:
                    resp = self.session.post(
                        url,
                        params=req_params,
                        json=body,
                        headers=BROWSER_HEADERS,
                        timeout=15,
                    )

                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code in (401, 403):
                    self.refresh()
                elif resp.status_code == 429:
                    time.sleep(2.5 * (attempt + 1) + random.uniform(0.4, 1.2))
                    self.refresh()
            except Exception:
                time.sleep(0.9 * (attempt + 1))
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


def _extract_raw_num(val: Any) -> Optional[float]:
    """
    Safely parses numeric values from Yahoo dicts ({'raw': 123}), formatted
    NASDAQ strings ('$1,234,567'), or plain ints/floats.
    """
    if val is None:
        return None
    if isinstance(val, dict):
        val = val.get("raw")
        if val is None:
            return None
    if isinstance(val, (int, float, np.number)):
        f = float(val)
        return f if math.isfinite(f) and f > 0 else None
    s = str(val).strip().replace("$", "").replace(",", "")
    if not s or s.upper() in ("N/A", "NA", "NONE", "-", "NULL"):
        return None
    mult = 1.0
    if s[-1:].upper() == "T":
        mult = 1_000_000_000_000.0
        s = s[:-1]
    elif s[-1:].upper() == "B":
        mult = 1_000_000_000.0
        s = s[:-1]
    elif s[-1:].upper() == "M":
        mult = 1_000_000.0
        s = s[:-1]
    elif s[-1:].upper() == "K":
        mult = 1_000.0
        s = s[:-1]
    try:
        f = float(s) * mult
        return f if math.isfinite(f) and f > 0 else None
    except Exception:
        return None


def _normalize_exchange(raw_exch: str) -> str:
    ex = str(raw_exch or "").strip().upper()
    if ex in ("NYQ", "NYSE", "N", "P", "PCX"):
        return "NYSE"
    if ex in ("NMS", "NGM", "NCM", "NAS", "NASDAQ"):
        return "NASDAQ"
    if ex in ("ASE", "AMEX", "A", "NYSE AMERICAN", "NYSE MKT"):
        return "AMEX"
    if ex in ("BATS", "BTS", "CBOE", "CBOE BZX", "Z"):
        return "CBOE"
    if "OTC" in ex or ex in ("PNK", "OQX", "OQB", "OEM"):
        return "OTC"
    return ex if ex else "OTC"


def _is_valid_equity_ticker(sym: str) -> bool:
    """
    Validates ticker format and filters out hyphenated derivatives
    (warrants, units, rights, preferreds) and 5-letter FINRA mutual funds (*X).
    Keeps all valid common stocks, share classes (-A/-B/-C/-D), and ADRs (*Y/*F).
    """
    if not sym or len(sym) > 7:
        return False
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ-")
    if not all(ch in allowed for ch in sym):
        return False
    if DERIVATIVE_SUFFIX_RE.search(sym):
        return False
    # FINRA strictly reserves 5-letter symbols ending in 'X' for US mutual funds
    if len(sym) == 5 and sym.isalpha() and sym.endswith("X"):
        return False
    return True


def fetch_us_common_stocks(max_symbols: int = 0) -> Tuple[pd.DataFrame, Set[str]]:
    """
    [1/4] Builds the complete active US equity & ADR directory (NYSE, NASDAQ,
    AMEX, CBOE, OTC & ADRs), reading NASDAQ Trader FIRST to build an exact
    blacklist of ETFs, closed-end funds, Test Issues, Warrants, Units, Rights,
    and Preferreds so they are also removed from SEC EDGAR (preventing 429 bans).
    """
    _log("[1/4] Fetching clean US Equities & ADRs directory (excluding ETFs/CEFs/warrants/funds)...")
    records: List[dict] = []
    seen_syms: Set[str] = set()
    non_equity_blacklist: Set[str] = set()
    skipped_etf_or_deriv = 0

    # Step 1A: NASDAQ Trader directories FIRST (contains explicit ETF flag & Security Name)
    nasdaq_urls = [
        ("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt", True),
        ("https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt", False),
    ]
    exch_code_map = {"N": "NYSE", "A": "AMEX", "P": "NYSE", "Z": "CBOE", "V": "IEX"}

    for url, is_nasdaq in nasdaq_urls:
        try:
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=20)
            r.raise_for_status()
            df_dir = pd.read_csv(io.StringIO(r.text), sep="|", on_bad_lines="skip")
            sym_col = "Symbol" if is_nasdaq else "ACT Symbol"
            if sym_col not in df_dir.columns:
                continue

            for _, row in df_dir.iterrows():
                raw_sym = str(row.get(sym_col, "")).strip().upper()
                if not raw_sym or "FILE CREATION TIME" in raw_sym or raw_sym == "NAN":
                    continue
                sym = raw_sym.replace(".", "-")
                is_etf = str(row.get("ETF", "N")).strip().upper() == "Y"
                is_test = str(row.get("Test Issue", "N")).strip().upper() == "Y"
                is_nextshares = str(row.get("NextShares", "N")).strip().upper() == "Y"
                sec_name = str(row.get("Security Name", "")).strip()

                if (
                    is_etf
                    or is_test
                    or is_nextshares
                    or not _is_valid_equity_ticker(sym)
                    or bool(NON_EQUITY_NAME_RE.search(sec_name))
                ):
                    non_equity_blacklist.add(sym)
                    skipped_etf_or_deriv += 1
                    continue

                if sym in seen_syms:
                    continue
                exch = "NASDAQ" if is_nasdaq else exch_code_map.get(
                    str(row.get("Exchange", "")).strip().upper(), "NYSE"
                )
                if exch not in ("NYSE", "NASDAQ", "AMEX", "CBOE", "OTC"):
                    exch = "NYSE"
                clean_name = sec_name.split(" - ")[0].strip() or sym
                seen_syms.add(sym)
                records.append({"Symbol": sym, "CleanName": clean_name, "Exchange": exch})
        except Exception as exc:
            _log(f"      Warning: NASDAQ Trader lookup skipped ({exc})")

    # Step 1B: SEC EDGAR company_tickers_exchange.json (adds OTC, ADRs & any missed listings)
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
            if not _is_valid_equity_ticker(sym) or sym in non_equity_blacklist or sym in seen_syms:
                continue
            exch = _normalize_exchange(r[idx_exch])
            if exch not in ("NYSE", "NASDAQ", "AMEX", "CBOE", "OTC"):
                continue
            clean_name = str(r[idx_name] or sym).strip()
            if NON_EQUITY_NAME_RE.search(clean_name):
                non_equity_blacklist.add(sym)
                skipped_etf_or_deriv += 1
                continue
            seen_syms.add(sym)
            records.append({"Symbol": sym, "CleanName": clean_name, "Exchange": exch})
    except Exception as exc:
        _log(f"      Warning: SEC EDGAR directory lookup failed ({exc}); using NASDAQ Trader entries.")

    universe = pd.DataFrame(records)
    if universe.empty:
        raise RuntimeError("Unable to retrieve US stock ticker universe from NASDAQ Trader or SEC EDGAR.")

    if max_symbols and max_symbols > 0:
        universe = universe.head(max_symbols).copy()

    exch_summary = universe["Exchange"].value_counts().to_dict()
    _log(
        f"      Loaded {len(universe):,} clean US equities & ADRs "
        f"(excluded {skipped_etf_or_deriv:,} ETFs/CEFs/warrants/units/rights/preferreds/funds)."
    )
    _log(f"      Exchanges: {exch_summary}")
    return universe, non_equity_blacklist


def _build_yf_sector_query_dict(
    yahoo_sector: str,
    low_cap: int,
    high_cap: Optional[int] = None,
) -> dict:
    operands: List[dict] = [
        {"operator": "EQ", "operands": ["region", "us"]},
        {"operator": "EQ", "operands": ["sector", yahoo_sector]},
        {"operator": "GTE", "operands": ["intradaymarketcap", low_cap]},
    ]
    if high_cap is not None:
        operands.append({"operator": "LT", "operands": ["intradaymarketcap", high_cap]})
    return {"operator": "AND", "operands": operands}


def _build_yf_sector_equity_query(
    yahoo_sector: str,
    low_cap: int,
    high_cap: Optional[int] = None,
):
    operands = [
        yf.EquityQuery("eq", ["region", "us"]),
        yf.EquityQuery("eq", ["sector", yahoo_sector]),
        yf.EquityQuery("gte", ["intradaymarketcap", low_cap]),
    ]
    if high_cap is not None:
        operands.append(yf.EquityQuery("lt", ["intradaymarketcap", high_cap]))
    return yf.EquityQuery("and", operands)


def _run_yf_screen_page(
    yahoo_sector: str,
    low_cap: int,
    high_cap: Optional[int],
    offset: int,
    page_size: int,
    yahoo_sess: YahooCrumbSession,
) -> Tuple[Optional[List[dict]], Optional[int]]:
    """
    Runs a single paginated Yahoo screener query via yf.screen() first, then
    falls back to direct authenticated POST on query2/query1 via curl_cffi.
    """
    if hasattr(yf, "EquityQuery") and hasattr(yf, "screen"):
        try:
            eq_query = _build_yf_sector_equity_query(yahoo_sector, low_cap, high_cap)
            for attempt in range(2):
                try:
                    try:
                        res = yf.screen(
                            eq_query,
                            offset=offset,
                            size=page_size,
                            sortField="intradaymarketcap",
                            sortAsc=False,
                        )
                    except TypeError:
                        try:
                            res = yf.screen(eq_query, offset=offset, size=page_size)
                        except TypeError:
                            res = yf.screen(eq_query, offset=offset, count=page_size)
                    if isinstance(res, dict) and res.get("quotes") is not None:
                        quotes = res.get("quotes") or []
                        total_val = res.get("total")
                        return quotes, int(total_val) if isinstance(total_val, (int, float)) else None
                except Exception:
                    time.sleep(1.0 * (attempt + 1))
        except Exception:
            pass

    body = {
        "offset": offset,
        "size": page_size,
        "sortField": "intradaymarketcap",
        "sortType": "DESC",
        "quoteType": "EQUITY",
        "query": _build_yf_sector_query_dict(yahoo_sector, low_cap, high_cap),
        "userId": "",
        "userIdType": "guid",
    }
    params = {"corsDomain": "finance.yahoo.com", "formatted": "false", "lang": "en-US", "region": "US"}
    for host in ("query2.finance.yahoo.com", "query1.finance.yahoo.com"):
        resp = yahoo_sess.post_json(f"https://{host}/v1/finance/screener", body=body, params=params, max_retries=2)
        results = ((resp or {}).get("finance") or {}).get("result") or []
        if results and isinstance(results[0], dict):
            quotes = results[0].get("quotes") or []
            total_val = results[0].get("total")
            return quotes, int(total_val) if isinstance(total_val, (int, float)) else None

    return None, None


def _fetch_sector_band_quotes(
    yahoo_sector: str,
    dash_sector: str,
    low_cap: int,
    high_cap: Optional[int],
    floor_mkt_cap_m: float,
    yahoo_sess: YahooCrumbSession,
    non_equity_blacklist: Set[str],
    bulk_meta: Dict[str, dict],
) -> Tuple[int, Optional[int]]:
    """
    Paginates through a single Yahoo sector + Market Cap range and records
    every qualifying equity under its exact GICS sector key.
    """
    offset = 0
    page_size = 250
    total_available: Optional[int] = None
    seen_in_band: Set[str] = set()

    while offset < 10000:
        quotes, page_total = _run_yf_screen_page(
            yahoo_sector=yahoo_sector,
            low_cap=low_cap,
            high_cap=high_cap,
            offset=offset,
            page_size=page_size,
            yahoo_sess=yahoo_sess,
        )
        if quotes is None or not quotes:
            break

        if total_available is None and page_total is not None:
            total_available = page_total

        new_in_page = 0
        for q in quotes:
            qtype = str(q.get("quoteType") or "EQUITY").strip().upper()
            if qtype and qtype != "EQUITY":
                continue
            sym = str(q.get("symbol", "")).strip().upper().replace(".", "-")
            if not sym:
                continue
            if sym not in seen_in_band:
                seen_in_band.add(sym)
                new_in_page += 1
            if sym in non_equity_blacklist or not _is_valid_equity_ticker(sym):
                continue

            raw_cap = _extract_raw_num(
                q.get("marketCap") or q.get("intradaymarketcap") or q.get("lastCloseMarketCap")
            )
            if raw_cap is None:
                continue
            mkt_cap_m = _safe_float(raw_cap / 1_000_000.0, digits=1, default=0.0) or 0.0
            if mkt_cap_m < floor_mkt_cap_m:
                continue

            raw_sector = str(
                q.get("sector") or q.get("sectorDisp") or q.get("sectorKey") or ""
            ).strip()
            # Always trust the queried Yahoo sector when quote omits "sector"
            sec_key = SECTOR_MAP.get(raw_sector, dash_sector)
            name = str(q.get("shortName") or q.get("longName") or sym).strip()
            exch = _normalize_exchange(q.get("exchange") or q.get("fullExchangeName") or "")

            bulk_meta[sym] = {
                "mktCapM": mkt_cap_m,
                "sector": sec_key,
                "name": name,
                "exchange": exch,
            }

        # Guard against Yahoo ignoring offset and repeating page 0
        if new_in_page == 0:
            break

        offset += len(quotes)
        if total_available is not None and offset >= total_available:
            break
        if len(quotes) < page_size:
            break
        time.sleep(0.35 + random.uniform(0.05, 0.25))

    return len(seen_in_band), total_available


def _bulk_fetch_yf_screener_meta(
    floor_mkt_cap_m: float,
    yahoo_sess: YahooCrumbSession,
    non_equity_blacklist: Set[str],
) -> Dict[str, dict]:
    """
    Fetches Market Cap & true GICS Sector across all 11 Yahoo Finance sectors
    with automatic Market Cap band splitting if Yahoo caps pagination.
    """
    bulk_meta: Dict[str, dict] = {}
    min_cap_dollars = int(max(1.0, floor_mkt_cap_m) * 1_000_000)

    cap_bands: List[Tuple[int, Optional[int]]] = [
        (250_000_000, 600_000_000),
        (600_000_000, 1_200_000_000),
        (1_200_000_000, 2_500_000_000),
        (2_500_000_000, 5_000_000_000),
        (5_000_000_000, 12_000_000_000),
        (12_000_000_000, 30_000_000_000),
        (30_000_000_000, 100_000_000_000),
        (100_000_000_000, None),
    ]
    if min_cap_dollars < 250_000_000:
        cap_bands.insert(0, (min_cap_dollars, 250_000_000))

    for yahoo_sector, dash_sector in YAHOO_SECTOR_QUERIES:
        before_syms = set(bulk_meta.keys())
        fetched_cnt, total_avail = _fetch_sector_band_quotes(
            yahoo_sector=yahoo_sector,
            dash_sector=dash_sector,
            low_cap=min_cap_dollars,
            high_cap=None,
            floor_mkt_cap_m=floor_mkt_cap_m,
            yahoo_sess=yahoo_sess,
            non_equity_blacklist=non_equity_blacklist,
            bulk_meta=bulk_meta,
        )

        # If Yahoo truncated pagination on a large sector, sweep Market Cap bands
        if total_avail is not None and fetched_cnt < total_avail:
            _log(
                f"      [Sector] {yahoo_sector}: {fetched_cnt}/{total_avail} on single sweep; "
                f"splitting by Market Cap bands..."
            )
            for b_low, b_high in cap_bands:
                if b_high is not None and b_high <= min_cap_dollars:
                    continue
                eff_low = max(b_low, min_cap_dollars)
                _fetch_sector_band_quotes(
                    yahoo_sector=yahoo_sector,
                    dash_sector=dash_sector,
                    low_cap=eff_low,
                    high_cap=b_high,
                    floor_mkt_cap_m=floor_mkt_cap_m,
                    yahoo_sess=yahoo_sess,
                    non_equity_blacklist=non_equity_blacklist,
                    bulk_meta=bulk_meta,
                )
                time.sleep(0.2)

        sec_added = len(set(bulk_meta.keys()) - before_syms)
        _log(f"      [Sector] {yahoo_sector}: {sec_added:,} equities >= ${floor_mkt_cap_m:.0f}M")
        time.sleep(0.25)

    return bulk_meta


def _bulk_fetch_nasdaq_screener_meta(
    floor_mkt_cap_m: float,
    non_equity_blacklist: Set[str],
) -> Dict[str, dict]:
    """
    Secondary bulk directory from NASDAQ's public screener table (1 HTTP call)
    with a short 12s timeout so Akamai cloud-IP timeouts never stall the run.
    """
    nasdaq_meta: Dict[str, dict] = {}
    headers = {
        **BROWSER_HEADERS,
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/market-activity/stocks/screener",
    }
    url = "https://api.nasdaq.com/api/screener/stocks"
    params = {"tableonly": "true", "limit": "25000", "download": "true"}
    try:
        if cffi_requests is not None:
            resp = cffi_requests.get(url, params=params, headers=headers, impersonate="chrome", timeout=12)
        else:
            resp = requests.get(url, params=params, headers=headers, timeout=12)
        if resp.status_code != 200:
            _log(f"      Note: NASDAQ screener returned HTTP {resp.status_code}; relying on Yahoo sector screener.")
            return nasdaq_meta
        payload = resp.json()
        rows = (((payload or {}).get("data") or {}).get("rows")) or []
        for row in rows:
            sym = str(row.get("symbol", "")).strip().upper().replace(".", "-")
            if not sym or sym in non_equity_blacklist or not _is_valid_equity_ticker(sym):
                continue
            raw_cap = _extract_raw_num(row.get("marketCap"))
            if raw_cap is None:
                continue
            mkt_cap_m = _safe_float(raw_cap / 1_000_000.0, digits=1, default=0.0) or 0.0
            if mkt_cap_m < floor_mkt_cap_m:
                continue
            raw_sector = str(row.get("sector") or "").strip()
            sec_key = SECTOR_MAP.get(raw_sector, "")
            name = str(row.get("name") or sym).strip()
            nasdaq_meta[sym] = {"mktCapM": mkt_cap_m, "sector": sec_key, "name": name, "exchange": ""}
    except Exception as exc:
        _log(f"      Note: NASDAQ screener supplement skipped ({exc})")
    return nasdaq_meta


def fetch_bulk_market_cap_and_sectors(
    min_mkt_cap_m: float,
    non_equity_blacklist: Set[str],
    yahoo_sess: YahooCrumbSession,
) -> Tuple[Dict[str, dict], bool]:
    """
    [2/4] Runs FIRST while the GitHub Actions IP is completely fresh (before
    heavy OHLCV batch downloads!). Collects true Market Cap & GICS Sector across
    all 11 sectors for every US stock & ADR above a slight 15% safety buffer
    below min_mkt_cap_m (e.g., >= $255M when --min-mkt-cap is $300M).
    """
    floor_mkt_cap_m = max(1.0, min_mkt_cap_m * 0.85)
    _log(
        f"[2/4] Pre-fetching Market Cap & true GICS Sectors across all 11 sectors "
        f"(fresh IP, buffer >= ${floor_mkt_cap_m:.0f}M)..."
    )

    bulk_meta = _bulk_fetch_yf_screener_meta(
        floor_mkt_cap_m=floor_mkt_cap_m,
        yahoo_sess=yahoo_sess,
        non_equity_blacklist=non_equity_blacklist,
    )
    distinct_sectors = {m["sector"] for m in bulk_meta.values() if m.get("sector")}
    _log(
        f"      Bulk Yahoo 11-sector screener returned {len(bulk_meta):,} US equities "
        f"across {len(distinct_sectors)} sectors."
    )

    # Supplement with NASDAQ Screener directory if accessible
    nasdaq_meta = _bulk_fetch_nasdaq_screener_meta(
        floor_mkt_cap_m=floor_mkt_cap_m,
        non_equity_blacklist=non_equity_blacklist,
    )
    if nasdaq_meta:
        _log(f"      NASDAQ screener supplement returned {len(nasdaq_meta):,} equities.")
        for sym, info in nasdaq_meta.items():
            if sym not in bulk_meta:
                bulk_meta[sym] = info
            elif not bulk_meta[sym].get("sector") and info.get("sector"):
                bulk_meta[sym]["sector"] = info["sector"]

    bulk_ok = len(bulk_meta) >= 1000 and len({m["sector"] for m in bulk_meta.values() if m.get("sector")}) >= 8
    return bulk_meta, bulk_ok


def _extract_ticker_df(raw_df: pd.DataFrame, sym: str, batch_len: int) -> Optional[pd.DataFrame]:
    """Extracts a clean, tz-naive OHLCV DataFrame for one ticker from yf.download output."""
    if raw_df is None or raw_df.empty:
        return None

    try:
        if isinstance(raw_df.columns, pd.MultiIndex):
            lvl0 = raw_df.columns.get_level_values(0)
            lvl1 = raw_df.columns.get_level_values(1)
            if sym in lvl0:
                sub = raw_df[sym].copy()
            elif sym in lvl1:
                sub = raw_df.xs(sym, axis=1, level=1).copy()
            else:
                return None
        else:
            if batch_len != 1:
                return None
            sub = raw_df.copy()

        # Deduplicate columns if any
        sub = sub.loc[:, ~sub.columns.duplicated()].copy()
        needed = ["Open", "High", "Low", "Close", "Volume"]
        if not all(col in sub.columns for col in needed):
            return None

        sub = sub[needed].copy()
        for col in needed:
            sub[col] = pd.to_numeric(sub[col], errors="coerce")

        sub = sub.dropna(subset=["Close", "Volume"])
        sub = sub[(sub["Close"] > 0) & (sub["Volume"] >= 0)]
        if len(sub) < 25:
            return None

        idx = pd.to_datetime(sub.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        sub.index = idx.normalize()
        sub = sub[~sub.index.duplicated(keep="last")].sort_index()
        return sub if len(sub) >= 25 else None
    except Exception:
        return None


def _download_yf_with_retry(
    tickers: List[str],
    period: str = "10y",
    interval: str = "1d",
    max_retries: int = 3,
    use_threads: bool = True,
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
                progress=False,
                threads=use_threads if attempt == 0 else False,
            )
            if df is not None and not df.empty:
                return df
        except Exception:
            pass
        sleep_s = (8.0 * (attempt + 1)) + random.uniform(1.0, 3.0)
        time.sleep(sleep_s)
    return pd.DataFrame()


def download_daily_ohlcv_batched(
    symbols: List[str],
    batch_size: int = 100,
    period: str = "10y",
) -> Dict[str, pd.DataFrame]:
    """
    [3/4] Downloads 10 years of regular-session daily OHLCV bars in polite
    batches (100 tickers/batch with jitter pauses & complete missing-ticker
    retry with zero dead zone) so Yahoo Finance does not trigger HTTP 429 bans.
    """
    total = len(symbols)
    batches = [symbols[i : i + batch_size] for i in range(0, total, batch_size)]
    daily_data: Dict[str, pd.DataFrame] = {}

    _log(
        f"[3/4] Downloading {period} daily OHLCV in {len(batches)} polite batches "
        f"({total:,} symbols, {batch_size}/batch)..."
    )

    for b_idx, batch in enumerate(batches, start=1):
        raw_df = _download_yf_with_retry(
            batch, period=period, interval="1d", max_retries=3, use_threads=True
        )
        batch_ok = 0
        missing_in_batch: List[str] = []

        for sym in batch:
            sub = _extract_ticker_df(raw_df, sym, len(batch))
            if sub is not None:
                daily_data[sym] = sub
                batch_ok += 1
            else:
                missing_in_batch.append(sym)

        # Retry missing tickers if a batch hit a transient 429 drop (>55% missing),
        # or sequentially in chunks of 25 for ANY smaller count (no 26-55 dead zone).
        if len(batch) >= 20 and batch_ok < len(batch) * 0.45 and missing_in_batch:
            _log(
                f"      Batch {b_idx}/{len(batches)} returned only {batch_ok}/{len(batch)}; "
                f"cooling down 15s and retrying sequentially..."
            )
            time.sleep(15.0 + random.uniform(1.0, 4.0))
            for sub_i in range(0, len(missing_in_batch), 25):
                sub_chunk = missing_in_batch[sub_i : sub_i + 25]
                retry_df = _download_yf_with_retry(
                    sub_chunk, period=period, interval="1d", max_retries=2, use_threads=False
                )
                for sym in sub_chunk:
                    sub = _extract_ticker_df(retry_df, sym, len(sub_chunk))
                    if sub is not None:
                        daily_data[sym] = sub
                time.sleep(1.5)
        elif missing_in_batch:
            time.sleep(2.0 + random.uniform(0.3, 0.9))
            recovered = 0
            for sub_i in range(0, len(missing_in_batch), 25):
                sub_chunk = missing_in_batch[sub_i : sub_i + 25]
                retry_df = _download_yf_with_retry(
                    sub_chunk, period=period, interval="1d", max_retries=1, use_threads=False
                )
                for sym in sub_chunk:
                    sub = _extract_ticker_df(retry_df, sym, len(sub_chunk))
                    if sub is not None:
                        daily_data[sym] = sub
                        recovered += 1
                if sub_i + 25 < len(missing_in_batch):
                    time.sleep(1.0)
            if recovered > 0:
                _log(
                    f"      Batch {b_idx}/{len(batches)} recovered "
                    f"{recovered}/{len(missing_in_batch)} missing ticker(s)."
                )

        if b_idx % 5 == 0 or b_idx == len(batches):
            _log(f"      Batch {b_idx}/{len(batches)} complete ({len(daily_data):,} active stocks)...")

        if b_idx < len(batches):
            time.sleep(1.2 + random.uniform(0.2, 0.8))

    return daily_data


def _log_spot_checks(
    daily_data: Dict[str, pd.DataFrame],
    bulk_meta: Dict[str, dict],
    spot_tickers: Tuple[str, ...] = ("GNRC", "MAAS", "RPD", "TPR", "LVS", "ETJ", "NVDA"),
) -> None:
    """Prints raw last-bar OHLCV and baseline metrics for reference tickers."""
    _log("      [Health] Spot-check of last downloaded bar per ticker:")
    for sym in spot_tickers:
        b_info = bulk_meta.get(sym)
        cap_str = f"${b_info['mktCapM']:.0f}M" if b_info else "NOT_IN_BULK"
        sec_str = (b_info.get("sector") or "blank") if b_info else "-"
        df = daily_data.get(sym)
        if df is None or df.empty:
            _log(f"        {sym:5s}: NO_OHLCV (bulk_cap={cap_str}, sec={sec_str})")
            continue
        last_dt = pd.Timestamp(df.index[-1]).strftime("%Y-%m-%d")
        last_c = float(df["Close"].iloc[-1])
        last_v = int(round(float(df["Volume"].iloc[-1])))
        if len(df) >= 2:
            prev_c = float(df["Close"].iloc[-2])
            pct = ((last_c - prev_c) / prev_c) * 100.0 if prev_c > 0 else 0.0
            prior_20 = float(df["Volume"].iloc[:-1].tail(20).mean())
            vm = (last_v / prior_20) if prior_20 > 0 else 0.0
        else:
            prev_c = last_c
            pct = 0.0
            prior_20 = 0.0
            vm = 0.0
        turn_m = (last_c * last_v) / 1_000_000.0
        _log(
            f"        {sym:5s}: last={last_dt} C=${last_c:.2f} (prev=${prev_c:.2f}, {pct:+.2f}%) "
            f"V={last_v:,} (p20={prior_20:,.0f}, {vm:.2f}x) Turn=${turn_m:.2f}M "
            f"Cap={cap_str} Sec={sec_str}"
        )


def inspect_and_guard_latest_session(
    daily_data: Dict[str, pd.DataFrame],
    bulk_meta: Dict[str, dict],
    allow_partial: bool = False,
) -> Optional[str]:
    """
    Logs coverage of the 3 most recent trading dates in `daily_data` and
    spot-checks reference tickers. If Yahoo Finance has only published a
    partial/placeholder newest session (< 25% of the prior day's active
    Volume > 0 count), strips that incomplete date in-place so the dashboard
    is not overwritten with a bogus 1-stock 'Auto-Synced' day.
    """
    if not daily_data:
        return None

    date_present: Dict[str, int] = {}
    date_pos_vol: Dict[str, int] = {}
    for df in daily_data.values():
        if df.empty:
            continue
        tail = df.tail(5)
        for dt, vol_val in zip(tail.index, tail["Volume"].to_numpy(dtype=float)):
            d_str = pd.Timestamp(dt).strftime("%Y-%m-%d")
            date_present[d_str] = date_present.get(d_str, 0) + 1
            if math.isfinite(vol_val) and vol_val > 0:
                date_pos_vol[d_str] = date_pos_vol.get(d_str, 0) + 1

    recent_dates = sorted(date_present.keys())[-3:]
    _log("      [Health] Recent session bar coverage across downloaded stocks:")
    for d_str in recent_dates:
        _log(
            f"        {d_str}: {date_present.get(d_str, 0):,}/{len(daily_data):,} present "
            f"({date_pos_vol.get(d_str, 0):,} with Volume > 0)"
        )

    _log_spot_checks(daily_data, bulk_meta)

    if allow_partial or len(recent_dates) < 2:
        return None

    latest_str = recent_dates[-1]
    prev_str = recent_dates[-2]
    latest_pos = date_pos_vol.get(latest_str, 0)
    prev_pos = date_pos_vol.get(prev_str, 0)

    if prev_pos >= 200 and latest_pos < int(prev_pos * 0.25):
        _log(
            f"      WARNING: Latest date {latest_str} looks INCOMPLETE on Yahoo Finance "
            f"({latest_pos:,} stocks with Volume > 0 vs {prev_pos:,} on {prev_str}). "
            f"Dropping {latest_str} so us_eod_data.json keeps the last complete session ({prev_str})."
        )
        to_delete: List[str] = []
        for sym, df in daily_data.items():
            if not df.empty and pd.Timestamp(df.index[-1]).strftime("%Y-%m-%d") == latest_str:
                trimmed = df.iloc[:-1]
                if len(trimmed) >= 25:
                    daily_data[sym] = trimmed
                else:
                    to_delete.append(sym)
        for sym in to_delete:
            del daily_data[sym]
        return latest_str

    return None


def _compute_tradingview_rma(series: pd.Series, length: int = 14) -> pd.Series:
    """
    Computes TradingView's exact ta.rma() (Wilder's Moving Average), seeded with
    the Simple Moving Average (SMA) of the first `length` valid (non-NaN) values.
    """
    arr = series.to_numpy(dtype=float)
    n = len(arr)
    out = np.full(n, np.nan, dtype=float)
    if length <= 0 or n < length:
        return pd.Series(out, index=series.index)

    valid_idx = np.flatnonzero(np.isfinite(arr))
    if len(valid_idx) < length:
        return pd.Series(out, index=series.index)

    seed_pos = int(valid_idx[length - 1])
    seed_val = float(np.mean(arr[valid_idx[:length]]))
    out[seed_pos] = seed_val

    alpha = 1.0 / float(length)
    one_minus_alpha = 1.0 - alpha
    prev = seed_val
    for i in range(seed_pos + 1, n):
        v = arr[i]
        if np.isfinite(v):
            prev = alpha * v + one_minus_alpha * prev
        out[i] = prev
    return pd.Series(out, index=series.index)


def _compute_point_in_time_mtf_indicators(
    df: pd.DataFrame,
    backtest_days: int,
) -> pd.DataFrame:
    """
    Computes Daily, Weekly (1W), and Monthly (1M) EMA/SMA (all MA_PERIODS) plus
    TradingView-exact SMA-seeded Wilder RSI(14) on 1W and 1M with ZERO look-ahead
    bias (every trading day sees the live running bar built strictly from prior
    completed periods + today's close). Assembles all columns in a single
    pd.concat() to prevent DataFrame fragmentation.
    """
    close = df["Close"].astype(float)
    volume = df["Volume"].astype(float)
    idx = df.index

    extra: Dict[str, Any] = {}
    prev_close = close.shift(1)
    extra["prev_close"] = prev_close

    # Daily volume & turnover metrics:
    # Rule 1 compares today's volume strictly against the PRIOR 20 completed sessions
    # (excluding today's spike from the baseline average); Rule 2 uses 30-day EMA Volume.
    sma_vol_20 = volume.shift(1).rolling(window=20, min_periods=1).mean()
    sma_vol_20_arr = sma_vol_20.to_numpy(dtype=float)
    volume_arr = volume.to_numpy(dtype=float)
    ema_vol_30 = volume.ewm(span=30, adjust=False).mean()
    valid_sma = np.isfinite(sma_vol_20_arr) & (sma_vol_20_arr > 0)
    vol_mult = np.where(
        valid_sma,
        volume_arr / np.where(valid_sma, sma_vol_20_arr, 1.0),
        0.0,
    )
    pct_chg = np.where(prev_close > 0, ((close - prev_close) / prev_close) * 100.0, 0.0)
    dollar_day = close * volume
    dollar_20d = dollar_day.rolling(window=20, min_periods=1).mean()

    extra["sma_vol_20"] = sma_vol_20
    extra["ema_vol_30"] = ema_vol_30
    extra["vol_mult"] = pd.Series(vol_mult, index=idx)
    extra["pct_chg"] = pd.Series(pct_chg, index=idx)
    extra["dollar_turnover_day"] = dollar_day
    extra["dollar_turnover_20d"] = dollar_20d

    # Daily EMA & SMA + previous-day values for crossover checks
    for p in MA_PERIODS:
        ema_s = close.ewm(span=p, adjust=False).mean()
        sma_s = close.rolling(window=p, min_periods=p).mean()
        extra[f"ema_{p}"] = ema_s
        extra[f"prev_ema_{p}"] = ema_s.shift(1)
        extra[f"sma_{p}"] = sma_s
        extra[f"prev_sma_{p}"] = sma_s.shift(1)

    # Point-in-time Weekly (1W) & Monthly (1M) Wilder RSI(14) + EMA/SMA
    rsi_len = 14
    for prefix, period_freq in (("w", "W-FRI"), ("m", "M")):
        p_idx = idx.to_period(period_freq)
        p_close = close.groupby(p_idx).last().sort_index()
        prev_p_close_map = p_close.shift(1)
        aligned_prev_c = p_idx.map(prev_p_close_map).to_numpy(dtype=float)
        extra[f"{prefix}_prev_close"] = aligned_prev_c

        # Point-in-time TradingView Wilder RSI(14) using SMA-14-seeded ta.rma()
        p_delta = p_close.diff()
        p_gain = p_delta.clip(lower=0.0)
        p_loss = (-p_delta).clip(lower=0.0)
        p_avg_gain = _compute_tradingview_rma(p_gain, length=rsi_len)
        p_avg_loss = _compute_tradingview_rma(p_loss, length=rsi_len)

        prev_ag = p_idx.map(p_avg_gain.shift(1)).to_numpy(dtype=float)
        prev_al = p_idx.map(p_avg_loss.shift(1)).to_numpy(dtype=float)
        # Seed the 14th live bar using the prior 13 completed changes + live change
        p_gain_sum_prev = p_gain.rolling(window=rsi_len - 1, min_periods=rsi_len - 1).sum().shift(1)
        p_loss_sum_prev = p_loss.rolling(window=rsi_len - 1, min_periods=rsi_len - 1).sum().shift(1)
        prev_g_sum = p_idx.map(p_gain_sum_prev).to_numpy(dtype=float)
        prev_l_sum = p_idx.map(p_loss_sum_prev).to_numpy(dtype=float)
        cur_close_arr = close.to_numpy(dtype=float)

        live_delta = cur_close_arr - aligned_prev_c
        live_gain = np.where(np.isfinite(live_delta) & (live_delta > 0), live_delta, 0.0)
        live_loss = np.where(np.isfinite(live_delta) & (live_delta < 0), -live_delta, 0.0)
        cur_ag = np.where(
            np.isfinite(prev_ag),
            (prev_ag * (rsi_len - 1) + live_gain) / float(rsi_len),
            np.where(
                np.isfinite(prev_g_sum),
                (prev_g_sum + live_gain) / float(rsi_len),
                np.nan,
            ),
        )
        cur_al = np.where(
            np.isfinite(prev_al),
            (prev_al * (rsi_len - 1) + live_loss) / float(rsi_len),
            np.where(
                np.isfinite(prev_l_sum),
                (prev_l_sum + live_loss) / float(rsi_len),
                np.nan,
            ),
        )

        rsi_vals = np.full(len(cur_close_arr), 50.0, dtype=float)
        valid_rsi = np.isfinite(cur_ag) & np.isfinite(cur_al)
        both_zero = valid_rsi & (cur_ag == 0.0) & (cur_al == 0.0)
        zero_loss = valid_rsi & (cur_al == 0.0) & (cur_ag > 0.0)
        normal_rsi = valid_rsi & (cur_al > 0.0)
        rsi_vals[both_zero] = 50.0
        rsi_vals[zero_loss] = 100.0
        rsi_vals[normal_rsi] = 100.0 - (100.0 / (1.0 + (cur_ag[normal_rsi] / cur_al[normal_rsi])))
        extra[f"rsi_14_{prefix}"] = rsi_vals

        # Point-in-time EMA & SMA for all MA_PERIODS
        for p in MA_PERIODS:
            alpha = 2.0 / (p + 1.0)
            p_ema = p_close.ewm(span=p, adjust=False).mean()
            prev_p_ema_arr = p_idx.map(p_ema.shift(1)).to_numpy(dtype=float)
            live_ema_arr = np.where(
                np.isfinite(prev_p_ema_arr),
                alpha * cur_close_arr + (1.0 - alpha) * prev_p_ema_arr,
                cur_close_arr,
            )
            extra[f"{prefix}_ema_{p}"] = live_ema_arr
            extra[f"{prefix}_prev_ema_{p}"] = prev_p_ema_arr

            # Exact live SMA(p) = (sum of prior p-1 completed periods + today's close) / p
            p_sma = p_close.rolling(window=p, min_periods=p).mean()
            p_sum_prev = p_close.rolling(window=p - 1, min_periods=p - 1).sum().shift(1)
            prev_p_sma_arr = p_idx.map(p_sma.shift(1)).to_numpy(dtype=float)
            sum_prev_arr = p_idx.map(p_sum_prev).to_numpy(dtype=float)
            live_sma_arr = np.where(
                np.isfinite(sum_prev_arr),
                (sum_prev_arr + cur_close_arr) / float(p),
                np.nan,
            )
            extra[f"{prefix}_sma_{p}"] = live_sma_arr
            extra[f"{prefix}_prev_sma_{p}"] = prev_p_sma_arr

    merged = pd.concat([df, pd.DataFrame(extra, index=idx)], axis=1)
    return merged.tail(backtest_days).copy()


def prefilter_candidates(
    daily_data: Dict[str, pd.DataFrame],
    backtest_days: int = 504,
    vol_mult_min: float = 0.8,
    ema_vol30_min: float = 0.0,
    pct_gain_min: float = 2.0,
    close_min: float = 0.5,
    turnover_min: float = 1_000_000.0,
) -> Dict[str, pd.DataFrame]:
    """
    Computes all technical indicators across the full 10-year history, slices to
    the last `backtest_days` trading sessions, and keeps every stock that
    triggered the baseline breakout rules at least once.
    """
    _log(f"      Evaluating breakout rules & 1D/1W/1M indicators across last {backtest_days} trading days...")
    candidates: Dict[str, pd.DataFrame] = {}

    for sym, df in daily_data.items():
        try:
            ind_df = _compute_point_in_time_mtf_indicators(df, backtest_days=backtest_days)
            pre_pass = (
                (ind_df["vol_mult"] >= vol_mult_min)
                & (ind_df["ema_vol_30"] >= ema_vol30_min)
                & (ind_df["pct_chg"] >= pct_gain_min)
                & (ind_df["Close"] > close_min)
                & (
                    (ind_df["dollar_turnover_day"] >= turnover_min)
                    | (ind_df["dollar_turnover_20d"] >= turnover_min)
                )
            )
            if bool(pre_pass.any()):
                ind_df["pre_pass"] = pre_pass
                candidates[sym] = ind_df
        except Exception:
            continue

    _log(f"      Found {len(candidates):,} candidate symbols with at least 1 breakout trigger.")
    return candidates


def log_latest_filter_funnel(
    candidates: Dict[str, pd.DataFrame],
    qualified_meta: Dict[str, dict],
    vol_mult_min: float,
    ema_vol30_min: float,
    pct_gain_min: float,
    close_min: float,
    turnover_min: float,
) -> None:
    """Prints a per-rule pass count on the latest date for qualified stocks."""
    if not qualified_meta:
        return
    latest_ts: Optional[pd.Timestamp] = None
    for sym in qualified_meta:
        df = candidates.get(sym)
        if df is not None and not df.empty:
            ts = pd.Timestamp(df.index[-1])
            if latest_ts is None or ts > latest_ts:
                latest_ts = ts
    if latest_ts is None:
        return

    d_str = latest_ts.strftime("%Y-%m-%d")
    n_row = 0
    n_vol_pos = 0
    n_price = 0
    n_gain = 0
    n_vm = 0
    n_ema = 0
    n_turn = 0
    n_all = 0
    for sym in qualified_meta:
        df = candidates.get(sym)
        if df is None or df.empty or latest_ts not in df.index:
            continue
        row = df.loc[latest_ts]
        if isinstance(row, pd.DataFrame):
            row = row.iloc[-1]
        n_row += 1
        if float(row["Volume"]) > 0:
            n_vol_pos += 1
        if float(row["Close"]) > close_min:
            n_price += 1
        if float(row["pct_chg"]) >= pct_gain_min:
            n_gain += 1
        if float(row["vol_mult"]) >= vol_mult_min:
            n_vm += 1
        if float(row["ema_vol_30"]) >= ema_vol30_min:
            n_ema += 1
        if (
            float(row["dollar_turnover_day"]) >= turnover_min
            or float(row["dollar_turnover_20d"]) >= turnover_min
        ):
            n_turn += 1
        if bool(row["pre_pass"]):
            n_all += 1

    _log(
        f"      [Health] Latest session {d_str} filter funnel across "
        f"{len(qualified_meta):,} qualified stocks:"
    )
    _log(
        f"        Has row={n_row:,} | Vol>0={n_vol_pos:,} | Close>${close_min:.2f}={n_price:,} | "
        f"Gain>={pct_gain_min:.1f}%={n_gain:,} | VolMult>={vol_mult_min:.2f}x={n_vm:,} | "
        f"EMA30>={ema_vol30_min:,.0f}={n_ema:,} | Turn>=${turnover_min / 1e6:.1f}M={n_turn:,} | "
        f"ALL={n_all:,}"
    )


def _fetch_sector_via_search(sym: str, yahoo_sess: YahooCrumbSession) -> str:
    try:
        data = yahoo_sess.get_json(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": sym, "quotesCount": 5, "newsCount": 0, "listsCount": 0},
            max_retries=2,
        )
        for q in (data or {}).get("quotes") or []:
            q_sym = str(q.get("symbol", "")).strip().upper().replace(".", "-")
            if q_sym == sym:
                raw_sec = str(q.get("sector") or q.get("sectorDisp") or q.get("sectorKey") or "").strip()
                sec_key = SECTOR_MAP.get(raw_sec, "")
                if sec_key:
                    return sec_key
    except Exception:
        pass
    return ""


def _fetch_single_ticker_meta_info(
    sym: str,
    yahoo_sess: Optional[YahooCrumbSession] = None,
) -> Tuple[Optional[float], str]:
    """
    Fallback using yf.Ticker.info (avoids deprecated fast_info) + /v1/finance/search.
    """
    time.sleep(random.uniform(0.25, 0.55))
    raw_cap: Optional[float] = None
    sec_key = ""
    if yahoo_sess is not None:
        sec_key = _fetch_sector_via_search(sym, yahoo_sess)
    try:
        info = yf.Ticker(sym).info or {}
        raw_cap = _extract_raw_num(info.get("marketCap"))
        if not sec_key:
            raw_sector = str(
                info.get("sector") or info.get("sectorDisp") or info.get("sectorKey") or ""
            ).strip()
            sec_key = SECTOR_MAP.get(raw_sector, "")
    except Exception:
        pass
    return raw_cap, sec_key


def finalize_fundamentals_metadata(
    candidates: Dict[str, pd.DataFrame],
    bulk_meta: Dict[str, dict],
    min_mkt_cap_m: float,
    yahoo_sess: YahooCrumbSession,
) -> Dict[str, dict]:
    """
    [4/4] Applies strict Market Cap > min_mkt_cap_m using the pre-fetched bulk
    11-sector directory. Only uses per-ticker fallback for any candidate missing
    from bulk_meta.
    """
    cand_syms = list(candidates.keys())
    _log(f"[4/4] Finalizing Market Cap > ${min_mkt_cap_m:.0f}M & Sectors for {len(cand_syms):,} candidates...")
    qualified_meta: Dict[str, dict] = {}
    unresolved_syms: List[str] = []

    for sym in cand_syms:
        if sym in bulk_meta:
            cap_m = float(bulk_meta[sym].get("mktCapM") or 0.0)
            if cap_m > min_mkt_cap_m:
                qualified_meta[sym] = {
                    "mktCapM": cap_m,
                    "sector": bulk_meta[sym].get("sector") or "",
                }
        else:
            unresolved_syms.append(sym)

    # Fallback only if bulk screener missed tickers (or failed entirely)
    if unresolved_syms:
        unresolved_syms.sort(
            key=lambda s: float(candidates[s]["dollar_turnover_20d"].max()) if s in candidates else 0.0,
            reverse=True,
        )
        cap_limit = 300 if len(bulk_meta) >= 1000 else 600
        check_subset = unresolved_syms[:cap_limit]
        _log(f"      Checking top {len(check_subset):,} unresolved liquid tickers via info/search...")

        def _worker(t_sym: str) -> Tuple[str, Optional[float], str]:
            cap_v, sec_v = _fetch_single_ticker_meta_info(t_sym, yahoo_sess=yahoo_sess)
            return t_sym, cap_v, sec_v

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(_worker, s) for s in check_subset]
            for fut in as_completed(futures):
                try:
                    t_sym, cap_val, sec_val = fut.result()
                    if cap_val is not None:
                        mkt_cap_m = _safe_float(cap_val / 1_000_000.0, digits=1, default=0.0) or 0.0
                        if mkt_cap_m > min_mkt_cap_m:
                            qualified_meta[t_sym] = {"mktCapM": mkt_cap_m, "sector": sec_val}
                except Exception:
                    continue

    # Resolve any blank sector on qualified stocks
    missing_sec_syms = [s for s, m in qualified_meta.items() if not m.get("sector")]
    if missing_sec_syms:
        _log(f"      Resolving blank sector for {len(missing_sec_syms):,} qualified stocks...")

        def _sec_worker(t_sym: str) -> Tuple[str, str]:
            sec_v = _fetch_sector_via_search(t_sym, yahoo_sess)
            if not sec_v:
                _, sec_v = _fetch_single_ticker_meta_info(t_sym, yahoo_sess=None)
            return t_sym, sec_v

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(_sec_worker, s) for s in missing_sec_syms[:500]]
            for fut in as_completed(futures):
                try:
                    sym_s, sec_val = fut.result()
                    if sec_val:
                        qualified_meta[sym_s]["sector"] = sec_val
                except Exception:
                    continue

    unresolved_sec_count = 0
    for meta in qualified_meta.values():
        if not meta.get("sector"):
            meta["sector"] = "technology"
            unresolved_sec_count += 1

    if unresolved_sec_count > 0:
        _log(
            f"      WARNING: {unresolved_sec_count:,} stock(s) had no sector returned and "
            f"defaulted to 'technology'."
        )

    sector_counts: Dict[str, int] = {}
    for meta in qualified_meta.values():
        sec_k = meta["sector"]
        sector_counts[sec_k] = sector_counts.get(sec_k, 0) + 1

    _log(f"      {len(qualified_meta):,} stocks passed Market Cap > ${min_mkt_cap_m:.0f}M (Sectors: {sector_counts}).")
    return qualified_meta


def build_json_payload(
    universe: pd.DataFrame,
    candidates: Dict[str, pd.DataFrame],
    qualified_meta: Dict[str, dict],
    bulk_meta: Dict[str, dict],
    turnover_min: float = 1_000_000.0,
    capture_floor: Optional[dict] = None,
) -> dict:
    """
    Assembles the compact JSON structure consumed by index.html, storing static
    ticker metadata once at the top level and encoding 1D/1W/1M Moving Averages
    as compact 37-element arrays so 2 years of data stays below GitHub's 100 MB limit.
    """
    name_lookup = dict(zip(universe["Symbol"], universe["CleanName"]))
    exch_lookup = dict(zip(universe["Symbol"], universe["Exchange"]))

    meta_dict: Dict[str, list] = {}
    for sym, meta in qualified_meta.items():
        b_info = bulk_meta.get(sym, {})
        disp_name = name_lookup.get(sym) or b_info.get("name") or sym
        disp_exch = exch_lookup.get(sym) or b_info.get("exchange") or "NASDAQ"
        meta_dict[sym] = [
            disp_name,
            disp_exch,
            meta["sector"],
            _safe_float(meta["mktCapM"], digits=1, default=0.0) or 0.0,
        ]

    all_dates_set: Set[str] = set()
    for sym in qualified_meta:
        for dt in candidates[sym].index:
            all_dates_set.add(pd.Timestamp(dt).strftime("%Y-%m-%d"))

    sorted_dates = sorted(all_dates_set)
    history_by_date: Dict[str, List[dict]] = {d: [] for d in sorted_dates}

    for sym in qualified_meta:
        df = candidates[sym]
        passed_rows = df[df["pre_pass"].fillna(False)]
        if passed_rows.empty:
            continue

        for dt, row in passed_rows.iterrows():
            d_str = pd.Timestamp(dt).strftime("%Y-%m-%d")
            day_turnover = _safe_int(row["dollar_turnover_day"], default=0)
            avg_turnover_20d = _safe_int(row["dollar_turnover_20d"], default=day_turnover)
            close_val = _safe_float(row["Close"], digits=2, default=0.0) or 0.0
            prev_close_val = _safe_float(row.get("prev_close", close_val), digits=2, default=close_val) or close_val
            w_prev_close_val = _safe_float(row.get("w_prev_close", prev_close_val), digits=2, default=prev_close_val) or prev_close_val
            m_prev_close_val = _safe_float(row.get("m_prev_close", prev_close_val), digits=2, default=prev_close_val) or prev_close_val

            # Pack [ema_5..200, sma_5..200, prevClose, prev_ema_5..200, prev_sma_5..200] (37 elements)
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
                    "price": close_val,
                    "pctChange": _safe_float(row["pct_chg"], digits=2, default=0.0) or 0.0,
                    "volume": _safe_int(row["Volume"], default=0),
                    "emaVol30": _safe_int(row["ema_vol_30"], default=0),
                    "volMult": _safe_float(row["vol_mult"], digits=2, default=0.0) or 0.0,
                    "turnover": day_turnover,
                    "turnover20d": avg_turnover_20d,
                    "rsi14W": _safe_float(row.get("rsi_14_w", 50.0), digits=1, default=50.0) or 50.0,
                    "rsi14M": _safe_float(row.get("rsi_14_m", 50.0), digits=1, default=50.0) or 50.0,
                    "m1d": m1d,
                    "m1w": m1w,
                    "m1m": m1m,
                }
            )

    history_list = [
        {"date": d_str, "stocks": sorted(history_by_date[d_str], key=lambda x: x["pctChange"], reverse=True)}
        for d_str in sorted_dates
    ]

    # Include last 60 days of real OHLCV candles for top latest triggered stocks
    latest_stocks = history_list[-1]["stocks"] if history_list else []
    candles_dict: Dict[str, List[dict]] = {}
    for st in latest_stocks[:60]:
        sym = st["symbol"]
        if sym in candidates:
            sub = candidates[sym].tail(60)
            c_list = []
            for dt, r in sub.iterrows():
                c_val = _safe_float(r["Close"], digits=2, default=0.0) or 0.0
                c_list.append(
                    {
                        "date": pd.Timestamp(dt).strftime("%Y-%m-%d"),
                        "o": _safe_float(r["Open"], digits=2, default=0.0) or 0.0,
                        "h": _safe_float(r["High"], digits=2, default=0.0) or 0.0,
                        "l": _safe_float(r["Low"], digits=2, default=0.0) or 0.0,
                        "c": c_val,
                        "v": _safe_int(r["Volume"], default=0),
                        "vwap": c_val,
                    }
                )
            candles_dict[sym] = c_list

    latest_date_str = history_list[-1]["date"] if history_list else datetime.now().strftime("%Y-%m-%d")
    floor_meta = capture_floor or {
        "minTurnoverM": round(turnover_min / 1_000_000.0, 2),
        "minGain": 2.0,
        "volMult": 0.8,
        "minEmaVol": 0.0,
        "minPrice": 0.5,
        "minMktCapM": 300.0,
    }
    return {
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "latestTradingDate": latest_date_str,
        "backtestDays": len(history_list),
        "universe": "All US (NYSE, NASDAQ, AMEX, CBOE, OTC & ADRs)",
        "source": "Yahoo Finance EOD (Price x Volume)",
        "maPeriods": list(MA_PERIODS),
        "captureFloor": floor_meta,
        "meta": meta_dict,
        "history": history_list,
        "candles": candles_dict,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch US EOD & Dollar Turnover (Price x Volume) Screener JSON")
    parser.add_argument("--output", default="us_eod_data.json", help="Output JSON path (default: us_eod_data.json)")
    parser.add_argument("--days", type=int, default=504, help="Backtest history trading days (default: 504 = 2 years)")
    parser.add_argument("--max-symbols", type=int, default=0, help="Optional symbol limit for quick testing (0 = all)")
    parser.add_argument("--min-turnover", type=float, default=1.0, help="Min Price x Volume turnover in $M (default: 1.0)")
    parser.add_argument("--min-gain", type=float, default=2.0, help="Min daily %% gain (default: 2.0)")
    parser.add_argument(
        "--min-vol-mult",
        type=float,
        default=0.8,
        help="Min volume multiplier vs prior 20-day SMA (default: 0.8; set 0.0 to capture quiet breakouts)",
    )
    parser.add_argument("--min-ema-vol", type=float, default=0.0, help="Min 30-day EMA volume (default: 0)")
    parser.add_argument("--min-price", type=float, default=0.5, help="Min closing price in USD (default: 0.5)")
    parser.add_argument("--min-mkt-cap", type=float, default=300.0, help="Min market cap in $M (default: 300.0)")
    parser.add_argument(
        "--allow-partial-latest",
        action="store_true",
        help="Do not drop an incomplete newest session (< 25%% Volume>0 coverage vs prior session)",
    )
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

    yahoo_sess = YahooCrumbSession()

    # [1/4] Build clean US equity directory (removes ETFs, CEFs, mutual funds, warrants, units, rights, preferreds)
    universe, non_equity_blacklist = fetch_us_common_stocks(max_symbols=args.max_symbols)

    # [2/4] Pre-fetch Market Cap & true 11 GICS Sectors FIRST while IP is fresh (prevents HTTP 429 bans!)
    bulk_meta, bulk_ok = fetch_bulk_market_cap_and_sectors(
        min_mkt_cap_m=args.min_mkt_cap,
        non_equity_blacklist=non_equity_blacklist,
        yahoo_sess=yahoo_sess,
    )

    # Scope OHLCV download strictly to qualifying equities when bulk screener succeeds
    if bulk_ok and not args.max_symbols:
        download_symbols = sorted(bulk_meta.keys())
        _log(
            f"      Scoped OHLCV download to {len(download_symbols):,} real US equities & ADRs "
            f"(>= ${max(1.0, args.min_mkt_cap * 0.85):.0f}M buffer) to avoid Yahoo rate limits."
        )
    else:
        download_symbols = universe["Symbol"].tolist()
        if not bulk_ok:
            _log(
                f"      Bulk screener incomplete ({len(bulk_meta)} symbols); falling back to cleaned "
                f"directory ({len(download_symbols):,} tickers)."
            )

    # [3/4] Polite batched 10-year daily OHLCV download + latest-session health check + indicator evaluation
    daily_data = download_daily_ohlcv_batched(download_symbols, batch_size=100, period="10y")
    dropped_date = inspect_and_guard_latest_session(
        daily_data=daily_data,
        bulk_meta=bulk_meta,
        allow_partial=args.allow_partial_latest,
    )
    candidates = prefilter_candidates(
        daily_data,
        backtest_days=args.days,
        vol_mult_min=args.min_vol_mult,
        ema_vol30_min=args.min_ema_vol,
        pct_gain_min=args.min_gain,
        close_min=args.min_price,
        turnover_min=turnover_dollars,
    )

    # [4/4] Strict Market Cap > min_mkt_cap_m & GICS Sector finalization
    qualified_meta = finalize_fundamentals_metadata(
        candidates=candidates,
        bulk_meta=bulk_meta,
        min_mkt_cap_m=args.min_mkt_cap,
        yahoo_sess=yahoo_sess,
    )

    log_latest_filter_funnel(
        candidates=candidates,
        qualified_meta=qualified_meta,
        vol_mult_min=args.min_vol_mult,
        ema_vol30_min=args.min_ema_vol,
        pct_gain_min=args.min_gain,
        close_min=args.min_price,
        turnover_min=turnover_dollars,
    )

    payload = build_json_payload(
        universe=universe,
        candidates=candidates,
        qualified_meta=qualified_meta,
        bulk_meta=bulk_meta,
        turnover_min=turnover_dollars,
        capture_floor=capture_floor,
    )

    total_matches = sum(len(d.get("stocks", [])) for d in payload.get("history", []))
    if not payload.get("history") or total_matches == 0:
        raise RuntimeError(
            f"Aborting write: generated 0 backtest records "
            f"(universe={len(universe)}, bulk_meta={len(bulk_meta)}, daily={len(daily_data)}, "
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
    _log("\n========================================================")
    _log(f"SUCCESS! Saved real US EOD backtest data to: {args.output}")
    if dropped_date:
        _log(f"Skipped Partial Date: {dropped_date} (Yahoo Finance had not finalized bars yet)")
    _log(f"Latest Session Date : {payload['latestTradingDate']}")
    _log(f"Latest Matches      : {latest_count} stocks")
    _log(f"Total Backtest Days : {len(payload['history'])} trading days")
    _log(f"Output JSON Size    : {size_mb:.2f} MB")
    _log("========================================================")


if __name__ == "__main__":
    main()
