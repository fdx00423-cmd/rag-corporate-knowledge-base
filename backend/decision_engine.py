"""Typed, bounded decision tables. No expressions, executable strings or implicit conversions."""
from datetime import date
from decimal import Decimal
import operator
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from business_facts import canonical

Name = Annotated[str, Field(pattern=r"^[\w·（）()\-]{1,48}$")]
Value = str | bool
NUMERIC = {"number", "integer"}
ORDERED = NUMERIC | {"date"}
COMPARISONS = {"eq": operator.eq, "ne": operator.ne, "gt": operator.gt, "gte": operator.ge,
               "lt": operator.lt, "lte": operator.le}
OPERATORS = COMPARISONS.keys() | {"in", "between"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Property(Strict):
    kind: Literal["number", "integer", "text", "boolean", "date", "ref"]
    to: Name | None = None
    unit: str | None = Field(default=None, pattern=r"^[\w%℃°/·]{1,16}$")
    aliases: list[Name] = Field(default_factory=list, max_length=8)
    choices: list[Name] = Field(default_factory=list, max_length=64)
    required: bool = False


class Entity(Strict):
    type: Name
    aliases: list[Name] = Field(default_factory=list, max_length=8)
    values: dict[Name, Value] = Field(default_factory=dict)


class Chain(Strict):
    start: Name
    steps: list[Name] = Field(min_length=2, max_length=6)
    aliases: list[Name] = Field(default_factory=list, max_length=8)


class Source(Strict):
    document_id: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1)
    chunk_id: str = Field(min_length=1, max_length=128)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class Rule(Strict):
    name: Name
    priority: int = Field(ge=0, le=9999)
    effect: Literal["review", "exempt"]
    when: dict


class Table(Strict):
    source: Source
    department: str = Field(min_length=1, max_length=128)
    applies: dict | None = None
    inputs: dict[Name, Property] = Field(min_length=1, max_length=24)
    rules: list[Rule] = Field(min_length=1, max_length=32)


def require(test, message):
    if not test:
        raise ValueError(message)


def unique(names, label):
    seen = set()
    for name in names:
        key = canonical(name)
        require(key not in seen, f"{label}重名或别名冲突 · {name}")
        seen.add(key)


def display(value, spec):
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value) + (spec.unit or "")


class Domain(Strict):
    types: dict[Name, dict[Name, Property]] = Field(default_factory=dict, max_length=32)
    objects: dict[Name, Entity] = Field(default_factory=dict, max_length=300)
    paths: dict[Name, Chain] = Field(default_factory=dict, max_length=32)
    decisions: dict[Name, Table] = Field(default_factory=dict, max_length=32)

    def check_property(self, name, spec):
        require((spec.to in self.types if spec.kind == "ref" else spec.to is None),
                f"{name} 引用类型无效")
        require(not spec.unit or spec.kind in NUMERIC, f"{name} 只有数值可指定单位")
        require(not spec.choices or spec.kind == "text", f"{name} 只有文本可指定枚举")
        unique(spec.choices, name)

    def value(self, name, spec, raw):
        if spec.kind == "boolean":
            require(type(raw) is bool, f"{name} 须为布尔值")
            return raw
        require(isinstance(raw, str) and 0 < len(raw) <= 120 and raw.strip() == raw
                and raw.isprintable(), f"{name} 须为非空字符串")
        if spec.kind in NUMERIC:
            require(re.fullmatch(r"-?(?:0|[1-9][0-9]{0,10})(?:\.[0-9]{1,4})?", raw),
                    f"{name} 须为十进制数字，最多 11 位整数和 4 位小数")
            number = Decimal(raw)
            require(spec.kind != "integer" or number == number.to_integral_value(), f"{name} 须为整数")
            return format(number.normalize(), "f") if number else "0"
        if spec.kind == "date":
            try:
                require(date.fromisoformat(raw).isoformat() == raw, "invalid")
            except ValueError:
                raise ValueError(f"{name} 须为有效日期 YYYY-MM-DD") from None
        if spec.kind == "ref":
            require(raw in self.objects and self.objects[raw].type == spec.to, f"{name} 应指向已发布的{spec.to}对象")
        require(not spec.choices or raw in spec.choices, f"{name} 不在枚举范围内")
        return raw

    def direct(self, start, steps):
        """Resolve schema paths even when the corresponding instance data is absent."""
        for step in steps:
            require(step in self.types.get(start, {}), f"路径无效 · {step}")
            spec = self.types[start][step]
            start = spec.to
        return spec

    def resolve(self, inputs, field):
        require(isinstance(field, str) and len(field) <= 300, "条件字段无效")
        name, *tail = field.split(".")
        require(name in inputs and len(tail) <= 6, f"输入字段或路径无效 · {field}")
        spec = inputs[name]
        steps = []
        for step in tail:
            chain = self.paths.get(step)
            if chain and chain.start == spec.to:
                steps.extend(chain.steps)
                spec = self.direct(spec.to, chain.steps)
            else:
                steps.append(step)
                spec = self.direct(spec.to, [step])
        require(len(steps) <= 6, f"路径超过 6 步 · {field}")
        return name, steps, spec

    def read(self, inputs, values, field):
        name, steps, spec = self.resolve(inputs, field)
        actual = values.get(name)
        proof = []
        for step in steps:
            if actual is None:
                break
            obj = self.objects[actual]
            target = obj.values.get(step)
            proof.append(dict(subject=actual, predicate=step, target=target))
            actual = target
        return actual, spec, proof

    def check(self):
        unique(self.types, "类型")
        unique((n for name, obj in self.objects.items() for n in [name, *obj.aliases]), "对象")
        for name, chain in self.paths.items():
            require(self.direct(chain.start, chain.steps).kind == "ref", f"{name} 属性链须指向对象")
        for kind, fields in self.types.items():
            require(len(fields) <= 32, f"{kind} 字段超过 32 个")
            labels = ["类型"]
            for name, spec in fields.items():
                self.check_property(name, spec)
                labels.extend([name, *spec.aliases])
            for name, chain in self.paths.items():
                if chain.start == kind:
                    labels.extend([name, *chain.aliases])
            unique(labels, kind)
        for name, obj in self.objects.items():
            require(obj.type in self.types, f"{name} 类型不存在")
            fields = self.types[obj.type]
            require(obj.values.keys() <= fields.keys(), f"{name} 包含未声明或推理字段")
            for field, spec in fields.items():
                require(not spec.required or field in obj.values, f"{name} 缺少必填属性 {field}")
                if field in obj.values:
                    obj.values[field] = self.value(field, spec, obj.values[field])
        unique(self.decisions, "决策")
        for name, table in self.decisions.items():
            unique(table.inputs, name)
            unique((r.name for r in table.rules), name)
            for field, spec in table.inputs.items():
                self.check_property(field, spec)
            # Traverse every branch before publication. Missing runtime data never hides a bad rule.
            decide(self, table.inputs, table.rules, {}, applies=table.applies)
        return self


def comparable(spec, value):
    return Decimal(value) if spec.kind in NUMERIC else value


def condition(domain, inputs, values, node, budget, depth=1):
    budget[0] -= 1
    require(depth <= 8 and budget[0] >= 0, "每张表最多 128 个条件节点，嵌套最多 8 层")
    require(isinstance(node, dict), "条件须为对象")
    if len(node) == 1 and next(iter(node)) in ("all", "any", "not"):
        group, items = next(iter(node.items()))
        if group == "not":
            items = [items]
        require(isinstance(items, list) and items, f"{group} 条件不能为空")
        children = [condition(domain, inputs, values, item, budget, depth+1) for item in items]
        results = [child["result"] for child in children]
        if group == "not":
            result = None if results[0] is None else not results[0]
        else:
            decisive = group == "any"
            result = decisive if decisive in results else None if None in results else not decisive
        return dict(group=group, children=children, result=result)

    require(set(node) in ({"field", "op", "value"}, {"field", "op", "other"}), "条件须指定 field、op 和 value 或 other")
    field, op = node["field"], node["op"]
    actual, spec, proof = domain.read(inputs, values, field)
    require(isinstance(op, str) and op in OPERATORS and
            (op in {"eq", "ne", "in"} or spec.kind in ORDERED), f"{field} 比较运算无效")
    if "other" in node:
        other, right, path = domain.read(inputs, values, node["other"])
        require(op not in {"in", "between"} and (right.kind, right.unit, right.to) == (spec.kind, spec.unit, spec.to),
                f"{field} 比较字段类型或单位不一致")
        expected = [other]
        proof += path
    else:
        raw = node["value"] if op in {"in", "between"} else [node["value"]]
        require(isinstance(raw, list) and 1 <= len(raw) <= 64 and (op != "between" or len(raw) == 2),
                f"{field} 比较值列表无效")
        expected = [domain.value(field, spec, item) for item in raw]
    result = None
    if None not in expected:
        targets = [comparable(spec, val) for val in expected]
        if op == "between":
            require(targets[0] <= targets[1], f"{field} 区间上下界颠倒")
        if actual is not None:
            a, b = comparable(spec, actual), targets[0]
            if op == "between":
                result = b <= a <= targets[1]
            elif op == "in":
                result = a in targets
            else:
                result = COMPARISONS[op](a, b)
    return dict(field=field, op=op, other=node.get("other"), expected=expected, actual=actual,
                unit=spec.unit, proof=proof, result=result)


def decide(domain, inputs, rules, supplied, *, applies=None):
    """Three-valued logic. An unknown at a competing priority can never authorize an action."""
    require(supplied.keys() <= inputs.keys(), "包含未声明的输入字段")
    values = {k: domain.value(k, inputs[k], v) for k, v in supplied.items()}
    budget = [128]
    scope = condition(domain, inputs, values, applies, budget) if applies is not None else None
    trace = [dict(name=r.name, priority=r.priority, effect=r.effect,
                  condition=condition(domain, inputs, values, r.when, budget)) for r in rules]
    matches = [r for r in trace if r["condition"]["result"] is True]
    top = max((r["priority"] for r in matches), default=-1)
    winners = [r for r in matches if r["priority"] == top]
    effects = {r["effect"] for r in winners}
    missing = [k for k, spec in inputs.items() if spec.required and k not in values]
    if scope and scope["result"] is not True:
        status = "outside" if scope["result"] is False else "unknown"
        winners = []
    elif len(effects) > 1:
        status = "conflict"
    elif missing or any(r["priority"] >= top and r["condition"]["result"] is None for r in trace):
        status = "unknown"
    else:
        status = next(iter(effects), "unmatched")
    outcome = {"outside": "不在适用范围内", "conflict": "同优先级结论冲突，需人工核对", "unknown": "信息不足，无法判断",
               "unmatched": "未命中规则", "review": "需部门复核", "exempt": "命中豁免条件"}[status]
    return dict(status=status, outcome=outcome, breach=status == "review", inputs=values,
                trace=trace, missing=missing, matched=[r["name"] for r in winners],
                **({"scope_trace": scope} if scope else {}))


def limit_check(choice, value):
    """Adapt a legacy limit to the same table runtime, keeping existing signed plans stable."""
    upper = choice["bound"] == "上限"
    kind = "integer" if choice["unit"] in {"家", "份", "件", "人", "次", "台", "套"} else "number"
    spec = Property(kind=kind)
    rule = Rule(name="限值", priority=0, effect="review",
                when=dict(field="实际值", op="gt" if upper else "lt", value=choice["number"]))
    result = decide(Domain(), {"实际值": spec}, [rule], {"实际值": value})
    actual = result["inputs"]["实际值"]
    return dict(actual=actual, breach=result["breach"],
                difference=format(abs(Decimal(actual)-Decimal(choice["number"])).normalize(), "f"),
                outcome=("超过上限" if upper else "低于下限") if result["breach"] else "符合限值")
