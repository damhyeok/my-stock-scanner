import argparse
import asyncio
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

# This must precede all third-party and analysis imports. The updated entrypoint
# is re-read in the same PID, preserving systemd's process supervision.
_BOOTSTRAPPED = False
if __name__ == "__main__":
    from cloud_bootstrap import prepare_job

    _BOOTSTRAPPED = prepare_job(Path(__file__).resolve().parent)

from dotenv import load_dotenv

from analysis_schedule import FULL_ANALYSIS_SLOTS, closest_full_analysis_cron
from analysis_slot_dispatch import SCHEDULED_ANALYSIS_TASKS, slot_start_delay
from market_calendar import is_krx_closed
from market_strength import MarketStrengthAnalyzer
from program_ws_collector import ProgramTradeCollector
from sector_flow_collector import SectorFlowCollector
from crawler import StockCrawler
from intraday_relative_strength import IntradayRelativeStrengthScanner
from market_betting_engine.runtime import run_market_betting_analysis
from market_betting_engine.positions import Position, remove_position, upsert_position
from web_database import (
    build_web_database,
    compress_web_database,
    create_recovery_database,
    restore_working_database,
)
from storage_maintenance import run_storage_maintenance
from watchlist import WatchlistManager, refresh_watchlist


PROJECT_DIR = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
load_dotenv(PROJECT_DIR / ".env")


@contextmanager
def file_lock(lock_name):
    lock_path = PROJECT_DIR / lock_name
    lock_file = lock_path.open("w")
    try:
        if os.name != "nt":
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if os.name != "nt":
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


def run_command(command, env=None, check=True):
    print(f"[Cloud Job] 실행: {' '.join(command)}")
    return subprocess.run(
        command,
        cwd=PROJECT_DIR,
        env=env,
        check=check,
        text=True,
    )


def pull_latest():
    if _BOOTSTRAPPED:
        return
    with file_lock(".cloud_git.lock"):
        run_command(["git", "pull", "--rebase", "--autostash", "origin", "main"])


STOCK_ANALYSIS_TIMERS = (
    "stock-analysis-0930.timer",
    "stock-analysis-0950.timer",
    "stock-analysis-1050.timer",
    "stock-analysis-1130.timer",
    "stock-analysis-1150.timer",
    "stock-analysis-1250.timer",
    "stock-analysis-1400.timer",
    "stock-analysis-1450.timer",
    "stock-analysis-1600.timer",
)


def install_stock_analysis_timers(*, strict=False):
    """Install nine independent full-analysis timers from the repository."""

    if os.name == "nt":
        return False

    try:
        for timer_name in STOCK_ANALYSIS_TIMERS:
            source = PROJECT_DIR / "deploy" / "oracle-cloud" / timer_name
            target = Path("/etc/systemd/system") / timer_name
            if not source.is_file():
                raise FileNotFoundError(f"timer source not found: {source}")
            run_command(
                ["sudo", "-n", "install", "-m", "0644", str(source), str(target)]
            )
        run_command(["sudo", "-n", "systemctl", "daemon-reload"])
        run_command(
            ["sudo", "-n", "systemctl", "disable", "--now", "stock-analysis.timer"],
            check=False,
        )
        run_command(
            ["sudo", "-n", "systemctl", "enable", "--now", *STOCK_ANALYSIS_TIMERS]
        )
        verification = subprocess.run(
            [
                "sudo",
                "-n",
                "systemctl",
                "show",
                *STOCK_ANALYSIS_TIMERS,
                "--property=Id",
                "--property=ActiveState",
                "--property=UnitFileState",
                "--property=NextElapseUSecRealtime",
            ],
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        report = {
            "installed_at_kst": datetime.now(KST).isoformat(timespec="seconds"),
            "timers": list(STOCK_ANALYSIS_TIMERS),
            "return_code": verification.returncode,
            "systemctl_show": verification.stdout,
            "stderr": verification.stderr,
        }
        report_path = PROJECT_DIR / "reports" / "stock_analysis_timers_latest.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if verification.returncode or verification.stdout.count("ActiveState=active") != len(STOCK_ANALYSIS_TIMERS):
            raise RuntimeError("one or more stock analysis timers are not active")
        print("[Timer Install] nine independent stock analysis timers enabled.")
        return True
    except (OSError, subprocess.CalledProcessError) as error:
        print(
            "[Timer Refresh Warning] automatic timer update failed; "
            f"the current analysis continues: {error}"
        )
        if strict:
            raise RuntimeError("stock analysis timer installation failed") from error
        return False


def refresh_storage_maintenance_timer():
    """Install and enable the independent off-hours maintenance timer."""

    if os.name == "nt":
        return False

    timer_name = "storage-maintenance.timer"
    source = PROJECT_DIR / "deploy" / "oracle-cloud" / timer_name
    target = Path("/etc/systemd/system") / timer_name
    if not source.is_file():
        print(f"[Timer Refresh Warning] source timer not found: {source}")
        return False

    needs_install = True
    try:
        if target.is_file() and source.read_bytes() == target.read_bytes():
            needs_install = False
    except OSError as error:
        print(f"[Timer Refresh] installed timer comparison skipped: {error}")

    try:
        if needs_install:
            run_command(
                ["sudo", "-n", "install", "-m", "0644", str(source), str(target)]
            )
            run_command(["sudo", "-n", "systemctl", "daemon-reload"])
        run_command(["sudo", "-n", "systemctl", "enable", "--now", timer_name])
        if needs_install:
            run_command(["sudo", "-n", "systemctl", "restart", timer_name])
        return needs_install
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"[Timer Refresh Warning] {timer_name} update failed: {error}")
        return False


def restart_trigger_server():
    """Reload the long-running trigger API after repository code updates."""

    if os.name == "nt":
        return False
    try:
        run_command(
            ["sudo", "-n", "systemctl", "try-restart", "stock-trigger.service"]
        )
        print("[Trigger Refresh] stock-trigger.service restarted.")
        return True
    except (OSError, subprocess.CalledProcessError) as error:
        print(
            "[Trigger Refresh Warning] trigger server restart failed; "
            f"the scheduled analysis continues: {error}"
        )
        return False


def push_reports(task_name):
    """Commit lightweight operational reports without rebuilding market data."""

    with file_lock(".cloud_git.lock"):
        reports_dir = PROJECT_DIR / "reports"
        if reports_dir.is_dir():
            run_command(["git", "add", "--", "reports/"])
        changed = run_command(["git", "diff", "--staged", "--quiet"], check=False)
        if changed.returncode == 0:
            print("[Cloud Job] GitHub에 반영할 변경사항이 없습니다.")
            return
        run_command(["git", "commit", "-m", f"Cloud update: {task_name} [skip ci]"])
        run_command(["git", "pull", "--rebase", "--autostash", "origin", "main"])
        run_command(["git", "push", "origin", "main"])


def push_outputs(task_name, scheduled_cron=None):
    watchlist_summary = refresh_watchlist(PROJECT_DIR / "stock_data.db")
    print(
        "[Watchlist] "
        f"updated={watchlist_summary['updated']}, "
        f"failures={len(watchlist_summary['failures'])}"
    )
    build_web_database(PROJECT_DIR / "stock_data.db", PROJECT_DIR / "web_data.db")
    compress_web_database(
        PROJECT_DIR / "web_data.db", PROJECT_DIR / "web_data.db.gz"
    )
    print("[Web Snapshot] published")
    push_reports(task_name)
    if scheduled_cron == "0 7 * * 1-5":
        recovery = create_recovery_database(
            PROJECT_DIR / "stock_data.db",
            PROJECT_DIR / "stock_data.recovery.db.gz",
        )
        print(
            "[Recovery Snapshot] "
            f"source={recovery['source_bytes']}, compressed={recovery['compressed_bytes']}"
        )


def run_full_analysis(manual=False, scheduled_slot=None):
    now = datetime.now(KST)
    env = os.environ.copy()
    env.pop("ANALYSIS_RUN_MODE", None)
    env.pop("MARKET_STRENGTH_MODE", None)
    env.pop("MARKET_STRENGTH_REQUESTED_AT_KST", None)
    env.pop("GITHUB_EVENT_SCHEDULE", None)
    env.pop("SKIP_MARKET_STRENGTH", None)
    if manual:
        env["ANALYSIS_RUN_MODE"] = "full"
    else:
        scheduled_cron = (scheduled_slot.cron if scheduled_slot is not None
                          else closest_full_analysis_cron(now.hour, now.minute))
        env["GITHUB_EVENT_SCHEDULE"] = scheduled_cron
        if scheduled_cron == "30 2 * * 1-5":
            # 14시 누적 분석에서 API 조회 범위를 벗어나는 오전 값을 보존한다.
            env["MARKET_STRENGTH_MODE"] = "checkpoint"
        else:
            # Morning strength has its own timer: a running 09:30 full-analysis
            # can otherwise swallow the 09:50 activation of the same unit.
            env["SKIP_MARKET_STRENGTH"] = "1"
    if not manual:
        try:
            from market_cash_flow import collect
            print("[Market Cash Flow]", collect(PROJECT_DIR / "stock_data.db", cron=scheduled_cron))
        except Exception as error:
            print(f"[Market Cash Flow Warning] main analysis continues: {type(error).__name__}")
    run_command([sys.executable, "main.py"], env=env)
    return scheduled_cron if not manual else None


def run_market_strength(analysis_type):
    analyzer = MarketStrengthAnalyzer(analysis_type=analysis_type)
    analyzer.run()


def run_collector(analysis_type):
    program_db = os.environ.get(
        "PROGRAM_SNAPSHOT_DB",
        str(PROJECT_DIR / "program_snapshots.db"),
    )
    collector = ProgramTradeCollector(analysis_type=analysis_type, db_path=program_db)
    asyncio.run(collector.collect())


def run_sector_flow():
    SectorFlowCollector(db_path=str(PROJECT_DIR / "stock_data.db")).run()


def run_bottom_model():
    env = os.environ.copy()
    env["ANALYSIS_RUN_MODE"] = "bottom_model"
    env.pop("GITHUB_EVENT_SCHEDULE", None)
    run_command([sys.executable, "main.py"], env=env)


def run_index_bar_collection():
    now = datetime.now(KST)
    if now.weekday() >= 5 or not (9 <= now.hour <= 15):
        print("[Index Bars] 정규장 수집 시간이 아니므로 건너뜁니다.")
        return
    crawler = StockCrawler(db_path=str(PROJECT_DIR / "stock_data.db"))
    cutoff_time = min(now.strftime("%H:%M"), "15:30")
    counts = IntradayRelativeStrengthScanner(crawler).collect_index_bars(
        trade_date=crawler.target_date,
        cutoff_time=cutoff_time,
    )
    print(
        f"[Index Bars] {crawler.target_date} {cutoff_time}: "
        + ", ".join(f"{name}={count}" for name, count in counts.items())
    )


def run_market_betting(*, job_started_at=None):
    return run_market_betting_analysis(PROJECT_DIR / "stock_data.db", job_started_at=job_started_at)


def send_close_document(day):
    from close_analysis_packet import SYNC_ROOT

    if (SYNC_ROOT / "close-document-id").is_file():
        subprocess.run(
            [str(SYNC_ROOT / ".venv312/bin/python"), str(PROJECT_DIR / "close_analysis_packet.py"),
             "--date", day, "--commit"], check=True, timeout=40,
        )


def publish_close_analysis_packet(scheduled_cron, run_id):
    from close_analysis_packet import store

    db_path = PROJECT_DIR / "stock_data.db"
    day = datetime.now(KST).strftime("%Y%m%d")
    schedule = next(((minutes, label) for minutes, cron, label in FULL_ANALYSIS_SLOTS
                     if cron == scheduled_cron), None)
    if schedule is None:
        return
    minutes, label = schedule
    slot = f"{minutes // 60:02d}:{minutes % 60:02d}"
    if slot == "16:00":
        try:
            from overnight_context import run as collect_overnight_context

            collect_overnight_context(db_path, trade_date=day, save=True)
        except Exception as error:
            print(f"[Close Packet] overnight context unavailable: {type(error).__name__}")
    try:
        data = store(db_path, day, run_id, slot=slot, cron=scheduled_cron, session=label)
        print(f"[Close Packet] date={data['date']} slot={data['slot']} rank_complete={data['rank_complete']} "
              f"rows={len(data['stocks'])}")
        send_close_document(data["date"])
    except Exception as error:
        print(f"[Close Packet Warning] existing scanner continues: {type(error).__name__}")


def finish_close_recovery(crawler):
    from closing_evidence import collect
    from close_analysis_packet import store_close_recovery

    try:
        collect(crawler)
    except Exception as error:
        print(f"[Close Recovery Evidence Warning] {type(error).__name__}; missing metrics remain unavailable")
    try:
        from top60_turnover_features import run as build_turnover

        build_turnover(crawler.db_path, crawler.target_date, "정규장(16:00)", save=True)
    except Exception as error:
        print(f"[Close Recovery Turnover Warning] {type(error).__name__}")
    try:
        if store_close_recovery(crawler.db_path, crawler.target_date):
            send_close_document(datetime.strptime(crawler.target_date, "%Y%m%d").date().isoformat())
    except Exception as error:
        print(f"[Close Recovery Document Warning] {type(error).__name__}; maintenance continues")


def run_api_verification():
    """Capture sanitized live-session evidence without promoting any field."""

    output_dir = PROJECT_DIR / "reports" / "api_probes"
    result = run_command(
        [
            sys.executable,
            "-m",
            "market_betting_engine.api_probe",
            "--all-executable",
            "--provider",
            "KIS",
            "--ticker",
            os.environ.get("MARKET_BETTING_VERIFICATION_TICKER", "005930"),
            "--output-dir",
            str(output_dir),
            "--db-path",
            str(output_dir / "api_probe_results.db"),
        ],
        check=False,
    )
    if result.returncode:
        print(
            f"[API Verification Warning] one or more probes failed "
            f"(exit={result.returncode}); the sanitized report was retained for review"
        )


def main():
    job_started_at = datetime.now(KST)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "task",
        choices=[
            "full-analysis",
            "manual-analysis",
            "morning-collector",
            "morning-strength",
            "afternoon-collector",
            "afternoon-strength",
            "closing-collector",
            "closing-strength",
            "sector-flow",
            "bottom-model",
            "watchlist-add",
            "watchlist-remove",
            "intraday-rs-backfill",
            "index-bars",
            "market-betting",
            "api-verification",
            "position-upsert",
            "position-remove",
            "storage-maintenance",
            *SCHEDULED_ANALYSIS_TASKS,
        ],
    )
    parser.add_argument("--ticker")
    parser.add_argument("--name")
    parser.add_argument("--market-cap", type=int, default=0)
    parser.add_argument("--average-price", type=float)
    parser.add_argument("--quantity", type=float)
    parser.add_argument("--thesis-status", default="UNSPECIFIED")
    parser.add_argument("--thesis-note", default="")
    parser.add_argument("--invalidation-price", type=float)
    parser.add_argument("--trade-date")
    parser.add_argument("--session", default="정규장(16:00)")
    args = parser.parse_args()
    scheduled_slot = SCHEDULED_ANALYSIS_TASKS.get(args.task)
    if scheduled_slot is not None:
        args.task = "full-analysis"
    scheduled_cron = None

    market_tasks = {
        "full-analysis", "manual-analysis", "morning-collector",
        "morning-strength", "afternoon-collector", "afternoon-strength",
        "closing-collector", "closing-strength", "sector-flow",
        "bottom-model", "index-bars", "market-betting", "api-verification",
    }
    if args.task in market_tasks and is_krx_closed():
        print(f"[Market Closed] KRX closed on {datetime.now(KST):%Y-%m-%d}; skipping {args.task}.")
        return
    if args.task == "intraday-rs-backfill" and not args.trade_date and is_krx_closed():
        print("[Market Closed] Current-day intraday RS backfill skipped.")
        return

    if args.task == "morning-collector":
        pull_latest()
        install_stock_analysis_timers(strict=True)
        refresh_storage_maintenance_timer()
        run_collector("morning")
    elif args.task == "afternoon-collector":
        pull_latest()
        run_collector("afternoon")
    elif args.task == "closing-collector":
        pull_latest()
        run_collector("closing")
    elif args.task == "index-bars":
        with file_lock(".cloud_data.lock"):
            pull_latest()
            restore_working_database(
                PROJECT_DIR / "web_data.db", PROJECT_DIR / "stock_data.db"
            )
            run_index_bar_collection()
    elif args.task == "api-verification":
        with file_lock(".cloud_data.lock"):
            pull_latest()
            run_api_verification()
    else:
        with file_lock(".cloud_data.lock"):
            if scheduled_slot is not None:
                started = datetime.now(KST)
                delay = slot_start_delay(scheduled_slot, started)
                if delay is None or is_krx_closed():
                    print(f"[Analysis Slot] {scheduled_slot.label} skipped outside its session: {started.isoformat()}")
                    return
                print(f"[Analysis Slot] {scheduled_slot.label} started={started.isoformat()} delay_minutes={delay}")
            pull_latest()
            if args.task in ("full-analysis", "manual-analysis"):
                refresh_storage_maintenance_timer()
            if args.task == "manual-analysis":
                install_stock_analysis_timers(strict=True)
            if args.task == "full-analysis":
                restart_trigger_server()
            restore_working_database(
                PROJECT_DIR / "web_data.db", PROJECT_DIR / "stock_data.db"
            )
            if args.task in ("full-analysis", "manual-analysis"):
                scheduled_cron = run_full_analysis(manual=args.task == "manual-analysis", scheduled_slot=scheduled_slot)
                receipt = None
                try:
                    receipt = run_market_betting()
                except Exception as error:
                    # The new decision-support engine must never prevent the
                    # existing scanner output from being published.
                    print(f"[Market Betting Warning] analysis failed; existing pipeline continues: {error}")
                if args.task == "full-analysis":
                    publish_close_analysis_packet(scheduled_cron, receipt.run_id if receipt is not None else None)
            elif args.task == "morning-strength":
                run_market_strength("morning")
            elif args.task == "afternoon-strength":
                run_market_strength("afternoon")
            elif args.task == "closing-strength":
                run_market_strength("closing")
                run_bottom_model()
                try:
                    from index_daily_history import collect

                    summary = collect(PROJECT_DIR / "stock_data.db")
                    print("[Index Daily]", summary)
                    from index_daily_structure import run as compute_index_structure

                    structure = compute_index_structure(PROJECT_DIR / "stock_data.db",
                                                        as_of=summary["last"], save=True)
                    print("[Index Structure]", {key: val["structure"] for key, val in structure.items()})
                except Exception as error:
                    print(f"[Index Daily Warning] 기존 결과 발행 계속: {error}")
                try:
                    from overnight_context import run as run_overnight_context

                    today = datetime.now(KST).strftime("%Y%m%d")
                    note = run_overnight_context(PROJECT_DIR / "stock_data.db", trade_date=today, save=True)
                    print("[Overnight Context]", note["date"], "news=", note["news"].get("candidate_count", 0),
                          "overnight_events=", len(note["events"]["overnight"]),
                          "calendar=", note["events"]["status"])
                except Exception as error:
                    print(f"[Overnight Context Warning] 기존 결과 발행 계속: {type(error).__name__}")
            elif args.task == "sector-flow":
                run_sector_flow()
            elif args.task == "bottom-model":
                run_bottom_model()
            elif args.task == "watchlist-add":
                WatchlistManager(PROJECT_DIR / "stock_data.db").add(
                    args.ticker, args.name, args.market_cap
                )
            elif args.task == "watchlist-remove":
                WatchlistManager(PROJECT_DIR / "stock_data.db").remove(args.ticker)
            elif args.task == "position-upsert":
                upsert_position(
                    PROJECT_DIR / "stock_data.db",
                    Position(
                        ticker=args.ticker,
                        name=args.name or args.ticker,
                        average_price=args.average_price,
                        quantity=args.quantity,
                        thesis_status=args.thesis_status,
                        thesis_note=args.thesis_note,
                        invalidation_price=args.invalidation_price,
                    ),
                )
            elif args.task == "position-remove":
                remove_position(PROJECT_DIR / "stock_data.db", args.ticker)
            elif args.task == "intraday-rs-backfill":
                crawler = StockCrawler(db_path=str(PROJECT_DIR / "stock_data.db"))
                trade_date = args.trade_date or crawler.target_date
                crawler.target_date = trade_date
                result = IntradayRelativeStrengthScanner(crawler).run(
                    trade_date=trade_date,
                    session=args.session,
                )
                print(f"[Intraday RS Backfill] saved={len(result)}")
            elif args.task == "market-betting":
                run_market_betting(job_started_at=job_started_at)
            elif args.task == "storage-maintenance":
                # Use the previous 16:00 candidate universe, never a new after-hours rank.
                try:
                    crawler = StockCrawler(db_path=str(PROJECT_DIR / "stock_data.db"))
                    crawler.scheduled_cron = "0 7 * * 1-5"
                    if not is_krx_closed() and crawler.recover_close_ranking():
                        print("[KRX Close Recovery] verified ranking saved")
                        build_web_database(PROJECT_DIR / "stock_data.db", PROJECT_DIR / "web_data.db")
                        compress_web_database(PROJECT_DIR / "web_data.db", PROJECT_DIR / "web_data.db.gz")
                        print("[Web Snapshot] recovered ranking published")
                        finish_close_recovery(crawler)
                except Exception as error:
                    print(f"[KRX Close Recovery Warning] {type(error).__name__}; maintenance continues")
                try:
                    from market_cash_flow import collect as collect_market_cash
                    today = datetime.now(KST).strftime("%Y%m%d")
                    print("[Market Cash Flow]", collect_market_cash(PROJECT_DIR / "stock_data.db", daily_date=today))
                except Exception as error:
                    print(f"[Market Cash Flow Warning] storage maintenance continues: {type(error).__name__}")
                try:
                    from stock_daily_history import collect

                    print("[Stock Daily 500B]", collect(PROJECT_DIR / "stock_data.db"))
                except Exception as error:
                    print(f"[Stock Daily 500B Warning] 기존 저장소 점검 계속: {error}")
                allow_vacuum = datetime.now(KST).weekday() == 4
                with file_lock(".cloud_git.lock"):
                    report = run_storage_maintenance(
                        PROJECT_DIR, allow_vacuum=allow_vacuum
                    )
                print(
                    "[Storage Maintenance] "
                    f"disk={report['disk']['used_percent']:.2f}% "
                    f"status={report['disk']['status']}"
                )
                push_reports(args.task)
                return
            push_outputs(args.task, scheduled_cron)


if __name__ == "__main__":
    main()
