"""Offline health admission and actual _tick ordering; no app DB or browser launch."""
import ast
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
import time
import unittest
from unittest.mock import Mock, patch

import requests
import vinted_offer_browser as browser
from offer_browser_service import server


class ReadinessTests(unittest.TestCase):
    @patch.dict('os.environ', {'MSJ_BROWSER_TOKEN':'x'*40})
    def test_prepared_call_has_one_post_and_no_inline_health_or_retry(self):
        session=Mock()
        session.post.return_value=Mock(status_code=200,content=b'{}')
        session.post.return_value.json.return_value={'conversation_id':'123'}
        with patch.object(browser.requests,'Session') as factory:
            factory.return_value.__enter__.return_value=session
            self.assertEqual(browser.call('/inquiry',{},readiness=browser.WorkerReadiness(time.monotonic())),{'conversation_id':'123'})
        session.get.assert_not_called()
        session.post.assert_called_once()

    @patch.dict('os.environ', {'MSJ_BROWSER_TOKEN':'x'*40})
    def test_missing_stale_future_markers_never_probe_or_submit(self):
        for marker in (None,browser.WorkerReadiness(time.monotonic()-31),browser.WorkerReadiness(time.monotonic()+10)):
            with self.subTest(marker=marker),patch.object(browser.requests,'Session') as factory:
                session=factory.return_value.__enter__.return_value
                with self.assertRaises(browser.WorkerUnavailable):browser.call('/inquiry',{},readiness=marker)
                session.get.assert_not_called();session.post.assert_not_called()

    @patch.dict('os.environ', {'MSJ_BROWSER_TOKEN':'x'*40})
    def test_after_post_timeout_is_not_safe_startup_retry(self):
        with patch.object(browser.requests,'Session') as factory:
            session=factory.return_value.__enter__.return_value
            session.post.side_effect=requests.ReadTimeout('private-secret')
            with self.assertRaises(requests.ReadTimeout):
                browser.call('/inquiry',{},readiness=browser.WorkerReadiness(time.monotonic()))
            session.post.assert_called_once();session.get.assert_not_called()

    @patch.dict("os.environ", {"MSJ_BROWSER_TOKEN": "x"*40})
    def test_prepare_sends_no_account_payload(self):
        with patch.object(browser.requests,'Session') as factory:
            session=factory.return_value.__enter__.return_value
            session.get.return_value=Mock(status_code=200)
            session.get.return_value.json.return_value={'ready':True}
            session.post.return_value=Mock(status_code=200, content=b'{}')
            session.post.return_value.json.return_value={'ready':True,'preparation_id':'p'*32}
            marker=browser.prepare_worker()
            self.assertIsInstance(marker,browser.WorkerReadiness)
            session.get.assert_called_once_with(browser.BASE+'/health',timeout=(5,5),allow_redirects=False)
            session.post.assert_called_once_with(browser.BASE+'/prepare',
                headers={'Authorization':'Bearer '+'x'*40}, timeout=(5,40), allow_redirects=False)
            self.assertEqual(marker.preparation_id, 'p'*32)
            self.assertFalse(session.trust_env)

    def test_navigation_header_timing_preserves_refusal_and_hides_url(self):
        page=Mock();response=Mock(status=403,frame=page.main_frame,headers={'content-type':'text/html'})
        response.request.is_navigation_request.return_value=True
        def goto(*a,**kw):
            page.on.call_args.args[1](response)
            return response
        page.goto.side_effect=goto
        with patch('builtins.print') as output:
            with self.assertRaises(server.VintedRefused):
                server.open_page(page,'https://www.vinted.co.uk/private-sensitive','homepage')
        self.assertIn('homepage_document_headers',str(output.call_args_list))
        self.assertNotIn('private-sensitive',str(output.call_args_list))
        page.remove_listener.assert_called_once()


class TickOrderingTests(unittest.TestCase):
    def make_worker(self, *, pending=True, scan=False, health_error=False, stale=False, existing=False, purchase_waiting=False):
        source=Path(browser.__file__).with_name('vinted_offers.py').read_text()
        tree=ast.parse(source)
        helper=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_offer_account_slot')
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='OfferWorker')
        tick=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='_tick')
        selection=ast.Module(body=[helper,ast.ClassDef(name='Worker',bases=[],keywords=[],body=[tick],decorator_list=[])],type_ignores=[])
        ast.fix_missing_locations(selection)
        events=[];locked=[False]
        class BuyerError(Exception):
            reason='busy'
        @contextmanager
        def exclusive(**kwargs):
            self.assertFalse(locked[0]);locked[0]=True;events.append('lock')
            try:yield
            finally:locked[0]=False;events.append('unlock')
        config={'account_id':'111','revision':1,'mode':'live','pause_reason':'','scan_page':1,'next_scan':999 if scan else 2000,'next_send':0}
        class Conn:
            def execute(self,sql,*args):
                if "status='sending'" in sql:return SimpleNamespace(fetchone=lambda:None)
                return SimpleNamespace(fetchone=lambda:(0 if existing else 1,) if pending else None)
            def close(self):pass
        def state():
            return dict(config,revision=2 if stale and 'health' in events else 1)
        def health():
            self.assertFalse(locked[0]);events.append('health')
            if health_error:raise browser.WorkerUnavailable()
            return browser.WorkerReadiness(time.monotonic())
        client=SimpleNamespace(_verified_session=('111',None,None),session=Mock())
        def connected():
            self.assertTrue(locked[0]);events.append('identity');return client
        def process(*args):
            self.assertTrue(locked[0]);events.append('process')
        def purchase_priority():
            if purchase_waiting:raise BuyerError()
        namespace={'contextmanager':contextmanager,'closing':closing,'time':time,'logger':Mock(),
            'buyer':SimpleNamespace(exclusive=exclusive,BuyerError=BuyerError),'_recover':Mock(),'state':state,
            '_initialise_live_priority':lambda c,n:c,'retry_deadline':lambda c:0,'connection':Conn,
            'history_cutoff':lambda c,n:0,'SEND_MODES':{'live','inbox'},'LIKE_DELAY':300,
            '_reserved_slot':lambda *args:None,'CHAT_SETUP_MARGIN':30,'_continue_inquiries':lambda:True,
            'seller_role':lambda:'seller','yield_to_purchase':purchase_priority,'OfferCheck':type('OfferCheck',(Exception,),{})}
        exec(compile(selection,'actual_offer_tick','exec'),namespace)
        worker=namespace['Worker']()
        worker.clock=lambda:1000
        worker.recent_key=('111',1);worker.queue_log_after=2000;worker.front_due=0
        worker.recent_scan={'next_scan':2000}
        worker.inbox=SimpleNamespace(due=lambda c,n:False)
        worker.coverage=SimpleNamespace(next_scan=2000,account='111')
        worker.client_factory=connected
        worker.test_config=config
        worker.home_grace=Mock()
        worker.home_grace.remaining.return_value=0
        def grace_wait(account_id,checkpoint):
            self.assertFalse(locked[0]);checkpoint()
        worker.home_grace.wait.side_effect=grace_wait
        worker.claim=lambda c:{}
        worker.process=process
        def do_scan(*args,**kwargs):
            self.assertTrue(locked[0]);events.append('scan')
        worker.scan=do_scan
        return worker,events,health,client

    def test_health_precedes_lock_and_all_account_work_remains_locked(self):
        worker,events,health,client=self.make_worker()
        worker.claim=lambda c:{'job':'existing'}
        with patch.object(browser,'enabled',return_value=True),patch.object(browser,'prepare_worker',side_effect=health):
            worker._tick()
        self.assertEqual(events,['health','lock','identity','process','unlock'])
        worker.home_grace.select.assert_called_once_with(('111',1,0))
        worker.home_grace.wait.assert_called_once()
        worker.home_grace.remaining.assert_called_once_with('111')
        client.session.close.assert_called_once()

    def test_failed_health_does_not_block_existing_conversation(self):
        worker,events,health,client=self.make_worker(health_error=True)
        worker.claim=lambda c:{'conversation_id':'123'}
        with patch.object(browser,'enabled',return_value=True),patch.object(browser,'prepare_worker',side_effect=health):worker._tick()
        self.assertIn('process',events);self.assertIsNone(worker.browser_readiness)

    def test_scan_does_not_warm_without_due_job_and_revision_change_stops_identity(self):
        worker,events,health,client=self.make_worker(pending=False,scan=True)
        with patch.object(browser,'enabled',return_value=True),patch.object(browser,'prepare_worker',side_effect=health):worker._tick()
        self.assertNotIn('health',events);self.assertIn('scan',events)
        worker.home_grace.wait.assert_not_called()
        worker,events,health,client=self.make_worker(stale=True)
        with patch.object(browser,'enabled',return_value=True),patch.object(browser,'prepare_worker',side_effect=health):worker._tick()
        self.assertEqual(events,['health','lock','unlock'])
        client.session.close.assert_not_called()

    def test_existing_conversation_does_not_start_blank_browser(self):
        worker,events,health,client=self.make_worker(existing=True)
        worker.claim=lambda c:{'conversation_id':'123'}
        with patch.object(browser,'enabled',return_value=True),patch.object(browser,'prepare_worker',side_effect=health) as prepare:
            worker._tick()
        prepare.assert_not_called()
        self.assertEqual(events,['lock','identity','process','unlock'])
        worker.home_grace.select.assert_called_once_with(None)
        worker.home_grace.wait.assert_not_called()

    def test_purchase_waiting_prevents_preparation_and_account_access(self):
        worker,events,health,client=self.make_worker(purchase_waiting=True)
        with patch.object(browser,'enabled',return_value=True),patch.object(browser,'prepare_worker',side_effect=health) as prepare:
            worker._tick()
        prepare.assert_not_called()
        self.assertEqual(events,[])
        client.session.close.assert_not_called()

    def test_grace_is_one_deadline_per_send_slot_not_per_preflight_or_claimed_job(self):
        import vinted_home_handoff as handoff
        worker,events,health,client=self.make_worker()
        now=[0.0]
        worker.home_grace=handoff.InquiryGrace(clock=lambda:now[0],sleep=lambda seconds:now.__setitem__(0,now[0]+seconds))
        worker.claim=lambda c:{'id':17}
        with patch.object(browser,'enabled',return_value=True),patch.object(browser,'prepare_worker',side_effect=health),patch.object(handoff,'active',return_value=True):
            worker._tick()
            self.assertAlmostEqual(now[0],3)
            worker.claim=lambda c:{'id':22}  # A skipped/backfill job must not restart grace.
            worker._tick()
            self.assertAlmostEqual(now[0],3)
            worker.test_config['next_send']=500  # A later due send receives its own grace.
            worker._tick()
            self.assertAlmostEqual(now[0],6)


if __name__=='__main__':unittest.main()
