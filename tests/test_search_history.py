"""Private historical review and saved-search wake-ups use offline fixtures only."""

import csv
import io
import json
import sqlite3
import unittest
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from unittest.mock import Mock, patch

import db
import polling
import search_history
import search_settings
import vinted_keywords
from test_search_controls import DatabaseFixture
from web_ui_plugin.web_ui import create_app


class HistoryTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.path = Path(db.DB_PATH)
        self.folder = self.path.parent / 'backups'
        self.folder.mkdir(exist_ok=True)
        self.app = create_app({'TESTING': True, 'SESSION_COOKIE_SECURE': False})
        self.client = self.app.test_client()
        self.url = '/search-history?start=2026-03-28&end=2026-03-29'

    def save(self, stamp):
        path = self.folder / ('before-search-controls-' + stamp + '000000Z.sqlite3')
        with closing(sqlite3.connect(self.path)) as src, closing(sqlite3.connect(path)) as dest:
            src.backup(dest)
        return path

    def snapshots(self):
        with closing(search_settings.connection()) as con, con:
            con.execute("UPDATE queries SET query_name='=not_a_formula',query=? WHERE id=1",
                        ('https://www.vinted.co.uk/catalog?brand_ids[]=3&catalog[]=12&size_ids[]=4&price_to=20',))
            con.execute("INSERT OR REPLACE INTO search_preferences(query_id,reminder,exclusions) VALUES(1,?,?)",
                        ('private note', json.dumps(['bundle', 'no trim'])))
            con.execute("INSERT OR REPLACE INTO search_dashboard(query_id,paused) VALUES(2,1)")
            con.execute("INSERT OR REPLACE INTO search_dashboard(query_id,archived) VALUES(3,1)")
            con.execute("INSERT INTO vinted_home_guides VALUES(4,'fixture')")
            con.execute("INSERT OR REPLACE INTO vinted_search_budgets VALUES(1,2000,220)")
            vinted_keywords.save(con, 1, 'https://www.vinted.co.uk/catalog', ['zip up', 'trim'])
            con.execute("UPDATE vinted_keyword_variants SET actual_interval=3.4")
        settings = self.save('20260329T093000')
        with closing(search_settings.connection()) as con, con:
            con.execute("UPDATE queries SET query_name='later edit' WHERE id=1")
            for i, (iso, platform, content, status) in enumerate([
                ('2026-03-27T23:59:59Z','vinted','before','sent'),
                ('2026-03-28T00:00:00Z','vinted','one','sent'),
                ('2026-03-29T22:59:59Z','vinted','two','sent'),
                ('2026-03-29T23:00:00Z','vinted','after','sent'),
                ('2026-03-29T22:59:51Z','vinted','🏠 home','sent'),
                ('2026-03-29T22:59:51Z','ebay','other','sent'),
                ('2026-03-29T22:59:52Z','vinted','failed','failed')]):
                t = datetime.fromisoformat(iso).timestamp()
                con.execute("""INSERT INTO alert_outbox(item_id,query_id,search_name,content,url,title,
                    price,currency,found_at,status,sent_at,platform)
                    VALUES(?,1,'test',?,'','private title','1','GBP',?,?,?,?)""",
                            (str(i),content,t,status,t,platform))
        return settings, self.save('20260330T100000')

    def test_snapshot_uk_days_filters_only_sent_and_immutable(self):
        files = self.snapshots()
        before = [file.read_bytes() for file in files]
        report = search_history.report(self.path,'2026-03-28','2026-03-29')
        self.assertEqual([n for _,n in report['days']], [1,1])
        self.assertEqual((report['sent'], report['matched'], len(report['rows']), report['checks']), (2,1,41,42))
        self.assertEqual(report['interval'], 3.4)
        data = search_history.export_csv(report).decode('utf-8-sig')
        row = next(csv.DictReader(io.StringIO(data)))
        self.assertEqual(row['Search'], "'=not_a_formula")
        self.assertEqual(row['Keywords'], 'zip up | trim')
        self.assertEqual(row['Max total GBP'], '20.00')
        self.assertEqual(row['Brand IDs'], '3')
        self.assertNotIn('private', data)
        self.assertNotIn('later edit', data)
        self.assertEqual(before, [file.read_bytes() for file in files])

    def test_owner_only_html_and_csv(self):
        self.snapshots()
        with patch('search_history.report') as report:
            self.assertEqual(self.client.get(self.url).status_code,302)
            self.assertEqual(self.client.get(self.url+'&format=csv').status_code,302)
            report.assert_not_called()
        with closing(search_settings.connection()) as con, con:
            con.execute("UPDATE dashboard_auth SET password_hash='offline'")
        with self.client.session_transaction() as session:
            session['owner'] = True
        page = self.client.get(self.url)
        self.assertEqual(page.status_code,200)
        self.assertIn('no trim', page.text)
        self.assertIn('3.4s',page.text)
        self.assertNotIn('private title', page.text)
        download = self.client.get(self.url + '&format=csv')
        self.assertIn('no-store', download.headers['Cache-Control'])
        self.assertIn('attachment', download.headers['Content-Disposition'])
        self.assertIn('zip up | trim',download.text)
        self.assertEqual(self.client.get('/search-history?start=bad&end=bad').status_code,400)

    def test_never_claim_missing_history_is_zero(self):
        missing = self.path.parent / 'no-snapshots' / 'database.sqlite3'
        with self.assertRaises(ValueError):
            search_history.report(missing, '2026-03-28','2026-03-29')
        with self.assertRaises(ValueError):
            search_history.report(self.path, '2026-03-28','2026-05-01')


class WakeupTests(DatabaseFixture, unittest.TestCase):
    def test_worker_wakes_on_first_completion_and_keeps_request_deadline(self):
        worker = polling.Poller(Queue())
        first, second = Future(), Future()
        worker.pending = {1: (first, 0, 0, None), 2: (second, 0, 0, None)}
        worker.next_dispatch = 45.04
        with patch.object(polling, 'wait') as wait:
            worker._wait_for_catalogue(45, 0)
            self.assertAlmostEqual(wait.call_args.kwargs['timeout'], .04)
            self.assertEqual(wait.call_args.kwargs['return_when'], polling.FIRST_COMPLETED)
            self.assertEqual(wait.call_args.args[0], [first, second])
            worker.config_checked = 45.02
            worker._wait_for_catalogue(45, 0)
            self.assertAlmostEqual(wait.call_args.kwargs['timeout'], .02)
            worker._wait_for_catalogue(45, 60)
            self.assertLessEqual(wait.call_args.kwargs['timeout'], .1)
            self.assertEqual(worker.next_dispatch,45.04)
            self.assertEqual(worker.individual_starts,0)
        second.set_result([])
        worker._wait_for_catalogue(45,0)
        self.assertFalse(first.done())

    def test_extractor_waits_without_connection_and_never_polls_empty(self):
        source = Mock()
        source.empty.side_effect = AssertionError("empty is racy")
        source.get.side_effect = Empty
        with patch.object(db, 'connection_scope') as connection:
            self.assertIsNone(self.core.clear_item_queue(source, Queue(), timeout=.1))
            source.get.assert_called_once_with(timeout=.1)
            connection.assert_not_called()
        source.get.side_effect = None
        source.get.return_value = ([], 1)
        self.assertTrue(self.core.clear_item_queue(source, Queue(), timeout=.1))

    def test_refresh_matches_complete_tables_for_parent_and_keyword_ids(self):
        with closing(search_settings.connection()) as conn, conn:
            for q in (2, 4, 9):
                vinted_keywords.save(conn, q, f'https://www.vinted.co.uk/catalog?catalog[]={q}', ['zip', 'hood'])
            conn.execute('UPDATE vinted_keyword_variants SET max_item_id=id*10,primed=1')
        all_queries = search_settings.active_queries()
        subset = [q for q in all_queries if q[0] in (1, 4)]
        expected = {k:v for k,v in vinted_keywords.expand(all_queries).items() if v[0] in (1, 4)}
        complete = search_settings.processing_states()
        with patch.object(db, '_connect', wraps=db._connect) as connect, db.connection_scope():
            scheduled = vinted_keywords.expand(iter(subset))
            self.assertEqual(scheduled, expected)
            self.assertEqual(set(scheduled), {1,-3,-4})
            self.assertEqual(search_settings.processing_states(scheduled), {k:complete[k] for k in scheduled})
            self.assertEqual(search_settings.processing_states({}), {})
            self.assertEqual(db.get_parameter('items_per_query'), '96')
            self.assertEqual(connect.call_count, 1)
        self.assertIsNone(getattr(db._batch_connections, 'connection', None))
