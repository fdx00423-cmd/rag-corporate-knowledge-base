"""Reconstruct generation inputs for disclosed drift; never call a model."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import patch

repo = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(repo/'backend'))
import citations
import confidence
import main
import sources
import subject_binding


def reconstruct(folder, case_id, flag):
    result = json.loads((folder/'results.json').read_text(encoding='utf8'))
    metadata = json.loads((folder/'experiment.json').read_text(encoding='utf8'))
    row = next(c for c in result['cases'] if c['id'] == case_id)
    overrides = {key: value for key, value in metadata['settings'].items() if value is not None}
    with patch.dict(os.environ, overrides):
        if flag is None:
            os.environ.pop('KB_SUBJECT_BINDING_ENABLED', None)
        else:
            os.environ['KB_SUBJECT_BINDING_ENABLED'] = flag
        db_uri = (Path(metadata['data_dir'])/'app.sqlite3').resolve().as_uri()+'?mode=ro'
        with sqlite3.connect(db_uri, uri=True) as connection:
            connection.row_factory = sqlite3.Row
            pool = {}
            ordered = sorted([item for item in row['trace']['recalled'] if item.get('rerank_rank') is not None], key=lambda i: i['rerank_rank'])
            for number, item in enumerate(ordered, 1):
                source = citations.chunk(connection, item['chunk_id'])
                original = citations.context(connection, source, json.loads(source['locator']), source['excerpt'])
                pool[number] = dict(sources.public_citation(source, number),
                                    choices=sources.quote_choices(source['excerpt'], original),
                                    distance=item['distance'], rerank=item['rerank_score'],
                                    retrieval=confidence.retrieval_component(item, .75))
            pool = subject_binding.attach_context(connection, pool)
            selected = main.prepare_generation_evidence(confidence.select_evidence(
                pool, confidence.evidence_budget(row['question']), question=row['question']), row['question'])
        assert {v['chunk_id'] for v in selected.values()} == {i['chunk_id'] for i in ordered if i.get('in_model')}
        inputs = [main.answer_prompt(row['question'], selected), main.evidence_response_format(selected)]
    digest = hashlib.sha256(json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return dict(generation_input_sha256=digest, action=row['action'], complete_answer=row['complete_answer'],
                citations=[c['excerpt'] for c in row['citation_checks']],
                retrieved=row['trace']['recalled'], models=metadata['local_model_digests'])


def verify(batch='20261202-default-on'):
    registered = subprocess.check_output(['git', 'show', '1ee14a5:docs/subject-binding-results.md'], cwd=repo).decode('utf8')
    registration = next(line for line in registered.splitlines() if 'H04' in line and '波动' in line)
    rows = []
    diagnostics = []
    for repeat in (1, 2):
        previous = reconstruct(repo/f'eval/baselines/subject-binding-20261202-sb10-C1-r{repeat}', 'H04', 'true')
        folder = repo/f'eval/baselines/subject-binding-{batch}-C1-r{repeat}'
        current = reconstruct(folder, 'H04', None)
        explicit = reconstruct(folder, 'H04', 'true')
        same_inputs = previous['generation_input_sha256'] == current['generation_input_sha256'] == explicit['generation_input_sha256']
        same_models = previous['models'] == current['models']
        same_retrieval = previous['retrieved'] == current['retrieved']
        assert same_inputs and same_models and same_retrieval
        rows.append(dict(repeat=repeat, case_id='H04', generation_inputs_identical=same_inputs,
                         models_identical=same_models, retrieval_identical=same_retrieval,
                         before=previous, after=current))
        for case_id in ('L01', 'L04', 'L05'):
            before = reconstruct(repo/f'eval/baselines/subject-binding-20261202-sb10-C1-r{repeat}', case_id, 'true')
            after = reconstruct(folder, case_id, None)
            explicit_after = reconstruct(folder, case_id, 'true')
            assert before['generation_input_sha256'] == after['generation_input_sha256'] == explicit_after['generation_input_sha256']
            assert before['models'] == after['models'] and before['retrieved'] == after['retrieved']
            assert before['action'] == after['action'] == 'refuse'
            assert before['citations'] == after['citations'] == []
            diagnostics.append(dict(repeat=repeat, case_id=case_id, before=before, after=after,
                                    generation_inputs_identical=True,
                                    note='Internal pre-refusal selection/signals differ; no published answer or metric changes. These specific cases were not previously registered as drift exceptions.'))
    outcome = dict(case_id='H04', prior_registration_commit='1ee14a5', prior_registration=registration,
                   rows=rows, internal_signal_diagnostics=diagnostics,
                   note='Exact reproduction remains false (complete_answers 8 vs 9). H04 is disclosed as previously registered model selection/completeness drift; scoring and admission criteria unchanged.')
    path = repo/f'eval/baselines/subject-binding-{batch}-generation-drift.json'
    path.write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding='utf8')
    print(json.dumps(dict(case_id='H04', identical_inputs=True, registered_at='1ee14a5'), ensure_ascii=False))


if __name__ == '__main__':
    verify()
