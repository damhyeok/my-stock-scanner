"""Build the bounded SQLite snapshot deployed with the Streamlit app."""
import argparse
from contextlib import closing
import gzip
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pandas as pd

from analyzer import StockAnalyzer
from dashboard_session_display import build_dashboard_sessions
from market_betting_display import compact_market_betting_runs
from news_display import build_stock_news_display
from news_issues import build_issue_display
from sector_trend_window import build_sector_trend_summary
from sector_overrides import NAME_SECTOR_OVERRIDES, SECTOR_LABEL_ALIASES, override_frame_sectors
from stock_catalog_display import build_stock_catalog_display
from market_strength2 import build_market_strength2_display
from etf_strength import build_etf_strength_display


RETENTION = {
    "etf_strength_display": ("trade_date", 30),
    "etf_strength_opens": ("trade_date", 30),
    "etf_strength_minutes": ("trade_date", 5),
    "foreign_broker_daily": ("trade_date", 60),
    "foreign_broker_universe": ("trade_date", 60),
    "foreign_broker_closes": ("trade_date", 60),
    "foreign_broker_runs": ("started_at", 60),
    "etf_sector_snapshots": ("trade_date", 50),
    "etf_sector_daily": ("trade_date", 60),
    "etf_sector_holdings": ("trade_date", 30),
    "etf_sector_runs": ("trade_date", 30),
    "daily_stocks": ("date", 30),
    "krx_close_rank_status": ("trade_date", 30),
    "stock_news": ("date", 15),
    "market_strength_snapshots": ("trade_date", 30),
    "web_market_strength2": ("trade_date", 30),
    "market_program_snapshots": ("trade_date", 30),
    "stock_program_net_snapshots": ("trade_date", 30),
    "stock_program_net_runs": ("trade_date", 30),
    "sector_flow_windows": ("trade_date", 30),
    "intraday_stock_bars": ("trade_date", 5),
    "intraday_index_bars": ("trade_date", 5),
    "intraday_relative_strength_snapshots": ("trade_date", 30),
    "intraday_relative_strength_runs": ("trade_date", 30),
    "close_bet_scans": ("trade_date", 30),
    "close_bet_scan_runs": ("trade_date", 30),
    "model_universe_snapshots": ("snapshot_date", 5),
    "model_ohlcv_daily": ("date", 180),
    "model_feature_daily": ("date", 180),
    "model_market_regimes": ("date", 180),
    "model_bottom_signals": ("signal_date", 30),
    "model_rule_scan_signals": ("signal_date", 30),
    "model_bottom_scan_runs": ("signal_date", 30),
    "market_betting_runs": ("target_trade_date", 30),
}

DROP_TABLES = {
    "krx_close_pending",
    "market_cash_flow",
    "market_index_daily",
    "market_index_structure",
    "late_session_features",
    "stock_turnover_minutes",
    "top60_turnover_features",
    "overnight_context",
    "stock_daily_history_progress",
    "stock_daily_history",
    "stock_daily_membership",
    "model_backtest_labels",
    "model_bottom_weight_runs",
    # The dashboard reads compact judgments/derived evidence, not raw minute observations.
    "market_betting_observations",
    "market_betting_close_samples",
}

# These remain in Oracle's full analysis DB. They are removed only from the
# bounded web copy after all display values that depend on them are materialized.
WEB_ONLY_SOURCE_TABLES = {
    "etf_strength_minutes", "etf_strength_opens",
    "foreign_broker_attempts",
    "news_discovery_articles", "news_discovery_runs", "news_discovery_snapshots", "news_discovery_versions",
    "news_issue_price_context",
    "news_issue_articles", "news_issue_versions", "news_issue_snapshots", "news_issue_runs",
    "intraday_stock_bars",
    "intraday_index_bars",
    "intraday_relative_strength_runs",
    "market_program_snapshots",
    "model_feature_daily",
    "model_ohlcv_daily",
    "model_universe_snapshots",
    "model_market_regimes",
    "model_bottom_signals",
    "model_rule_scan_signals",
    "stock_news",
}

SCORE_SOURCE_COLUMNS = {
    "date", "session", "category", "ticker", "name", "foreign_net",
    "inst_net", "trading_value", "volume", "fluctuation_rate",
}
SCORE_COLUMNS = [
    "display_order", "ticker", "name", "presence_index",
    "retention_ratio", "is_pullback", "total_score",
]


def _table_exists(conn, table):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _table_columns(conn, table):
    if not _table_exists(conn, table):
        return set()
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _trim_to_latest_dates(conn, table, date_column, keep_dates):
    if not _table_exists(conn, table):
        return
    cutoff = conn.execute(
        f'''SELECT MIN("{date_column}") FROM (
                SELECT DISTINCT "{date_column}" FROM "{table}"
                WHERE "{date_column}" IS NOT NULL
                ORDER BY "{date_column}" DESC LIMIT ?
            )''',
        (keep_dates,),
    ).fetchone()[0]
    if cutoff is not None:
        conn.execute(
            f'DELETE FROM "{table}" WHERE "{date_column}" < ?', (cutoff,)
        )


def build_web_database(source="stock_data.db", target="web_data.db"):
    source_path = Path(source)
    target_path = Path(target)
    if not source_path.is_file():
        raise FileNotFoundError(f"Source database not found: {source_path}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f"{target_path.stem}_", suffix=".db", dir=target_path.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        source_conn = sqlite3.connect(source_path)
        target_conn = sqlite3.connect(temp_path)
        try:
            sector_rows = pd.DataFrame()
            if _table_exists(source_conn, "daily_stocks"):
                # The UI exposes 30 dates, and an historical selection still
                # needs its preceding nine dates for a complete 10-day chart.
                sector_rows = pd.read_sql_query(
                    "SELECT * FROM daily_stocks "
                    "WHERE session='정규장(16:00)' AND category='VOLUME_TOP_60' "
                    "AND date IN ("
                    "SELECT DISTINCT date FROM daily_stocks "
                    "WHERE session='정규장(16:00)' AND category='VOLUME_TOP_60' "
                    "ORDER BY date DESC LIMIT ?"
                    ") ORDER BY date DESC, rowid ASC",
                    source_conn,
                    params=(RETENTION["daily_stocks"][1] + 9,),
                )
                sector_rows = override_frame_sectors(sector_rows)
            source_conn.backup(target_conn)
        finally:
            target_conn.close()
            source_conn.close()
        analysis_scores = pd.DataFrame(columns=SCORE_COLUMNS)
        with closing(sqlite3.connect(source_path)) as score_source:
            can_score = SCORE_SOURCE_COLUMNS.issubset(
                _table_columns(score_source, "daily_stocks")
            )
        if can_score:
            analysis_scores = StockAnalyzer(source_path).run_analysis().reset_index(drop=True)
            analysis_scores.insert(0, "display_order", range(len(analysis_scores)))
        conn = sqlite3.connect(temp_path)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            # A tiny trading-date marker keeps holiday reruns of stale rank APIs
            # out of the web history without shipping raw minute/daily bars.
            conn.execute("CREATE TABLE IF NOT EXISTS web_trading_dates (date TEXT PRIMARY KEY)")
            conn.execute("DELETE FROM web_trading_dates")
            for table, column in (
                ("intraday_index_bars", "trade_date"),
                ("model_ohlcv_daily", "date"),
            ):
                if _table_exists(conn, table):
                    conn.execute(
                        f'INSERT OR IGNORE INTO web_trading_dates(date) '
                        f'SELECT DISTINCT "{column}" FROM "{table}" '
                        f'WHERE "{column}" IS NOT NULL'
                    )
            # Preserve only the two chart series, including 60 days before the
            # earliest of the 30 selectable dates. Keep private history separate.
            if {"index_code", "trade_date", "open", "high", "low", "close", "collected_at_kst"} <= _table_columns(conn, "market_index_daily"):
                conn.execute("DROP TABLE IF EXISTS web_index_daily")
                conn.execute("""CREATE TABLE web_index_daily AS
                    SELECT index_code, trade_date, open, high, low, close, collected_at_kst
                    FROM market_index_daily
                    WHERE index_code IN ('0001', '1001') AND trade_date IN (
                        SELECT DISTINCT trade_date FROM market_index_daily
                        WHERE index_code IN ('0001', '1001')
                        ORDER BY trade_date DESC LIMIT 90
                    )""")
            for table in DROP_TABLES:
                conn.execute(f'DROP TABLE IF EXISTS "{table}"')
            for table, (date_column, keep_dates) in RETENTION.items():
                _trim_to_latest_dates(conn, table, date_column, keep_dates)
            if {"name", "sector"}.issubset(_table_columns(conn, "daily_stocks")):
                conn.executemany(
                    "UPDATE daily_stocks SET sector=? WHERE sector=?",
                    ((new, old) for old, new in SECTOR_LABEL_ALIASES.items()),
                )
                conn.executemany(
                    "UPDATE daily_stocks SET sector=? WHERE name=? AND sector IS NOT ?",
                    ((sector, name, sector) for name, sector in NAME_SECTOR_OVERRIDES.items()),
                )
            if not sector_rows.empty:
                build_sector_trend_summary(sector_rows).to_sql(
                    "web_sector_trend_daily", conn, if_exists="replace", index=False
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_web_sector_trend_date_kind "
                    "ON web_sector_trend_daily(date, trend_kind, trading_rank)"
                )
            analysis_scores[SCORE_COLUMNS].to_sql(
                "web_stock_analysis_scores", conn, if_exists="replace", index=False
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_web_stock_analysis_order "
                "ON web_stock_analysis_scores(display_order)"
            )
            build_stock_catalog_display(conn)
            compact_market_betting_runs(conn)
            build_stock_news_display(conn)
            build_issue_display(conn)
            build_dashboard_sessions(conn)
            # Carry bounded derived history forward even after Oracle's raw
            # minutes expire. Do not copy old raw data or overwrite fresh rows.
            if target_path.is_file():
                with closing(sqlite3.connect(target_path)) as previous:
                    if _table_exists(previous, "web_market_strength2"):
                        conn.execute("CREATE TABLE IF NOT EXISTS web_market_strength2 (trade_date TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                        conn.executemany(
                            "INSERT OR IGNORE INTO web_market_strength2 VALUES (?,?)",
                            previous.execute("SELECT trade_date,payload FROM web_market_strength2 ORDER BY trade_date DESC LIMIT 30").fetchall(),
                        )
            build_market_strength2_display(conn)
            build_etf_strength_display(conn)
            for table in WEB_ONLY_SOURCE_TABLES:
                conn.execute(f'DROP TABLE IF EXISTS "{table}"')
            conn.commit()
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"Web database integrity check failed: {integrity}")
            conn.execute("VACUUM").close()
        finally:
            conn.close()
        os.replace(temp_path, target_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    return {
        "source_bytes": source_path.stat().st_size,
        "target_bytes": target_path.stat().st_size,
    }


def compress_web_database(source="web_data.db", target="web_data.db.gz"):
    """Write a deterministic, atomically replaced gzip copy of a web DB."""

    source_path = Path(source)
    target_path = Path(target)
    if not source_path.is_file():
        raise FileNotFoundError(f"Web database not found: {source_path}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f"{target_path.stem}_", suffix=".gz", dir=target_path.parent
    )
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with source_path.open("rb") as source_file, temp_path.open("wb") as raw_target:
            with gzip.GzipFile(
                filename=source_path.name,
                mode="wb",
                fileobj=raw_target,
                mtime=0,
            ) as compressed_file:
                shutil.copyfileobj(source_file, compressed_file, length=1024 * 1024)
        os.replace(temp_path, target_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    return {
        "source_bytes": source_path.stat().st_size,
        "compressed_bytes": target_path.stat().st_size,
    }


def create_recovery_database(source="stock_data.db", target="stock_data.recovery.db.gz"):
    """Create a consistent, compressed full-analysis recovery snapshot."""
    source_path = Path(source)
    target_path = Path(target)
    if not source_path.is_file():
        raise FileNotFoundError(f"Source database not found: {source_path}")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix="stock_data_recovery_", suffix=".db", dir=target_path.parent
    )
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        source_conn = sqlite3.connect(source_path)
        recovery_conn = sqlite3.connect(temp_path)
        try:
            source_conn.backup(recovery_conn)
        finally:
            recovery_conn.close()
            source_conn.close()
        with closing(sqlite3.connect(temp_path)) as conn:
            integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"Recovery database integrity check failed: {integrity}")
        summary = compress_web_database(temp_path, target_path)
        return {
            "source_bytes": source_path.stat().st_size,
            "compressed_bytes": summary["compressed_bytes"],
        }
    finally:
        if temp_path.exists():
            temp_path.unlink()


def decompress_web_database(source="web_data.db.gz", target="web_data.db"):
    """Restore a gzip snapshot atomically after checking SQLite integrity."""

    source_path = Path(source)
    target_path = Path(target)
    if not source_path.is_file():
        raise FileNotFoundError(f"Compressed web database not found: {source_path}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f"{target_path.stem}_", suffix=".db", dir=target_path.parent
    )
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with gzip.open(source_path, "rb") as compressed_file, temp_path.open("wb") as db_file:
            shutil.copyfileobj(compressed_file, db_file, length=1024 * 1024)
        with temp_path.open("rb") as db_file:
            if db_file.read(16) != b"SQLite format 3\000":
                raise ValueError("Decompressed file is not a SQLite database.")
        connection = sqlite3.connect(temp_path)
        try:
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Decompressed SQLite database failed quick_check.")
        finally:
            connection.close()
        os.replace(temp_path, target_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    return target_path


def restore_working_database(
    web_db="web_data.db",
    working_db="stock_data.db",
    compressed_web_db="web_data.db.gz",
    bootstrap_web_db="web_data.bootstrap.db.gz",
    recovery_db="stock_data.recovery.db.gz",
):
    web_path = Path(web_db)
    working_path = Path(working_db)
    if working_path.is_file():
        return False
    recovery_path = Path(recovery_db)
    if recovery_path.is_file():
        try:
            decompress_web_database(recovery_path, working_path)
            return True
        except Exception:
            # Keep the older bounded bootstrap path available if a recovery
            # upload or disk write was interrupted.
            pass
    if not web_path.is_file() and Path(compressed_web_db).is_file():
        decompress_web_database(compressed_web_db, web_path)
    if not web_path.is_file() and Path(bootstrap_web_db).is_file():
        decompress_web_database(bootstrap_web_db, web_path)
    if not web_path.is_file():
        raise FileNotFoundError(f"Neither {working_path} nor {web_path} exists")
    shutil.copy2(web_path, working_path)
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default="stock_data.db")
    parser.add_argument("--target", default="web_data.db")
    parser.add_argument("--compressed-target", default="")
    args = parser.parse_args()
    summary = build_web_database(args.source, args.target)
    print(
        "Web DB built: "
        f"{summary['source_bytes'] / 1048576:.1f} MB -> "
        f"{summary['target_bytes'] / 1048576:.1f} MB"
    )
    if args.compressed_target:
        compressed = compress_web_database(args.target, args.compressed_target)
        print(
            "Web DB compressed: "
            f"{compressed['source_bytes'] / 1048576:.1f} MB -> "
            f"{compressed['compressed_bytes'] / 1048576:.1f} MB"
        )
