"""Versioned, deterministic semantic-point rubric; no model-based judging.

Each point is a conjunction of concepts with alternative wordings. Document
identity and source verification remain mandatory in the evaluation runner.
"""
import re
import unicodedata


def normalized(text):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', text).casefold())


def citation_match(case, document_id, excerpt):
    if document_id not in case['expected_doc_ids']:
        return False, []
    rubric=case.get('citation_judgement')
    if rubric and rubric['mode']=='semantic_points':
        text=normalized(excerpt)
        matched=[p['id'] for p in rubric['points']
                 if all(any(normalized(alias) in text for alias in alternatives)
                        for alternatives in p['concepts'])]
        return bool(matched), matched
    quotes=[q for gold in case['gold_evidence'] if gold['document_id']==document_id for q in gold['supporting_quotes']]
    return any(q in excerpt for q in quotes), []
