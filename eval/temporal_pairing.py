"""Preregistered HE-001 functional and latency comparisons."""

from decimal import Decimal
from statistics import median

from subject_binding_metrics import old_gate


def citation_identity(row):
    return [
        {key: citation[key] for key in ('document_id', 'chunk_id', 'locator', 'excerpt')}
        for citation in row['answer'].get('citations', [])
    ]


def publication(row):
    return {
        'action': row['action'],
        'answer': row['answer'].get('content'),
        'citations': citation_identity(row),
    }


def pair_rows(label, repeat, left, right, *, include_latency=False):
    """Expose all case pairs, including unchanged rows and internal completeness."""
    for before, after in zip(left['cases'], right['cases'], strict=True):
        if before['id'] != after['id'] or before['question'] != after['question']:
            raise ValueError('Paired cases differ')
        a, b = publication(before), publication(after)
        a['complete_answer'] = before.get('complete_answer')
        b['complete_answer'] = after.get('complete_answer')
        pair = {
            'pair': label,
            'repeat': repeat,
            'case_id': before['id'],
            'changed_fields': [key for key in a if a[key] != b[key]],
            **{f'off_{key}': value for key, value in a.items()},
            **{f'on_{key}': value for key, value in b.items()},
        }
        if include_latency:
            off, on = Decimal(str(before['elapsed_ms'])), Decimal(str(after['elapsed_ms']))
            pair.update(off_elapsed_ms=str(off), on_elapsed_ms=str(on), delta_ms=str(on-off))
        yield pair


def functional_checks(rounds, totals, repeat, pairs, references):
    hard_ids = [row['case_id'] for row in pairs if row['pair'] == 'H0->H1' and row['repeat'] == repeat
                and {'action', 'citations', 'complete_answer'}.intersection(row['changed_fields'])]
    temporal = totals['T1', repeat]
    temporal_checks = dict(
        complete_at_least_eighteen=temporal['complete_answers'] >= 18,
        mismatches_zero=temporal['temporal_mismatches'] == 0,
        historical_at_least_four=temporal['historical_answered'] >= 4,
        current_old_source_zero=temporal['current_old_source'] == 0,
        answered_at_least_eighteen=temporal['answered'] >= 18,
    )
    legacy_checks = old_gate(rounds['O0', repeat]['cases'], rounds['O1', repeat]['cases'], totals['O1', repeat],
                             refusal_only=True)
    closing_checks = {arm: not reference['rounds'][repeat-1]['published_differences']
                      for arm, reference in references.items()}
    gates = dict(
        hard_zero_difference=not hard_ids,
        temporal=all(temporal_checks.values()),
        legacy=legacy_checks['passed'],
        explicit_false=all(closing_checks.values()),
    )
    return dict(
        repeat=repeat, gates=gates, h_differing_cases=hard_ids,
        temporal=temporal_checks, legacy=legacy_checks,
        explicit_false=closing_checks,
    )


def v2_round(rounds, totals, repeat, pairs, references):
    result = functional_checks(rounds,totals,repeat,pairs,references)
    deltas = {
        group: Decimal(str(totals[group+'1', repeat]['p95_ms'])) - Decimal(str(totals[group+'0', repeat]['p95_ms']))
        for group in ('T', 'H', 'O')
    }
    result['gates']['p95'] = all(abs(delta) <= 300 for delta in deltas.values())
    return dict(result,passed=all(result['gates'].values()),p95_delta_ms={k:str(v) for k,v in deltas.items()})


def latency_summary(pairs, group, repeat):
    matched = [(Decimal(row['delta_ms']),row['case_id']) for row in pairs
               if row['pair'] == f'{group}0->{group}1' and row['repeat'] == repeat]
    ordered = sorted(delta for delta,_ in matched)
    n = len(ordered)
    middle = median(ordered)
    p90 = ordered[(9*n+9)//10-1]
    largest = ordered[-1]
    spikes = [case_id for delta,case_id in matched if delta>300]
    gate = middle<=200 and len(spikes)*10<=n if group=='T' else None
    return dict(group=group, repeat=repeat, case_count=n, median_ms=str(middle), p90_ms=str(p90),
                max_ms=str(largest), max_case_ids=[case_id for delta,case_id in matched if delta==largest],
                over_300ms_count=len(spikes), over_300ms_fraction=f'{len(spikes)}/{n}',
                over_300ms_case_ids=spikes, passed=gate)


def v3_round(rounds, totals, repeat, pairs, references):
    result = functional_checks(rounds,totals,repeat,pairs,references)
    latency = [latency_summary(pairs,group,repeat) for group in ('T','H','O')]
    result['gates']['latency'] = latency[0]['passed']
    return dict(result,passed=all(result['gates'].values()),paired_latency=latency)
