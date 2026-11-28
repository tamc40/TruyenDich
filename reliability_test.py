"""Do not weaken TLS or repeat an entire chapter to recover a lost OCR worker."""
import ssl
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch,Mock
import requests
from core import Cancelled
from network_health import TLSSetupError,tls_ready,connection_check
from pipeline import ChapterPipeline
from process_engine import WorkerCrashed,ProcessEngine


class ReliabilityTests(unittest.TestCase):
    def test_tls_requires_trust_and_hostname_verification(self):
        self.assertEqual(tls_ready()['status'],'ok')
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.assertEqual(context.verify_mode,ssl.CERT_REQUIRED);self.assertTrue(context.check_hostname)
    def test_missing_runtime_policy_is_reported_before_request(self):
        with patch('network_health.ssl.SSLContext',side_effect=FileNotFoundError('missing policy')),patch('network_health.requests.Session') as request:
            result=connection_check('https://example.org')
            self.assertFalse(result['ok']);self.assertEqual(result['checks'][0]['code'],'tls_setup');request.assert_not_called()
    def test_tls_missing_ca_is_not_silently_disabled(self):
        with patch('certifi.where',return_value='missing-ca-cannot-exist.pem'):
            with self.assertRaises(TLSSetupError):tls_ready()
    def test_connection_only_streams_headers_with_normal_verification(self):
        response=Mock(status_code=200);response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        session=Mock();session.headers={};session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False);session.get.return_value=response
        with patch('network_health.requests.Session',return_value=session):result=connection_check('https://example.org/chapter?token=secret')
        self.assertTrue(result['ok']);self.assertEqual(result['checks'][-1]['url'],'https://example.org/chapter')
        self.assertTrue(session.get.call_args.kwargs['stream']);self.assertNotIn('verify',session.get.call_args.kwargs)
        response.iter_content.assert_not_called()
    def test_certificate_rejection_stays_rejected(self):
        session=Mock();session.headers={};session.__enter__=Mock(return_value=session);session.__exit__=Mock(return_value=False);session.get.side_effect=requests.exceptions.SSLError('bad certificate')
        with patch('network_health.requests.Session',return_value=session):result=connection_check('https://example.org')
        self.assertFalse(result['ok']);self.assertEqual(result['checks'][-1]['code'],'certificate');self.assertEqual(session.get.call_count,1)
    def test_private_credentials_not_accepted_or_returned(self):
        with self.assertRaises(ValueError):connection_check('https://user:password@example.org')
    def test_ocr_worker_restart_is_bounded_and_preserves_options(self):
        first=Mock();first.process.side_effect=WorkerCrashed('lost');second=Mock();second.process.return_value=['saved-result']
        factory=Mock(return_value=second);pipeline=ChapterPipeline(first,engine_factory=factory);events=[]
        result=pipeline.process_with_recovery('en','source','target',threading.Event(),events.append,reuse_ocr=['verified'],force_ocr=False)
        self.assertEqual(result,['saved-result']);factory.assert_called_once_with('en');first.close.assert_called_once()
        second.process.assert_called_once();self.assertEqual(second.process.call_args.kwargs['reuse_ocr'],['verified'])
        self.assertEqual(len(events),1)
    def test_repeated_crash_does_not_restart_forever(self):
        first=Mock();first.process.side_effect=WorkerCrashed('lost');second=Mock();second.process.side_effect=WorkerCrashed('lost again')
        factory=Mock(return_value=second);pipeline=ChapterPipeline(first,engine_factory=factory)
        with self.assertRaises(WorkerCrashed):pipeline.process_with_recovery('en','source','target',threading.Event(),lambda e:None)
        factory.assert_called_once();self.assertEqual(second.process.call_count,1)
    def test_quality_failure_is_not_retried_as_a_worker_crash(self):
        first=Mock();first.process.side_effect=ValueError('bad output');factory=Mock();pipeline=ChapterPipeline(first,engine_factory=factory)
        with self.assertRaises(ValueError):pipeline.process_with_recovery('en','source','target',threading.Event(),lambda e:None)
        factory.assert_not_called()
    def test_cancelled_job_never_restarts_worker(self):
        cancel=threading.Event();cancel.set();factory=Mock();pipeline=ChapterPipeline(Mock(),engine_factory=factory)
        with self.assertRaises(Cancelled):pipeline.process_with_recovery('en','source','target',cancel,lambda e:None)
        factory.assert_not_called();pipeline.engine.process.assert_not_called()
    def test_broken_worker_pipe_becomes_actionable_error(self):
        engine=ProcessEngine.__new__(ProcessEngine);engine.lock=threading.Lock();engine.process_handle=Mock();engine.process_handle.is_alive.return_value=True
        engine.cancel=threading.Event();engine.gpu_request_started=threading.Event();engine.connection=Mock();engine.connection.recv.side_effect=EOFError()
        with self.assertRaises(WorkerCrashed):engine.process('source','target',threading.Event())


if __name__=='__main__':unittest.main()
