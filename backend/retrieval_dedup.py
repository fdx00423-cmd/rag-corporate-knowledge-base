"""Optional, read-only folding of already authorized retrieval candidates.

Never combine documents, versions or visible index cohorts. SQL remains the
only authorization authority; callers supply cohorts from their checked rows.
"""
import os

import confidence
import sources

VERSION = "same-document-exact-v1"


def enabled():
    value = os.getenv("KB_DEDUP_ENABLED", "false").strip().lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError("KB_DEDUP_ENABLED 须为 true 或 false")
    return value in {"true", "1"}


def fold(candidates, cohorts, trace=None):
    """Keep the best rerank retrieval component for identical text in one cohort.

    Identical text in the same document has the same lexical/title component.
    The retrieval component includes the existing exact-identifier override.
    Stable ties keep the earlier recall position and its original locator.
    Missing SQL cohort context is never eligible for folding.
    """
    cutoff = float(os.getenv("RAG_MAX_DISTANCE", "0.75"))
    winners, groups, scores = {}, {}, {}
    for number, item in candidates.items():
        doc = item["document_id"]
        cohort = cohorts.get(doc)
        key = ((doc, item["version"], cohort, sources.digest(item["excerpt"]))
               if cohort is not None else ("unscoped", number))
        score = confidence.retrieval_component(item, cutoff)
        groups.setdefault(key, []).append(number)
        if key not in winners or score > scores[key]:
            winners[key], scores[key] = number, score
    keep = set(winners.values())
    result = {number: item for number, item in candidates.items() if number in keep}
    if trace is not None:
        aliases = {candidates[number]["chunk_id"]: candidates[winners[key]]["chunk_id"]
                   for key, members in groups.items() for number in members if number != winners[key]}
        trace["dedup"] = {"enabled": True, "version": VERSION,
                          "before": len(candidates), "after": len(result), "folded": len(candidates)-len(result)}
        for entry in trace.get("recalled", []):
            if entry["chunk_id"] in aliases:
                entry["folded_into"] = aliases[entry["chunk_id"]]
    return result
