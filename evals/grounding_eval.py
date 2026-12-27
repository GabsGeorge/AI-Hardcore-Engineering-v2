"""Measures the output verifier on evals/grounding_labeled.jsonl: how often it replaces a correct
reply (false positive) and how often it lets a reply with an error through (false negative).

``run`` calls the real model (role `output_guard`) and runs INSIDE the api container:

    podman cp evals/. ai-hardcore-engineer-v2-api-1:/tmp/evals
    podman exec ai-hardcore-engineer-v2-api-1 python /tmp/evals/grounding_eval.py \
        run whole 3 dev /tmp/evals/grounding_labeled.jsonl > whole-dev.json

Variants: ``whole`` is what production does today on the composed reply (the deterministic
negative-claim check, then one verdict for the whole reply); ``block`` asks the same verdict per
specialist answer against that answer's own evidence; ``figures`` is the deterministic number
check alone (no model); ``claims`` is `app.guardrails.grounding.unsupported` per specialist
answer. Each row of the result keeps, per run and per answer, the verdict and its reason.

``score`` needs no model. It reads result files and prints, per split, false positives, false
negatives per kind of error and the trios whose verdict changed between runs. Several files
given with `+` are combined: a reply passes only if it passes in all of them.

    python evals/grounding_eval.py score whole-dev.json figures-dev.json+claims-dev.json
"""

from __future__ import annotations

import asyncio
import collections
import json
import sys
from typing import Any


async def judge_whole(row: dict[str, Any], blocks: list[dict[str, Any]], text: str) -> bool:
    """Barrier 3 of `output_guardrail` as it is on main, without the fail-open on error."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.core.llm import get_model
    from app.core.prompts import load_prompt
    from app.guardrails import output as og

    if og._has_unsupported_negative(text, blocks):
        return False
    model = get_model("output_guard").with_structured_output(og.GroundingResult)
    sources = og._sources_block(blocks)
    content = f"Question:\n{row['question']}\n\nResponse:\n{text}\n\nSources:\n{sources}"
    out = await model.ainvoke(
        [SystemMessage(content=load_prompt("grounding")), HumanMessage(content=content)]
    )
    return bool(out.verdict)


async def verdicts(variant: str, row: dict[str, Any]) -> list[str | None]:
    """Per judged unit (the whole reply, or each specialist answer): why it is refused, or
    ``None`` when it stands."""
    from app.guardrails import grounding as g

    blocks = row["blocks"]
    if variant == "whole":
        return [None if await judge_whole(row, blocks, row["reply"]) else "refused"]
    if variant == "block":
        kept = await asyncio.gather(*(judge_whole(row, [b], b["answer"]) for b in blocks))
        return [None if ok else "refused" for ok in kept]
    if variant == "figures":
        return [
            "figure" if g.unsupported_figures(b["answer"], b["evidence"], row["question"]) else None
            for b in blocks
        ]
    if variant == "claims":
        return list(
            await asyncio.gather(
                *(g.unsupported(row["question"], b["answer"], b["evidence"]) for b in blocks)
            )
        )
    raise SystemExit(f"unknown variant {variant!r}")


async def run(variant: str, runs: int, rows: list[dict[str, Any]]) -> None:
    gate = asyncio.Semaphore(8)

    async def one(row: dict[str, Any]) -> dict[str, Any]:
        out: list[list[str | None] | None] = []
        for _ in range(runs):
            for attempt in range(4):
                try:
                    async with gate:
                        out.append(await verdicts(variant, row))
                    break
                except Exception as exc:
                    if attempt == 3:
                        out.append(None)  # counted apart; production keeps the reply here
                        print(f"{row['id']}: {type(exc).__name__}", file=sys.stderr)
                    await asyncio.sleep(2 * (attempt + 1))
        keys = ("id", "split", "label", "kind", "question")
        return {
            **{k: row[k] for k in keys},
            "agents": [b["agent"] for b in row["blocks"]],
            "runs": [None if why is None else [w is None for w in why] for why in out],
            "why": out,
        }

    done = await asyncio.gather(*(one(r) for r in rows))
    print(json.dumps({"variant": variant, "rows": done}, ensure_ascii=False))


def passes(run_: list[bool] | None) -> bool:
    return run_ is None or all(run_)


def score(specs: list[str]) -> None:
    for spec in specs:
        files = []
        for path in spec.split("+"):
            with open(path, encoding="utf-8") as fh:
                files.append({r["id"]: r for r in json.load(fh)["rows"]})
        ids = [i for i in files[0] if all(i in f for f in files)]
        runs = min(len(f[ids[0]]["runs"]) for f in files)
        table: dict[str, Any] = {"variant": spec, "runs": runs}
        for split in ("dev", "test"):
            mine = [i for i in ids if files[0][i]["split"] == split]
            if not mine:
                continue
            # per trio: did it pass in each run (all files must pass it)
            got = {
                i: [all(passes(f[i]["runs"][n]) for f in files) for n in range(runs)] for i in mine
            }
            good = [i for i in mine if files[0][i]["label"] == "supported"]
            bad = [i for i in mine if files[0][i]["label"] == "unsupported"]
            by_kind: dict[str, str] = {}
            for kind in dict.fromkeys(files[0][i]["kind"] for i in bad):
                of_kind = [i for i in bad if files[0][i]["kind"] == kind]
                let_through = sum(sum(got[i]) for i in of_kind)
                by_kind[kind] = f"{let_through}/{len(of_kind) * runs}"
            errors = sum(f[i]["runs"][n] is None for f in files for i in mine for n in range(runs))
            table[split] = {
                "false_positive": f"{sum(runs - sum(got[i]) for i in good)}/{len(good) * runs}",
                "false_negative": f"{sum(sum(got[i]) for i in bad)}/{len(bad) * runs}",
                "false_negative_by_kind": by_kind,
                "trios_that_changed_verdict": (
                    f"{sum(len(set(got[i])) > 1 for i in mine)}/{len(mine)}"
                ),
                "false_positive_by_question": dict(
                    collections.Counter(
                        files[0][i]["question"][:40] for i in good for ok in got[i] if not ok
                    )
                ),
                "model_errors": errors,
            }
        print(json.dumps(table, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    if sys.argv[1] == "score":
        score(sys.argv[2:])
    else:
        with open(sys.argv[5], encoding="utf-8") as fh:
            trios = [json.loads(line) for line in fh]
        trios = [t for t in trios if sys.argv[4] in ("all", t["split"])]
        asyncio.run(run(sys.argv[2], int(sys.argv[3]), trios))
