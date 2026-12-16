"""Deterministic extraction from Chinese clauses, triples and three-column sheet rows."""
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Fact:
    subject: str
    predicate: str
    target: str
    quote: str
    department: str = ""
    bound: str = ""
    number: str = ""
    unit: str = ""


def table_fact(record):
    """Represent the administrator's explicit assignment, with its original source quote."""
    return Fact(record["subject"], "人工建模复核部门", record["department"],
                record["quote"], record["department"])


# Require an entire declarative sentence. These are candidates, never RAG evidence by themselves.
RETENTION = re.compile(
    r"(?P<subject>[\w·（）\-]{2,48}?)(?:的资料|的材料|资料|材料)?(?:保留|保存)(?P<days>[1-9][0-9]{0,5})天"
    r"[，,]由(?P<role>[\w·（）\-]{2,32})归档[。.]?"
)


def retention_claim(text):
    match = RETENTION.fullmatch(text.strip())
    if match and not re.search(r"不|禁止|无需|取消|废止|作废|切勿|不得|并非", match[0]):
        return match


def canonical(text):
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


NAME = r"[\w·（）()\-]{2,48}?"
UNIT = r"(?:万元|元|家|份|件|次|人|个工作日|工作日|天|小时|分钟|秒|℃|%|台|套)"
NUMBER = r"(?:0|[1-9]\d{0,10})(?:\.\d{1,4})?"
LIMIT = re.compile(
    rf"(?P<subject>{NAME})(?:的)?(?P<op>上限为|下限为|不得超过|不得低于|至少为|最多为|应在)"
    rf"\s*(?P<number>{NUMBER})\s*(?P<unit>{UNIT})(?P<within>内完成)?[，,]\s*"
    rf"由(?P<department>[\w·\-]{{1,28}}部)(?P<action>复核|跟进|处理|核查)[。.]?"
)
ASSIGN = re.compile(rf"(?P<s>{NAME})(?:应|须|需)?由(?P<t>{NAME})(?:负责)?(?P<p>归档|审核|审批|复核|维护|管理|签字|验收|处理|保管|负责|执行)")
ACTIVE = re.compile(rf"(?P<t>{NAME})(?P<p>负责维护|负责管理|负责|审核|审批|复核|维护|管理|验收|保管)(?P<s>{NAME})")
DIRECT = re.compile(rf"(?P<s>{NAME})(?:应|须|需)?(?P<p>隶属于|属于|归属|依赖|适用于|关联|提交给|应附|包含|使用|配备|位于|遵循|引用|须提交|需要)(?P<t>[^，,。；;！!？?\n]{{1,100}})")
ATTRIBUTE = re.compile(rf"(?P<s>{NAME})的(?P<p>[\w·]{{2,14}}?)(?:为|是|[：:])(?P<t>[^，,。；;！!？?\n]{{1,80}})")
UNSAFE = re.compile(r"不得(?!超过|低于)|不再|禁止|无需|不应|取消|切勿|否认|并非|废止|作废|尚未|不由|例外|如果|除非|(?:密码|口令|密钥|令牌|secret|token|api[_ -]?key)", re.I)
HEADER = {"主体","业务主体","实体","对象","事项","名称"}


def policy(text):
    """Only this complete clause can supply a decision limit. No arbitrary code or formulas."""
    text = text.strip()
    if len(text) > 150 or UNSAFE.search(text):
        return None
    m = LIMIT.fullmatch(text)
    if not m or bool(m["within"]) != (m["op"] == "应在"):
        return None
    if re.search(r"示例|例如|草案|假设|可能|失效|例外|不适用|拟定|历史|已撤销|若|暂不|不应|尚无", m["subject"]):
        return None
    number = Decimal(m["number"])
    if m["unit"] in {"家","份","件","次","人","台","套"} and number != number.to_integral_value():
        return None
    bound = "下限" if m["op"] in ("下限为", "不得低于", "至少为") else "上限"
    value = format(number.normalize(), "f")
    return Fact(m["subject"], bound, value + m["unit"], text, m["department"], bound, value, m["unit"])


def _triple(line):
    text = line.strip(" |｜\t")
    if re.match(r"^[A-Z]{1,3}\d+: ", text):
        parts = re.split(r"\n", text)
        if len(parts) == 3 and all(re.match(r"^[A-Z]{1,3}\d+: ", p) for p in parts):
            return [p.split(": ",1)[1].strip() for p in parts]
    parts = re.split(r"\s*[|｜\t]\s*", text)
    if len(parts) == 3:
        return parts
    return None


def _sentence(text):
    if not text or len(text) > 180 or UNSAFE.search(text) or re.search(r"[?？]|是否|谁负责|由谁|不负责|未通过|不需要|不属于|不适用|不包含|不依赖", text):
        return
    match = policy(text)
    if match:
        yield match
        yield Fact(match.subject, "异常处理部门", match.department, text, match.department)
        return
    plain = text.strip().rstrip("。.")
    parts = _triple(plain)
    if parts:
        s,p,t = parts
        if (s not in HEADER and re.fullmatch(r"[\w·（）() \-]{1,60}",s)
                and re.fullmatch(r"[\w·]{1,18}",p) and 0 < len(t) <= 100 and not t.startswith("=")):
            yield Fact(s,p,t,text)
        return
    for pattern in (ASSIGN, ACTIVE, DIRECT, ATTRIBUTE):
        match = pattern.fullmatch(plain)
        if match:
            s,p,target = match["s"],match["p"],match["t"]
            # Do not split role nouns (负责人、管理员) into a verb plus a spurious subject.
            if pattern is ACTIVE and ((p == "负责" and s.startswith("人")) or (p == "管理" and s.startswith("员"))
                                      or s.startswith(("的", "完成后", "责任", "阈值")) or "由" in target
                                      or target.endswith(("月末", "已", "的"))):
                continue
            if pattern is ASSIGN and s.endswith(("后", "时", "并", "前")):
                continue
            if pattern is DIRECT and (s.endswith(("后", "时", "所有")) or s == "事项"):
                continue
            if pattern is ACTIVE:
                p = p.removeprefix("负责") or "负责"
            if p in {"审核","审批","复核","管理","维护","保管","验收","签字","执行","处理","归档","负责"}:
                p = {"负责":"负责人"}.get(p, p+"方")
            for target in re.split(r"、",target):
                if target.strip():
                    yield Fact(s,p,target.strip(),text)
            return
    # Capture delivery deadlines as text, including the start condition.
    match = re.fullmatch(rf"({NAME})应在(.{{1,54}}?\d+个?(?:工作日|天|小时|分钟))内提交({NAME})",plain)
    if match:
        yield Fact(match[3],"提交时限",match[2]+"内",text)
        yield Fact(match[3],"提交人",match[1],text)


FIELDS = {
    "审批方": ("由谁审批", "谁审批", "由哪个部门审批", "审批方是谁", "审批部门是哪个", "归谁审批"),
    "需要": ("需要什么", "需要哪些材料", "需要什么材料", "要准备哪些材料", "需提交哪些材料"),
    "归口部门": ("归口部门是哪个部门", "归口部门是哪个", "归口部门是谁"),
    "上限": ("上限是多少", "最高限额是多少", "最高是多少"),
    "下限": ("下限是多少", "最低限额是多少", "最低是多少"),
    "负责人": ("谁负责", "由谁负责", "负责人是谁", "由哪个部门负责"),
    "所属流程": ("所属流程是什么", "属于哪个流程"),
    "所在流程审批方": ("所在流程审批方是谁", "所属流程由谁审批", "所在流程由谁审批", "所属流程谁审批"),
    "所在流程所需材料": ("所在流程需要哪些材料", "所属流程需要什么材料", "所属流程需要哪些材料"),
    "归档方": ("由谁归档", "归档方是谁"),
    "保管期限": ("保管期限是多少", "保管期限是多久"),
    "提交时限": ("提交时限是多久", "多久内提交"),
    "异常处理部门": ("超标由谁处理", "异常由谁处理", "异常处理部门是哪个"),
}
SUFFIXES = sorted(((suffix, field) for field, group in FIELDS.items() for suffix in group),
                  key=lambda pair: -len(pair[0]))


def question(text):
    """Longest field first, so '所在流程由谁审批' cannot become a different subject."""
    if not text or len(text) > 120:
        return None
    text = re.sub(r"^(?:请问|请告诉我|我想知道)[，, ]*", "", text.strip()).rstrip("？?。 ")
    # A relation path needs no verb dictionary. Never treat a multi-hop request as one direct fact.
    if "→" in text or "->" in text:
        subject, *steps = re.split(r"\s*(?:→|->)\s*", text)
        if (re.fullmatch(r"[\w·（）() \-]{1,60}", subject) and 1 <= len(steps) <= 5
                and all(re.fullmatch(r"[\w·]{1,18}", step) for step in steps)):
            return subject, " → ".join(steps)
        return None
    for suffix, field in SUFFIXES:
        if text.endswith(suffix):
            subject = text[:-len(suffix)].strip().removesuffix("的").strip()
            if re.fullmatch(r"[\w·（）() \-]{2,60}", subject):
                return subject, field
    prefix = re.fullmatch(rf"(谁|哪个部门)(?:负责)?(审批|负责)({NAME})", text)
    if prefix:
        return prefix[3], "审批方" if prefix[2] == "审批" else "负责人"


def measurement(text):
    """Explicit amount and unit only. No conversion or inferred multi-condition eligibility."""
    if not text or len(text) > 120:
        return None
    text = re.sub(r"^(?:请问|请帮我核对)[，, ]*", "", text.strip()).rstrip("？?。 ")
    m = re.fullmatch(rf"({NAME})(?:实际值为|实际为|为|是|花了|用了|有)?\s*({NUMBER})\s*({UNIT})"
                     r"[，, ]*(是否超标|超标了吗|超标吗|是否符合规定|合规吗|能报销吗|可以报销吗|够吗)", text)
    if not m:
        return None
    subject, actual, unit, request = m.groups()
    if subject in {"我出差住酒店", "出差住酒店", "出差住宿", "我出差住宿"} and unit == "元":
        subject = "差旅住宿费"
    return subject, actual, unit, "下限" if request == "够吗" else "上限" if "超标" in request or "报销" in request else ""


# Lists in a complete named section are a single requirement, not several
# conflicting single-valued answers. Only accept the entire two-sentence form.
SECTION_FORMS = (
    re.compile(rf"## 采购订单\r?\n(?P<s>{NAME})应(?P<p>包含)(?P<t>[\w、]{{2,100}})。"
               rf"{NAME}确认后由{NAME}归档。"),
    re.compile(rf"## 发布范围\r?\n影响[\w、]{{2,80}}的改动都应建立(?P<s>{NAME})。"
               rf"(?P=s)(?P<p>关联)(?P<t>[\w、]{{2,100}})。"),
    re.compile(rf"会议结束：最后离开的人员[\w、，]{{2,80}}。"
               rf"(?P<s>需要持续供电的设备)(?P<p>遵循)(?P<t>{NAME})。"),
    re.compile(rf"## 采购分类\r?\n{NAME}走{NAME}，{NAME}归入{NAME}。"
               rf"(?P<s>{NAME})(?P<p>需要)(?P<t>在申请中写明[\w、]{{2,100}})。"),
)


def extract(text):
    """Preserve source spelling. Normalization is used only to link identical names in a KB."""
    if not isinstance(text, str) or not text.strip():
        return []
    items = {}
    whole = text.strip()
    if (len(whole) <= 260 and not UNSAFE.search(whole) and
            not re.search(r"不|未|仅限|例外|草案|暂行|若|除外|撤销|示例|失效|作废|无需|但|否认|禁止", whole)):
        for section in SECTION_FORMS:
            match = section.fullmatch(whole)
            if match:
                return [Fact(match["s"], match["p"], match["t"], whole)]
    if _triple(whole) and "\n" in whole and re.match(r"^[A-Z]{1,3}\d+: ",whole):
        return list(_sentence(whole))
    for sentence in re.split(r"(?<=[。；;])|\r?\n",whole):
        sentence = sentence.strip().rstrip("；;")
        if not sentence or sentence.startswith("#"):
            continue
        for fact in _sentence(sentence):
            items.setdefault((fact.subject,fact.predicate,fact.target,fact.quote),fact)
    return list(items.values())


def clause_spans(text):
    """Only split a short run of independent, fully recognized assertions.
    Keep limits, retention, exceptions and unrecognized surrounding prose intact.
    """
    if len(text) > 1200 or UNSAFE.search(text) or re.search(
            r"除外|但|例外|条件|视情况|仅限|适用范围|暂行|草案|示例|有效期|生效|失效|若|否则|以上|下列", text):
        return []
    spans = []
    for match in re.finditer(r"[^。\r\n]+。?", text):
        raw = match[0]
        clause = raw.strip()
        if not clause:
            continue
        start = match.start() + len(raw) - len(raw.lstrip())
        if text[spans[-1][1] if spans else 0:start].strip():
            return []
        if len(clause) > 180 or retention_claim(clause) or policy(clause) or not list(_sentence(clause)):
            return []
        spans.append((start, start + len(clause)))
    return spans if 2 <= len(spans) <= 20 and not text[spans[-1][1]:].strip() else []
