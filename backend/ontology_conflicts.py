"""Find reproducible conflicts with the same three-valued semantics as live decisions."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from itertools import product

from decision_engine import decide

# A global limit prevents many large tables from multiplying the cost of publication.
MAX_CASES = 4096
MAX_PER_TABLE = 1024


def _leaves(node):
    if "field" in node:
        yield node
        return
    group = next(iter(node.values()))
    for child in group if isinstance(group, list) else [group]:
        yield from _leaves(child)


def _samples(domain, spec, constants):
    """Cover each distinct comparison interval, including the boundary itself."""
    if spec.kind == "boolean":
        return [True, False]
    if spec.kind == "ref":
        return sorted(name for name, obj in domain.objects.items() if obj.type == spec.to)
    if spec.kind == "text":
        if spec.choices:
            return list(spec.choices)
        other = next("其他" + str(i) for i in range(len(constants) + 1) if "其他" + str(i) not in constants)
        return sorted(constants) + [other]
    if spec.kind == "date":
        days = {date.fromisoformat(value) for value in constants} or {date(2000, 1, 1)}
        return [day.isoformat() for day in sorted(days | {d - timedelta(days=1) for d in days if d > date.min}
                                                  | {d + timedelta(days=1) for d in days if d < date.max})]
    step = Decimal(1) if spec.kind == "integer" else Decimal("0.0001")
    values = {Decimal(v) for v in constants} or {Decimal(0)}
    return [format(n, "f") for n in sorted({v + delta for v in values for delta in (0, -step, step)})
            if abs(n) < 10**11]


def _inputs(domain, table):
    fields, constants = set(), defaultdict(set)
    complete = True
    for tree in [table.applies, *(rule.when for rule in table.rules)]:
        if not tree:
            continue
        for leaf in _leaves(tree):
            name, steps, spec = domain.resolve(table.inputs, leaf["field"])
            fields.add(name)
            if "other" in leaf:
                fields.add(leaf["other"].split(".")[0])
                # Relative order of two free fields isn't partitioned by constants alone.
                complete = False
            elif not steps:
                raw = leaf["value"]
                constants[name].update(raw if isinstance(raw, list) else [raw])
    names, samples = [], []
    for name, spec in sorted(table.inputs.items()):
        if name not in fields and not spec.required:
            continue
        choices = _samples(domain, spec, constants[name])
        if name not in fields:
            choices = choices[:1]
        if not spec.required:
            choices.append(None)
        if not choices:
            complete = False
        names.append(name)
        samples.append(choices)
    return complete, (dict((key, v) for key, v in zip(names, values) if v is not None)
                      for values in product(*samples))


def analyze(domain):
    """Report one witness per conflicting priority and rule set. Never certify a partial search."""
    conflicts, partial = [], []
    checked = 0
    # Input key ordering differs between manual JSON, fused drafts and stored models.
    # Keep the same budget and witnesses for semantically identical requests.
    for subject, table in sorted(domain.decisions.items()):
        review = {r.priority for r in table.rules if r.effect == "review"}
        if not any(r.priority in review and r.effect == "exempt" for r in table.rules):
            continue
        complete, cases = _inputs(domain, table)
        seen = set()
        for index, supplied in enumerate(cases):
            if index >= MAX_PER_TABLE or checked >= MAX_CASES:
                complete = False
                break
            checked += 1
            result = decide(domain, table.inputs, table.rules, supplied, applies=table.applies)
            if result["status"] != "conflict":
                continue
            winners = tuple(result["matched"])
            if winners in seen:
                continue
            seen.add(winners)
            priority = next(r.priority for r in table.rules if r.name == winners[0])
            conflicts.append(dict(subject=subject, priority=priority, rules=list(winners), inputs=result["inputs"]))
            if len(seen) == 8:
                complete = False
                break
        if not complete:
            partial.append(subject)
    return dict(conflicts=conflicts, partial=partial, checked=checked)
