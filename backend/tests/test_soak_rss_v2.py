from datetime import datetime,timedelta,timezone
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch,Mock

import db
from vector_test_support import SqlVectorFixture
import test_vector_soak_review as legacy
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
import soak_rss as rss
import vector_health as health


class RssTests(unittest.TestCase):
    def setUp(self):
        self.start=datetime(2026,11,27,tzinfo=timezone.utc)
        self.server=dict(pid=123,started='same')
        self.warm=dict(rules_version='v2',questions=[dict(success=True,conversation_id=str(i),
            completed_at=health.utc_text(self.start-timedelta(minutes=6-i))) for i in range(5)],
            samples=[dict(captured_at=health.utc_text(self.start-timedelta(seconds=90-i*30)),
                rss_bytes=value,pid=123,process_started='same') for i,value in enumerate([99_000_000,101_000_000,100_000_000])],
            baseline_rss_bytes=100_000_000)
        self.baseline=dict(rules_version='v2',rss_bytes=100_000_000,rss_warmup=self.warm,server=self.server,started_at=health.utc_text(self.start))
        self.points=[dict(captured_at=health.utc_text(self.start+timedelta(hours=i)),rss_bytes=100_000_000) for i in range(3)]

    def result(self,end=100_000_000,started='same'):
        return rss.verdict(self.baseline,self.points,dict(started=started,rss_bytes=end),self.start+timedelta(hours=2))

    def test_linear_regression_uses_elapsed_hours_and_decimal_megabytes(self):
        points=[dict(captured_at=health.utc_text(self.start+timedelta(hours=i)),rss_bytes=100_000_000+3_000_000*i) for i in [0,1,3]]
        fit=rss.regression(points)
        self.assertAlmostEqual(fit['slope_MB_per_hour'],3)
        self.assertAlmostEqual(fit['r_squared'],1)

    def test_constant_rss_zero_slope_and_r_squared(self):
        fit=rss.regression(self.points)
        self.assertEqual((fit['slope_MB_per_hour'],fit['r_squared']),(0,0))

    def test_collector_does_not_duplicate_its_own_measurement_as_a_second_endpoint(self):
        sample=self.points[:1]
        result=rss.verdict(self.baseline,sample,dict(started='same',rss_bytes=100_000_000),
            self.start+timedelta(microseconds=123),include_endpoint=False)
        self.assertFalse(result['passed'])
        self.assertFalse(result['steady_regression']['available'])

    def test_insufficient_samples_or_duplicate_timestamps_cannot_imply_healthy(self):
        self.assertFalse(rss.regression(self.points[:1])['available'])
        with self.assertRaises(ValueError):rss.regression([self.points[0],self.points[0]])

    def test_exact_median_is_required(self):
        self.assertEqual(rss.validate_warmup(self.warm,self.server),100_000_000)
        bad=deepcopy(self.warm);bad['baseline_rss_bytes']=101_000_000
        with self.assertRaisesRegex(ValueError,'median'):rss.validate_warmup(bad,self.server)

    def test_five_successful_independent_answers_are_mandatory(self):
        for mode in ['four','failed','same_room']:
            with self.subTest(mode=mode):
                bad=deepcopy(self.warm)
                if mode=='four':bad['questions'].pop()
                if mode=='failed':bad['questions'][0]['success']=False
                if mode=='same_room':bad['questions'][0]['conversation_id']=bad['questions'][1]['conversation_id']
                with self.assertRaisesRegex(ValueError,'five_successful'):rss.validate_warmup(bad,self.server)

    def test_samples_must_follow_fifth_answer_and_use_same_process(self):
        bad=deepcopy(self.warm);bad['samples'][0]['captured_at']=bad['questions'][-1]['completed_at']
        with self.assertRaises(ValueError):rss.validate_warmup(bad,self.server)
        bad=deepcopy(self.warm);bad['samples'][0]['process_started']='new'
        with self.assertRaises(ValueError):rss.validate_warmup(bad,self.server)

    def test_ten_percent_growth_boundary_is_still_strict(self):
        self.assertFalse(self.result(110_000_000)['passed'])
        self.assertTrue(self.result(109_999_999)['passed'])

    def test_slope_or_r_squared_logic_and_strict_boundaries(self):
        for slope,r2,expected in [(1.999,1,True),(2,.7,False),(3,.699,True),(3,.7,False),(-3,1,True)]:
            with self.subTest(slope=slope,r2=r2),patch.object(rss,'regression',return_value=dict(available=True,slope_MB_per_hour=slope,r_squared=r2)):
                self.assertEqual(self.result()['passed'],expected)

    def test_regression_excludes_cold_and_warmup_measurements(self):
        self.points.insert(0,dict(captured_at=health.utc_text(self.start-timedelta(minutes=5)),rss_bytes=1_000_000))
        result=self.result()
        self.assertTrue(result['passed'])
        self.assertEqual(result['steady_regression']['samples'],3)
        self.assertEqual(result['steady_regression']['slope_MB_per_hour'],0)

    def test_restart_or_baseline_tampering_fails(self):
        self.assertFalse(self.result(10_000_000,started='new')['passed'])
        self.baseline['rss_bytes']=90_000_000
        with self.assertRaises(ValueError):self.result()

    def test_final_review_uses_v2_without_cold_monotonic_rule(self):
        fixture=legacy.FinalReviewTests();fixture.setUp()
        fixture.baseline.update(rules_version='v2',rss_warmup={})
        with patch.object(rss,'verdict',return_value=dict(passed=True,steady_regression={'available':True})) as check:
            result=fixture.result()
        self.assertTrue(result['conditions']['6']['passed'])
        self.assertEqual(result['rules_version'],'v2')
        check.assert_called_once()


class InflightTests(SqlVectorFixture,unittest.TestCase):
    def state(self,status):
        with db.connect() as sql:sql.execute("UPDATE documents SET status=?,index_generation='old' WHERE id='doc'",(status,))
        return health.sql_snapshot()

    def test_rebuild_queued_or_indexing_is_skipped_without_hiding_raw_difference(self):
        for status in ['queued','indexing']:
            with self.subTest(status=status):
                state=self.state(status)
                self.assertEqual(state['inflight_rebuilds'],['doc'])
                report=health.build_report({'doc':4},{'doc':2},state)
                self.assertTrue(report['ok'])
                self.assertEqual(report['mismatched_documents'],0)
                self.assertEqual(report['skipped_rebuild_inflight'][0]['comparison_status'],'skipped_rebuild_inflight')
                self.assertEqual(report['skipped_rebuild_inflight'][0]['difference'],2)

    def test_same_drift_after_ready_is_red(self):
        report=health.build_report({'doc':4},{'doc':2},self.state('ready'))
        self.assertFalse(report['ok'])
        self.assertEqual(report['mismatched_documents'],1)

    def test_other_document_drift_or_sync_failure_still_red(self):
        state=self.state('indexing')
        self.assertFalse(health.build_report({'doc':4,'unknown':1},{'doc':2},state)['ok'])
        state['pending_sync_failures']=1
        self.assertFalse(health.build_report({'doc':4},{'doc':2},state)['ok'])

    def test_inflight_points_are_excluded_from_cohort_validation(self):
        result=health.cohort_purity([{'document_id':'doc'}],{'doc':dict(status='indexing',index_generation='old')},managed_mode=True)
        self.assertTrue(result['ok'])
        self.assertEqual(result['skipped_rebuild_points'],1)


    def test_final_review_requires_rebuild_skips_resolved(self):
        fixture=legacy.FinalReviewTests();fixture.setUp()
        fixture.evidence['health']['skipped_rebuild_inflight']=[{'document_id':'doc'}]
        self.assertFalse(fixture.result()['conditions']['4']['passed'])


if __name__=='__main__':unittest.main()
