"""Frozen, source-verified evaluation data; no model or storage mutations."""
import argparse
from collections import Counter
from datetime import date
import hashlib
import json
from pathlib import Path

DEFAULT_DATASET = Path(__file__).with_name('eval_cases.json')
HARD_CATEGORIES = {'long_document', 'multi_hop', 'near_miss', 'paraphrase', 'temporal_version', 'multi_topic'}


def document_id(kb_id, filename):
    return hashlib.sha256(f'office-examples-v1:{kb_id}:{filename}'.encode()).hexdigest()[:32]


def source_path(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('Source outside fictional corpus')
    return path


def validate_dataset(data, repo):
    root = Path(repo) / 'backend/example_documents'
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    originals = {item['path'] for item in manifest}
    additions = data.get('additional_documents', [])
    allowed = originals | {item['path'] for item in additions}
    hard = data.get('metrics_version') == 'hard-v1-quote-passages'
    temporal = data.get('metrics_version') == 'temporal-v1-quote-passages'
    field = data.get('metrics_version') == 'field-v1-quote-passages'
    field_sources = {}
    intervals = {}
    for item in additions:
        path = source_path(root, item['path'])
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != item['source_sha256']:
            raise ValueError('Additional source SHA mismatch: ' + item['path'])
        lines = raw.decode('utf-8').splitlines()
        if not lines or '虚构演示数据' not in lines[0] or (not (temporal or field) and len(raw) < 30 * 1024):
            raise ValueError('Invalid additional fictional source: ' + item['path'])
        if temporal:
            start, end = (date.fromisoformat(item[k]) for k in ('valid_from', 'valid_until'))
            declared = {'生效日期：' + str(start), '有效期至：' + str(end), '制度名称：' + item['policy_family']}
            if start > end or not declared.issubset(lines):
                raise ValueError('Temporal rubric disagrees with source: ' + item['path'])
            intervals[document_id(data['fixture_kb_id'], path.name)] = (item['policy_family'], start, end)
        if field:
            actual_fields = [line[3:] for line in lines if line.startswith('## ')]
            if len(actual_fields)!=6 or actual_fields!=item['fields'] or len(set(actual_fields))!=6:
                raise ValueError('Field declarations disagree with source: '+item['path'])
            field_sources[document_id(data['fixture_kb_id'],path.name)] = (
                set(actual_fields),raw.decode('utf8'),item['path'])
        if item['path'] in originals:
            raise ValueError('Additional source must not replace original manifest documents')
    cases, seen, quotes, manual = data['cases'], set(), 0, []
    counts = Counter()
    for case in cases:
        identity = case['id']
        if identity in seen or case['expected_action'] not in {'answer', 'refuse'}:
            raise ValueError('Duplicate case or invalid expected action')
        seen.add(identity)
        counts[case['category']] += 1
        if temporal:
            point = date.fromisoformat(case['expected_time_point'])
            if case['time_anchor'] != case['category'] or not case['gold_evidence']:
                raise ValueError('Missing temporal anchor or gold: ' + identity)
            for doc_id in case['expected_doc_ids']:
                family, start, end = intervals[doc_id]
                if not start <= point <= end or family != case['time_annotation']['policy_family']:
                    raise ValueError('Temporal gold outside declared family/interval: ' + identity)
        if field:
            local, body, path = field_sources[case['source_identity']]
            asked = case['asked_fields']
            if len(asked)!=(2 if case['category']=='dual_field' else 1) or len(set(asked))!=len(asked):
                raise ValueError('Invalid asked fields: '+identity)
            literal = case['field_evidence']
            if not literal or any(label not in local or not quote or quote not in body
                                  for label,quote in literal.items()):
                raise ValueError('Nonliteral field evidence: '+identity)
            if not case['supporting_quotes'] or any(quote not in literal.values() for quote in case['supporting_quotes']):
                raise ValueError('Missing literal field anchors: '+identity)
            if case['category']=='missing_field':
                all_fields = set().union(*(fields for fields,_,_ in field_sources.values()))
                if (case['expected_action']!='refuse' or case['expected_doc_ids'] or case['gold_evidence']
                        or case['expected_answer_points'] or set(asked)&local or not set(asked)<=all_fields):
                    raise ValueError('Field absence rubric disagrees with corpus: '+identity)
            elif (case['expected_action']!='answer' or not set(asked)<=literal.keys()
                  or case['expected_doc_ids']!=[case['source_identity']]
                  or case['supporting_quotes']!=[literal[field] for field in asked]
                  or case['expected_answer_points']!=case['supporting_quotes']
                  or any(gold['path']!=path for gold in case['gold_evidence'])):
                raise ValueError('Field answer rubric disagrees with corpus: '+identity)
        is_manual = case['category'] == 'manual_review'
        if is_manual:
            manual.append(identity)
        if hard and not case['gold_evidence'] and not is_manual:
            raise ValueError('Hard cases must include exact source anchors: ' + identity)
        gold_ids = set()
        for gold in case['gold_evidence']:
            if gold['path'] not in allowed:
                raise ValueError('Unregistered source: ' + gold['path'])
            path = source_path(root, gold['path'])
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != gold['source_sha256']:
                raise ValueError('Gold source SHA mismatch: ' + gold['path'])
            if gold['filename'] != path.name or gold['document_id'] != document_id(data['fixture_kb_id'], path.name):
                raise ValueError('Gold document identity mismatch: ' + identity)
            gold_ids.add(gold['document_id'])
            text = raw.decode('utf-8-sig')
            if not gold['supporting_quotes'] and not is_manual:
                raise ValueError('Missing supporting quotes: ' + identity)
            for quote in gold['supporting_quotes']:
                if not quote or quote not in text:
                    if not is_manual:
                        raise ValueError('Nonliteral supporting quote: ' + identity)
                else:
                    quotes += 1
            if hard and case['category'] == 'long_document':
                sections = {text[:text.index(quote)].rfind('## ') for quote in gold['supporting_quotes']}
                if len(raw) < 30 * 1024 or len(sections) < 3:
                    raise ValueError('Long case needs 30KB and at least 3 source sections')
        if not is_manual and case['expected_action'] == 'answer' and set(case['expected_doc_ids']) != gold_ids:
            raise ValueError('Expected documents differ from required gold: ' + identity)
        if hard and case['category'] == 'multi_hop' and not 2 <= len(gold_ids) <= 3:
            raise ValueError('Multi-hop must require 2–3 distinct documents')
        if hard and case['category'] == 'near_miss':
            if case['expected_action'] != 'refuse' or case['expected_doc_ids'] or not case.get('unanswerable_reason'):
                raise ValueError('Near-miss refusal rubric missing')
        for distractor in case.get('historical_distractors', []):
            sources = [item for item in additions if document_id(data['fixture_kb_id'], Path(item['path']).name) == distractor['document_id']]
            if len(sources) != 1 or distractor['quote'] not in source_path(root, sources[0]['path']).read_text(encoding='utf-8'):
                raise ValueError('Historical distractor source mismatch')
    if hard and (not 25 <= len(cases) <= 30 or any(counts[name] < 4 for name in HARD_CATEGORIES)):
        raise ValueError('Hard set must have 25–30 cases and at least 4 per category')
    if temporal and counts != Counter(dict(current=5, explicit_historical=5, relative=5, none=5)):
        raise ValueError('Temporal set requires five questions per anchor')
    if field and (len(field_sources)!=5 or counts!=Counter(dict(single_field=5,nearby_field=5,dual_field=5,missing_field=5))):
        raise ValueError('Field set requires five sources and five cases per category')
    return dict(dataset=data['id'], case_count=len(cases), automatic_cases=len(cases)-len(manual),
                categories=dict(counts), exact_supporting_quotes=quotes, manual_review=manual,
                source_documents=(0 if field else len(manifest))+len(additions))


def load_dataset(path=DEFAULT_DATASET, repo=None):
    path = Path(path)
    data = json.loads(path.read_text(encoding='utf-8'))
    validate_dataset(data, repo or Path(__file__).resolve().parents[1])
    return data


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dataset', type=Path, default=DEFAULT_DATASET)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    data = load_dataset(args.dataset)
    result = validate_dataset(data, Path(__file__).resolve().parents[1])
    result['dataset_sha256'] = hashlib.sha256(args.dataset.read_bytes()).hexdigest()
    if args.output:
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))
