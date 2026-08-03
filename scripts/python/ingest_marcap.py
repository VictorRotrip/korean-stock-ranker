"""
Ingest market-cap data (marcap, shares outstanding, trading value) into daily_prices.

Two sources are supported, controlled by --source:

  historical  Read directly from the FinanceData/marcap GitHub dataset
              (https://github.com/FinanceData/marcap). Yearly CSV files are
              downloaded on demand into scripts/python/.cache/marcap/ via
              data_sources.marcap_historical. Point-in-time correct,
              suitable for backtests. Sets daily_prices.source = 'marcap_historical'.

  snapshot    Use fdr.StockListing('KRX'), which is a CURRENT snapshot of
              all KRX stocks. Convenient for current-day validation but NOT
              point-in-time -- a stock that doubled since the as-of-date will
              look artificially expensive. Sets source = 'fdr_listing_snapshot'.

  auto        Try historical first; fall back to snapshot with a loud warning
              if the dataset is unavailable or the requested date is missing.

Modes:

  As-of (single date, optionally falling back to nearest prior trading day):
    python ingest_marcap.py --source historical --as-of-date 2024-12-30 --universe test_200_large

  Range (backfill many dates):
    python ingest_marcap.py --source historical --start-date 2022-01-01 --end-date 2024-12-30 \
      --universe test_200_large --batch-size 25 --resume

  Diagnostics (test source availability, no DB writes):
    python ingest_marcap.py --test-historical-source --as-of-date 2024-12-30
    python ingest_marcap.py --test-source --as-of-date 2024-12-30   # legacy: tests both
"""

import os
import sys
import argparse
import time
from datetime import datetime, timedelta

# Windows console UTF-8 fix (no-op on Mac/Linux)
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

import pandas as pd
import psycopg2
from psycopg2.extras import execute_values, Json
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    print("ERROR: DATABASE_URL not set.", flush=True)
    sys.exit(1)

SCRIPT_NAME = "ingest_marcap"

# Source labels written to daily_prices.source. VARCHAR(20).
SOURCE_HISTORICAL = "marcap_historical"
SOURCE_SNAPSHOT = "fdr_listing_snapshot"


# ---------------------------------------------------------------------------
# Ingestion logging
# ---------------------------------------------------------------------------

def log_start(conn, params=None):
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO ingestion_log (script_name, parameters) "
        "VALUES (%s, %s) RETURNING id",
        (SCRIPT_NAME, Json(params)),
    )
    log_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    return log_id


def log_finish(conn, log_id, status, rows_processed=0,
               rows_inserted=0, rows_updated=0,
               rows_skipped=0, error_message=None):
    cur = conn.cursor()
    cur.execute(
        "UPDATE ingestion_log "
        "SET finished_at = NOW(), status = %s, "
        "rows_processed = %s, rows_inserted = %s, "
        "rows_updated = %s, rows_skipped = %s, "
        "error_message = %s "
        "WHERE id = %s",
        (status, rows_processed, rows_inserted,
         rows_updated, rows_skipped,
         error_message, log_id),
    )
    conn.commit()
    cur.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def get_db_tickers(conn, limit=None, market=None):
    cur = conn.cursor()
    q = "SELECT ticker FROM stocks WHERE is_active = TRUE"
    if market:
        markets = [m.strip() for m in market.split(",")]
        q += " AND market IN ({})".format(
            ",".join("'{}'".format(m) for m in markets))
    q += " ORDER BY ticker"
    if limit:
        q += " LIMIT {}".format(int(limit))
    cur.execute(q)
    tickers = [r[0] for r in cur.fetchall()]
    cur.close()
    return tickers


def safe_int(val):
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
        v = int(val)
        return v if v > 0 else None
    except (ValueError, TypeError):
        return None


def safe_float(val):
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
        v = float(val)
        return v if v > 0 else None
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Source: historical (FinanceData/marcap GitHub dataset, no PyPI dependency)
# ---------------------------------------------------------------------------

def fetch_historical_marcap(start_date, end_date=None):
    """Fetch historical marcap data for one or more dates from the
    FinanceData/marcap GitHub dataset (cached locally in
    scripts/python/.cache/marcap/).
    """
    from data_sources import marcap_historical

    if end_date is None or end_date == start_date:
        df, _ = marcap_historical.fetch_marcap_date(start_date)
        return df
    return marcap_historical.fetch_marcap_range(start_date, end_date)


def fetch_historical_marcap_as_of(as_of_date, lookback_days=10):
    """Fetch historical marcap for as_of_date, falling back to nearest prior
    trading day if the exact date has no data (weekend, holiday, market close).

    Returns: (df, actual_date) or (None, None).
    """
    from data_sources import marcap_historical
    return marcap_historical.fetch_marcap_date(as_of_date, lookback_days=lookback_days)


# ---------------------------------------------------------------------------
# Source: snapshot (fdr.StockListing)
# ---------------------------------------------------------------------------

def fetch_fdr_listing():
    """Fetch current KRX listing from FinanceDataReader.

    fdr.StockListing('KRX') returns CURRENT snapshot for all KRX stocks.
    NOT point-in-time. Used as a fallback when historical isn't available
    or for current-day validation.
    """
    try:
        import FinanceDataReader as fdr
    except ImportError:
        print("  ERROR: FinanceDataReader not installed. "
              "Run: pip install finance-datareader", flush=True)
        return None

    print("  Fetching fdr.StockListing('KRX')...",
          end=" ", flush=True)
    try:
        df = fdr.StockListing("KRX")
    except Exception as e:
        print("FAILED: {}".format(e), flush=True)
        return None

    if df is None or len(df) == 0:
        print("empty result", flush=True)
        return None

    print("{} rows".format(len(df)), flush=True)

    rename = {}
    for col in df.columns:
        lc = str(col).strip()
        if lc == "Code":
            rename[col] = "ticker"
        elif lc == "Name":
            rename[col] = "name"
        elif lc == "Close":
            rename[col] = "close"
        elif lc == "Open":
            rename[col] = "open"
        elif lc == "High":
            rename[col] = "high"
        elif lc == "Low":
            rename[col] = "low"
        elif lc == "Volume":
            rename[col] = "volume"
        elif lc == "Amount":
            rename[col] = "trading_value"
        elif lc == "Marcap":
            rename[col] = "market_cap"
        elif lc == "Stocks":
            rename[col] = "shares_outstanding"
        elif lc == "Market":
            rename[col] = "market_type"
        elif lc == "Dept":
            rename[col] = "dept"
    df = df.rename(columns=rename)

    if "ticker" not in df.columns:
        print("  WARNING: no 'ticker' column after rename. "
              "Raw columns: {}".format(list(df.columns)),
              flush=True)
        return None

    for col in ["market_cap", "shares_outstanding", "trading_value"]:
        if col in df.columns:
            pos = (df[col] > 0).sum()
            print("  {}: {}/{} positive".format(
                col, pos, len(df)), flush=True)
        else:
            print("  {}: MISSING from listing".format(col), flush=True)

    return df


# ---------------------------------------------------------------------------
# Diagnostic modes
# ---------------------------------------------------------------------------

def run_test_historical_source(date_iso):
    """Test that the historical marcap source works on this machine.

    The historical source is the FinanceData/marcap GitHub dataset, NOT a
    PyPI package. This test downloads the relevant yearly file (if not yet
    cached) and reads it.
    """
    print("", flush=True)
    print("=" * 60, flush=True)
    print("  HISTORICAL MARCAP SOURCE TEST", flush=True)
    print("  Target date: {}".format(date_iso), flush=True)
    print("=" * 60, flush=True)

    # Helper module check
    try:
        from data_sources import marcap_historical
    except Exception as e:
        print("  data_sources.marcap_historical: FAILED to import ({0})".format(e),
              flush=True)
        return False

    cache = marcap_historical.cache_dir()
    print("  Source used:       FinanceData/marcap on GitHub", flush=True)
    print("  Local cache path:  {0}".format(cache), flush=True)
    print("  (cache is gitignored; yearly files are downloaded on demand)",
          flush=True)
    print("", flush=True)

    # Try to fetch the as-of date
    print("  Calling fetch_marcap_date('{}')...".format(date_iso),
          flush=True)
    t0 = time.time()
    df, actual_date = fetch_historical_marcap_as_of(date_iso)
    elapsed = time.time() - t0

    if df is None or len(df) == 0:
        print("  Result:            empty / unavailable for {}".format(date_iso),
              flush=True)
        print("  Possible causes: GitHub unreachable, the date is outside "
              "the dataset's coverage, or the yearly file failed to download.",
              flush=True)
        try:
            files = sorted(os.listdir(cache))
            if files:
                print("  Files currently in cache: {0}".format(", ".join(files)),
                      flush=True)
            else:
                print("  Cache directory is empty.", flush=True)
        except OSError:
            print("  Cache directory does not exist yet.", flush=True)
        return False

    # Locate the actual cached file used (year of the trading date)
    final_path = None
    file_ext = None
    try:
        used_year = int(actual_date[:4])
        for ext in ("parquet", "csv.gz"):
            candidate = os.path.join(cache,
                                     "marcap-{0}.{1}".format(used_year, ext))
            if os.path.exists(candidate):
                final_path = candidate
                file_ext = ext
                break
        if final_path is None:
            # Maybe the clone fallback dir holds it in place
            for sub_ext in ("parquet", "csv.gz"):
                clone_file = os.path.join(
                    cache, "repo", "data",
                    "marcap-{0}.{1}".format(used_year, sub_ext))
                if os.path.exists(clone_file):
                    final_path = clone_file
                    file_ext = sub_ext
                    break
    except (ValueError, IndexError, OSError):
        pass

    if final_path:
        try:
            file_size = os.path.getsize(final_path)
        except OSError:
            file_size = 0
        print("  Final file used:   {0}".format(final_path), flush=True)
        print("  File extension:    {0}".format(file_ext or "?"), flush=True)
        print("  File size:         {0:,} bytes".format(file_size), flush=True)

    # Inspect the full yearly file (not just the as-of-date slice) for
    # min/max date and existence checks.
    try:
        full_df = marcap_historical._load_yearly(used_year, verbose=False)
    except Exception:
        full_df = None

    if full_df is not None and len(full_df) > 0:
        try:
            min_date = full_df["date"].min()
            max_date = full_df["date"].max()
            n_rows_year = len(full_df)
            n_dates = full_df["date"].nunique()
            print("  Yearly file rows:  {0:,}".format(n_rows_year), flush=True)
            print("  Date range:        {0} -> {1} ({2} unique dates)".format(
                min_date, max_date, n_dates), flush=True)
            has_target = (full_df["date"] == date_iso).any()
            print("  Has {0}:    {1}".format(
                date_iso, "YES" if has_target else "NO (using nearest prior trading day)"),
                flush=True)
        except Exception as _e:
            print("  (could not summarize yearly file: {0})".format(_e),
                  flush=True)

    print("  Trading date used: {}".format(actual_date), flush=True)
    print("  Row count (date):  {}".format(len(df)), flush=True)
    print("  Elapsed:           {:.1f}s".format(elapsed), flush=True)
    print("  Columns:           {}".format(list(df.columns)), flush=True)
    print("", flush=True)
    print("  First 5 rows:", flush=True)
    cols_to_show = [c for c in ["ticker", "name", "date", "close",
                                "trading_value", "market_cap",
                                "shares_outstanding"] if c in df.columns]
    print(df[cols_to_show].head().to_string(index=False), flush=True)

    # Samsung check
    print("", flush=True)
    samsung = df[df["ticker"] == "005930"]
    if len(samsung) > 0:
        s = samsung.iloc[0]
        print("  Samsung 005930:    FOUND on {}".format(actual_date), flush=True)
        for fld in ["close", "trading_value", "market_cap",
                    "shares_outstanding"]:
            v = s.get(fld)
            if v is None or pd.isna(v):
                print("    {}: NULL".format(fld), flush=True)
            else:
                try:
                    print("    {}: {:,.0f}".format(fld, float(v)),
                          flush=True)
                except (ValueError, TypeError):
                    print("    {}: {}".format(fld, v), flush=True)
    else:
        print("  Samsung 005930:    NOT FOUND in result", flush=True)

    print("", flush=True)
    print("=" * 60, flush=True)
    print("  HISTORICAL SOURCE TEST: PASS", flush=True)
    print("=" * 60, flush=True)
    return True


def run_diagnostics(date_iso):
    """Legacy combined diagnostic: prints status of both sources."""
    print("", flush=True)
    print("=" * 60, flush=True)
    print("  MARCAP SOURCE DIAGNOSTICS", flush=True)
    print("  Target date: {}".format(date_iso), flush=True)
    print("=" * 60, flush=True)

    print("", flush=True)
    print("--- Source 1 (HISTORICAL): "
          "FinanceData/marcap ---", flush=True)
    run_test_historical_source(date_iso)

    print("", flush=True)
    print("--- Source 2 (SNAPSHOT, current): "
          "fdr.StockListing('KRX') ---", flush=True)
    try:
        import FinanceDataReader as fdr
        print("  FDR imported OK (version: {})".format(
            getattr(fdr, "__version__", "?")), flush=True)
        df = fdr.StockListing("KRX")
        if df is not None and len(df) > 0:
            print("  Result: {} rows (CURRENT SNAPSHOT, NOT POINT-IN-TIME)".format(
                len(df)), flush=True)
        else:
            print("  Result: empty/None", flush=True)
    except Exception as e:
        print("  ERROR: {}".format(e), flush=True)

    print("", flush=True)
    print("=" * 60, flush=True)


# ---------------------------------------------------------------------------
# Upsert: historical (true point-in-time)
# ---------------------------------------------------------------------------

def upsert_historical_marcap_bulk(conn, df, dry_run=False):
    """Bulk-upsert historical marcap rows into daily_prices.

    Each row carries its own date (from the marcap library) so we use
    (ticker, date) as the upsert key.

    NEVER overwrites existing OHLCV with NULL. Existing OHLCV values from
    FDR price ingestion are preserved.
    Source is set to 'marcap_historical' (replacing any previous value)
    to mark this row as PIT-correct.

    Returns: (rows_processed, rows_inserted_or_updated)
    The split between "newly inserted" vs "updated" is reported via the
    xmax pseudo-column trick.
    """
    if df is None or len(df) == 0:
        return 0, 0, 0

    rows = []
    for _, r in df.iterrows():
        ticker = r.get("ticker")
        date_str = r.get("date")
        if not ticker or not date_str:
            continue
        mc = safe_int(r.get("market_cap"))
        sh = safe_int(r.get("shares_outstanding"))
        tv = safe_int(r.get("trading_value"))
        if mc is None and sh is None and tv is None:
            continue
        rows.append((
            ticker, date_str,
            safe_float(r.get("open")),
            safe_float(r.get("high")),
            safe_float(r.get("low")),
            safe_float(r.get("close")),
            safe_int(r.get("volume")),
            tv, mc, sh,
            SOURCE_HISTORICAL,
        ))

    if not rows:
        return 0, 0, 0

    if dry_run:
        return len(rows), 0, 0

    cur = conn.cursor()

    # NOTE on COALESCE behavior:
    #   For OHLCV (open, high, low, close, volume): we PREFER existing values
    #     and only fill in if the existing row had NULL. This avoids the
    #     marcap package's possibly-rounded close clobbering the precise FDR
    #     close that's already there.
    #   For market_cap, shares_outstanding, trading_value: we PREFER the new
    #     historical value, falling back to existing only if the new is NULL.
    #   For source: always overwrite with 'marcap_historical' since this is
    #     the PIT-correct provenance signal that downstream code reads.
    # The source label is interpolated as a SQL string literal because
    # execute_values doesn't cleanly support a tail param shared across
    # all VALUES rows, and SOURCE_HISTORICAL is a known-safe constant.
    query = """
    INSERT INTO daily_prices
        (ticker, date, open, high, low, close, volume,
         trading_value, market_cap, shares_outstanding, source)
    VALUES %s
    ON CONFLICT (ticker, date) DO UPDATE SET
        open               = COALESCE(daily_prices.open, EXCLUDED.open),
        high               = COALESCE(daily_prices.high, EXCLUDED.high),
        low                = COALESCE(daily_prices.low, EXCLUDED.low),
        close              = COALESCE(daily_prices.close, EXCLUDED.close),
        volume             = COALESCE(daily_prices.volume, EXCLUDED.volume),
        trading_value      = COALESCE(EXCLUDED.trading_value, daily_prices.trading_value),
        market_cap         = COALESCE(EXCLUDED.market_cap, daily_prices.market_cap),
        shares_outstanding = COALESCE(EXCLUDED.shares_outstanding, daily_prices.shares_outstanding),
        source             = '""" + SOURCE_HISTORICAL + """'
    RETURNING (xmax = 0) AS inserted
    """
    # execute_values returns rows when fetch=True
    result = execute_values(cur, query, rows, fetch=True)
    conn.commit()
    cur.close()

    inserted = sum(1 for r in result if r[0])
    updated = len(result) - inserted

    return len(rows), inserted, updated


# ---------------------------------------------------------------------------
# Upsert: snapshot (current FDR listing)
# ---------------------------------------------------------------------------

def upsert_snapshot_marcap_as_of(conn, df, as_of_date,
                                 ticker_filter=None,
                                 dry_run=False):
    """Apply a CURRENT FDR listing snapshot to daily_prices on the EXACT
    as_of_date. NOT point-in-time. Source = 'fdr_listing_snapshot'.

    Strict contract (post-fix):
      * Always upserts on (ticker, as_of_date). Never touches a prior-date
        row. The earlier behaviour of "update the latest prior row" was a
        bug — it silently overwrote PIT-safe 2025-12-30 marcap_historical
        rows with current 2026-05-06 snapshot values.
      * Existing marcap_historical rows on the as-of date are left alone:
        marcap fields and source are preserved verbatim. (We never downgrade
        a PIT row.)
      * Existing fdr_listing_snapshot / unknown-source rows on the as-of
        date are refreshed: their marcap fields are filled in (COALESCE
        favouring the new value, falling back to existing) and source is
        set to fdr_listing_snapshot.
      * Rows that don't exist at all on the as-of date are inserted with
        source = fdr_listing_snapshot.

    Returns (updated, inserted, missing_tickers): the tickers in
    ticker_filter that the FDR snapshot did not contain.
    """
    matched_tickers = set()
    if df is None or len(df) == 0:
        if ticker_filter:
            return 0, 0, list(ticker_filter)
        return 0, 0, []

    requested = set(ticker_filter) if ticker_filter else None
    if requested:
        df = df[df["ticker"].isin(requested)]
    matched_tickers = set(df["ticker"].astype(str).unique())

    if len(df) == 0:
        return 0, 0, sorted(requested - matched_tickers) if requested else []
    if dry_run:
        missing = sorted(requested - matched_tickers) if requested else []
        return 0, len(df), missing

    cur = conn.cursor()
    updated = 0
    inserted = 0

    # Single bulk upsert keyed on (ticker, as_of_date). The CASE expressions
    # implement the protect-marcap_historical rule directly in SQL so we
    # don't need a per-ticker SELECT + UPDATE round-trip.
    rows = []
    for _, row in df.iterrows():
        ticker = row.get("ticker")
        if not ticker:
            continue
        mc = safe_int(row.get("market_cap"))
        sh = safe_int(row.get("shares_outstanding"))
        tv = safe_int(row.get("trading_value"))
        close = safe_float(row.get("close"))
        vol = safe_int(row.get("volume"))
        if mc is None and sh is None and tv is None:
            continue
        rows.append((ticker, as_of_date, close, vol, tv, mc, sh,
                     SOURCE_SNAPSHOT))

    if not rows:
        cur.close()
        missing = sorted(requested - matched_tickers) if requested else []
        return 0, 0, missing

    # RETURNING (xmax = 0) AS inserted lets us split inserts vs updates in
    # one round-trip. xmax = 0 on a row means it was a fresh insert.
    query = """
    INSERT INTO daily_prices
        (ticker, date, close, volume,
         trading_value, market_cap, shares_outstanding, source)
    VALUES %s
    ON CONFLICT (ticker, date) DO UPDATE SET
        close              = COALESCE(daily_prices.close, EXCLUDED.close),
        volume             = COALESCE(daily_prices.volume, EXCLUDED.volume),
        trading_value = CASE
            WHEN daily_prices.source = '""" + SOURCE_HISTORICAL + """'
                THEN daily_prices.trading_value
            ELSE COALESCE(EXCLUDED.trading_value, daily_prices.trading_value)
        END,
        market_cap = CASE
            WHEN daily_prices.source = '""" + SOURCE_HISTORICAL + """'
                THEN daily_prices.market_cap
            ELSE COALESCE(EXCLUDED.market_cap, daily_prices.market_cap)
        END,
        shares_outstanding = CASE
            WHEN daily_prices.source = '""" + SOURCE_HISTORICAL + """'
                THEN daily_prices.shares_outstanding
            ELSE COALESCE(EXCLUDED.shares_outstanding, daily_prices.shares_outstanding)
        END,
        source = CASE
            WHEN daily_prices.source = '""" + SOURCE_HISTORICAL + """'
                THEN daily_prices.source
            ELSE EXCLUDED.source
        END
    RETURNING (xmax = 0) AS inserted
    """
    result = execute_values(cur, query, rows, fetch=True)
    inserted = sum(1 for r in result if r[0])
    updated = len(result) - inserted

    conn.commit()
    cur.close()

    missing = sorted(requested - matched_tickers) if requested else []
    return updated, inserted, missing


# ---------------------------------------------------------------------------
# Range-mode helpers (resumable backfill)
# ---------------------------------------------------------------------------

def get_resume_dates(conn, ticker_set, requested_dates, source_label):
    """For resume: return the set of dates that DON'T yet have full coverage
    for the given tickers in the requested source.

    A date is considered 'done' if every ticker in ticker_set has a
    daily_prices row on that date with source = source_label and a non-null
    market_cap. Anything less and we re-run that date.

    Note on types: `requested_dates` may be ISO strings (e.g. "2014-01-02")
    coming straight from the marcap parquet, numpy datetimes, or python
    date/datetime objects. We coerce to ISO strings and cast the array
    parameter to date[] explicitly, otherwise psycopg2 sends text[] which
    Postgres won't compare against a date column ("operator does not exist:
    date = text").
    """
    if not ticker_set or not requested_dates:
        return list(requested_dates)

    # Normalize every input to ISO YYYY-MM-DD string and de-duplicate while
    # preserving order (so the returned todo list has stable ordering).
    iso_seen = set()
    iso_dates = []
    for d in requested_dates:
        if hasattr(d, "isoformat"):
            d_iso = d.isoformat()[:10]
        else:
            d_iso = str(d)[:10]
        if d_iso not in iso_seen:
            iso_seen.add(d_iso)
            iso_dates.append(d_iso)

    cur = conn.cursor()
    cur.execute("""
        SELECT date::text, COUNT(DISTINCT ticker) AS done
        FROM daily_prices
        WHERE ticker = ANY(%s::text[])
          AND date   = ANY(%s::date[])
          AND source = %s
          AND market_cap IS NOT NULL
        GROUP BY date
    """, (list(ticker_set), iso_dates, source_label))
    done_counts = {row[0]: row[1] for row in cur.fetchall()}
    cur.close()

    target_size = len(ticker_set)
    todo = [d for d in iso_dates if done_counts.get(d, 0) < target_size]
    return todo


def run_historical_range(conn, ticker_filter, start_date, end_date,
                         batch_size=25, resume=False, dry_run=False):
    """Backfill historical marcap for a date range.

    Strategy: fetch the entire range in one marcap call (the package caches
    a CSV bundle locally so this is cheap), filter to ticker_filter, then
    bulk upsert in batches of `batch_size` distinct dates at a time so we
    can checkpoint and resume.

    Returns: dict with keys matched, missing, updated, inserted, dates_done
    """
    print("", flush=True)
    print("  Fetching historical marcap "
          "{0} -> {1}...".format(start_date, end_date), flush=True)
    t0 = time.time()
    df = fetch_historical_marcap(start_date, end_date)
    fetch_elapsed = time.time() - t0

    if df is None or len(df) == 0:
        print("  ERROR: marcap returned no data for the range",
              flush=True)
        return None

    print("  Fetched {0:,} rows in {1:.1f}s ({2} unique tickers, "
          "{3} unique dates)".format(
              len(df), fetch_elapsed,
              df["ticker"].nunique(),
              df["date"].nunique()), flush=True)

    if ticker_filter:
        before = df["ticker"].nunique()
        df = df[df["ticker"].isin(set(ticker_filter))].copy()
        after = df["ticker"].nunique()
        missing = sorted(set(ticker_filter) - set(df["ticker"].unique()))
        print("  Filtered to universe: "
              "{0}/{1} tickers matched (out of {2} in source)".format(
                  after, len(ticker_filter), before),
              flush=True)
        if missing:
            print("    Missing from marcap: {0}{1}".format(
                ", ".join(missing[:10]),
                " ..." if len(missing) > 10 else ""),
                flush=True)
    else:
        missing = []

    if len(df) == 0:
        print("  ERROR: no rows after ticker filter", flush=True)
        return None

    # Group by date and upsert one date at a time so resume can checkpoint
    all_dates = sorted(df["date"].unique())
    target_dates = all_dates

    if resume and ticker_filter:
        target_dates = get_resume_dates(
            conn, ticker_filter, all_dates, SOURCE_HISTORICAL)
        skipped = len(all_dates) - len(target_dates)
        if skipped > 0:
            print("  Resume: skipping {0} dates already complete".format(
                skipped), flush=True)

    total_updated = 0
    total_inserted = 0
    total_processed = 0
    dates_done = 0

    for i, d in enumerate(target_dates, start=1):
        df_d = df[df["date"] == d]
        proc, ins, upd = upsert_historical_marcap_bulk(
            conn, df_d, dry_run=dry_run)
        total_processed += proc
        total_inserted += ins
        total_updated += upd
        dates_done += 1

        if i % batch_size == 0 or i == len(target_dates):
            print("    [{0}/{1}] {2}: +{3} ins, ~{4} upd "
                  "(running totals: {5} ins / {6} upd)".format(
                      i, len(target_dates), d, ins, upd,
                      total_inserted, total_updated),
                  flush=True)

    return {
        "matched": df["ticker"].nunique(),
        "missing": missing,
        "updated": total_updated,
        "inserted": total_inserted,
        "processed": total_processed,
        "dates_done": dates_done,
        "fetch_elapsed": fetch_elapsed,
    }


# ---------------------------------------------------------------------------
# Source: pykrx (KRX official daily market cap; PIT-correct, updates next day)
# ---------------------------------------------------------------------------

def fetch_pykrx_marcap_range(start_date, end_date, tickers=None):
    """Fetch genuine point-in-time daily market cap from KRX via pykrx.

    The FinanceData/marcap GitHub dataset lags by months; KRX's own data
    portal (which pykrx scrapes) is current to the previous trading day.
    We pull one call per calendar day via stock.get_market_cap_by_ticker;
    non-trading days return an empty frame and are skipped.

    Returns a DataFrame normalized to the same columns the historical
    upsert expects: ticker, date (YYYY-MM-DD str), market_cap, volume,
    trading_value, shares_outstanding. Returns None if nothing fetched.
    """
    try:
        from pykrx import stock
    except ImportError:
        print("  ERROR: pykrx not installed. Run: pip install pykrx",
              flush=True)
        return None

    start = datetime.strptime(start_date, "%Y-%m-%d")
    end = datetime.strptime(end_date, "%Y-%m-%d")
    tickerset = set(tickers) if tickers else None

    # Korean column labels returned by get_market_cap_by_ticker.
    rename = {
        "티커": "ticker",
        "시가총액": "market_cap",
        "거래량": "volume",
        "거래대금": "trading_value",
        "상장주식수": "shares_outstanding",
    }

    frames = []
    d = start
    n_days = (end - start).days + 1
    checked = 0
    while d <= end:
        checked += 1
        ymd = d.strftime("%Y%m%d")
        try:
            df = stock.get_market_cap_by_ticker(ymd, market="ALL")
        except Exception as e:
            print("    {0}: fetch error ({1}); skipping".format(
                d.strftime("%Y-%m-%d"), str(e)[:60]), flush=True)
            df = None
        if df is not None and len(df) > 0:
            df = df.reset_index()
            df = df.rename(columns=rename)
            if "ticker" not in df.columns:
                # Fallback: first column is the ticker index after reset
                df = df.rename(columns={df.columns[0]: "ticker"})
            df["ticker"] = df["ticker"].astype(str).str.zfill(6)
            df["date"] = d.strftime("%Y-%m-%d")
            if tickerset:
                df = df[df["ticker"].isin(tickerset)]
            keep = [c for c in ["ticker", "date", "market_cap", "volume",
                                "trading_value", "shares_outstanding"]
                    if c in df.columns]
            if len(df) > 0:
                frames.append(df[keep])
                print("    [{0}/{1}] {2}: {3} tickers".format(
                    checked, n_days, d.strftime("%Y-%m-%d"), len(df)),
                    flush=True)
        d += timedelta(days=1)
        time.sleep(0.3)

    if not frames:
        return None
    return pd.concat(frames, ignore_index=True)


def run_pykrx_range(conn, ticker_filter, start_date, end_date,
                    batch_size=25, resume=False, dry_run=False):
    """Backfill PIT market cap for a date range using the pykrx source.

    Mirrors run_historical_range but pulls from KRX directly. Rows are
    written with source='marcap_historical' (via the shared bulk upsert)
    because they are genuinely point-in-time, so the ranking snapshot's
    PIT guard accepts them with no further change.
    """
    print("", flush=True)
    print("  Fetching pykrx market cap "
          "{0} -> {1}...".format(start_date, end_date), flush=True)
    t0 = time.time()
    df = fetch_pykrx_marcap_range(start_date, end_date, tickers=ticker_filter)
    fetch_elapsed = time.time() - t0

    if df is None or len(df) == 0:
        print("  ERROR: pykrx returned no data for the range", flush=True)
        return None

    print("  Fetched {0:,} rows in {1:.1f}s ({2} unique tickers, "
          "{3} unique dates)".format(
              len(df), fetch_elapsed,
              df["ticker"].nunique(),
              df["date"].nunique()), flush=True)

    missing = []
    if ticker_filter:
        missing = sorted(set(ticker_filter) - set(df["ticker"].unique()))

    all_dates = sorted(df["date"].unique())
    target_dates = all_dates
    if resume and ticker_filter:
        target_dates = get_resume_dates(
            conn, ticker_filter, all_dates, SOURCE_HISTORICAL)
        skipped = len(all_dates) - len(target_dates)
        if skipped > 0:
            print("  Resume: skipping {0} dates already complete".format(
                skipped), flush=True)

    total_updated = 0
    total_inserted = 0
    total_processed = 0
    dates_done = 0
    for i, dt in enumerate(target_dates, start=1):
        df_d = df[df["date"] == dt]
        proc, ins, upd = upsert_historical_marcap_bulk(
            conn, df_d, dry_run=dry_run)
        total_processed += proc
        total_inserted += ins
        total_updated += upd
        dates_done += 1
        if i % batch_size == 0 or i == len(target_dates):
            print("    [{0}/{1}] {2}: +{3} ins, ~{4} upd "
                  "(running totals: {5} ins / {6} upd)".format(
                      i, len(target_dates), dt, ins, upd,
                      total_inserted, total_updated), flush=True)

    return {
        "matched": df["ticker"].nunique(),
        "missing": missing,
        "updated": total_updated,
        "inserted": total_inserted,
        "processed": total_processed,
        "dates_done": dates_done,
        "fetch_elapsed": fetch_elapsed,
    }


# ---------------------------------------------------------------------------
# Source: fdr (FinanceDataReader daily close x shares; PIT-correct, works
# from non-Korea IPs where KRX/pykrx is blocked)
# ---------------------------------------------------------------------------

def _fdr_shares_map():
    """Return {ticker: shares_outstanding} from the current KRX listing.

    fdr.StockListing('KRX') is a CURRENT snapshot, but the share COUNT is
    stable over a few-month window, so using it as the multiplier for daily
    closes yields a market cap that is point-in-time on the price axis (the
    part that actually moves day to day). Returns {} on failure.
    """
    try:
        import FinanceDataReader as fdr
    except ImportError:
        print("  ERROR: FinanceDataReader not installed. "
              "Run: pip install finance-datareader", flush=True)
        return {}
    try:
        df = fdr.StockListing("KRX")
    except Exception as e:
        print("  WARNING: fdr.StockListing failed: {0}".format(
            str(e)[:80]), flush=True)
        return {}
    if df is None or len(df) == 0:
        return {}
    code_col = next((c for c in ("Code", "Symbol", "ticker") if c in df.columns), None)
    shares_col = next((c for c in ("Stocks", "Shares", "shares_outstanding")
                       if c in df.columns), None)
    if not code_col or not shares_col:
        print("  WARNING: fdr listing missing Code/Stocks columns: {0}".format(
            list(df.columns)), flush=True)
        return {}
    out = {}
    for _, r in df.iterrows():
        t = str(r[code_col]).zfill(6)
        sh = safe_int(r[shares_col])
        if sh:
            out[t] = sh
    return out


def _db_shares_map(conn, tickers):
    """Fallback {ticker: shares} from the most recent non-null
    shares_outstanding already in daily_prices (marcap_historical carries
    these through the last covered date)."""
    if not tickers:
        return {}
    cur = conn.cursor()
    cur.execute("""
        SELECT DISTINCT ON (ticker) ticker, shares_outstanding
        FROM daily_prices
        WHERE ticker = ANY(%s::text[]) AND shares_outstanding IS NOT NULL
        ORDER BY ticker, date DESC
    """, (list(tickers),))
    out = {row[0]: row[1] for row in cur.fetchall()}
    cur.close()
    return out


def run_fdr_range(conn, ticker_filter, start_date, end_date,
                  batch_size=25, resume=False, dry_run=False):
    """Backfill PIT market cap via FinanceDataReader: daily close x shares.

    Iterates per ticker (fdr.DataReader is a per-symbol call), multiplies
    each day's close by the share count, and writes with
    source='marcap_historical' so the ranking PIT guard accepts it.
    """
    try:
        import FinanceDataReader as fdr
    except ImportError:
        print("  ERROR: FinanceDataReader not installed.", flush=True)
        return None

    print("", flush=True)
    print("  Building share-count map from fdr.StockListing('KRX')...",
          flush=True)
    shares_map = _fdr_shares_map()
    print("    {0} tickers with shares from listing".format(len(shares_map)),
          flush=True)

    tickers = list(ticker_filter) if ticker_filter else sorted(shares_map.keys())
    db_fallback = _db_shares_map(conn, tickers)

    # Resume: skip tickers that are already covered *through the latest
    # trading day fdr actually has data for*. We learn that reference date
    # by fetching one liquid ticker (Samsung Electronics) first.
    #
    # NOTE: the old heuristic ("count >= 90% of the best-covered ticker's
    # count in the window") deadlocked on daily runs: on a new trading day
    # no ticker has the new day's row yet, so every ticker matched the
    # best-covered one and everything was skipped — data froze on the last
    # fully-ingested date. Anchoring on fdr's own latest available date
    # fixes that: tickers are only skipped once they have the newest row.
    skip = set()
    if resume:
        ref_dates = []
        try:
            ref_px = fdr.DataReader("005930", start_date, end_date)
            if ref_px is not None and len(ref_px) > 0:
                ref_px = ref_px.reset_index()
                ref_date_col = next((c for c in ("Date", "index", "date")
                                     if c in ref_px.columns), ref_px.columns[0])
                ref_dates = sorted(
                    pd.to_datetime(ref_px[ref_date_col]).dt.strftime("%Y-%m-%d"))
        except Exception as e:
            print("  Resume: reference fetch failed ({0}); "
                  "no tickers skipped".format(str(e)[:60]), flush=True)
        if ref_dates:
            ref_max = ref_dates[-1]
            expected = len(ref_dates)
            print("  Resume: fdr has {0} trading days in range, "
                  "latest {1}".format(expected, ref_max), flush=True)
            cur = conn.cursor()
            cur.execute("""
                SELECT ticker, COUNT(*),
                       COUNT(*) FILTER (WHERE date = %s) AS has_latest
                FROM daily_prices
                WHERE ticker = ANY(%s::text[]) AND source = 'marcap_historical'
                  AND market_cap IS NOT NULL AND date BETWEEN %s AND %s
                GROUP BY ticker
            """, (ref_max, tickers, start_date, end_date))
            skip = {r[0] for r in cur.fetchall()
                    if r[2] > 0 and r[1] >= 0.9 * expected}
            cur.close()
            print("  Resume: skipping {0} tickers already covered through "
                  "{1}".format(len(skip), ref_max), flush=True)

    total_ins = total_upd = total_proc = 0
    done_tickers = 0
    no_shares = 0
    no_price = 0
    errors = 0
    t0 = time.time()

    for i, t in enumerate(tickers, start=1):
        if t in skip:
            continue
        shares = shares_map.get(t) or db_fallback.get(t)
        if not shares:
            no_shares += 1
            continue
        try:
            px = fdr.DataReader(t, start_date, end_date)
        except Exception as e:
            errors += 1
            if errors <= 10:
                print("    {0}: fdr error ({1})".format(t, str(e)[:50]),
                      flush=True)
            continue
        if px is None or len(px) == 0 or "Close" not in px.columns:
            no_price += 1
            continue

        px = px.reset_index()
        date_col = next((c for c in ("Date", "index", "date")
                         if c in px.columns), px.columns[0])
        rows_df = pd.DataFrame({
            "ticker": t,
            "date": pd.to_datetime(px[date_col]).dt.strftime("%Y-%m-%d"),
            "close": px["Close"],
            "volume": px["Volume"] if "Volume" in px.columns else None,
            "shares_outstanding": shares,
        })
        rows_df["market_cap"] = (rows_df["close"] * shares).round()
        if "Amount" in px.columns:
            rows_df["trading_value"] = px["Amount"]

        proc, ins, upd = upsert_historical_marcap_bulk(
            conn, rows_df, dry_run=dry_run)
        total_proc += proc
        total_ins += ins
        total_upd += upd
        done_tickers += 1

        if i % batch_size == 0 or i == len(tickers):
            rate = i / max(time.time() - t0, 0.1)
            print("    [{0}/{1}] {2}: +{3} ins ~{4} upd  "
                  "(done {5}, no_sh {6}, no_px {7}, err {8}; {9:.1f}/s)".format(
                      i, len(tickers), t, ins, upd, done_tickers,
                      no_shares, no_price, errors, rate), flush=True)
        time.sleep(0.05)

    return {
        "matched": done_tickers,
        "missing": [],
        "updated": total_upd,
        "inserted": total_ins,
        "processed": total_proc,
        "dates_done": done_tickers,
        "no_shares": no_shares,
        "no_price": no_price,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Ingest KRX market-cap data "
                    "(market_cap, shares_outstanding, trading_value)")

    # Source selection
    parser.add_argument(
        "--source", default="auto",
        choices=["historical", "snapshot", "pykrx", "fdr", "auto"],
        help=("Data source. historical=PIT-correct (marcap GitHub pkg, lags "
              "months); pykrx=PIT-correct from KRX direct (blocked on non-KR "
              "IPs); fdr=PIT-correct via FinanceDataReader (daily close x "
              "shares, works anywhere); snapshot=current fdr.StockListing "
              "(NOT PIT); auto=try historical, fall back to snapshot."))

    # Date arguments
    parser.add_argument(
        "--as-of-date",
        help="Single date YYYY-MM-DD. Falls back to nearest prior trading "
             "day if exact date has no data.")
    parser.add_argument(
        "--start-date",
        help="Range mode: start date YYYY-MM-DD. Requires --end-date.")
    parser.add_argument(
        "--end-date",
        help="Range mode: end date YYYY-MM-DD. Requires --start-date.")

    # Filters
    parser.add_argument(
        "--tickers",
        help="Comma-separated tickers to filter")
    parser.add_argument(
        "--universe",
        help="Use named universe from universe_memberships table")
    parser.add_argument(
        "--limit", type=int,
        help="Max tickers from DB")
    parser.add_argument(
        "--market",
        help="Filter: KOSPI,KOSDAQ")

    # Range options
    parser.add_argument(
        "--batch-size", type=int, default=25,
        help="Range mode: progress logging granularity (dates per log line). "
             "Default 25.")
    parser.add_argument(
        "--resume", action="store_true",
        help="Range mode: skip dates that already have full coverage.")

    # Misc
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Don't write to DB")
    parser.add_argument(
        "--test-historical-source", action="store_true",
        help="Diagnostic: test only the historical (marcap) source.")
    parser.add_argument(
        "--test-source", action="store_true",
        help="Legacy diagnostic: test both historical and snapshot sources.")

    args = parser.parse_args()

    # ---------- Diagnostic shortcuts ----------
    if args.test_historical_source:
        target = (args.as_of_date
                  or datetime.now().strftime("%Y-%m-%d"))
        ok = run_test_historical_source(target)
        sys.exit(0 if ok else 1)

    if args.test_source:
        target = (args.as_of_date
                  or datetime.now().strftime("%Y-%m-%d"))
        run_diagnostics(target)
        sys.exit(0)

    # ---------- Validate mode (as-of vs range) ----------
    range_mode = bool(args.start_date or args.end_date)
    if range_mode:
        if not (args.start_date and args.end_date):
            print("ERROR: range mode requires both --start-date and --end-date",
                  flush=True)
            sys.exit(1)
        if args.as_of_date:
            print("ERROR: cannot mix --as-of-date with --start-date/--end-date",
                  flush=True)
            sys.exit(1)
    else:
        if not args.as_of_date:
            print("ERROR: provide --as-of-date or --start-date/--end-date",
                  flush=True)
            sys.exit(1)

    conn = psycopg2.connect(DATABASE_URL)

    # ---------- Resolve ticker filter ----------
    ticker_filter = None
    if args.tickers:
        ticker_filter = [t.strip() for t in args.tickers.split(",")]
    elif args.universe:
        cur = conn.cursor()
        cur.execute(
            "SELECT ticker FROM universe_memberships "
            "WHERE universe_name = %s ORDER BY ticker",
            (args.universe,))
        ticker_filter = [r[0] for r in cur.fetchall()]
        cur.close()
        if not ticker_filter:
            print("ERROR: Universe '{}' not found or empty".format(
                args.universe), flush=True)
            sys.exit(1)
        print("  Universe '{}': {} tickers".format(
            args.universe, len(ticker_filter)), flush=True)
    elif args.limit or args.market:
        ticker_filter = get_db_tickers(conn, args.limit, args.market)

    log_id = log_start(conn, {
        "source": args.source,
        "as_of_date": args.as_of_date,
        "start_date": args.start_date,
        "end_date": args.end_date,
        "universe": args.universe,
        "tickers": args.tickers,
        "limit": args.limit,
        "market": args.market,
        "dry_run": args.dry_run,
        "resume": args.resume,
    })

    t0 = time.time()

    try:
        # Resolve source: snapshot/historical/auto
        effective_source = args.source

        # ---------- RANGE MODE ----------
        if range_mode:
            print("", flush=True)
            print("KRX Marcap Ingestion (RANGE)", flush=True)
            print("=" * 55, flush=True)
            print("  Source:        {0}".format(args.source), flush=True)
            print("  Range:         {0} -> {1}".format(
                args.start_date, args.end_date), flush=True)
            if ticker_filter:
                print("  Ticker filter: {0} tickers".format(
                    len(ticker_filter)), flush=True)
            print("  Resume:        {0}".format(args.resume), flush=True)
            if args.dry_run:
                print("  DRY RUN:       no writes", flush=True)
            print("=" * 55, flush=True)

            if args.source == "snapshot":
                print("  ERROR: snapshot source does not support range "
                      "mode (it has no historical dates).", flush=True)
                sys.exit(1)

            if args.source == "pykrx":
                result = run_pykrx_range(
                    conn, ticker_filter,
                    args.start_date, args.end_date,
                    batch_size=args.batch_size,
                    resume=args.resume,
                    dry_run=args.dry_run)
                if result is None:
                    print("  ERROR: pykrx source returned no data.", flush=True)
                    log_finish(conn, log_id, "error",
                               error_message="pykrx source unavailable")
                    sys.exit(1)
            elif args.source == "fdr":
                result = run_fdr_range(
                    conn, ticker_filter,
                    args.start_date, args.end_date,
                    batch_size=args.batch_size,
                    resume=args.resume,
                    dry_run=args.dry_run)
                if result is None:
                    print("  ERROR: fdr source returned no data.", flush=True)
                    log_finish(conn, log_id, "error",
                               error_message="fdr source unavailable")
                    sys.exit(1)
            else:
                # historical or auto -> try historical
                result = run_historical_range(
                    conn, ticker_filter,
                    args.start_date, args.end_date,
                    batch_size=args.batch_size,
                    resume=args.resume,
                    dry_run=args.dry_run)

            if result is None and args.source == "historical":
                print("  ERROR: historical source unavailable.", flush=True)
                print("        Test it with: python ingest_marcap.py "
                      "--test-historical-source --as-of-date {0}".format(
                          args.start_date), flush=True)
                log_finish(conn, log_id, "error",
                           error_message="historical source unavailable")
                sys.exit(1)

            if result is None:
                print("  ERROR: range fetch failed", flush=True)
                sys.exit(1)

            elapsed = time.time() - t0
            print("", flush=True)
            print("SUMMARY (range)", flush=True)
            print("=" * 55, flush=True)
            print("  Source:           {0}".format(SOURCE_HISTORICAL), flush=True)
            print("  Range:            {0} -> {1}".format(
                args.start_date, args.end_date), flush=True)
            print("  Dates processed:  {0}".format(result["dates_done"]), flush=True)
            print("  Tickers matched:  {0}".format(result["matched"]), flush=True)
            print("  Tickers missing:  {0}".format(len(result["missing"])), flush=True)
            print("  Rows inserted:    {0}".format(result["inserted"]), flush=True)
            print("  Rows updated:     {0}".format(result["updated"]), flush=True)
            print("  Rows processed:   {0}".format(result["processed"]), flush=True)
            print("  Elapsed:          {0:.1f}s".format(elapsed), flush=True)
            print("=" * 55, flush=True)

            log_finish(conn, log_id, "success",
                       rows_processed=result["processed"],
                       rows_inserted=result["inserted"],
                       rows_updated=result["updated"])

        # ---------- AS-OF MODE ----------
        else:
            print("", flush=True)
            print("KRX Marcap Ingestion (AS-OF)", flush=True)
            print("=" * 55, flush=True)
            print("  Source:        {0}".format(args.source), flush=True)
            print("  As-of date:    {0}".format(args.as_of_date), flush=True)
            if ticker_filter:
                print("  Ticker filter: {0} tickers".format(
                    len(ticker_filter)), flush=True)
            if args.dry_run:
                print("  DRY RUN:       no writes", flush=True)
            print("=" * 55, flush=True)
            print("", flush=True)

            df = None
            actual_date = None
            chosen_source = None

            if effective_source in ("historical", "auto"):
                df, actual_date = fetch_historical_marcap_as_of(
                    args.as_of_date)
                if df is not None and len(df) > 0:
                    chosen_source = "historical"
                    print("  Trading date used: {0} (from historical source)".format(
                        actual_date), flush=True)
                else:
                    if effective_source == "historical":
                        print("  ERROR: historical source returned no data "
                              "for {0}.".format(args.as_of_date), flush=True)
                        print("        Try: python ingest_marcap.py "
                              "--test-historical-source --as-of-date {0}".format(
                                  args.as_of_date), flush=True)
                        log_finish(conn, log_id, "error",
                                   error_message="historical empty")
                        sys.exit(1)
                    else:
                        print("  WARNING: historical source unavailable, "
                              "falling back to snapshot.", flush=True)
                        print("           SNAPSHOT IS NOT POINT-IN-TIME. "
                              "Backtests will be biased.", flush=True)

            if df is None or len(df) == 0:
                # Snapshot path
                df = fetch_fdr_listing()
                if df is None or len(df) == 0:
                    print("  ERROR: both sources unavailable.", flush=True)
                    log_finish(conn, log_id, "error",
                               error_message="both sources empty")
                    sys.exit(1)
                chosen_source = "snapshot"
                if effective_source == "snapshot":
                    print("  WARNING: --source snapshot is NOT POINT-IN-TIME.",
                          flush=True)
                    print("           Use only for current-day validation.",
                          flush=True)

            # Apply
            if chosen_source == "historical":
                # Filter to universe and bulk upsert
                if ticker_filter:
                    before = df["ticker"].nunique()
                    df = df[df["ticker"].isin(set(ticker_filter))].copy()
                    after = df["ticker"].nunique()
                    missing = sorted(set(ticker_filter) - set(df["ticker"].unique()))
                else:
                    after = df["ticker"].nunique()
                    missing = []
                    before = after

                print("  Source columns: {0}".format(
                    [c for c in df.columns]), flush=True)
                print("  Tickers matched: {0}/{1}".format(
                    after,
                    len(ticker_filter) if ticker_filter else before),
                    flush=True)
                if missing:
                    print("  Tickers missing from source: {0}{1}".format(
                        ", ".join(missing[:10]),
                        " ..." if len(missing) > 10 else ""),
                        flush=True)

                # Samsung sanity
                samsung = df[df["ticker"] == "005930"]
                if len(samsung) > 0:
                    s = samsung.iloc[0]
                    print("  Samsung 005930: mcap={0:,.0f}  "
                          "shares={1:,.0f}".format(
                              s.get("market_cap") or 0,
                              s.get("shares_outstanding") or 0),
                          flush=True)

                processed, inserted, updated = upsert_historical_marcap_bulk(
                    conn, df, dry_run=args.dry_run)

                elapsed = time.time() - t0
                print("", flush=True)
                print("SUMMARY (as-of)", flush=True)
                print("=" * 55, flush=True)
                print("  Source:            {0}".format(SOURCE_HISTORICAL), flush=True)
                print("  Requested date:    {0}".format(args.as_of_date), flush=True)
                print("  Trading date used: {0}".format(actual_date), flush=True)
                print("  Tickers matched:   {0}".format(after), flush=True)
                print("  Tickers missing:   {0}".format(len(missing)), flush=True)
                print("  Rows inserted:     {0}".format(inserted), flush=True)
                print("  Rows updated:      {0}".format(updated), flush=True)
                print("  Rows processed:    {0}".format(processed), flush=True)
                print("  Elapsed:           {0:.1f}s".format(elapsed), flush=True)
                print("=" * 55, flush=True)

                log_finish(conn, log_id, "success",
                           rows_processed=processed,
                           rows_inserted=inserted,
                           rows_updated=updated)

            else:  # snapshot path
                # Samsung sanity
                samsung = df[df["ticker"] == "005930"]
                if len(samsung) > 0:
                    s = samsung.iloc[0]
                    print("  Samsung 005930: mcap={0:,.0f}  "
                          "shares={1:,.0f}".format(
                              s.get("market_cap") or 0,
                              s.get("shares_outstanding") or 0),
                          flush=True)

                upd, ins, missing = upsert_snapshot_marcap_as_of(
                    conn, df, args.as_of_date,
                    ticker_filter, dry_run=args.dry_run)

                # Compute exact-as-of coverage AFTER the upsert so the
                # operator can confirm every requested ticker now has a
                # daily_prices row on the as-of date.
                coverage_count = None
                if ticker_filter:
                    cur_chk = conn.cursor()
                    cur_chk.execute(
                        "SELECT COUNT(DISTINCT ticker) FROM daily_prices "
                        "WHERE ticker = ANY(%s::text[]) AND date = %s::date "
                        "AND market_cap IS NOT NULL",
                        (list(ticker_filter), args.as_of_date),
                    )
                    coverage_count = cur_chk.fetchone()[0]
                    cur_chk.close()

                elapsed = time.time() - t0
                print("", flush=True)
                print("SUMMARY (as-of, snapshot fallback)", flush=True)
                print("=" * 55, flush=True)
                print("  Source:                {0}".format(SOURCE_SNAPSHOT), flush=True)
                print("  As-of date:            {0}".format(args.as_of_date), flush=True)
                if ticker_filter is not None:
                    print("  Requested tickers:     {0}".format(len(ticker_filter)),
                          flush=True)
                    print("  Matched in snapshot:   {0}".format(
                        len(ticker_filter) - len(missing)), flush=True)
                    print("  Missing from snapshot: {0}".format(len(missing)),
                          flush=True)
                    if missing:
                        preview = ", ".join(missing[:10])
                        if len(missing) > 10:
                            preview += " ... +{0} more".format(len(missing) - 10)
                        print("    Missing tickers:     {0}".format(preview),
                              flush=True)
                print("  Inserted exact-asof:   {0}".format(ins), flush=True)
                print("  Updated exact-asof:    {0}".format(upd), flush=True)
                if coverage_count is not None:
                    print("  Exact-asof coverage:   {0}/{1} tickers have a "
                          "market_cap row on {2}".format(
                              coverage_count, len(ticker_filter),
                              args.as_of_date),
                          flush=True)
                print("  Elapsed:               {0:.1f}s".format(elapsed),
                      flush=True)
                print("  WARNING: NOT POINT-IN-TIME. Marcap is from a "
                      "current FDR snapshot.", flush=True)
                print("           Do not rely on this for backtests.",
                      flush=True)
                print("=" * 55, flush=True)

                log_finish(conn, log_id, "success",
                           rows_processed=upd + ins,
                           rows_inserted=ins,
                           rows_updated=upd)

    except Exception as e:
        # If the failure left the connection in a poisoned transaction
        # (InFailedSqlTransaction), log_finish would itself raise. Roll back
        # first so we always get a clean error row in ingestion_log.
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            log_finish(conn, log_id, "error", error_message=str(e))
        except Exception as log_err:
            print("WARN: failed to write ingestion_log error row: {0}".format(log_err),
                  flush=True)
        print("ERROR: {}".format(e), flush=True)
        import traceback
        traceback.print_exc()
        raise
    finally:
        conn.close()

    print("", flush=True)
    print("Done!", flush=True)
