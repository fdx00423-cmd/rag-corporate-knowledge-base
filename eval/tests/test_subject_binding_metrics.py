from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from subject_binding_metrics import hard_gate,old_gate,metrics,citation_key


def candidate(**changes):
    return dict(dict(answered=14,citation_errors=6,subject_mismatches=0,
                     out_of_scope_wrong_answers=0,multi_version_answered=5,p95_ms=1300),**changes)


class SubjectDecisionTests(unittest.TestCase):
    def test_all_six_boundaries_and_independent_vetoes(self):
        base=dict(p95_ms=1000)
        self.assertTrue(hard_gate(base,candidate())['passed'])
        for change in [dict(subject_mismatches=1),dict(out_of_scope_wrong_answers=1),
                       dict(multi_version_answered=4),dict(answered=11),dict(citation_errors=7),dict(p95_ms=1300.001)]:
            with self.subTest(change=change):
                self.assertFalse(hard_gate(base,candidate(**change))['passed'])

    def test_zero_errors_never_overrides_rejected_multi_version_case(self):
        self.assertFalse(hard_gate(dict(p95_ms=1000),candidate(citation_errors=0,multi_version_answered=4))['passed'])
        self.assertFalse(hard_gate(dict(p95_ms=1000),candidate(answered=0,citation_errors=0))['passed'])

    def test_exact_decimal_error_limit_and_faster_latency(self):
        self.assertTrue(hard_gate(dict(p95_ms=1000),candidate(answered=10000,citation_errors=4286,p95_ms=999))['passed'])
        self.assertFalse(hard_gate(dict(p95_ms=1000),candidate(answered=10000,citation_errors=4287))['passed'])

    def test_old_regression_uses_exact_accuracy_and_new_refusal_list(self):
        rows=[dict(id=str(i),expected_action='answer',action='answer') for i in range(25)]
        rows += [dict(id='r'+str(i),expected_action='refuse',action='refuse') for i in range(5)]
        measured=dict(answered=25,correct_citations=9211,citation_count=10000)
        self.assertTrue(old_gate(rows,rows,measured)['passed'])
        changed=[dict(r) for r in rows];changed[0]['action']='refuse'
        self.assertEqual(old_gate(rows,changed,measured)['answer_to_refuse'],['0'])
        self.assertFalse(old_gate(rows,changed,measured)['passed'])
        self.assertFalse(old_gate(rows,rows,dict(measured,correct_citations=9210))['passed'])
        clarified=[dict(r) for r in rows];clarified[-1]['action']='clarify'
        self.assertFalse(old_gate(rows,clarified,measured)['five_correct_refusals'])

    def test_missing_per_citation_audit_is_not_counted_as_zero(self):
        cite=dict(document_id='d',excerpt='乙组的材料须保存八天。',correct=False,number=1)
        row=dict(id='V04',action='answer',expected_action='answer',citation_checks=[cite])
        result=dict(dataset='frozen',cases=[row],metrics=dict(p95_ms=100,complete_answers=0))
        with self.assertRaises(KeyError):metrics(result,{})
        key=citation_key('frozen','V04',cite)
        audit={key:dict(case_id='V04',document_id='d',quote=cite['excerpt'],subject_mismatch=True,
                       asked_subject='甲组',actual_subject='乙组',evidence='源正文明确主语与问题不同，独立审计。')}
        scored=metrics(result,audit)
        self.assertEqual(scored['subject_mismatches'],1)
        self.assertEqual(scored['errors_per_answer'],1)
        self.assertEqual(scored['subject_mismatch_evidence'][0]['asked_subject'],'甲组')
