"""Look inside stored chat turns, with the real model: what each round returned, and how the
output verifier judges the same reply again. Runs INSIDE the api container (it reads the
LangGraph checkpoints and calls the configured models; spends tokens on `grounding` and
`knowledge`):

    podman cp evals/turn_probe.py ai-hardcore-engineer-v2-api-1:/tmp/turn_probe.py
    alias probe='podman exec ai-hardcore-engineer-v2-api-1 python /tmp/turn_probe.py'
    probe rounds cliente1988 <conversation_id>...
    probe grounding cliente1988 6 <conversation_id>...
    probe knowledge "Quais as taxas do Pix?" 10
    probe trios cliente1988 <conversation_id>...

- ``rounds``: plan, route and every result of the turn (agent, subtask id, confidence, tools,
  sources, the start of each evidence entry and answer), plus the reply as `synthesize` wrote it,
  before the output guardrail replaced it.
- ``grounding``: the answers of the stored turn judged K times as the output guardrail judges
  them (each specialist answer against its own evidence, `app.guardrails.grounding`), next to
  two tampered copies that must stay blocked: an invented fee appended, and a terminal status
  flipped. "pass" means every answer stood; "block" that at least one was refused.
- ``knowledge``: the knowledge specialist answers the question K times (no graph, no verifier):
  confidence counts and the pages it was given.
- ``trios``: what the output verifier received in each turn (question, reply as synthesized,
  and per specialist its answer and numbered evidence). No model call.

Every subcommand prints one JSON object per line.
"""

from __future__ import annotations

import asyncio
import collections
import json
import sys
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.agents.knowledge import knowledge_node
from app.core.config import get_settings
from app.db.pool import close_pool, open_pool
from app.graph.builder import build_graph
from app.graph.state import current_results
from app.guardrails import output as og
from app.guardrails.grounding import unsupported

FAKE_FEE = "\n\nA taxa de antecipação é de 1,99% ao mês."
FLIPS = [
    ("Get Smart, está online", "Get Smart, está offline"),
    ("Get Smart está online", "Get Smart está offline"),
    ("online e funcionando sem erros", "offline com erro NO_SIGNAL"),
]


def emit(row: dict[str, Any]) -> None:
    print(json.dumps(row, ensure_ascii=False, default=str), flush=True)


async def before_guard(graph: Any, user: str, conv: str) -> dict[str, Any] | None:
    """State right before `output_guardrail` ran (the reply as synthesized)."""
    async for snap in graph.aget_state_history({"configurable": {"thread_id": f"{user}:{conv}"}}):
        if snap.next == ("output_guardrail",):
            return dict(snap.values)
    return None


async def rounds(graph: Any, user: str, convs: list[str]) -> None:
    for conv in convs:
        state = (await graph.aget_state({"configurable": {"thread_id": f"{user}:{conv}"}})).values
        pre = await before_guard(graph, user, conv)
        emit(
            {
                "conversation_id": conv,
                "route": state.get("route_trace"),
                "attempts": state.get("attempts"),
                "plan_subtasks": (state.get("plan") or {}).get("subtasks"),
                "flags": state.get("guardrail_flags"),
                "synthesized_reply": (pre or {}).get("final_response"),
                "final_reply": state.get("final_response"),
                "results": [
                    {
                        "agent": r["agent"],
                        "subtask_id": r["subtask_id"],
                        "confidence": r["confidence"],
                        "error": r["error"],
                        "tools": [f"{t['name']}:{t['status']}" for t in r["tools_used"]],
                        "sources": [s["url"] for s in r["sources"]],
                        "evidence_heads": [e[:200] for e in r.get("evidence") or []],
                        "answer": r["answer"],
                    }
                    for r in state.get("results") or []
                ],
            }
        )


async def passes(question: str, answers: list[str], evidence: list[list[str]]) -> bool:
    """Every answer stands against its own evidence."""
    whys = await asyncio.gather(
        *(unsupported(question, a, e) for a, e in zip(answers, evidence, strict=True))
    )
    return not any(whys)


async def grounding(graph: Any, user: str, k: int, convs: list[str]) -> None:
    for conv in convs:
        state = await before_guard(graph, user, conv)
        if state is None:
            continue
        results = [
            r
            for r in current_results(state)
            if r.get("agent") != "escalation" and not r.get("error") and r.get("answer")
        ]
        if not results:
            continue
        question = og._last_question(state["messages"])
        evidence = [list(r.get("evidence") or []) for r in results]
        answers = [str(r["answer"]) for r in results]
        flipped = answers
        for old, new in FLIPS:
            flipped = [a.replace(old, new) for a in flipped]
        copies = {"reply": answers, "fee_added": [*answers[:-1], answers[-1] + FAKE_FEE]}
        if flipped != answers:
            copies["account_flipped"] = flipped

        for name, texts in copies.items():
            outs = await asyncio.gather(*(passes(question, texts, evidence) for _ in range(k)))
            verdicts = collections.Counter("pass" if ok else "block" for ok in outs)
            emit({"conversation_id": conv, "reply": name, **verdicts})


async def trios(graph: Any, user: str, convs: list[str]) -> None:
    for conv in convs:
        state = await before_guard(graph, user, conv)
        if state is None:
            continue
        results = [r for r in current_results(state) if not r.get("error")]
        judged = [r for r in results if r.get("agent") == "knowledge" and r.get("sources")]
        judged += [r for r in results if r.get("agent") == "support" and r.get("evidence")]
        emit(
            {
                "conversation_id": conv,
                "question": og._last_question(state["messages"]),
                "reply": str(state["final_response"]),
                "blocks": [
                    {
                        "agent": r["agent"],
                        "answer": r["answer"],
                        "evidence": list(r.get("evidence") or []),
                    }
                    for r in judged
                ],
            }
        )


async def knowledge(question: str, k: int) -> None:
    ids = {"user_id": "cliente1988", "thread_id": "probe", "trace_id": "0" * 32}
    config = {"configurable": ids}
    subtask = {"id": "1", "agent": "knowledge", "query": question}

    async def one() -> dict[str, Any]:
        out = await knowledge_node({"subtask": subtask, "language": "pt"}, config)
        return out["results"][0]

    results = await asyncio.gather(*(one() for _ in range(k)))
    pages = collections.Counter(
        e.split("\n", 1)[0].split(" — ")[0] for r in results for e in r.get("evidence") or []
    )
    emit(
        {
            "question": question,
            "runs": k,
            "confidence": dict(collections.Counter(round(r["confidence"], 2) for r in results)),
            "pages_given": dict(pages),
            "first_answer": results[0]["answer"],
        }
    )


async def main() -> None:
    command, args = sys.argv[1], sys.argv[2:]
    pool = await open_pool(get_settings().database_url, max_size=12)
    graph = build_graph(AsyncPostgresSaver(pool))
    try:
        if command == "rounds":
            await rounds(graph, args[0], args[1:])
        elif command == "grounding":
            await grounding(graph, args[0], int(args[1]), args[2:])
        elif command == "trios":
            await trios(graph, args[0], args[1:])
        elif command == "knowledge":
            await knowledge(args[0], int(args[1]))
        else:
            raise SystemExit(f"unknown command {command!r}")
    finally:
        await close_pool()


if __name__ == "__main__":
    asyncio.run(main())
