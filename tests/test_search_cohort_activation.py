"""Offline guarded five-route startup: cohort, Home and purchase isolation."""

import ast
import json
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from test_search_draft_import import DraftImportTests

import db
import home_search_scope
import original_search_selection
import search_cohort_activation as activation
import search_draft_import
import search_settings
import vinted_budget
import vinted_keywords
from search_proxy_routes import ASSIGNMENT_KEY, ENVIRONMENT_KEY, HOLD_KEY, SearchProxyRoutes, parse_routes
from vinted_buyer import BuyerError

REAL_PREFLIGHT = activation.preflight


class ActivationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = DraftImportTests("test_one_hundred_paused_rows_preserve_all_existing_data_and_live_routes")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE search_dashboard SET revision=1 WHERE query_id=41")
            conn.execute("UPDATE search_dashboard SET paused=0 WHERE query_id=42")
            conn.execute("INSERT INTO vinted_home_guides VALUES(42,'dedicated_home')")
            conn.execute("INSERT INTO parameters VALUES(?,?)", (original_search_selection.MARKER,
                         json.dumps({"changed":[[41,0,0]]})))
            conn.executemany("INSERT INTO parameters VALUES(?,?)", [
                ("vinted_catalogue_auth_cooldown_until", "2000000500"),
                ("vinted_catalogue_rate_recovery", "20:2000001000:0.1"),
                ("home_monitor_enabled", "1"),
                ("saved_search_alerts_paused", "0"),
            ])
        self.drafts = search_draft_import.apply(self.fixture.raw())
        self.old_routes = [dict(name=name, proxy=f"http://review-user:review-secret@proxy{i}.example:8000", searches="assign-once")
                           for i,name in enumerate(("one","two"),1)]
        self.env = {ENVIRONMENT_KEY:json.dumps(self.old_routes), "MSJ_INDIVIDUAL_SEARCHES":"1"}
        self.names = ["one","two","fixed3","fixed4","fixed5"]
        self.plan = activation.preview(self.fixture.manifest["batch_id"], self.drafts["folder_id"], self.names, environ=self.env)
        self.pending = [dict(name=name, proxy=f"http://review-user:review-secret@proxy{i}.example:8000", searches=self.plan["routes"][name])
                        for i,name in enumerate(self.names,1)]
        self.env[activation.PENDING_ENV] = json.dumps(self.pending)
        self.env[activation.PLAN_ENV] = json.dumps(self.plan)
        self.preflight = self.enterContext(patch.object(activation,"preflight",return_value={"checked":5,"distinct_ipv4":5}))
        self.enterContext(patch.object(activation.time,"time",return_value=2000000100.0))

    def parameters(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            return dict(conn.execute("SELECT key,value FROM parameters"))

    def snapshot(self):
        return self.fixture.snapshot()

    def active(self):
        return sorted(vinted_keywords.expand(search_settings.active_queries()))

    def home(self):
        return [s["id"] for s in home_search_scope.active_searches()]

    def test_preview_is_read_only_and_never_logs_credentials(self):
        self.env[activation.PREVIEW_ENV] = json.dumps({"batch_id":self.plan["batch_id"], "folder_id":self.plan["folder_id"]})
        before = self.snapshot()
        with self.assertLogs(activation.logger, level="INFO") as logs:
            result = activation.emit_startup_preview(environ=self.env)
        self.assertEqual(result["plan"], self.plan)
        text = " ".join(logs.output)
        self.assertIn("Search cohort preview:",text)
        self.assertIn("proxy1.example",text)
        self.assertNotIn("review-user",text)
        self.assertNotIn("review-secret",text)
        self.assertNotIn("http://",text)
        self.assertEqual(self.snapshot(),before)
        self.preflight.assert_not_called()

    def test_no_armed_plan_retains_two_clients_and_all_existing_data(self):
        del self.env[activation.PLAN_ENV]
        before, original = self.snapshot(), self.env[ENVIRONMENT_KEY]
        self.assertEqual(activation.startup(environ=self.env)["state"],"not_requested")
        self.assertEqual(self.env[ENVIRONMENT_KEY],original)
        self.assertEqual(self.snapshot(),before)
        self.preflight.assert_not_called()

    def test_atomic_success_changes_only_saved_cohort_and_preserves_full_home_scope_and_holds(self):
        before = self.parameters()
        home = self.home()
        self.assertIn(41,home)  # An earlier automatically restored guide.
        self.assertIn(42,home)  # A dedicated Home-only guide.
        result = activation.startup(environ=self.env)
        self.assertEqual(result["state"],"activated")
        self.preflight.assert_called_once()
        self.assertEqual(self.active(),sorted(q for ids in self.plan["routes"].values() for q in ids))
        self.assertEqual(self.home(),home)
        self.assertFalse(set(self.plan["new_ids"]) & set(self.home()))
        self.assertEqual(self.env[ENVIRONMENT_KEY],self.env[activation.PENDING_ENV])
        after = self.parameters()
        for key,value in before.items():
            if key not in (ASSIGNMENT_KEY,HOLD_KEY):
                self.assertEqual(after[key],value,key)
        self.assertEqual(json.loads(after[ASSIGNMENT_KEY]),self.plan["routes"])
        self.assertEqual(json.loads(after[HOLD_KEY]),dict(one=2000000000,two=2000000001,fixed3=0,fixed4=0,fixed5=0))
        for query_id in self.plan["old_ids"]:
            self.assertTrue(search_settings.get_search(query_id)["paused"])
        for query_id in self.plan["new_ids"]:
            search = search_settings.get_search(query_id)
            self.assertFalse(search["paused"])
            self.assertTrue(search["rebaseline"])
            self.assertFalse(search["vinted_variants"][0]["primed"])
        routes = SearchProxyRoutes(parse_routes(self.env[ENVIRONMENT_KEY]), catalogue_factory=lambda **_:object())
        routes.validate_active(dict.fromkeys(self.active()))
        with closing(sqlite3.connect(json.loads(after[activation.COMMIT_KEY])["backup"])) as conn:
            self.assertEqual(search_draft_import._active(conn),list(range(1,41)))

    def test_stale_definition_and_proxy_rebinding_leave_two_clients_and_database_unchanged(self):
        for change in ("notes","proxy","malformed_plan","missing_proxy"):
            with self.subTest(change=change):
                env = dict(self.env)
                with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
                    if change == "notes":
                        conn.execute("UPDATE search_preferences SET reminder='Owner changed this' WHERE query_id=?", (self.plan["new_ids"][0],))
                if change == "proxy":
                    pending = json.loads(env[activation.PENDING_ENV])
                    pending[0]["proxy"] = "http://other.example:8000"
                    env[activation.PENDING_ENV] = json.dumps(pending)
                if change == "malformed_plan":
                    env[activation.PLAN_ENV] = "{}"
                if change == "missing_proxy":
                    del env[activation.PENDING_ENV]
                before = self.snapshot()
                result = activation.startup(environ=env)
                self.assertEqual(result["state"],"deferred")
                self.assertEqual(self.snapshot(),before)
                self.assertEqual(env[ENVIRONMENT_KEY],self.env[ENVIRONMENT_KEY])
                self.assertNotIn(activation.BLOCKED_ENV,env)
        self.preflight.assert_not_called()

    def test_failed_preflight_and_failure_mid_transaction_roll_back_all_state(self):
        before = self.snapshot()
        self.preflight.side_effect = ValueError("private proxy check failure")
        self.assertEqual(activation.startup(environ=self.env)["state"],"deferred")
        self.assertEqual(self.snapshot(),before)
        self.preflight.side_effect = None
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("""CREATE TRIGGER fail_cohort BEFORE UPDATE ON search_dashboard
                WHEN NEW.query_id=80 AND NEW.paused=0 BEGIN SELECT RAISE(ABORT,'offline transaction failure'); END""")
        before = self.snapshot()
        self.assertEqual(activation.startup(environ=self.env)["state"],"deferred")
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(self.active(),list(range(1,41)))

    def test_existing_proxy_hold_defers_without_any_preflight_and_preserves_global_wait(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE parameters SET value=? WHERE key=?", (json.dumps({"one":2000000237,"two":2000000001}),HOLD_KEY))
        before = self.snapshot()
        result = activation.startup(environ=self.env)
        self.assertEqual(result,{"state":"deferred","reason_code":"held_proxy_or_preflight_provider"})
        self.assertEqual(self.snapshot(),before)
        self.preflight.assert_not_called()

    def test_preflight_refusal_is_durable_before_old_clients_resume_and_stops_repeat_checks(self):
        self.preflight.side_effect = activation.PreflightFailed({"one":2000000237,"fixed3":2000000300},2000000250)
        result = activation.startup(environ=self.env)
        self.assertEqual(result,{"state":"deferred","reason_code":"preflight_failed"})
        self.assertEqual(self.active(),list(range(1,41)))
        parameters = self.parameters()
        self.assertEqual(json.loads(parameters[HOLD_KEY]),{"one":2000000237,"two":2000000001})
        self.assertEqual(parameters["vinted_catalogue_auth_cooldown_until"],"2000000500")
        self.assertEqual(json.loads(parameters[activation.PREFLIGHT_HOLDS_KEY]),
                         {"routes":{"one":2000000237,"fixed3":2000000300},"provider_until":2000000250})
        self.preflight.reset_mock()
        self.assertEqual(activation.startup(environ=self.env)["reason_code"],"held_proxy_or_preflight_provider")
        self.preflight.assert_not_called()

    def test_unpersistable_proxy_refusal_blocks_saved_polling_instead_of_falling_back(self):
        self.preflight.side_effect = activation.PreflightFailed({"one":2000000237})
        before = self.snapshot()
        with patch.object(activation,"_record_preflight_refusal",side_effect=activation.RefusalStorageFailed):
            result = activation.startup(environ=self.env)
        self.assertEqual(result,{"state":"blocked","reason_code":"proxy_refusal_storage_failed"})
        self.assertEqual(self.env[activation.BLOCKED_ENV],"1")
        self.assertEqual(self.snapshot(),before)

    def test_preflight_has_no_db_write_lock_and_concurrent_owner_edit_is_revalidated(self):
        def owner_edit(routes):
            with closing(sqlite3.connect(db.DB_PATH,timeout=.01)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE search_preferences SET reminder='Edited during connectivity check' WHERE query_id=?", (self.plan["new_ids"][-1],))
            return {"checked":5,"distinct_ipv4":5}
        self.preflight.side_effect = owner_edit
        result = activation.startup(environ=self.env)
        self.assertEqual(result["state"],"deferred")
        self.assertEqual(self.active(),list(range(1,41)))
        self.assertNotIn(activation.COMMIT_KEY,self.parameters())
        self.assertEqual(search_settings.get_search(self.plan["new_ids"][-1])["reminder"],"Edited during connectivity check")

    def test_committed_restart_uses_five_without_recheck_or_overwriting_later_edits(self):
        original = self.env[ENVIRONMENT_KEY]
        activation.startup(environ=self.env)
        query_id = self.plan["new_ids"][0]
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE queries SET query_name='Owner renamed this' WHERE id=?", (query_id,))
            conn.execute("UPDATE search_dashboard SET paused=1,revision=revision+1 WHERE query_id=?", (query_id,))
        self.preflight.reset_mock()
        self.env[ENVIRONMENT_KEY] = original
        self.env[activation.PLAN_ENV] = "stale plan is ignored after a recorded commit"
        before = self.snapshot()
        self.assertEqual(activation.startup(environ=self.env)["state"],"committed")
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(self.env[ENVIRONMENT_KEY],self.env[activation.PENDING_ENV])
        self.preflight.assert_not_called()

    def test_missing_committed_credentials_blocks_saved_workers_only_without_respawn(self):
        activation.startup(environ=self.env)
        del self.env[activation.PENDING_ENV]
        before = self.snapshot()
        self.assertEqual(activation.startup(environ=self.env)["state"],"blocked")
        self.assertEqual(self.env[activation.BLOCKED_ENV],"1")
        self.assertEqual(self.snapshot(),before)
        tree = ast.parse(Path("vinted_notifications.py").read_text())
        node = next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="monitor_search_workers")
        namespace = {"os":os,"scrape_process":None,"item_extractor_process":None,"dispatcher_process":None}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"supervisor-test","exec"),namespace)
        with patch.dict(os.environ,self.env), patch("process_watchdog.ensure_running") as start:
            namespace["monitor_search_workers"](None,None,None,(Mock(),Mock()))
        start.assert_not_called()

    def test_home_only_purchase_exception_does_not_change_saved_purchase_policy(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO vinted_search_budgets(query_id,max_total) VALUES(1,2000)")
            conn.execute("""INSERT INTO alert_outbox(item_id,query_id,search_name,content,url,title,price,currency,found_at)
                VALUES('home-item',1,'old','🏠 Home','https://example.test/item','top','5','GBP',100)""")
            conn.execute("INSERT INTO vinted_alert_details VALUES('home-item',?)", (json.dumps({"home_discovery":{"version":1,"womens_clothing":True,"source_role":"seller"}}),))
        self.plan = activation.preview(self.plan["batch_id"],self.plan["folder_id"],self.names,environ=self.env)
        self.env[activation.PLAN_ENV] = json.dumps(self.plan)
        activation.startup(environ=self.env)
        with patch.dict(os.environ,{"MSJ_AUTOBUY_PRICE_POLICY":""}), patch("vinted_home_controls.source_selected",return_value=True):
            self.assertEqual(vinted_budget.purchase_limits({"query_id":1,"item_id":"home-item"}).total_maximum,2000)
            with self.assertRaises(BuyerError):
                vinted_budget.purchase_limits({"query_id":1,"item_id":"saved-item"})
            self.assertEqual(vinted_budget.purchase_limits({"query_id":self.plan["new_ids"][0],"item_id":"new-saved"}).total_maximum,2500)
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE search_dashboard SET revision=revision+1 WHERE query_id=1")
        self.assertNotIn(1,self.home())  # A later owner edit supersedes automatic preservation.

    def test_old_pending_saved_alerts_cancel_but_home_receipts_leases_and_ebay_survive(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO search_platforms(query_id,ebay_enabled,ebay_generation) VALUES(2,1,9)")
            for item,content,platform,lease,receipt in (("saved","saved","vinted",0,None),
                    ("home","🏠 Home","vinted",0,None),("home-json","legacy","vinted",0,None),
                    ("leased","saved","vinted",4102444800,None),("receipt","saved","vinted",0,99),
                    ("ebay","saved","ebay",0,None)):
                conn.execute("""INSERT INTO alert_outbox(item_id,query_id,search_name,content,url,title,price,currency,
                    found_at,platform,leased_until,telegram_message_id) VALUES(?,2,'old',?,'','item','5','GBP',100,?,?,?)""",
                             (item,content,platform,lease,receipt))
            conn.execute("INSERT INTO vinted_alert_details VALUES('home-json',?)", (json.dumps({"home_discovery":{}}),))
        self.plan = activation.preview(self.plan["batch_id"],self.plan["folder_id"],self.names,environ=self.env)
        self.env[activation.PLAN_ENV] = json.dumps(self.plan)
        self.assertEqual(activation.startup(environ=self.env)["state"],"activated")
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            statuses = dict(conn.execute("SELECT item_id,status FROM alert_outbox"))
            platform = conn.execute("SELECT vinted_enabled,ebay_enabled,ebay_generation FROM search_platforms WHERE query_id=2").fetchone()
        self.assertEqual(statuses["saved"],"cancelled")
        for item in ("home","home-json","leased","receipt","ebay"):
            self.assertEqual(statuses[item],"pending")
        self.assertEqual(platform,(0,1,9))
        self.assertFalse(search_settings.get_search(2)["paused"])
        self.assertIn(2,self.home())


class ProxyPreflightTests(unittest.TestCase):
    def routes(self):
        return parse_routes(json.dumps([dict(name=f"route{i}",proxy=f"http://secret-user:secret-pass@proxy{i}.example:8000",searches=list(range(i*20+1,i*20+21))) for i in range(5)]))

    def test_five_provider_gets_are_bounded_and_use_no_environment_or_redirects(self):
        clients = []
        def client(**kwargs):
            index = int(kwargs["proxy"].split("@proxy")[1].split(".")[0])
            self.assertFalse(kwargs["trust_env"])
            self.assertFalse(kwargs["follow_redirects"])
            self.assertEqual(kwargs["timeout"].connect,2)
            self.assertEqual(kwargs["timeout"].read,5)
            response = Mock(status_code=200)
            response.iter_bytes.return_value = [f"8.8.8.{index+1}\n".encode()]
            manager = Mock()
            manager.__enter__ = Mock(return_value=response)
            manager.__exit__ = Mock(return_value=False)
            instance = Mock()
            instance.stream.return_value = manager
            instance.__enter__ = Mock(return_value=instance)
            instance.__exit__ = Mock(return_value=False)
            clients.append(instance)
            return instance
        with patch("httpx.Client",side_effect=client):
            self.assertEqual(REAL_PREFLIGHT(self.routes()),{"checked":5,"distinct_ipv4":5})
        self.assertEqual(len(clients),5)
        for client in clients:
            client.stream.assert_called_once_with("GET","https://ipv4.webshare.io/")

    def test_duplicate_egress_and_transport_errors_reject_without_exposing_credentials(self):
        for body, error in ((b"8.8.8.8",None),(b"not-an-ip",None),(b"x"*65,None),(None,RuntimeError("http://secret-user:secret-pass@private"))):
            with self.subTest(body=body):
                response = Mock(status_code=200)
                response.iter_bytes.return_value=[body]
                manager = Mock(__enter__=Mock(return_value=response),__exit__=Mock(return_value=False))
                client = Mock(stream=Mock(return_value=manager))
                client.__enter__=Mock(return_value=client)
                client.__exit__=Mock(return_value=False)
                with patch("httpx.Client",return_value=client,side_effect=error):
                    with self.assertRaisesRegex(ValueError,"preflight_failed") as caught:
                        REAL_PREFLIGHT(self.routes())
                self.assertNotIn("secret",str(caught.exception))
                self.assertNotIn("http",str(caught.exception))

    def test_actual_407_and_provider_429_preserve_retry_after_and_connect_proxy_error_floor(self):
        import httpx
        def client(**kwargs):
            index = int(kwargs["proxy"].split("@proxy")[1].split(".")[0])
            if index == 2:
                raise httpx.ProxyError("private proxy URL must not escape")
            response = Mock(status_code={0:407,1:429}.get(index,200),
                            headers={"Retry-After":str({0:137,1:149}.get(index,0))})
            response.iter_bytes.return_value=[f"8.8.8.{index+1}".encode()]
            manager = Mock(__enter__=Mock(return_value=response),__exit__=Mock(return_value=False))
            instance = Mock(stream=Mock(return_value=manager))
            instance.__enter__=Mock(return_value=instance)
            instance.__exit__=Mock(return_value=False)
            return instance
        with patch("httpx.Client",side_effect=client), patch.object(activation.time,"time",return_value=1000):
            with self.assertRaises(activation.PreflightFailed) as caught:
                REAL_PREFLIGHT(self.routes())
        self.assertEqual(caught.exception.proxy_holds,{"route0":1137,"route2":1060})
        self.assertEqual(caught.exception.provider_until,1149)


if __name__ == "__main__":
    unittest.main()
