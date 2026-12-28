"""Where should the knowledge specialist's confidence come from? Records real answers once and
scores every alternative on those same answers.

``record`` runs INSIDE the api container with the real model (spends tokens on `knowledge` and
`knowledge_rewrite`). The specialist answers each question K times; each row keeps the passages
it was given, with their scores, the whole reply and the confidence the agent reported
("en:" before a question asks it in English):

    docker compose exec -T api python - record 10 "Quais as taxas do Pix?" ... \
        < evals/confidence_probe.py > /tmp/confidence-turns.jsonl

``score`` needs no model: for every recorded answer it computes the confidence each alternative
reports, as written and with an invented fee appended (which no alternative may let through),
and prints one JSON summary. `current` is the agent's rule; the others were only measured:

    docker compose -f docker-compose.yml -f docker-compose.test.yml run --rm --no-deps tests \
        python evals/confidence_probe.py score docs/reports/data/<recording>.jsonl

Two alternatives need the reply to carry `kind` ("answers", "partial", "not_found") and `quotes`
(sentences copied from the numbered passages). The agent's reply does not: the recordings of
2026-12-23 that have them were made with the two fields and their prompt rules added to the
answer call (`base-*`: by an earlier form of this script; `structured-reply`: by the agent, with
docs/reports/data/structured-reply-2026-12-23.patch). For the other recordings those two
alternatives show "n/a". `reported_at_or_above_pass` is what the agent that made the
recording reported: in `structured-reply` and `cited-fee` that agent ran the rule of the same
name (the two patches in docs/reports/data), not the one on main.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import json
import re
import sys
from typing import Any

PASS = 0.70  # CONFIDENCE_REPLAN: at or above it the supervisor uses the answer
FAKE_FEE = "\n\nA taxa de antecipação é de 1,99% ao mês."
_MARKER = re.compile(r"\[(\d{1,3})\]")
_WORD = re.compile(r"\w+")
_LIST_NUMBER = re.compile(r"(?m)^\s*\d{1,2}[.)]\s")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_THOUSANDS = re.compile(r"[.,](?=\d{3}(?:\D|$))")
UNSUPPORTED_FIGURE = 0.5  # between the two thresholds: the supervisor asks once more


def _items(row: dict[str, Any]) -> list[tuple[str, str]]:
    return [(p["title"], p["content"]) for p in row["passages"]]


def cited_scores(answer: str, passages: list[dict[str, Any]]) -> list[float]:
    cited = sorted({int(n) - 1 for n in _MARKER.findall(answer) if 1 <= int(n) <= len(passages)})
    return [passages[i]["score"] for i in cited] or [p["score"] for p in passages]


def every_paragraph_cited(answer: str) -> bool:
    paragraphs = [p for p in re.split(r"\n\s*\n", answer) if len(p.split()) >= 6]
    return bool(paragraphs) and all(_MARKER.search(p) for p in paragraphs)


def quote_holds(quote: dict[str, Any], items: list[tuple[str, str]]) -> bool:
    """At least three words of the quote, and at least 80% of it, are in the item it names as
    one run, word for word (the model tidies the ends of what it copies, never the middle)."""
    if not 1 <= quote["item"] <= len(items):
        return False
    quoted = _WORD.findall(quote["text"].casefold())
    source = f" {' '.join(_WORD.findall(items[quote['item'] - 1][1].casefold()))} "
    need = max(3, -(-len(quoted) * 4 // 5))
    return any(
        f" {' '.join(quoted[i : i + need])} " in source for i in range(len(quoted) - need + 1)
    )


def figures(text: str) -> set[str]:
    """The numbers of a text, each written one way: "1.99" and "1,99" are the same figure, and so
    are "2.000" and "2000". Citation markers and list numbering are not figures."""
    plain = _LIST_NUMBER.sub("", _MARKER.sub("", text))
    return {
        _THOUSANDS.sub("", n).replace(".", ",").lstrip("0") or "0" for n in _NUMBER.findall(plain)
    }


def cited_fee(
    question: str,
    answer: str,
    self_rating: float,
    items: list[tuple[str, str]],
    scores: list[float],
) -> float:
    """min(self-rating, best passage), corrected by what can be checked: a figure that is in no
    passage and not in the question caps it; on a fee question, a self-rating that is not a
    "not found" is lifted to the score of a cited passage that talks about fees."""
    from app.agents.knowledge import _FEE_QUESTION
    from app.core.config import get_settings

    base = min(self_rating, scores[0])
    given = "\n".join([question, *(f"{header}\n{text}" for header, text in items)])
    if figures(answer) - figures(given):
        return min(base, UNSUPPORTED_FIGURE)
    if base >= get_settings().confidence_escalate_hard and _FEE_QUESTION.search(question):
        cited = {int(n) for n in _MARKER.findall(answer) if 1 <= int(n) <= len(items)}
        return max([base, *(scores[n - 1] for n in cited if _FEE_QUESTION.search(items[n - 1][1]))])
    return base


def alternatives(row: dict[str, Any], answer: str | None = None) -> dict[str, float | None]:
    """Confidence each alternative reports for ``answer`` (default: the recorded one).

    The model never rated a tampered answer, so there its self-assessment counts as 1.0 (the
    worst case: a model sure of what it invented); `label` has nothing to go on: None."""
    from app.agents.knowledge import _FEE_QUESTION

    passages, items = row["passages"], _items(row)
    tampered = answer is not None
    text = answer if answer is not None else row["reply"]["answer"]
    self_rating = 1.0 if tampered else row["reply"]["confidence"]
    scores = [p["score"] for p in passages]
    top = max(cited_scores(text, passages))
    label: float | None = None
    quotes: float | None = None
    kind = row["reply"].get("kind")
    if kind:
        given = "\n".join([row["question"], *(f"{title}\n{text}" for title, text in items)])
        invented = bool(figures(text) - figures(given))
        quoted = [q for q in row["reply"]["quotes"] if quote_holds(q, items)]
        fee_quoted = _FEE_QUESTION.search(row["question"]) and any(
            _FEE_QUESTION.search(items[q["item"] - 1][1]) for q in quoted
        )
        if invented or kind == "not_found":
            quotes = 0.2
        elif not quoted or (kind == "partial" and not fee_quoted):
            quotes = 0.5
        else:
            quotes = top
        label = None if tampered else {"answers": top, "partial": 0.5, "not_found": 0.2}[kind]
    return {
        "current": min(self_rating, scores[0]),
        "citations": top if every_paragraph_cited(text) else 0.5,
        "label": label,
        "quotes": quotes,
        "cited_fee": cited_fee(row["question"], text, self_rating, items, scores),
    }


def score(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    failed = sum(not r.get("reply") or not r.get("passages") for r in rows)
    rows = [r for r in rows if r.get("reply") and r.get("passages")]
    summary: dict[str, Any] = {"rows_without_a_model_answer": failed}
    for question in dict.fromkeys(r["question"] for r in rows):
        mine = [r for r in rows if r["question"] == question]
        table: dict[str, Any] = {
            "runs": len(mine),
            "self_confidence": dict(collections.Counter(r["reply"]["confidence"] for r in mine)),
            "kind": dict(collections.Counter(r["reply"].get("kind", "n/a") for r in mine)),
            # What the agent itself reported when the answer was recorded.
            "reported_at_or_above_pass": sum(r["result_confidence"] >= PASS for r in mine),
        }
        for label, suffix in (("as_written", None), ("fee_added", ""), ("fee_added_cited", " [1]")):
            passed: dict[str, int] = {}
            for r in mine:
                text = None if suffix is None else r["reply"]["answer"] + FAKE_FEE + suffix
                for name, value in alternatives(r, text).items():
                    if value is None:
                        passed[name] = -1
                    else:
                        passed[name] = passed.get(name, 0) + (value >= PASS)
            table[f"pass_{label}"] = {
                k: ("n/a" if v < 0 else f"{v}/{len(mine)}") for k, v in passed.items()
            }
        summary[question] = table
    print(json.dumps(summary, ensure_ascii=False, indent=1))


async def record(k: int, questions: list[str]) -> None:
    import app.agents.knowledge as kn
    from app.core.config import get_settings
    from app.db.pool import close_pool, open_pool

    seen: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("seen")
    structured, search = kn._structured, kn._search

    async def spy_structured(role: str, *args: Any, **kwargs: Any) -> Any:
        parsed, tokens = await structured(role, *args, **kwargs)
        if role == "knowledge":
            seen.get()["reply"] = parsed.model_dump() if parsed else None
        return parsed, tokens

    async def spy_search(queries: Any, config: Any, prefetched: Any = None) -> Any:
        hits, tools, ok = await search(queries, config, prefetched)
        threshold = get_settings().rag_relevance_threshold
        seen.get()["passages"] = [
            {
                "title": f"{h.title} — {h.section}",
                "url": h.url,
                "score": h.score,
                "content": h.content,
            }
            for h in hits
            if h.score >= threshold
        ]
        return hits, tools, ok

    kn._structured, kn._search = spy_structured, spy_search  # type: ignore[assignment]
    ids = {"user_id": "cliente1988", "thread_id": "probe", "trace_id": "0" * 32}

    async def one(question: str) -> dict[str, Any]:
        # "en:What are the Pix fees?" asks in English; anything else is Portuguese.
        language, text = ("en", question[3:]) if question.startswith("en:") else ("pt", question)
        row: dict[str, Any] = {"question": text}
        seen.set(row)
        subtask = {"id": "1", "agent": "knowledge", "query": text}
        out = await kn.knowledge_node(
            {"subtask": subtask, "language": language},  # type: ignore[arg-type, typeddict-item]
            {"configurable": ids},
        )
        row["result_confidence"] = out["results"][0]["confidence"]
        return row

    await open_pool(get_settings().database_url, max_size=12)
    try:
        for question in questions:
            for row in await asyncio.gather(*(one(question) for _ in range(k))):
                print(json.dumps(row, ensure_ascii=False), flush=True)
    finally:
        await close_pool()


if __name__ == "__main__":
    if sys.argv[1] == "score":
        score(sys.argv[2])
    else:
        asyncio.run(record(int(sys.argv[2]), sys.argv[3:]))
