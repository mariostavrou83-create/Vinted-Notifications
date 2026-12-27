import multiprocessing
import os
import signal
import sqlite3
import threading
import time
from queue import Empty, Full

from apscheduler.schedulers.background import BackgroundScheduler

import db
from logger import get_logger
from process_watchdog import stop_process

# Get logger for this module
logger = get_logger(__name__)

# Starting sequence
# Db check
if not os.path.exists("./data/vinted_notifications.db"):
    logger.info("Database not found, creating a new one.")
    # Create the folder if it doesn't exist
    os.makedirs("./data", exist_ok=True)
    db.create_or_update_sqlite_db("initial_db.sql")
    logger.info("Database created successfully")

import core
from rss_feed_plugin.rss_feed import rss_feed_process
from web_ui_plugin.web_ui import web_ui_process

# Global process references
telegram_process = None
rss_process = None
ebay_worker_process = None
offers_worker_process = None
order_messages_process = None
home_monitor_process = None
buying_home_monitor_process = None
home_comparison_process = None
scrape_process = None
item_extractor_process = None
dispatcher_process = None
web_ui_process_instance = None
buyer_check_process = None
current_query_refresh_delay = None
monitor_lock = threading.Lock()
shutdown_requested = threading.Event()


def ebay_history_process():
    import asyncio
    from ebay_monitor import run_delivery

    logger.info("eBay listing alerts off; historical Telegram maintenance active")
    asyncio.run(run_delivery())


def scraper_process(items_queue):
    from polling import DEFAULT_WORKERS, Poller

    logger.info(
        "Scrape process started: up to %s independent workers; interval updates apply without restart",
        DEFAULT_WORKERS,
    )
    Poller(items_queue).run(stop_when_paused=True)


def item_extractor(items_queue, new_items_queue, stop_event):
    logger.info("Item extractor process started")
    try:
        while True:
            try:
                # Wake on arrival without keeping a SQLite connection open.
                # Idle time is bounded for heartbeat and shutdown checks.
                while core.clear_item_queue(items_queue, new_items_queue, timeout=.1):
                    pass
            except Exception as exc:  # noqa: BLE001
                # The next poll retries unseen items after a failed atomic write.
                logger.error("Item extraction will retry after %s", type(exc).__name__)
                time.sleep(1)
            if stop_event.is_set():
                from frontier_heartbeats import flush

                flush()
                return
    except (KeyboardInterrupt, SystemExit):
        logger.info("Consumer process stopped")


def dispatcher_function(input_queue, rss_queue, stop_event):
    logger.info("Dispatcher process started")
    try:
        while True:
            try:
                item = input_queue.get(timeout=0.5)
            except Empty:
                if stop_event.is_set():
                    return
                continue
            # Telegram consumes the persistent outbox directly. Do not also
            # enqueue it in memory, or grow queues for disabled consumers.
            if db.get_parameter("rss_process_running") == "True":
                while not stop_event.is_set():
                    try:
                        rss_queue.put(item[:5], timeout=0.5)
                        break
                    except Full:
                        continue
    except (KeyboardInterrupt, SystemExit):
        logger.info("Dispatcher process stopped")
    except Exception:
        logger.exception("Error in dispatcher process")


def telegram_bot_process(queue):
    logger.info("Telegram bot process started")
    import asyncio

    try:
        # Import LeRobot
        from telegram_bot_plugin.telegram_bot import LeRobot

        # LeRobot owns Application.run_polling(), a synchronous lifecycle method.
        # Give this child its own loop instead of passing a non-coroutine to run().
        asyncio.set_event_loop(asyncio.new_event_loop())
        LeRobot(queue)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Telegram bot process stopped")
    except Exception:
        logger.exception("Error in telegram bot process")


def check_refresh_delay(items_queue):
    """Check if the query refresh delay has changed and update the scheduler if needed"""
    global scrape_process, current_query_refresh_delay

    # Check if the scheduler is running

    if scrape_process is None or not scrape_process.is_alive():
        return

    # Get the current value from the database
    try:
        new_delay = float(db.get_parameter("query_refresh_delay"))

        # If the delay has changed, update the scheduler
        if new_delay != current_query_refresh_delay:
            logger.info(
                f"Query refresh delay changed from {current_query_refresh_delay} to {new_delay} seconds"
            )

            # Update the global variable
            current_query_refresh_delay = new_delay

            # Remove the existing job and add a new one with the updated interval
            scrape_process.terminate()
            scrape_process.join()
            scrape_process = multiprocessing.Process(
                target=scraper_process, args=(items_queue,)
            )
            scrape_process.start()

            logger.info(
                f"Scheduler updated with new refresh delay of {new_delay} seconds"
            )
    except Exception:
        logger.exception("Error updating refresh delay")


def monitor_search_workers(items_queue, new_items_queue, rss_queue, stop_events):
    from alert_controls import state
    from process_watchdog import ensure_running

    global scrape_process, item_extractor_process, dispatcher_process
    extractor_stop, dispatcher_stop = stop_events

    if os.environ.get("MSJ_SEARCH_COHORT_BLOCKED") == "1":
        # Startup selected a committed cohort whose private route configuration
        # is unavailable. Other account and delivery workers still run.
        return

    if state("search").paused:
        # Let producers finish before their consumers exit. Terminating a
        # worker while it owns a multiprocessing queue can break the next run.
        if scrape_process is not None and scrape_process.is_alive():
            return
        extractor_stop.set()
        if item_extractor_process is None or not item_extractor_process.is_alive():
            dispatcher_stop.set()
        return

    consumers = ((item_extractor_process, extractor_stop), (dispatcher_process, dispatcher_stop))
    if any(
        event.is_set() and process is not None and process.is_alive()
        for process, event in consumers
    ):
        return
    extractor_stop.clear()
    dispatcher_stop.clear()
    dispatcher_process = ensure_running(
        dispatcher_process, dispatcher_function,
        (new_items_queue, rss_queue, dispatcher_stop), name="dispatcher",
    )
    item_extractor_process = ensure_running(
        item_extractor_process, item_extractor,
        (items_queue, new_items_queue, extractor_stop), name="item-extractor",
    )
    scrape_process = ensure_running(
        scrape_process, scraper_process, (items_queue,), name="vinted-poller",
    )


def monitor_processes(items_queue, telegram_queue, rss_queue, new_items_queue=None, search_stop_events=None):
    with monitor_lock:
        if shutdown_requested.is_set():
            return
        _monitor_processes(items_queue, telegram_queue, rss_queue, new_items_queue, search_stop_events)


def _monitor_processes(items_queue, telegram_queue, rss_queue, new_items_queue=None, search_stop_events=None):
    global telegram_process, rss_process, ebay_worker_process, offers_worker_process
    global order_messages_process, home_monitor_process, buying_home_monitor_process, home_comparison_process
    global web_ui_process_instance

    if new_items_queue is not None:
        from alert_controls import state
        from process_watchdog import ensure_running

        monitor_search_workers(items_queue, new_items_queue, rss_queue, search_stop_events)
        web_ui_process_instance = ensure_running(
            web_ui_process_instance, web_ui_process, name="dashboard"
        )

        from vinted_offers import run as offers_run

        offers_worker_process = ensure_running(
            offers_worker_process, offers_run, name="vinted-offers"
        )
        from vinted_order_messages import run as order_messages_run

        order_messages_process = ensure_running(
            order_messages_process, order_messages_run, name="vinted-order-messages"
        )
        if not state("home").paused:
            from vinted_home_controls import source_selected
            from vinted_home_monitor import run as home_monitor_run

            home_monitor_process = ensure_running(
                home_monitor_process, home_monitor_run, ("seller", True), name="vinted-home-monitor"
            )
            if source_selected("buyer"):
                buying_home_monitor_process = ensure_running(
                    buying_home_monitor_process, home_monitor_run, ("buyer", True), name="vinted-buying-home-monitor"
                )
            elif buying_home_monitor_process is not None and stop_process(
                buying_home_monitor_process, name="vinted-buying-home-monitor"
            ):
                buying_home_monitor_process = None

        from vinted_home_comparison import needs_worker, run as comparison_run

        if needs_worker():
            home_comparison_process = ensure_running(
                home_comparison_process, comparison_run, name="vinted-home-comparison",
            )

    from ebay_store import listing_alerts_enabled

    if ebay_worker_process is None or not ebay_worker_process.is_alive():
        from ebay_monitor import ebay_process

        if listing_alerts_enabled():
            target, name = ebay_process, "ebay-monitor"
        else:
            target, name = ebay_history_process, "ebay-history"
        ebay_worker_process = multiprocessing.Process(target=target, name=name)
        ebay_worker_process.start()

    # Check if the query refresh delay has changed
    # Poller reads the interval live, so changing it must not kill in-flight work.

    ### TELEGRAM ###
    # Check telegram process status
    telegram_should_run = db.get_parameter("telegram_process_running") == "True"
    # Check if the telegram token and chat ID are set
    telegram_token = db.get_parameter("telegram_token")
    telegram_chat_id = db.get_parameter("telegram_chat_id")
    if not telegram_token or not telegram_chat_id:
        telegram_should_run = False
    telegram_is_running = telegram_process is not None and telegram_process.is_alive()

    if telegram_should_run and not telegram_is_running:
        # Start telegram process
        logger.info("Starting telegram bot process.")
        telegram_process = multiprocessing.Process(
            target=telegram_bot_process, args=(telegram_queue,)
        )
        telegram_process.start()
    elif not telegram_should_run and telegram_is_running:
        # Stop telegram process
        logger.info("Stopping telegram bot process.")
        if stop_process(telegram_process, name="telegram"):
            telegram_process = None

    ### RSS ###
    # Check RSS process status
    rss_should_run = db.get_parameter("rss_process_running") == "True"
    rss_is_running = rss_process is not None and rss_process.is_alive()

    if rss_should_run and not rss_is_running:
        # Start RSS process
        logger.info("Starting RSS process based on database status")
        rss_process = multiprocessing.Process(
            target=rss_feed_process, args=(rss_queue,)
        )
        rss_process.start()
    elif not rss_should_run and rss_is_running:
        # Stop RSS process
        logger.info("Stopping RSS process based on database status")
        if stop_process(rss_process, name="rss"):
            rss_process = None


def plugin_checker():
    # Get telegram and rss enable status
    telegram_enabled = db.get_parameter("telegram_enabled")
    logger.info(f"Telegram enabled: {telegram_enabled}")
    rss_enabled = db.get_parameter("rss_enabled")
    logger.info(f"RSS enabled: {rss_enabled}")

    # Reset process status at startup
    db.set_parameter("telegram_process_running", telegram_enabled)
    db.set_parameter("rss_process_running", rss_enabled)


if __name__ == "__main__":

    import alert_controls
    import search_settings

    backup_path = search_settings.ensure_schema()
    import vinted_autobuy

    vinted_autobuy.configure()
    from alert_delivery import log_listing_health
    from contextlib import closing

    with closing(search_settings.connection()) as health_conn:
        log_listing_health(health_conn, time.time())
    if backup_path:
        logger.info(
            "Search controls migration complete; verified database backup: %s",
            backup_path,
        )

    from finder_buy_guides import apply_release as load_buying_guides, coverage as buying_guide_coverage

    try:
        load_buying_guides()
        from vinted_home_guides import install as install_home_guides

        logger.info("Home-only buying guides installed this startup: %s", install_home_guides())
        logger.info(
            "Finder buying guides: active=%s with_guidance=%s with_reference=%s "
            "Home_sent_24h=%s Vinted_saved_sent_24h=%s recent_Home_receipts=%s",
            *buying_guide_coverage(),
        )
    except Exception as exc:
        logger.warning("Finder buying guide release deferred: %s", type(exc).__name__)

    from search_audit_release import apply_once as apply_search_audit

    try:
        audit_release = apply_search_audit()
    except Exception:
        # A concurrent owner edit must stop this guarded settings release, not
        # take otherwise healthy monitoring offline. apply_once rolls back its
        # entire transaction before raising; verify the marker after deployment.
        logger.exception("Audited search release not applied; saved settings retained")
        audit_release = None
    if audit_release:
        logger.info("Approved search audit applied: %s", audit_release)

    from search_review_release import apply_once as apply_search_review

    try:
        review_release = apply_search_review()
    except Exception:
        logger.exception("Reviewed search edits not applied; saved settings retained")
        review_release = None
    if review_release:
        logger.info("Reviewed search edits applied: %s", review_release)

    from vinted_offer_storage_recovery import run_once as recover_offer_storage

    try:
        storage_recovery = recover_offer_storage()
        if storage_recovery != "not_requested":
            logger.info("Vinted offers storage incident recovery: result=%s", storage_recovery)
    except Exception as exc:  # noqa: BLE001 -- keep a saved pause on failed repair
        logger.warning("Vinted offers storage incident recovery unavailable: %s", type(exc).__name__)

    from vinted_buyer import import_auth_results_once

    import_auth_results_once()

    # Only an explicit owner-attestation marker can resolve an uncertain saved
    # attempt. This local operation sends no marketplace or payment request.
    if os.environ.get("MSJ_OWNER_FAILED_PAYMENT_ON_START"):
        from vinted_owner_payment_resolution import run_once as resolve_owner_failure

        resolve_owner_failure()

    # Run db migrations
    current_version = db.get_parameter("version")
    # Check if there is a file that starts with the current version in the migrations folder. We keep comparing until
    # we find no migration files that start with the current version.
    migration_files = [f for f in os.listdir("migrations")]
    while True:
        migration_file = next(
            (f for f in migration_files if f.startswith(current_version)), None
        )
        if migration_file:
            logger.info(f"Running migration: {migration_file}")
            db.create_or_update_sqlite_db("./migrations/" + migration_file)
            # Increment the version
            current_version = db.get_parameter("version")
        else:
            break

    from resource_controls import apply_deployment_targets

    try:
        targets = apply_deployment_targets()
    except (ValueError, OSError, sqlite3.Error) as exc:
        logger.warning("Finder alert targets deferred: error_type=%s", type(exc).__name__)
    else:
        if targets is not None:
            logger.info("Finder alert targets applied: home_seconds=%d saved_search_seconds=%d", *targets)

    if os.environ.get("MSJ_ORIGINAL_URL_SELECTION"):
        try:
            from original_search_selection import apply_once as select_originals

            selection = select_originals()
            if selection is not None:
                logger.info("Original saved-search selection: %s", selection)
        except Exception as exc:
            logger.warning("Original saved-search selection rolled back: %s", type(exc).__name__)

    # Only this parent startup can change the live saved-search cohort. A stale
    # plan retains the original two clients; a committed plan restores five.
    from search_cohort_activation import startup as select_search_cohort, emit_startup_preview

    emit_startup_preview()
    cohort = select_search_cohort()
    if cohort["state"] != "not_requested":
        logger.info("Saved-search cohort startup: state=%s searches=%s routes=%s reason_code=%s",
                    cohort["state"], cohort.get("searches"), cohort.get("routes"),cohort.get("reason_code","none"))

    # Splits the confirmed five routes across ten once five more proxies are added.
    from search_route_expansion import startup as expand_search_routes

    expanded = expand_search_routes()
    if expanded["state"] != "not_requested":
        logger.info("Saved-search route expansion: state=%s routes=%s reason_code=%s",
                    expanded["state"], expanded["routes"], expanded.get("reason_code", "none"))

    # Runs after the cohort is confirmed and before any worker reads a search.
    from october_search_rebuild import startup as rebuild_october_searches

    rebuild_october_searches()

    from october_search_report import emit as emit_october_report, emit_current

    emit_october_report()
    emit_current()

    from search_wording_probe import startup as probe_wording

    probe_wording()

    # Plugin checker
    plugin_checker()

    # Create a shared queue
    # Apply backpressure if extraction slows; never accumulate an unlimited
    # number of complete catalogue responses as more searches are added.
    items_queue = multiprocessing.Queue(maxsize=64)
    new_items_queue = multiprocessing.Queue(maxsize=128)
    rss_queue = multiprocessing.Queue(maxsize=128)
    telegram_queue = multiprocessing.Queue(maxsize=128)

    # Start only the workers needed for the persisted alert settings.
    current_query_refresh_delay = float(db.get_parameter("query_refresh_delay"))
    search_stop_events = (multiprocessing.Event(), multiprocessing.Event())
    logger.info(
        "Listing alerts at startup: home_paused=%s search_paused=%s",
        alert_controls.state("home").paused, alert_controls.state("search").paused,
    )
    monitor_search_workers(items_queue, new_items_queue, rss_queue, search_stop_events)

    # 4. Set up a scheduler to monitor processes
    # This will check the process status in the database and start/stop processes as needed
    monitor_scheduler = BackgroundScheduler()
    monitor_scheduler.add_job(
        monitor_processes,
        "interval",
        seconds=5,
        args=[items_queue, telegram_queue, rss_queue, new_items_queue, search_stop_events],
        name="process_monitor",
    )
    monitor_scheduler.start()

    # 5. Create and start the Web UI process
    # This process will provide a web interface to control the application
    web_ui_process_instance = multiprocessing.Process(target=web_ui_process)
    web_ui_process_instance.start()

    if os.environ.get("MSJ_PAYMENT_RECONCILE_ON_START"):
        from vinted_payment_check import run_once as run_payment_check_once

        payment_check_process = multiprocessing.Process(
            target=run_payment_check_once, name="existing-payment-status-check"
        )
        payment_check_process.start()

    if os.environ.get("MSJ_BUYER_RECOVERY_ON_LINK"):
        from vinted_session_recovery import run_if_ready

        recovery_process = multiprocessing.Process(
            target=run_if_ready, name="private-session-recovery"
        )
        recovery_process.start()

    if os.environ.get("MSJ_BUYER_CHECK_ON_START"):
        from vinted_connection_check import run_once

        buyer_check_process = multiprocessing.Process(
            target=run_once, name="buyer-connection-check"
        )
        buyer_check_process.start()

    network_check_process = None
    if os.environ.get("MSJ_NETWORK_CHECK_ON_START"):
        from vinted_network_check import run_once as run_network_check_once

        network_check_process = multiprocessing.Process(
            target=run_network_check_once, name="private-network-connection-check"
        )
        network_check_process.start()

    alert_check_process = None
    if os.environ.get("MSJ_ALERT_CHECK_ON_START"):
        from vinted_alert_check import run_once as run_alert_check_once

        alert_check_process = multiprocessing.Process(
            target=run_alert_check_once, name="private-alert-verification"
        )
        alert_check_process.start()

    recovery_check_process = None
    if os.environ.get("MSJ_SERVICE_RECOVERY_CHECK_ON_START"):
        from supabase_service_recovery_check import run_once as run_recovery_check_once

        recovery_check_process = multiprocessing.Process(
            target=run_recovery_check_once, name="private-service-recovery-check"
        )
        recovery_check_process.start()

    telegram_review_process = None
    if (
        os.environ.get("MSJ_TELEGRAM_REVIEW_ON_START")
        or os.environ.get("MSJ_TELEGRAM_ITEM_APPROVAL_ON_START")
        or os.environ.get("MSJ_TELEGRAM_RECONCILE_ON_START")
        or os.environ.get("MSJ_TELEGRAM_ENABLE_ON_START")
    ):
        from vinted_telegram_review import run_once as run_telegram_review_once

        telegram_review_process = multiprocessing.Process(
            target=run_telegram_review_once, name="private-telegram-checkout-review"
        )
        telegram_review_process.start()

    parent_pid = os.getpid()

    def stop_main(signum, frame):
        # Watchdog replacements may inherit handlers when forked. Their normal
        # terminate behavior must remain independent of the parent's cleanup.
        if os.getpid() != parent_pid:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            return
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_main)

    try:
        # Workers can be replaced by the watchdog; do not join obsolete handles.
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        logger.info("Main process interrupted")
    finally:
        shutdown_requested.set()
        monitor_scheduler.shutdown(wait=False)
        # A running watchdog must finish before we capture the final handles;
        # otherwise it could start an orphan replacement during shutdown.
        with monitor_lock:
            for process in (
                scrape_process,
                item_extractor_process,
                dispatcher_process,
                web_ui_process_instance,
                ebay_worker_process,
                offers_worker_process,
                order_messages_process,
                home_monitor_process,
                buying_home_monitor_process,
                home_comparison_process,
                telegram_process,
                rss_process,
                buyer_check_process,
                network_check_process,
                alert_check_process,
                recovery_check_process,
                telegram_review_process,
            ):
                if process:
                    stop_process(process, name=process.name)
        logger.info("All processes terminated")

