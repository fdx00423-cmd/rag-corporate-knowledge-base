import math
import ontology_retrieval
import os
import re
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass

import question_memory
import rag_features
import semantic_rerank
import subject_binding
import field_binding
import temporal_evidence
import temporal_applicability
import workflow_evidence


LEGACY_RULE_VERSION = "confidence-v10-contextual-coverage"
RULE_VERSION = "confidence-v11-tiered-evidence-mean"
WEIGHTS = {"retrieval": 25, "rerank": 20, "coverage": 25, "consistency": 20, "clarity": 10}
REFUSAL = "现有资料不足以核验这个问题，暂不能回答。"
REASONS = {
    "ontology_incomplete": "业务关系存在冲突、失效或缺少完整的原文依据。",
    "published_gap_answer": "原问题命中了管理员已复核发布的答案。",
    "published_ticket_answer": "与已发布的工单原题一致，管理员审核的答复已核验原文。",
    "subject_mismatch": "同字段存在主体匹配证据，但所选引用全部绑定其他主体。",
    "cache_reuse": "复用了已核验且权限仍有效的回答。",
    "strong_evidence": "检索、重排和引用校验结果支持本轮回答。",
    "weak_retrieval": "引用片段的向量匹配度偏低。",
    "weak_rerank": "提问和已引用原文的关键词匹配度偏低。",
    "missing_evidence": "未找到可核验的引用。",
    "invalid_citation": "候选答案的引用未通过校验。",
    "incomplete_coverage": "有效引用未覆盖所有需要回答的内容。",
    "ambiguous_query": "提问里的对象或适用范围不明确。",
    "ambiguous_candidates": "多个来源得分接近，问题未明确指定来源。",
    "scope_mismatch": "原文未覆盖提问中明确指定的范围、版本或单位。",
    "missing_answer_detail": "引用中缺少问题要求的数值或时长。",
    "conflicting_evidence": "相关来源给出了不同的数值，当前条件不足以判断。",
    "below_threshold": "综合分数低于当前最低回答阈值。",
    "moderate_evidence": "原文已核验，综合支持程度有限。",
    "zero_coverage": "有效引用未覆盖任何明确请求，按硬门禁拦截。",
    "multiple_uncovered_slots": "至少两个明确子问题未覆盖，按硬门禁拦截。",
    "temporal_coverage_gap": "已移除失效来源，剩余有效引用不足以覆盖本轮请求。",
    "field_mismatch": "检索到了被问字段，但选中的引文提供了其他字段。",
    "field_missing": "已识别的来源没有声明所问字段。",
}
FILLER = re.compile(
    r"请逐字引用(?:完整)?原文|请问|请告诉我|请|一下|多少|多久|几天|几小时|几分钟|"
    r"第一次|首次|该做|应该做|需要做|要做|做些什么|哪些事情|有哪些|有什么|需要|应该|"
    r"回来(?:后)?|要准备|准备哪些|哪些|是什么|怎么|如何|什么|能否|是否|有几|的|吗|呢|"
    r"\b(?:what|how|many|much|long|which|is|are|the|a|an|for|of|please|quote|exact|sentence)\b",
    re.I,
)
QUESTION_LEAD = re.compile(r"^(?:我(?:们)?(?:刚刚|刚|是|想)|麻烦(?:你)?(?:告诉我)?|想问一下)")
RECEPTION_TERMS = re.compile(r"接客|接待客户|接待客人|招待客人")
TOKENS = re.compile(r"[\u3400-\u9fff]+|[a-z][a-z0-9._-]*|\d+(?:\.\d+)?%?")
QUESTION = re.compile(r"多少|多久|如何|怎么|什么|哪些|是否|能否|几[天日个小时分钟]|(?:\bwhat\b|\bhow\b|\bwhich\b)", re.I)
REFERENT = re.compile(r"^(?:那个|这个|这项|该项|这份|那份|上述|前者|后者|它|那)")
GENERIC_TERMS = {"申请", "处理", "流程", "规定", "要求", "办理", "操作", "apply", "process", "request", "handle"}
SLOTS = re.compile(r"[？?；;、，,]+|以及|另外|同时问|还有|并且|和(?=多久|多少|如何|怎么|什么)")
SCOPE = re.compile(r"生产环境|测试环境|开发环境|预发布环境|(?:20\d{2}年)|\bv\d+(?:\.\d+)*\b|(?:第\s*\d+\s*版)", re.I)
UNIT = re.compile(r"工作日|自然日|小时|分钟|百分比|%|\b(?:days?|hours?|minutes?|percent)\b", re.I)
CHINESE_DIGITS = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
CHINESE_SMALL_UNITS = {"十": 10, "百": 100, "千": 1000}
CHINESE_LARGE_UNITS = {"万": 10_000, "亿": 100_000_000}
NUMBER = r"\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万亿]+(?:点[零〇一二两三四五六七八九]+)?"
MEASURE = re.compile(rf"({NUMBER})\s*(?:个\s*)?(工作日|自然日|小时|分钟|天|日|%|percent|days?|hours?|minutes?)", re.I)
CHINESE_DURATION_QUESTION = r"几\s*(?:个\s*)?(?:工作日|自然日|天|日|小时|分钟|秒|周|月|年)"
QUANTITATIVE = re.compile(rf"多少|多久|{CHINESE_DURATION_QUESTION}|\bhow (?:many|much|long)\b", re.I)
DURATION = re.compile(rf"多久|{CHINESE_DURATION_QUESTION}|\bhow long\b", re.I)
QUANTITY = re.compile(r"\d+|[零一二两三四五六七八九十百千万]+(?=个|天|日|时|分|秒|人|次|份|年|月|元)")
DURATION_VALUE = re.compile(
    rf"(?:{NUMBER})\s*(?:个\s*)?"
    r"(?:工作日|自然日|天|日|小时|分钟|秒|周|月|年|days?|hours?|minutes?|seconds?|weeks?|months?|years?)", re.I,
)


@dataclass(frozen=True)
class Settings:
    high: int = 80
    medium: int = 60
    strategy: str = "refuse"
    enabled: bool = True
    # Missing keys in historical checkpoints retain their original policy.
    # Newly started requests obtain the qualified defaults through from_env().
    v2_enabled: bool = False
    temporal_guard_enabled: bool = False
    temporal_as_of: str | None = None
    subject_binding_enabled: bool = False
    # Frozen request anchor; older checkpoints omit this key.
    temporal_anchor: dict | None = None
    field_binding_enabled: bool = False

    def __post_init__(self):
        if not 1 <= self.medium < self.high <= 100:
            raise ValueError("置信度阈值须满足 1 ≤ 中置信阈值 < 高置信阈值 ≤ 100")
        if self.strategy not in {"clarify", "handoff", "refuse"}:
            raise ValueError("RAG_LOW_CONFIDENCE_ACTION 须为 clarify、handoff 或 refuse")
        if self.temporal_as_of is not None:
            temporal_evidence.date.fromisoformat(self.temporal_as_of)
        elif self.v2_enabled and self.temporal_guard_enabled:
            object.__setattr__(self, 'temporal_as_of', temporal_evidence.today())

    @classmethod
    def from_env(cls, question=""):
        flag = os.getenv("RAG_CONFIDENCE_ENABLED", "true").strip().lower()
        if flag not in {"true", "false", "1", "0"}:
            raise ValueError("RAG_CONFIDENCE_ENABLED 须为 true 或 false")
        v2 = os.getenv('KB_CONFIDENCE_V2_ENABLED', str(rag_features.DEFAULT_CONFIDENCE_V2)).strip().lower()
        if v2 not in {'true', 'false', '1', '0'}:
            raise ValueError('KB_CONFIDENCE_V2_ENABLED 须为 true 或 false')
        guard = os.getenv('KB_TEMPORAL_PUBLICATION_GUARD_ENABLED', str(rag_features.DEFAULT_TEMPORAL_GUARD)).strip().lower()
        if guard not in {'true', 'false', '1', '0'}:
            raise ValueError('KB_TEMPORAL_PUBLICATION_GUARD_ENABLED 须为 true 或 false')
        applicability = rag_features.boolean('KB_TEMPORAL_APPLICABILITY_ENABLED', True)
        reference = (os.getenv('KB_TEMPORAL_AS_OF') or temporal_evidence.today()) if applicability or guard in {'true', '1'} else None
        anchor = None
        if applicability:
            resolved = temporal_applicability.resolve(question, reference)
            anchor = {key: value for key, value in resolved.items() if key != 'question'}
            anchor['reference_date'] = reference
        return cls(
            high=int(os.getenv("RAG_CONFIDENCE_HIGH", "80")),
            medium=int(os.getenv("RAG_CONFIDENCE_MEDIUM", "60")),
            strategy=os.getenv("RAG_LOW_CONFIDENCE_ACTION", "refuse").strip().lower(),
            enabled=flag in {"true", "1"},
            v2_enabled=v2 in {'true', '1'},
            temporal_guard_enabled=guard in {'true', '1'},
            temporal_as_of=reference,
            temporal_anchor=anchor,
            subject_binding_enabled=subject_binding.enabled(),
            field_binding_enabled=rag_features.boolean('KB_FIELD_BINDING_ENABLED',rag_features.DEFAULT_FIELD_BINDING),
        )

    def checkpoint(self):
        state = asdict(self)
        if self.temporal_anchor is None:
            state.pop('temporal_anchor')
        if not self.field_binding_enabled:
            state.pop('field_binding_enabled')
        return state

    def snapshot(self):
        return {"high": self.high, "medium": self.medium, "strategy": self.strategy,
                **({'v2_enabled': True} if self.v2_enabled else {}),
                **({'temporal_guard_enabled': True, 'temporal_as_of': self.temporal_as_of}
                   if self.temporal_policy else {}),
                **({'subject_binding_enabled': True} if self.subject_binding_enabled else {}),
                **({'field_binding_enabled': True} if self.field_binding_enabled else {}),
                **({'temporal_anchor': self.temporal_anchor} if self.temporal_anchor else {})}

    @property
    def temporal_policy(self):
        return self.temporal_as_of if self.v2_enabled and self.temporal_guard_enabled else None

    @property
    def publication_policy(self):
        return self.temporal_anchor or self.temporal_policy

    def retrieval_options(self, question):
        options = {'field_binding_enabled':True} if self.field_binding_enabled else {}
        if self.temporal_anchor is not None:
            options['temporal_anchor'] = {**self.temporal_anchor, 'question': question}
        return options

    @property
    def rule_version(self):
        # Freeze the rule in each turn/checkpoint; existing events are not rescored.
        if self.field_binding_enabled:
            return 'confidence-v15-field-binding'
        if self.temporal_anchor:
            return 'confidence-v14-temporal-applicability'
        if self.subject_binding_enabled:
            return 'confidence-v13-subject-binding'
        if self.temporal_policy:
            return 'confidence-v12-temporal-publication'
        return RULE_VERSION if self.v2_enabled else LEGACY_RULE_VERSION


def normalize(value):
    return unicodedata.normalize("NFKC", value).lower()


def topic_query(text):
    """Expand colloquial topic wording without inventing any answer facts."""
    return RECEPTION_TERMS.sub(" 访客接待 ", text)


def terms(text, question=False):
    text = normalize(text)
    if question:
        # Score topic evidence, not first-person/action phrases. The full
        # question remains unchanged for retrieval, generation and scope gates.
        text = QUESTION_LEAD.sub("", text)
        text = topic_query(text)
        text = FILLER.sub(" ", text)
    result = set()
    for token in TOKENS.findall(text):
        if "\u3400" <= token[0] <= "\u9fff":
            if len(token) >= 2:
                result.update(token[i:i + 2] for i in range(len(token) - 1))
        else:
            result.add(token)
    return result


def overlap(query, text):
    return len(query & terms(text)) / len(query) if query else 0.0


def unique_questions(questions):
    seen, result = set(), []
    for question in questions:
        key = "".join(character for character in normalize(question).casefold()
                      if not character.isspace() and not unicodedata.category(character).startswith("P"))
        if key not in seen:
            seen.add(key)
            result.append(question)
    return result


def question_topics(question):
    if not RECEPTION_TERMS.search(question):
        parts = [part.strip() for part in SLOTS.split(question) if QUESTION.search(part)]
        return unique_questions(parts if len(parts) > 1 else [question])
    topics = [part.strip(" ，,。?？") for part in RECEPTION_TERMS.split(question)
              if terms(part, question=True) - GENERIC_TERMS]
    return unique_questions([*topics, "访客接待"])


def short_topic_parts(question):
    topics = question_topics(question)
    return topics if len(question) <= 40 and not QUESTION.search(question) and len(topics) > 1 else []


def evidence_question(question):
    topics = short_topic_parts(question)
    return "请分别说明以下主题的规范或办理流程：" + "、".join(topics) if topics else question


def unresolved_reference(question):
    marker = REFERENT.match(question)
    return marker is not None and len(terms(question[marker.end():], question=True)) <= 3


def resolve_query(question, recent):
    if recent and recent[-1].get("needs_clarification") and len(question) <= 100 and not QUESTION.search(question):
        prior = next((item["content"] for item in reversed(recent) if QUESTION.search(item["content"])),
                     recent[-1]["content"])
        return prior[:200] + "\n补充条件：" + question, True
    if recent and (REFERENT.match(question) and len(question) < 24
                   or re.match(r"^(?:还有|另外|以及)", question)):
        prior = recent[-1]["content"]
        if terms(prior, question=True) - GENERIC_TERMS and not unresolved_reference(prior):
            return prior[:200] + "\n" + question, True
    return question, False


def retrieval_score(distance, cutoff):
    if distance is None or not math.isfinite(distance):
        return 0.0
    return 100 * min(1.0, max(0.0, 1 - distance / max(cutoff, 0.0001)))


def retrieval_component(candidate, cutoff):
    # Shared with dedup so exact-identifier precedence cannot drift.
    return 75 if candidate.get('retrieval_kind') == 'exact_identifier' else retrieval_score(candidate.get('distance'), cutoff)


def rerank(candidates, query, cutoff):
    tokens = terms(query, question=True)
    ranked = []
    for candidate in candidates.values():
        lexical = overlap(tokens, candidate["excerpt"])
        title = overlap(tokens, candidate["filename"])
        retrieval = retrieval_component(candidate, cutoff)
        item = {**candidate, "retrieval": retrieval,
                "rerank": 100 * min(1.0, lexical + 0.2 * title)}
        ranked.append(item)
    if ranked and semantic_rerank.enabled():
        semantic = semantic_rerank.score(query, ranked)
        if semantic is not None:
            for item, score in zip(ranked, semantic):
                # Retain established lexical support; synonyms can add support.
                # The fused value feeds both selection and confidence gates.
                item['lexical_rerank'] = item['rerank']
                item['semantic_rerank'] = score
                item['rerank'] = max(item['rerank'], 0.5 * item['rerank'] + 0.5 * score)
    # A short, explicit document topic such as "入职" should not admit a
    # zero-topic passage from an unrelated manual just because it is nearby
    # in vector space. Multi-topic and synonymous queries keep their recall.
    if 0 < len(tokens) <= 2 and any(overlap(tokens, item["filename"]) >= 0.8 for item in ranked):
        ranked = [item for item in ranked if item["rerank"] > 0 or item.get("_ontology_step")]
    # The proof determines selection order only. Never synthesize a similarity or confidence score.
    ranked.sort(key=lambda item: (item.get("_ontology_step", 100),
                                  -(0.55 * item["retrieval"] + 0.45 * item["rerank"])))
    return {number: {**item, "number": number} for number, item in enumerate(ranked, 1)}


def select_evidence(candidates, limit=8, question=None):
    """Keep relevant sources from several documents in the model context.

    First reserve up to two passages per document in relevance order, then
    fill unused places. A long single document cannot consume every slot.
    """
    if question and subject_binding.enabled():
        candidates = subject_binding.annotate(candidates, question)
    workflow = workflow_evidence.select(candidates, limit)
    if workflow is not None:
        return workflow
    considered = list(candidates.values())
    if any(item.get("rerank", 0) > 0 for item in considered):
        # A different document earns a place through relevance, not diversity
        # alone. Keep strong semantic matches even when wording is synonymous.
        considered = [item for item in considered if item.get("_ontology_step") or item.get("rerank", 0) > 0 or item.get("retrieval", 0) >= 70]
    selected, deferred, counts = [], [], {}
    for candidate in considered:
        document_id = candidate["document_id"]
        if (candidate.get("_ontology_step") or counts.get(document_id, 0) < 2) and len(selected) < limit:
            selected.append(candidate)
            counts[document_id] = counts.get(document_id, 0) + 1
        else:
            deferred.append(candidate)
    selected.extend(deferred[:max(0, limit - len(selected))])
    return {number: {**item, "number": number} for number, item in enumerate(selected, 1)}


def requested_slots(question):
    workflow = workflow_evidence.parse_request(question)
    if workflow:
        return workflow.slots()
    topics = short_topic_parts(question)
    if topics:
        return topics
    if "分别" in question:
        expanded = []
        found_fields = False
        for clause in re.split(r"[？?；;，,]", question):
            fields = coordinated_fields(clause)
            if fields:
                expanded.extend(fields)
                found_fields = True
            else:
                expanded.extend(part.strip() for part in SLOTS.split(clause) if QUESTION.search(part))
        if found_fields:
            return unique_questions(expanded)
    parts = [part.strip() for part in SLOTS.split(question) if QUESTION.search(part)]
    return unique_questions(parts if len(parts) > 1 else [question])


def coordinated_fields(clause):
    match = re.fullmatch(r"\s*(.+?)\s*分别(?:是|为|有)?(什么|哪些|多少|多久)\s*[。！!]?\s*", clause)
    if not match:
        return []
    subject, separator, tail = match[1].partition("的")
    # A conjunction in the shared subject is not another requested field.
    fields = re.split(r"以及|和|与|及|、", tail if separator else subject)
    if len(fields) < 2 or not all(field.strip() for field in fields):
        return []
    scope = " ".join(SCOPE.findall(subject)) if separator else ""
    suffix = match[2] if match[2] in {"多久", "多少"} else ""
    return [(scope + " " + field.strip() + suffix).strip() for field in fields]


def evidence_budget(question, base=8, cap=12):
    """Reserve extra passages for compound requests without changing recall."""
    if not rag_features.dynamic_budget():
        return min(base, cap)
    return min(cap, base + 2 * max(0, len(requested_slots(question)) - 2))


def coverage_questions(question, query, inherited):
    if not inherited:
        return requested_slots(question)
    if "\n补充条件：" in query:
        prior, condition = query.rsplit("\n补充条件：", 1)
        return unique_questions([condition + " " + slot for slot in requested_slots(prior)])
    current = question_memory.CONTINUATION.sub("", question).strip()
    return requested_slots(current or query)


def normalized_unit(value):
    value = normalize(value)
    if value in {"天", "日", "day", "days"}:
        return "天"
    if value in {"hour", "hours", "小时"}:
        return "小时"
    if value in {"minute", "minutes", "分钟"}:
        return "分钟"
    if value in {"percent", "百分比", "%"}:
        return "%"
    return value


def measure_value(number):
    if number[0].isdecimal():
        return float(number)
    integer, _, fraction = number.partition("点")
    total = section = 0
    digit = None
    for character in integer:
        if character in CHINESE_DIGITS:
            digit = (digit or 0) * 10 + CHINESE_DIGITS[character]
        elif character in CHINESE_SMALL_UNITS:
            section += (digit if digit is not None else 1) * CHINESE_SMALL_UNITS[character]
            digit = None
        else:
            section += digit or 0
            scale = CHINESE_LARGE_UNITS[character]
            total = (total + section) * scale if character == "亿" else total + section * scale
            section = 0
            digit = None
    value = total + section + (digit or 0)
    if fraction:
        value += float("0." + "".join(str(CHINESE_DIGITS[character]) for character in fraction))
    return value


def measures(text):
    return {(measure_value(number), normalized_unit(unit)) for number, unit in MEASURE.findall(normalize(text))}


def scope_matches(question, excerpt):
    text = normalize(excerpt)
    return all(re.sub(r"\s+", "", scope) in re.sub(r"\s+", "", text)
               for scope in SCOPE.findall(normalize(question)))


def coverage_match(slot, segment, item, slot_count):
    if workflow_evidence.parse_slot(slot) and (item.get('_workflow_evaluation') or workflow_evidence.bound(item)):
        return workflow_evidence.match_slot(slot, segment, item)
    tokens = terms(slot, question=True)
    first = item["excerpt"].splitlines()[0] if item["excerpt"].splitlines() else ""
    heading = re.match(r"^\s*#{1,6}\s+(.+)$", first)
    process_request = re.search(r"如何|怎么|流程|申请|开通", slot)
    has_action = re.search(r"提交|填写|发起|办理|开通|申请|审批|确认|登记|报备", segment["quote"])
    if overlap(tokens, segment["quote"]) >= 0.25:
        return "quote_terms"
    if (slot_count == 1 and overlap(tokens, item["excerpt"]) >= 0.30 and item["retrieval"] >= 45
            and (not heading or not process_request or has_action)):
        return "paragraph_terms"
    # Verified body text may express a heading's topic without repeating its
    # name (e.g. a VPN section calls it remote access). Require the complete
    # topic anchor, same checked paragraph, and an appropriate action sentence.
    topics = tokens - GENERIC_TERMS
    if (not heading or not topics or not topics <= terms(heading.group(1))
            or item["retrieval"] < 45 or segment["quote"].strip().startswith("#")):
        return None
    if process_request and not has_action:
        return None
    return "source_heading"


def relative_timing(text):
    return re.search(
        r"(?:在|应于|须于)[^，。；\n0-9]{1,18}(?:之前|之后|前|后)"
        r"(?=提交|申请|办理|完成|登记|报备|，|。|；|$)|先[^。；\n]+再", text) is not None


def conflicts(slot, segment, selected, candidates):
    asked = measures(slot)
    if not QUANTITATIVE.search(slot) and not asked:
        return False
    requested = {normalized_unit(unit) for unit in UNIT.findall(normalize(slot))}
    current = {(value, unit) for value, unit in measures(segment["quote"])
               if not requested or unit in requested}
    if not current or len(current) != 1:
        return False
    tokens = terms(slot, question=True)
    if len(tokens) < 2:
        return False
    value, unit = next(iter(current))
    if asked and not re.search(r"至少|至多|超过|以上|以下|大于|小于|不少于|不低于|不高于|不超过", slot):
        requested_values = {number for number, requested_unit in asked if requested_unit == unit}
        if requested_values and value not in requested_values:
            return True
    quote_overlap = overlap(tokens, segment["quote"])
    for other in candidates.values():
        if (other["chunk_id"] in segment["chunk_ids"] or other["retrieval"] < selected["retrieval"] - 15
                or not scope_matches(slot, other["excerpt"])):
            continue
        for option in other["choices"].values():
            text = option["text"]
            if overlap(tokens, text) >= max(0.45, quote_overlap - 0.15):
                alternatives = measures(text)
                if len(alternatives) == 1 and any(other_unit == unit and other_value != value
                                                  for other_value, other_unit in alternatives):
                    return True
    return False


def level_for(score, settings):
    if score >= settings.high:
        return "high"
    if score >= settings.medium:
        return "medium"
    return "low"


def assess(question, query, inherited, candidates, segments, citation_status, settings):
    lookup = {item["chunk_id"]: item for item in candidates.values()}
    verified = [item for item in segments if item["valid"]]
    if workflow_evidence.parse_request(question):
        lookup = {identity:{**item,'_workflow_evaluation':True}
                  for identity,item in workflow_evidence.annotate_coverage(lookup, verified).items()}
    selected = [lookup[chunk_id] for item in verified for chunk_id in item["chunk_ids"] if chunk_id in lookup]
    if settings.v2_enabled:
        # Each distinct cited chunk is one evidence unit. Documents with n
        # verified chunks therefore have weight n; repeated refs add no weight.
        selected = list({item['chunk_id']: item for item in selected}.values())
    retrieval = min((item["retrieval"] for item in selected), default=0)
    rerank_score = min((item["rerank"] for item in selected), default=0)
    weakest_retrieval, weakest_rerank = retrieval, rerank_score
    if settings.v2_enabled and selected:
        retrieval = math.fsum(item['retrieval'] for item in selected) / len(selected)
        rerank_score = math.fsum(item['rerank'] for item in selected) / len(selected)
    distances = [item["distance"] for item in selected if item.get("distance") is not None]

    slots = coverage_questions(question, query, inherited)
    # A shared prefix such as “归档” cannot prove both “归档编号” and “归档期限”.
    field_terms = {}
    if "分别" in question:
        for clause in re.split(r"[？?；;，,]", question):
            fields = coordinated_fields(clause)
            tokens = {field: terms(field, question=True) for field in fields}
            counts = Counter(token for group in tokens.values() for token in group)
            for field, own in tokens.items():
                distinct = {token for token in own if counts[token] == 1}
                if distinct and distinct != own:
                    field_terms[field] = distinct
    # A proven validity declaration supplies date scope even when the cited
    # business sentence does not repeat that date. Keep all other scope checks.
    if settings.temporal_anchor and selected and all(item.get('_temporal_point') for item in selected):
        expression = settings.temporal_anchor.get('expression')
        if expression:
            slots = [slot.replace(expression, '', 1).strip(' ，,') or slot for slot in slots]
    slot_checks = []
    covered = 0
    scope_mismatch = conflict = missing_detail = False
    for slot in slots:
        relevant, match_bases = [], set()
        for segment in verified:
            for chunk_id in segment["chunk_ids"]:
                item = lookup.get(chunk_id)
                if item is None:
                    continue
                basis = coverage_match(slot, segment, item, len(slots))
                if basis == "quote_terms" and slot in field_terms and not field_terms[slot] & terms(segment["quote"]):
                    continue
                if basis:
                    relevant.append((segment, item))
                    match_bases.add(basis)
        if QUANTITATIVE.search(slot) and relevant:
            pattern = DURATION_VALUE if DURATION.search(slot) else QUANTITY
            quantified = [(segment, item) for segment, item in relevant if pattern.search(segment["quote"])
                          or (DURATION.search(slot) and relative_timing(segment["quote"]))]
            missing_detail |= not quantified
            relevant = quantified
        if relevant:
            covered += 1
        requested_units = {normalized_unit(unit) for unit in UNIT.findall(normalize(slot))}
        matching = [(segment, item) for segment, item in relevant
                    if scope_matches(slot, item["excerpt"]) and (
                        not requested_units or bool(requested_units & {unit for _, unit in measures(segment["quote"])})
                    )]
        if relevant and not matching:
            scope_mismatch = True
        if any(conflicts(slot, segment, item, candidates) for segment, item in matching):
            conflict = True
        slot_checks.append({"question": slot, "covered": bool(relevant), "scope_match": bool(matching),
                            "match_basis": sorted(match_bases) if relevant else []})

    expected = max(1, len(slots))
    valid = covered
    coverage = 100 * valid / expected
    consistency = 0 if not verified else 50 if scope_mismatch or conflict or missing_detail else 100 * len(verified) / max(1, len(segments))
    query_terms = terms(query, question=True)
    ambiguous = (unresolved_reference(question) and not inherited) or not (query_terms - GENERIC_TERMS)
    close_candidates = False
    ordered = list(candidates.values())
    if len(ordered) > 1 and not SCOPE.search(normalize(question)):
        first, second = ordered[:2]
        close_candidates = (first["document_id"] != second["document_id"]
                            and abs(first["retrieval"] - second["retrieval"]) < 5
                            and abs(first["rerank"] - second["rerank"]) < 5
                            and len(query_terms) <= 3)
    clarity = 0 if ambiguous else 60 if close_candidates else 75 if inherited else 100

    reasons, gates = [], []
    if not verified:
        gates.append("missing_evidence")
    if citation_status == "unverified":
        gates.append("invalid_citation")
    if covered < len(slots) or valid < expected:
        gates.append("incomplete_coverage")
    if ambiguous:
        gates.append("ambiguous_query")
    if scope_mismatch:
        gates.append("scope_mismatch")
    if missing_detail:
        # Missing a usable answer remains an uncovered subquestion. Numeric
        # contradiction is a separate gate; do not invent a numeric requirement
        # for valid relative timing such as "before booking".
        reasons.append("missing_answer_detail")
    if conflict:
        gates.append("conflicting_evidence")
    if close_candidates:
        reasons.append("ambiguous_candidates")
    if selected and retrieval < 60:
        reasons.append("weak_retrieval")
    if selected and rerank_score < 55:
        reasons.append("weak_rerank")
    signals = {
        "retrieval": {"score": round(retrieval, 2), "distances": [round(value, 5) for value in distances]},
        "rerank": {"score": round(rerank_score, 2), "candidate_count": len(candidates)},
        "coverage": {"score": round(coverage, 2), "valid": valid, "expected": expected,
                     "covered_slots": covered, "requested_slots": len(slots),
                     "subquestions": slots, "subquestion_checks": slot_checks,
                     "source": "current_turn" if inherited else "question"},
        "consistency": {"score": round(consistency, 2), "scope_mismatch": scope_mismatch,
                        "conflict": conflict, "missing_detail": missing_detail},
        "clarity": {"score": clarity, "ambiguity": 100 - clarity, "used_context": inherited},
    }
    if settings.subject_binding_enabled:
        with subject_binding.request_timing.measure('subject_binding_gate_ms'):
            binding = subject_binding.check(question_memory.current_request(question, query, inherited), candidates, verified)
        signals['subject_binding'] = binding
        if binding['mismatch']:
            gates.append('subject_mismatch')
    if settings.field_binding_enabled:
        field_check = field_binding.assess(candidates, verified)
        signals['field_binding'] = field_check
        if field_check['mismatch']:
            gates.append('field_mismatch')
        if field_check['missing_fields']:
            gates.append('field_missing')
    relation_status = ontology_retrieval.check_reports(candidates, verified)
    if relation_status:
        marker = ontology_retrieval.path_marker(candidates)
        signals["ontology"] = {"status":relation_status, "required":len(marker["chunks"]),
                               "predicates":marker["predicates"]}
        if relation_status != "complete":
            gates.append("ontology_incomplete")
    raw_score = round(sum(signals[key]["score"] * weight for key, weight in WEIGHTS.items()) / 100, 2)
    score = min(raw_score, settings.medium - 1) if gates else raw_score
    level = level_for(score, settings)
    if settings.v2_enabled:
        for name, weakest, threshold in (('retrieval', weakest_retrieval, 60), ('rerank', weakest_rerank, 55)):
            field = 'retrieval' if name == 'retrieval' else 'rerank'
            signals[name].update(aggregation='evidence_count_weighted_mean', evidence_count=len(selected),
                                 weakest_score=round(weakest, 2), weakest_warning=bool(selected) and weakest < threshold,
                                 weakest_chunk_ids=[item['chunk_id'] for item in selected if item[field] == weakest])
        hard = [gate for gate in gates if gate in {'missing_evidence', 'invalid_citation', 'subject_mismatch',
                                                   'field_mismatch', 'field_missing', 'ontology_incomplete'}]
        soft = [gate for gate in gates if gate in {'incomplete_coverage', 'scope_mismatch', 'conflicting_evidence'}]
        uncovered = expected - covered
        escalated = []
        # Ambiguity is a separate clarification path, not an incomplete answer.
        if soft and not ambiguous:
            if covered == 0:
                escalated.append('zero_coverage')
            if uncovered >= 2:
                escalated.append('multiple_uncovered_slots')
        gates.extend(escalated)
        signals['coverage']['uncovered_slots'] = uncovered
        signals['gate_policy'] = dict(hard=hard, soft=soft, escalated=escalated,
                                      ambiguous_query=ambiguous, additional_penalty=0)
        if hard or escalated:
            score, level = min(raw_score, settings.medium - 1), 'low'
        elif ambiguous:
            score, level = raw_score, 'low'
        else:
            # Coverage already contributes 25% of raw_score. Do not penalize
            # the same gap twice or turn every partial answer into a refusal.
            score = raw_score
            level = level_for(score, settings)
            if soft and level == 'high':
                level = 'medium'
    reasons = [*gates, *reasons]
    if not reasons:
        reasons.append({"high": "strong_evidence", "medium": "moderate_evidence", "low": "below_threshold"}[level])
    return {"level": level, "score": score, "raw_score": raw_score, "reason_codes": reasons,
            "reasons": [REASONS[reason] for reason in reasons], "signals": signals, "gates": gates}


def action_for(assessment, settings):
    if assessment['level'] != 'low':
        return 'answer'
    if settings.temporal_anchor and settings.temporal_anchor['kind'] == 'explicit_historical':
        if 'missing_evidence' in assessment['gates']:
            return 'refuse'
    if settings.v2_enabled:
        policy = assessment['signals'].get('gate_policy', {})
        # Evidence/citation vetoes retain precedence over clarification too.
        if policy.get('hard'):
            return 'refuse'
        if 'ambiguous_query' in assessment['reason_codes']:
            return 'clarify'
        if policy.get('escalated'):
            return 'refuse'
    return settings.strategy


def explain_partial_answer(content, assessment):
    checks = assessment.get("signals", {}).get("coverage", {}).get("subquestion_checks", [])
    if len(checks) < 2:
        return content
    missing = [item["question"] for item in checks if not item["covered"]]
    if not missing:
        return content
    return content + "\n\n以下部分缺少可核验的依据：" + "；".join(missing) + "。"


def clarification(reasons):
    if "ambiguous_query" in reasons:
        return "你具体指的是哪个制度、系统或流程？"
    if "conflicting_evidence" in reasons or "scope_mismatch" in reasons:
        return "你要查询的是哪个版本、时间范围或使用环境？"
    if "incomplete_coverage" in reasons and "missing_evidence" not in reasons:
        return "你想先确认哪个问题？可以单独提出其中一项。"
    return "请补充你要查询的具体对象、适用条件或文档名称。"
