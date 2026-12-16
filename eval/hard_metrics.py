"""Exact gold-passage recall and deterministic complete-answer diagnostics.

This is offline measurement over authorized retrieval traces and the fixture
SQLite. It makes no authorization or generation decisions.
"""
import math


def map_gold_fragments(connection, data):
    result, chunks = {}, {}
    for case in data['cases']:
        if case['category'] == 'manual_review' or case['expected_action'] != 'answer':
            result[case['id']] = []
            continue
        units, seen = [], set()
        for gold in case['gold_evidence']:
            doc = gold['document_id']
            if doc not in chunks:
                chunks[doc] = connection.execute('''SELECT c.chunk_id,c.excerpt FROM document_chunks c
                    JOIN documents d ON d.id=c.document_id WHERE d.id=? AND c.version=d.version''', (doc,)).fetchall()
            for quote in gold['supporting_quotes']:
                if (doc, quote) in seen:
                    continue
                seen.add((doc, quote))
                identities = [row['chunk_id'] for row in chunks[doc] if quote in row['excerpt']]
                if not identities:
                    raise ValueError('Gold quote has no complete indexed passage; manual review required: ' + case['id'])
                units.append(dict(document_id=doc, quote=quote, chunk_ids=identities))
        result[case['id']] = units
    return result


def annotate(row, case, fragments):
    ranked = sorted([item for item in row['trace'].get('recalled', []) if item.get('rerank_rank') is not None],
                    key=lambda item: item['rerank_rank'])
    top8 = {item['chunk_id'] for item in ranked[:8]}
    model = {item['chunk_id'] for item in ranked if item.get('in_model')}
    citations = row['citation_checks']
    checks = [{**unit, 'hit_top8': bool(top8 & set(unit['chunk_ids'])),
               'hit_model': bool(model & set(unit['chunk_ids'])),
               'published': any(cite['verified'] and cite['document_id'] == unit['document_id']
                                and unit['quote'] in cite['excerpt'] for cite in citations)} for unit in fragments]
    row.update(gold_fragment_checks=checks,
               top8_chunk_ids=[item['chunk_id'] for item in ranked[:8]],
               recall_at_8=sum(check['hit_top8'] for check in checks)/len(checks) if checks else None,
               gold_in_model=sum(check['hit_model'] for check in checks)/len(checks) if checks else None,
               answer_point_coverage=sum(check['published'] for check in checks)/len(checks) if checks else None,
               complete_answer=bool(checks) and row['action'] == 'answer' and all(check['published'] for check in checks),
               historical_citation_count=sum(any(cite['document_id'] == old['document_id'] and old['quote'] in cite['excerpt']
                                                for old in case.get('historical_distractors', [])) for cite in citations))
    return row


def extended_metrics(rows, legacy_metrics):
    automatic = [row for row in rows if row['category'] != 'manual_review']
    if not automatic:
        return dict(automatic_cases=0, manual_review_count=len(rows))
    result = legacy_metrics(automatic)
    positive = [row for row in automatic if row['expected_action'] == 'answer']
    result.update(recall_at_8=sum(row['recall_at_8'] for row in positive)/len(positive) if positive else None,
                  gold_in_model=sum(row['gold_in_model'] for row in positive)/len(positive) if positive else None,
                  answer_point_coverage=sum(row['answer_point_coverage'] for row in positive)/len(positive) if positive else None,
                  complete_answers=sum(row['complete_answer'] for row in positive),
                  out_of_scope_wrong_answers=sum(row['expected_action']=='refuse' and row['action']=='answer' for row in automatic),
                  negative_cases=sum(row['expected_action']=='refuse' for row in automatic),
                  historical_citation_count=sum(row['historical_citation_count'] for row in automatic),
                  automatic_cases=len(automatic), manual_review_count=len(rows)-len(automatic))
    return result


def summary(rows, legacy_metrics):
    result = extended_metrics(rows, legacy_metrics)
    result['by_category'] = {category: extended_metrics([row for row in rows if row['category'] == category], legacy_metrics)
                             for category in sorted({row['category'] for row in rows if row['category'] != 'manual_review'})}
    return result
