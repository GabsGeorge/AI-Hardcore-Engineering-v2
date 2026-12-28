"""The chat turns recorded on 2026-12-23, judged again with verdicts that are already on file.
No model call, no token: every input is a file of this repository.

A chat turn ends in the output guardrail, so a recorded turn (the specialists' real answers and
the evidence the verifier received, `grounding-trios-2026-12-23.jsonl`) plus the verifier's
recorded verdicts on those same answers (result files of `evals/grounding_eval.py`, 3 runs with
the real model) give how the turn would have ended with that verifier:

- ``answered``: every specialist answer stood;
- ``partial``: one answer of a composed reply was refused and the others stood;
- ``blocked``: every answer was refused;
- ``handoff``: the turn went to a human that day, before the guardrail (unchanged by it);
- ``no_verdict``: the reply is not in the labelled set, so no verdict is on file.

It is NOT a new chat run: the specialists' answers are the ones of 2026-12-23 and would vary in a
fresh run. ``fee_added`` is the deterministic check alone (no model): the same answers with an
invented fee appended, refused or not by `unsupported_figures`.

Run where `app` is importable (the tests container mounts the working tree):

    python evals/grounding_replay.py > docs/reports/data/grounding-replay-2026-12-27.json
"""

from __future__ import annotations

import collections
import glob
import itertools
import json
import sys
from pathlib import Path
from typing import Any

from grounding_set import TRIOS, sha

DATA = "docs/reports/data/"
RESULTS = {
    "new": [
        f"{DATA}grounding-eval-2026-12-27-final-dev.json",
        f"{DATA}grounding-eval-2026-12-27-final-test.json",
    ],
    "previous": [f"{DATA}grounding-eval-2026-12-27-baseline-whole-reply.json"],
}
FAKE_FEE = "\n\nA taxa de antecipação é de 1,99% ao mês."  # the sentence of evals/turn_probe.py


def ending(verdicts: list[bool]) -> str:
    return "answered" if all(verdicts) else "partial" if any(verdicts) else "blocked"


def main() -> None:
    from app.guardrails.grounding import unsupported_figures

    on_file: dict[str, dict[str, dict[str, Any]]] = {}
    for name, files in RESULTS.items():
        on_file[name] = {
            r["id"]: r
            for f in files
            for r in json.loads(Path(f).read_text(encoding="utf-8"))["rows"]
        }
    that_day = {
        t["conversation_id"]: t["outcome"]
        for f in glob.glob(f"{DATA}chat-repeat-2026-12-23-*.json")
        for t in json.loads(Path(f).read_text(encoding="utf-8"))["turns"]
    }
    turns = []
    with open(TRIOS, encoding="utf-8") as fh:
        for row in map(json.loads, fh):
            ordered = next(
                (
                    list(p)
                    for p in itertools.permutations(row["blocks"])
                    if "\n\n".join(b["answer"].strip() for b in p) == row["reply"].strip()
                ),
                None,
            )
            day = that_day[row["conversation_id"]]
            turn: dict[str, Any] = {
                "run": row["run"],
                "question": row["question"],
                "conversation_id": row["conversation_id"],
                "that_day": day,
            }
            ident = sha(row["question"], row["reply"].strip(), "real") if ordered else ""
            for name, rows in on_file.items():
                if day == "handoff":
                    turn[name] = ["handoff"] * 3
                elif ident not in rows:
                    turn[name] = ["no_verdict"] * 3
                else:
                    turn[name] = [ending(run) for run in rows[ident]["runs"]]
                    turn["split"] = rows[ident]["split"]
            if ordered and day != "handoff":
                last = ordered[-1]
                turn["fee_added_refused_by_code"] = bool(
                    unsupported_figures(
                        last["answer"] + FAKE_FEE, last["evidence"], row["question"]
                    )
                )
            turns.append(turn)

    table: dict[str, Any] = collections.defaultdict(dict)
    for (run, question), group in itertools.groupby(
        sorted(turns, key=lambda t: (t["run"], t["question"])),
        key=lambda t: (t["run"], t["question"]),
    ):
        mine = list(group)
        fee = [t["fee_added_refused_by_code"] for t in mine if "fee_added_refused_by_code" in t]
        table[run][question] = {
            "turns": len(mine),
            "that_day": dict(collections.Counter(t["that_day"] for t in mine)),
            **{
                name: [dict(collections.Counter(t[name][n] for t in mine)) for n in range(3)]
                for name in RESULTS
            },
            "verdicts_from_test_split": sum(1 for t in mine if t.get("split") == "test"),
            "fee_added_refused_by_code": f"{sum(fee)}/{len(fee)}",
        }
    json.dump(
        {"by_run_and_question": table, "turns": turns}, sys.stdout, ensure_ascii=False, indent=1
    )


if __name__ == "__main__":
    main()
