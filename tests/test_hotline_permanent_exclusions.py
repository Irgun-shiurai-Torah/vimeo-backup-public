"""Proposed regression tests use synthetic IDs; no private Drive IDs."""
import hashlib
import io
from contextlib import redirect_stdout
import time
import unittest
from unittest.mock import Mock, patch
import hotline_derivatives as m

class PermanentExclusionTest(unittest.TestCase):
    identity = "audio:a-test-permanent"
    alt_identity = "audio:a-test-transient"
    exact = "TEST_DRIVE_ID_123456"
    transient = "TEST_DRIVE_OTHER_987654"
    source = "123456"
    def setUp(self):
        fixture = {self.identity:(self.source, 100, 1000), self.alt_identity:("654321",100,1000)}
        digest = hashlib.sha256(f"{self.identity}|{self.source}|{self.exact}".encode()).hexdigest()
        self.addCleanup(patch.stopall)
        patch.object(m,"KH_SOURCE_RECOVERY",fixture).start()
        patch.object(m,"KH_PERMANENT_CORRUPT_HASHES",frozenset({digest})).start()
    def test_exact_only(self):
        self.assertTrue(m.kh_permanently_excluded(self.identity,self.exact))
        self.assertFalse(m.kh_permanently_excluded(self.identity,self.transient))
        self.assertFalse(m.kh_permanently_excluded(self.alt_identity,self.exact))
        self.assertFalse(m.kh_permanently_excluded("994157123",self.exact))
        self.assertFalse(m.kh_permanently_excluded(self.identity,None))
        with patch.dict(m.KH_SOURCE_RECOVERY,{self.identity:("999999",100,1000)}):
            self.assertFalse(m.kh_permanently_excluded(self.identity,self.exact))
    def test_recovery_guard_before_download_and_transient_retry(self):
        drive = Mock()
        state = {"results":{},"kh_source_recovery_v1":{self.exact:{"status":"retry","next_check":0}}}
        selected=[(self.identity,self.exact),(self.alt_identity,self.transient)]
        sources={self.identity:(self.exact,{}),self.alt_identity:(self.transient,{})}
        boro={self.identity:True,self.alt_identity:True}
        with patch.object(m,"kh_recover_source",side_effect=m.KHRecoveryError("transient")) as recover:
            m.kh_recover_pending(drive,selected,sources,state,1000,boro,time.monotonic()+1000,5)
            recover.assert_called_once()
            self.assertEqual(recover.call_args[0][1:3],(self.alt_identity,self.transient))
            self.assertEqual(state["kh_source_recovery_v1"][self.transient]["next_check"],4600)
            self.assertEqual(state["kh_source_recovery_v1"][self.exact],{"status":"retry","next_check":0})
            drive.save_archive_state.assert_called_once()
    def test_automatic_order_filters_exact_and_keeps_vimeo(self):
        drive=Mock()
        drive.quota_remaining.return_value=None
        drive.load_archive_state.return_value={"results":{}}
        selected=[(self.identity,self.exact),(self.alt_identity,self.transient),("994157123","OTHER_VIMEO_ID")]
        expected=selected[1:]
        out=io.StringIO()
        with patch.object(m,"automatic_order",return_value=iter(())) as order, patch.object(m,"kh_recover_pending") as recover, redirect_stdout(out):
            m.prepare_automatic(drive,selected,5,lecture_dates={},standalone_sources={self.identity:(self.exact,{}),self.alt_identity:(self.transient,{})},now=1000,boro_groups={self.identity:True,self.alt_identity:True})
            self.assertTrue(all(c.args[0]==expected for c in order.call_args_list))
            self.assertEqual(recover.call_args.args[1], expected)
            self.assertIn("KH permanent corrupt-source skips: 1",out.getvalue())
            drive.metadata.assert_not_called()
    def test_backoff_still_respected(self):
        drive=Mock()
        state={"results":{},"kh_source_recovery_v1":{self.transient:{"status":"retry","next_check":2000}}}
        with patch.object(m,"kh_recover_source") as recover:
            m.kh_recover_pending(drive,[(self.alt_identity,self.transient)],{self.alt_identity:(self.transient,{})},state,1000,{self.alt_identity:True},time.monotonic()+1000,5)
            recover.assert_not_called()
            drive.save_archive_state.assert_not_called()

if __name__=="__main__": unittest.main()
