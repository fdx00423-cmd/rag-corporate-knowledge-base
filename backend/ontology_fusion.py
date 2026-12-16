"""Review-only union of independently valid, typed document proposals."""
from fastapi import HTTPException

from business_facts import canonical
import ontology_domains as domains


def _combine(target, incoming, label):
    for name, value in incoming.items():
        if name in target and target[name] != value:
            raise HTTPException(409, f"{label}「{name}」有不同定义或取值，请核对原文后分别审核")
        target[name] = value


def _rewrite_constants(model, inputs, node, names):
    if "field" not in node:
        branch = next(iter(node.values()))
        for child in branch if isinstance(branch, list) else [branch]:
            _rewrite_constants(model, inputs, child, names)
    elif "value" in node and model.resolve(inputs, node["field"])[2].kind == "ref":
        value = node["value"]
        node["value"] = [names[v] for v in value] if isinstance(value, list) else names[value]


def combine(base, addition):
    """Prefer an existing identity, reject ambiguous aliases and conflicting single-valued facts."""
    merged = base.model_copy(deep=True)
    incoming = addition.model_copy(deep=True)
    for kind, fields in incoming.types.items():
        _combine(merged.types.setdefault(kind, {}), fields, f"类型「{kind}」的字段")
    _combine(merged.paths, incoming.paths, "路径")
    lookup = {canonical(label): name for name, obj in base.objects.items() for label in [name, *obj.aliases]}
    names = {}
    for name, obj in incoming.objects.items():
        matches = {lookup[canonical(n)] for n in [name, *obj.aliases] if canonical(n) in lookup}
        if len(matches) > 1:
            raise HTTPException(409, f"「{name}」匹配多个已有对象，请先处理别名")
        names[name] = next(iter(matches), name)
    if len(set(names.values())) != len(names):
        raise HTTPException(409, "多个不同对象指向同一已有对象，请核对别名")

    aligned = []
    for name, obj in incoming.objects.items():
        key = names[name]
        for field, value in obj.values.items():
            if incoming.types[obj.type][field].kind == "ref":
                obj.values[field] = names[value]
        if key not in merged.objects:
            merged.objects[key] = obj
            continue
        prior = merged.objects[key]
        if prior.type != obj.type:
            raise HTTPException(409, f"「{key}」类型不一致（{prior.type}、{obj.type}），请先统一类型")
        aligned.append(dict(incoming=name, existing=key, fields=sorted(obj.values)))
        labels = {canonical(n) for n in [key, *prior.aliases]}
        for alias in [name, *obj.aliases]:
            if canonical(alias) not in labels:
                prior.aliases.append(alias)
                labels.add(canonical(alias))
        _combine(prior.values, obj.values, f"对象「{key}」的属性")
    for table in incoming.decisions.values():
        for node in [table.applies, *(rule.when for rule in table.rules)]:
            if node:
                _rewrite_constants(incoming, table.inputs, node, names)
    _combine(merged.decisions, incoming.decisions, "决策表")
    return domains.parse(merged.model_dump(exclude_defaults=True)), aligned
