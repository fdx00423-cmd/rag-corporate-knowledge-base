"""Read-only case inspection of saved evaluation JSON, SSE and SQLite snapshots.

Prints a one-case Markdown page or JSON to stdout. Uses saved checkpoints when
available to distinguish model-visible spans from the full chunk excerpt.
"""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

from diagnose import confidence_event, load_json, load_run, value


@contextmanager
def readonly_db(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        yield connection


def checkpoint_state(path, thread, case, answer_id):
    if path is None or not path.is_file():
        return {}, {"available": False, "reason": "未提供检查点文件"}
    with readonly_db(path) as connection:
        row = connection.execute("""
            SELECT checkpoint_id,type,checkpoint FROM checkpoints
            WHERE thread_id=? AND checkpoint_ns='' ORDER BY checkpoint_id DESC LIMIT 1
        """, (thread,)).fetchone()
    if row is None:
        return {}, {"available": False, "reason": "该 thread 无检查点"}
    if row["type"] == "msgpack":
        import ormsgpack
        # No pickle or dynamic reconstruction of checkpoint object extensions.
        data = ormsgpack.unpackb(row["checkpoint"], ext_hook=lambda code, payload: None,
                                option=ormsgpack.OPT_NON_STR_KEYS)
    elif row["type"] == "json":
        data = json.loads(row["checkpoint"])
    else:
        raise ValueError(f"不支持的检查点编码 {row['type']}，仅支持 json/msgpack")
    state = data.get("channel_values", {})
    if (state.get("answer_id"), state.get("conversation_id"), state.get("question")) != (
            answer_id, case["conversation_id"], case["question"]):
        raise ValueError("检查点与结果的回答编号、会话或问题不一致")
    if state.get("answer") is not None and state["answer"] != case.get("answer"):
        raise ValueError("检查点保存的最终回答与 results.json 不一致")
    return state, {"available": True, "path": str(path.resolve()), "thread_id": thread,
                   "checkpoint_id": row["checkpoint_id"], "stage": state.get("stage")}


def number_lookup(candidates):
    return {int(number): item for number, item in candidates.items()}


def gold_phrases(spec):
    return [{"document_id": item["document_id"], "filename": item.get("filename"), "phrase": phrase}
            for item in spec.get("gold_evidence", []) for phrase in item.get("supporting_quotes", [])]


def database_snapshot(path, case, answer_id):
    with readonly_db(path) as connection:
        message = connection.execute("SELECT * FROM messages WHERE id=? AND conversation_id=?",
                                     (answer_id, case["conversation_id"])).fetchone()
        event = connection.execute("SELECT * FROM confidence_events WHERE message_id=? AND conversation_id=?",
                                   (answer_id, case["conversation_id"])).fetchone()
        if message is None or event is None:
            raise ValueError("所给数据库缺少该会话的回答或置信度事件")
        saved = confidence_event(case)
        if saved.get("id") is not None and saved["id"] != event["id"]:
            raise ValueError("数据库 confidence_event.id 不匹配，可能来自另一轮运行")
        answer = case.get("answer") or {}
        if message["content"] != answer.get("content") or message["citation_status"] != answer.get("citation_status"):
            raise ValueError("数据库最终回答与 results.json 不一致")
        checks = [dict(row) for row in connection.execute("""
            SELECT id,number,chunk_id,result,reason FROM citation_checks
            WHERE conversation_id=? AND message_id=? ORDER BY id
        """, (case["conversation_id"], answer_id))]
        chunks = {}
        for candidate in (case.get("trace") or {}).get("recalled", []):
            row = connection.execute("""
                SELECT chunk_id,document_id,version,excerpt,digest FROM document_chunks WHERE chunk_id=?
            """, (candidate["chunk_id"],)).fetchone()
            if row is not None:
                chunks[row["chunk_id"]] = dict(row)
    return chunks, checks


def candidate_rows(case, state, chunks, phrases):
    pool = {item["chunk_id"]: item for item in state.get("candidate_pool", {}).values()}
    selected = number_lookup(state.get("candidates", {}))
    by_chunk = {item["chunk_id"]: (number, item) for number, item in selected.items()}
    rows = []
    entries = list((case.get("trace") or {}).get("recalled", []))
    traced = {entry["chunk_id"] for entry in entries}
    for chunk_id, item in pool.items():
        if chunk_id not in traced:
            entries.append({"chunk_id": chunk_id, "document_id": item["document_id"], "version": item["version"],
                            "distance": item.get("distance"), "recall_rank": None, "rerank_rank": None,
                            "in_model": chunk_id in by_chunk, "observation_source": "checkpoint_pool"})
    for entry in entries:
        item = dict(entry)
        chunk_id = item["chunk_id"]
        snapshot = pool.get(chunk_id) or (by_chunk.get(chunk_id) or (None, {}))[1]
        excerpt, source = item.get("excerpt"), "trace"
        if excerpt is None and snapshot.get("excerpt") is not None:
            excerpt, source = snapshot["excerpt"], "checkpoint"
        if excerpt is None:
            current = chunks.get(chunk_id)
            if current and current["document_id"] == item["document_id"] and current["version"] == item["version"]:
                if hashlib.sha256(current["excerpt"].encode()).hexdigest() != current["digest"]:
                    raise ValueError(f"数据库 chunk 文本摘要不一致 {chunk_id}")
                excerpt, source = current["excerpt"], "database_snapshot"
        actual = by_chunk.get(chunk_id)
        rows.append({
            **item, "excerpt": excerpt, "excerpt_preview": excerpt[:200] if excerpt is not None else None,
            "excerpt_source": source if excerpt is not None else "unavailable",
            "expected_document": item["document_id"] in case.get("expected_doc_ids", []),
            "supporting_phrases": [p["phrase"] for p in phrases if p["document_id"] == item["document_id"]
                                   and excerpt is not None and p["phrase"] in excerpt],
            "model_evidence_number": actual[0] if actual else item.get("rerank_rank") if item.get("in_model") else None,
            "checkpoint_in_model": bool(actual) if "candidates" in state else None,
        })
    return rows


def validation_segments(state, checks):
    raw = state.get("raw")
    if raw is None:
        return [], "检查点未保存生成原文，citation_checks 表也未保存 segment 索引"
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return [], "保存的生成原文为非 JSON 内容"
    segments = parsed.get("segments") if isinstance(parsed, dict) else None
    if not isinstance(segments, list):
        return [], "保存的生成原文缺少 segments 数组"
    candidates = number_lookup(state.get("candidates", {}))
    reports = state.get("reports", [])
    result = []
    for index, segment in enumerate(segments):
        numbers = segment.get("citations", [])
        span = segment.get("span")
        chosen = candidates.get(numbers[0], {}) if numbers else {}
        choices = chosen.get("choices", {})
        choice = choices.get(span, choices.get(str(span), {}))
        quote = segment.get("text") if "text" in segment else choice.get("text")
        report = reports[index] if index < len(reports) else {}
        related = [check for check in checks if check["number"] in numbers
                   and (check["chunk_id"] is None or check["chunk_id"] in {
                       candidates.get(number, {}).get("chunk_id") for number in numbers})]
        result.append({
            "segment": index + 1, "evidence_numbers": numbers, "span": span,
            "submitted_quote": quote, "validated_quote": report.get("quote"),
            "chunk_ids": [candidates[number]["chunk_id"] for number in numbers if number in candidates],
            "document_ids": [candidates[number]["document_id"] for number in numbers if number in candidates],
            "valid": report.get("valid"),
            "status": "valid" if report.get("valid") is True else "discarded" if report.get("valid") is False else "unknown",
            "reasons": list(dict.fromkeys(check["reason"] for check in related if check["reason"])),
            "database_checks": related,
        })
    return result, None


def phrase_diagnosis(phrase, candidates, state, segments, model_saved, recall_complete=True):
    doc_id, text = phrase["document_id"], phrase["phrase"]
    physical = [row for row in candidates if row["document_id"] == doc_id
                and row["excerpt"] is not None and text in row["excerpt"]]
    unknown = any(row["document_id"] == doc_id and row["excerpt"] is None for row in candidates)
    recalled = True if physical else None if unknown or not recall_complete else False
    model = number_lookup(state.get("candidates", {}))
    evidence = [number for number, item in model.items()
                if item["document_id"] == doc_id and text in item.get("excerpt", "")]
    options = [{"evidence_number": number, "span": int(span), "text": choice["text"]}
               for number, item in model.items() if item["document_id"] == doc_id
               for span, choice in item.get("choices", {}).items() if text in choice["text"]]
    visible = bool(options) if "candidates" in state else None
    generated = [segment for segment in segments if doc_id in segment["document_ids"]
                 and text in (segment["submitted_quote"] or "")]
    valid = [segment for segment in generated if segment["valid"] is True]
    discarded = [segment for segment in generated if segment["valid"] is False]
    unknown_reports = any(segment["valid"] is None for segment in generated)
    modes = []
    if recalled is False:
        modes.append("A")
    if recalled is True and visible is False:
        modes.append("B")
    if discarded:
        modes.append("C")
    if modes:
        conclusion = " / ".join(modes)
    elif recalled is True and visible is True and model_saved and not generated:
        conclusion = "三类之外：模型未选择期望句"
    elif valid:
        conclusion = "期望句已生成并通过引用校验"
    else:
        conclusion = "证据不足，无法归类"
    return {**phrase, "physically_recalled": recalled, "recalled_chunk_ids": [r["chunk_id"] for r in physical],
            "model_chunk_evidence_numbers": evidence, "model_visible_options": options, "model_visible": visible,
            "generated": bool(generated) if model_saved else None,
            "valid": True if valid else None if not model_saved or unknown_reports else False,
            "discarded": True if discarded else None if not model_saved or unknown_reports else False,
            "segment_numbers": [s["segment"] for s in generated], "modes": modes, "conclusion": conclusion}


def inspect_case(case_id, output, database, gold_path, checkpoints=None):
    run = load_run(output)
    if case_id not in run["cases"]:
        raise ValueError(f"结果中没有题目 {case_id}")
    case = run["cases"][case_id]
    gold = load_json(gold_path)
    spec = next((row for row in gold["cases"] if row["id"] == case_id), None)
    if spec is None:
        raise ValueError(f"冻结标注中没有题目 {case_id}")
    if run["data"].get("dataset_sha256") != hashlib.sha256(gold_path.read_bytes()).hexdigest():
        raise ValueError("results.json 与冻结标注 SHA-256 不一致")
    answer_id = (case.get("answer") or {}).get("id") or (case.get("confidence_event") or {}).get("message_id")
    if answer_id is None:
        raise ValueError("结果缺少回答编号")
    chunks, checks = database_snapshot(database, case, answer_id)
    path = checkpoints if checkpoints is not None else database.parent / "graph_checkpoints.sqlite3"
    state, checkpoint = checkpoint_state(path, f'{case["conversation_id"]}:{answer_id}', case, answer_id)
    phrases = gold_phrases(spec)
    candidates = candidate_rows(case, state, chunks, phrases)
    segments, missing_segments = validation_segments(state, checks)
    recall_complete = "recalled" in (case.get("trace") or {}) or "candidate_pool" in state
    details = [phrase_diagnosis(phrase, candidates, state, segments, "raw" in state and missing_segments is None,
                               recall_complete)
               for phrase in phrases]
    flags = [p["physically_recalled"] for p in details]
    physically_present = False if False in flags else None if None in flags or not flags else True
    sse_path = (output if output.is_dir() else output.parent) / "sse" / f"{case_id}.sse"
    sse = sse_path.read_bytes() if sse_path.is_file() else None
    if sse is not None and case.get("sse_sha256") and hashlib.sha256(sse).hexdigest() != case["sse_sha256"]:
        raise ValueError("原始 SSE 与 results.json 的 sse_sha256 不一致")
    coverage = (confidence_event(case).get("signals") or {}).get("coverage") or {}
    warnings = []
    if missing_segments:
        warnings.append(missing_segments)
    if any(row["excerpt_source"] == "database_snapshot" for row in candidates):
        warnings.append("部分候选全文来自所给数据库快照；trace 未保存原文，无法仅凭版本号证明其历史内容未变。")
    if any(row["excerpt"] is None for row in candidates):
        warnings.append("部分候选全文不可得，相应物理存在性可能无法判断。")
    modes = sorted({mode for detail in details for mode in detail["modes"]})
    if any(p["conclusion"] == "三类之外：模型未选择期望句" for p in details):
        modes.append("三类之外：模型未选择期望句")
    if not modes:
        modes = ["请按逐句结论查看"]
    return {
        "case_id": case_id, "question": case["question"], "conversation_id": case["conversation_id"],
        "answer_id": answer_id, "phase": run["data"].get("phase"),
        "inputs": {"results": run["path"], "results_sha256": run["sha256"], "database": str(database.resolve()),
                   "gold": str(gold_path.resolve()), "checkpoint": checkpoint,
                   "sse": str(sse_path.resolve()) if sse is not None else None,
                   "sse_sha256": hashlib.sha256(sse).hexdigest() if sse is not None else None},
        "expected_doc_ids": spec["expected_doc_ids"], "expected_answer_points": spec["expected_answer_points"],
        "citation_judgement": spec.get("citation_judgement"),
        "supporting_phrases": details, "all_expected_phrases_physically_recalled": physically_present,
        "classification": modes,
        "failure_modes": {
            "A": False if physically_present is True else True if physically_present is False else None,
            "B": True if "B" in modes else None if any(
                p["physically_recalled"] is not False and p["model_visible"] is None for p in details) else False,
            "C": True if "C" in modes else None if any(p["discarded"] is None for p in details) else False,
        },
        "candidates": candidates,
        "model_evidence_numbers": sorted(number_lookup(state["candidates"])) if "candidates" in state else
            [row["model_evidence_number"] for row in candidates if row.get("in_model")],
        "model_raw": state.get("raw"), "validation_segments": segments, "database_citation_checks": checks,
        "coverage": coverage, "level": confidence_event(case).get("level"), "score": confidence_event(case).get("score"),
        "reason_codes": confidence_event(case).get("reason_codes"),
        "action": case.get("action"), "citation_status": case.get("answer", {}).get("citation_status"),
        "warnings": warnings,
        "notes": ["支持短语采用冻结标注的原句包含检查；检查本身不重新评分。",
                  "model_visible 按保存的可用 span 文本判断，完整 chunk 在候选中不等于该句在模型可选 span 中。",
                  "citation_checks 表没有 segment 索引，按 evidence number/chunk_id 展示关联记录；逐段 valid 来自保存的 reports。",
                  "SSE 保存最终发布结果；raw 模型选句与逐段 reports 取自本轮检查点。",
                  "covered/scope_match/match_basis 原样展示，不重跑覆盖规则。"]}


def yes_no(item):
    return "是" if item is True else "否" if item is False else "无法确定"


def markdown(report):
    lines = [f"# {report['case_id']} 单题深度归因", "", report["question"], "",
             f"**期望支持短语是否全部物理存在于召回候选　{yes_no(report['all_expected_phrases_physically_recalled'])}。**",
             f"分类　{value(report['classification'])}。action={report['action']}，level={report['level']}，score={report['score']}。",
             f"reason_codes={value(report['reason_codes'])}", "",
             f"- A 漏召回　{yes_no(report['failure_modes']['A'])}",
             f"- B 选证据后未进入模型可选 span　{yes_no(report['failure_modes']['B'])}",
             f"- C 期望句被引用校验丢弃　{yes_no(report['failure_modes']['C'])}", "",
             "## 期望答案与逐句去向", "",
             f"- expected_doc_ids={value(report['expected_doc_ids'])}",
             f"- answer_points={value(report['expected_answer_points'])}"]
    for phrase in report["supporting_phrases"]:
        spans = [f"{option['evidence_number']}/{option['span']}" for option in phrase["model_visible_options"]]
        lines += [f"- **{phrase['phrase']}**",
                  f"  - doc_id={phrase['document_id']}；召回={yes_no(phrase['physically_recalled'])}；"
                  f"进入模型可选 span={yes_no(phrase['model_visible'])}；evidence/span={value(spans)}",
                  f"  - 模型选出={yes_no(phrase['generated'])}；校验通过={yes_no(phrase['valid'])}；"
                  f"校验丢弃={yes_no(phrase['discarded'])}；结论={phrase['conclusion']}"]
    lines += ["", "## 全部召回候选", "",
              f"进入模型的 evidence 编号　{value(report['model_evidence_numbers'])}。编号取保存的模型候选，缺少该快照时取 trace 的 rerank_rank。", ""]
    for row in report["candidates"]:
        lines += [f"- recall#{row.get('recall_rank')} → rerank/evidence#{row.get('rerank_rank')}，"
                  f"distance={row.get('distance')}，rerank={row.get('rerank_score', row.get('rerank'))}，"
                  f"in_model={value(row.get('in_model'))}，expected_doc={value(row['expected_document'])}",
                  f"  - doc_id={row['document_id']}；chunk_id={row['chunk_id']}；excerpt 来源={row['excerpt_source']}",
                  f"  - 命中支持短语={value(row['supporting_phrases'])}；excerpt前200字　{value(row['excerpt_preview'])}"]
    lines += ["", "## 模型选句与逐段校验", "", f"保存的原始生成内容　{value(report['model_raw'])}", ""]
    for segment in report["validation_segments"]:
        lines += [f"- segment {segment['segment']}，evidence={value(segment['evidence_numbers'])}，span={segment['span']}，"
                  f"结果={segment['status']}，reason={value(segment['reasons'])}",
                  f"  - 选句　{value(segment['submitted_quote'])}"]
    lines += ["", f"数据库校验记录共 {len(report['database_citation_checks'])} 条。"]
    lines += [f"- check#{row['id']}，evidence={row['number']}，chunk_id={row['chunk_id']}，"
              f"{row['result']}，reason={value(row['reason']) if row['reason'] is not None else '无（NULL）'}" for row in report["database_citation_checks"]]
    lines += ["", "## 覆盖槽原始判断", "",
              f"覆盖 {value(report['coverage'].get('valid'))}/{value(report['coverage'].get('expected'))}，"
              f"subquestions={value(report['coverage'].get('subquestions'))}"]
    lines += [f"- {check.get('question')}；covered={value(check.get('covered'))}；"
              f"scope_match={value(check.get('scope_match'))}；match_basis={value(check.get('match_basis'))}"
              for check in report["coverage"].get("subquestion_checks", [])]
    lines += ["", "## 数据来源", "", f"- results={report['inputs']['results']}",
              f"- DB={report['inputs']['database']}；answer_id={report['answer_id']}；conversation_id={report['conversation_id']}",
              f"- checkpoint={value(report['inputs']['checkpoint'])}", f"- SSE={value(report['inputs']['sse'])}", ""]
    lines += [f"- {note}" for note in [*report["warnings"], *report["notes"]]]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True)
    parser.add_argument("--output", type=Path, required=True, help="existing evaluation output directory or results.json")
    parser.add_argument("--db", type=Path, required=True, help="matching SQLite snapshot, opened mode=ro")
    parser.add_argument("--gold", type=Path, default=Path(__file__).with_name("eval_cases.json"))
    parser.add_argument("--checkpoints", type=Path, help="matching graph checkpoint SQLite; defaults to DB sibling")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown")
    args = parser.parse_args(argv)
    try:
        report = inspect_case(args.case, args.output, args.db, args.gold, args.checkpoints)
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.format == "json" else markdown(report))
    except (OSError, ValueError, TypeError, KeyError, ImportError, sqlite3.Error) as error:
        parser.exit(2, f"case_dive: {error}\n")


if __name__ == "__main__":
    main()
