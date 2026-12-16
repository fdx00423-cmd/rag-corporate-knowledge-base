"""Bounded goal-directed traversal. Never join a curated edge to a document citation."""
from dataclasses import dataclass
import re

from business_facts import canonical
from decision_engine import display
from ontology_store import encode
import sources

MAX_HOPS = 5
MAX_EXPANSIONS = 48
MAX_BRANCH = 16


def goal(text):
    if not text or len(text) > 120:
        return None
    question = re.sub(r"^(?:请问|请帮我|帮我)[，, ]*", "", text.strip()).rstrip("？?。 ")
    match = re.fullmatch(r"(?:追溯\s*([\w·（）()\- ]{1,60}?)\s*的\s*([\w·（）()\-]{1,48})|"
                         r"([\w·（）()\- ]{1,60}?)\s*的\s*([\w·（）()\-]{1,48}?)(?:是什么|是谁|是哪个|在哪里|在哪儿|是哪家|是多少))", question)
    if match:
        start, field = match.groups()[:2] if match[1] else match.groups()[2:]
        if start.strip() and field not in {"保管期限", "归档方", "上限", "下限", "异常处理部门"}:
            return start.strip(), field


@dataclass
class Step:
    subject: str
    predicate: str
    target: str
    scalar: bool = False
    aliases: tuple = ()
    row: object = None


class Stopped(Exception):
    pass


def find(subject, field, outgoing):
    """Examine the entire winning depth. Two shortest paths are ambiguous, even if they converge."""
    layer = [(subject, (), {canonical(subject)})]
    expanded = 0
    for depth in range(MAX_HOPS):
        next_layer, wins = [], []
        for node, path, visited in layer:
            expanded += 1
            if expanded > MAX_EXPANSIONS:
                raise Stopped("overflow")
            steps = outgoing(node)
            if len(steps) > MAX_BRANCH:
                raise Stopped("overflow")
            for step in steps:
                target = canonical(step.target)
                if not step.scalar and target in visited:
                    continue
                if any(canonical(label) == canonical(field) for label in (step.predicate, *step.aliases)):
                    wins.append((*path, step))
                elif not step.scalar:
                    next_layer.append((step.target, (*path, step), visited | {target}))
        if len(wins) > 1:
            raise Stopped("ambiguous")
        if wins:
            return wins[0]
        if not next_layer:
            raise Stopped("absent" if not depth else "incomplete")
        if len(next_layer) + expanded > MAX_EXPANSIONS:
            raise Stopped("overflow")
        layer = next_layer
    raise Stopped("overflow")


def model_path(kb, domain, subject, field):
    """Return None only when this starting object isn't a published identity."""
    start = next((name for name, obj in domain.objects.items()
                  if any(canonical(n) == canonical(subject) for n in [name, *obj.aliases])), None)
    if start is None:
        return None

    def outgoing(name):
        obj = domain.objects[name]
        steps = []
        for key, value in obj.values.items():
            spec = domain.types[obj.type][key]
            steps.append(Step(name, key, display(value, spec), spec.kind != "ref", tuple(spec.aliases)))
        return steps

    path = find(start, field, outgoing)
    proof = [dict(subject=s.subject, predicate=s.predicate, target=s.target) for s in path]
    return dict(id=sources.digest(encode([kb, "model-path", proof])), subject=start,
                predicate=" → ".join(s.predicate for s in path), target=path[-1].target, scalar=path[-1].scalar,
                object_type=domain.objects[start].type, origin="inferred", proof=proof, automatic=True)
