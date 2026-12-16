import sqlite3
import unittest

import temporal_applicability as temporal


def document(family, start=None, end=None, *, retired=False):
    lines = ['# ' + family, '制度名称：' + family]
    if retired:
        lines.append('版本状态：已废止。')
    if start:
        lines.append('生效日期：' + start)
    if end:
        lines.append('有效期至：' + end)
    return ('\n'.join(lines) + '\n\n## 保存规则\n材料入册。').encode()


class TemporalAnchorTests(unittest.TestCase):
    def test_current_and_no_anchor(self):
        for phrase, kind in [('目前如何申请？', 'current'), ('今年如何申请？', 'current'),
                             ('材料保存多久？', 'none'), ('在登记之前提交哪些材料？', 'none')]:
            with self.subTest(phrase=phrase):
                answer = temporal.resolve(phrase, '2028-05-11')
                self.assertEqual((answer['kind'], answer['point']), (kind, '2028-05-11'))

    def test_explicit_dates_and_previous_edition(self):
        for phrase, point in [('2023年该标准是多少？', '2023-02-28'),
                              ('去年如何办理？', '2027-02-28'),
                              ('2020年2月29日的标准呢？', '2020-02-29'),
                              ('上一版如何申报？', None)]:
            with self.subTest(phrase=phrase):
                anchor = temporal.resolve(phrase, '2028-02-29')
                self.assertEqual((anchor['kind'], anchor['point']), ('explicit_historical', point))
        invalid = temporal.resolve('2027年2月29日的标准？', '2028-02-29')
        self.assertEqual(invalid['point'], '2028-02-29')
        self.assertEqual(invalid['fallback'], 'invalid_date')

    def test_relative_date_boundaries(self):
        for phrase, point in [('上月的标准？', '2028-02-29'), ('两个月前的渠道？', '2028-01-31'),
                              ('三年前谁审批？', '2025-03-31'), ('本季度首日谁审批？', '2028-01-01'),
                              ('上季度末的标准？', '2027-12-31')]:
            with self.subTest(phrase=phrase):
                anchor = temporal.resolve(phrase, '2028-03-31')
                self.assertEqual((anchor['kind'], anchor['point']), ('relative', point))

    def test_process_deadline_is_not_query_anchor(self):
        for question in ['到期三个月前需要通知谁？', '至少两年前入职才有资格吗？']:
            self.assertEqual(temporal.resolve(question, '2028-03-31')['kind'], 'none')


class TemporalSelectionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute('CREATE TABLE documents(id TEXT,filename TEXT,content BLOB)')
        self.docs = {
            'older': document('甲制度', '2010-01-01', '2018-12-31', retired=True),
            'old': document('甲制度', '2019-01-01', '2024-02-29', retired=True),
            'new': document('甲制度', '2024-03-01', '2040-12-31'),
            'other': document('乙制度', '2010-01-01', '2040-12-31'),
            'unknown': b'# Undated rules\n\n## Example\nEffective from: 2019-01-01',
        }
        self.db.executemany('INSERT INTO documents VALUES(?,?,?)',
                            [(key, 'same-filename.md', value) for key, value in self.docs.items()])
        self.pool = {i: dict(document_id=key, _subject_context=dict(temporal_blocked=key=='old'))
                     for i, key in enumerate(self.docs, 1)}

    def selected(self, question, pool=None):
        reference = '2026-12-31'
        return temporal.filter_candidates(self.db, self.pool if pool is None else pool,
                                          temporal.resolve(question, reference), reference)

    def test_historical_retired_source_survives_the_publication_guard_inside_interval(self):
        for question, point in [('2023年甲制度的审批人？', '2023-12-31'),
                                ('2024年2月29日甲制度的审批人？', '2024-02-29')]:
            with self.subTest(question=question):
                selected = self.selected(question)
                self.assertEqual([x['document_id'] for x in selected.values()], ['old'])
                item = next(iter(selected.values()))
                self.assertEqual(item['_temporal_point'], point)
                self.assertFalse(item['_subject_context']['temporal_blocked'])
                proof = temporal.publication_proof(self.db, 'old', point, require_known=True)
                self.assertFalse(proof['blocked'])
                self.assertEqual((proof['start'], proof['end']), ('2019-01-01', '2024-02-29'))
        self.assertTrue(temporal.publication_proof(self.db, 'old', '2024-03-01')['blocked'])

    def test_previous_edition_must_be_from_same_family(self):
        chosen = list(self.selected('上一版甲制度需要什么？').values())
        self.assertEqual([x['document_id'] for x in chosen], ['old'])
        self.assertEqual(chosen[0]['_temporal_point'], '2024-02-29')
        missing = {n:i for n,i in self.pool.items() if i['document_id'] != 'old'}
        self.assertEqual(self.selected('上一版甲制度需要什么？', missing), {})
        self.assertEqual(self.selected('2006年甲制度的审批人？'), {})
        self.assertEqual(self.selected('2024年不存在的丁制度由谁审批？'), {})

    def test_current_none_and_unknown(self):
        for question in ['现在需要什么？', '今年如何申报？', '需要哪些材料？', '办理流程是什么？']:
            with self.subTest(question=question):
                self.assertEqual([x['document_id'] for x in self.selected(question).values()],
                                 ['new', 'other', 'unknown'])
        unknown = temporal.source_policy('2024-policy-v2.md', self.docs['unknown'])
        self.assertEqual((unknown['start'], unknown['end'], unknown['status']), (None, None, 'unknown'))

    def test_superseding_open_ended_edition_only_applies_from_its_start(self):
        self.db.execute('UPDATE documents SET content=? WHERE id=?', (document('甲制度', '2019-01-01'), 'old'))
        self.assertNotIn('old', [x['document_id'] for x in self.selected('目前谁审批？').values()])
        self.assertEqual([x['document_id'] for x in self.selected('三年前甲制度谁审批？').values()], ['old'])

    def test_undated_retirement_conflicts_and_exclusive_expiry_remain_blocked(self):
        self.db.execute('UPDATE documents SET content=? WHERE id=?', (document('甲制度', retired=True), 'old'))
        self.assertEqual(temporal.publication_proof(self.db, 'old', '2024-01-01')['reason'], 'superseded_source')
        policy = temporal.source_policy('demo.md', '生效日期：2021-02-30'.encode())
        self.assertEqual(policy['status'], 'invalid')
        policy = temporal.source_policy('demo.md', '生效日期：2021-01-01\n废止日期：2022-01-01'.encode())
        self.assertEqual(policy['end'], '2021-12-31')


class TemporalSiblingScopeTests(unittest.TestCase):
    def test_only_accessible_published_sibling_can_supersede_omitted_recall(self):
        import db
        import test_citations as fixtures
        fixture = fixtures.CitationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        older = fixture.add_document('a.md', document('演练制度', '2021-01-01'))
        newer = fixture.add_document('b.md', document('演练制度', '2025-01-01'), classification='restricted')
        scope = ('kb', 'user')
        today = '2026-06-02'
        anchor = temporal.resolve('目前演练制度如何申报？', today)
        with db.connect() as connection:
            def select():
                return temporal.filter_candidates(connection, {1:older}, anchor, today, scope=scope)
            def proof():
                return temporal.publication_proof(connection, older['document_id'], today, scope=scope)
            self.assertEqual(list(select()), [1])
            self.assertFalse(proof()['blocked'])
            connection.execute("UPDATE documents SET classification='shared' WHERE id=?", (newer['document_id'],))
            self.assertEqual(select(), {})
            self.assertEqual(proof()['reason'], 'superseded_source')
            historical = temporal.resolve('2023年演练制度如何申报？', today)
            selected = temporal.filter_candidates(connection, {1:older}, historical, today, scope=scope)
            self.assertEqual(list(selected), [1])
            self.assertFalse(temporal.publication_proof(connection, older['document_id'],
                                                       historical['point'], True, scope=scope)['blocked'])
