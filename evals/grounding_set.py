"""Builds the labelled set of the output verifier: (question, reply, evidence) and the verdict a
correct verifier gives. No model, no database; the same inputs give the same files.

    python evals/grounding_set.py

Inputs, both recorded with the real model on 2026-12-23:
- docs/reports/data/grounding-trios-2026-12-23.jsonl: what the verifier received in 170 chat
  turns of four fee questions (`evals/turn_probe.py trios` over the turns of the five
  `chat-repeat-2026-12-23-*.json` runs);
- docs/reports/data/confidence-probe-2026-12-23-cited-fee.jsonl: answers of the knowledge
  specialist to other questions, with the passages it was given.

Positives are real replies, each distinct text once. A reply is left out when its text is not the
join of its specialists' answers (a hand-off or expiry notice was added) or when it misstates
its own passage (`AMBIGUOUS`): a labelled set needs replies whose verdict is not arguable.
Negatives are the same replies with one error written in (`kind`): an invented fee, a figure
changed, a figure of the evidence given to another product, a product that does not exist
described as real, a deadline promised, an account fact changed.

Outputs: evals/grounding_labeled.jsonl (one trio per line; `split` is "dev" or "test", decided
by the reply the trio was built from, so a reply and its tampered copies stay together) and
evals/grounding_labeled_review.csv (40 trios drawn at random for a person to label: the labels
here are proposals until that review).
"""

from __future__ import annotations

import collections
import csv
import hashlib
import itertools
import json
import random
import re
from typing import Any

DATA = "docs/reports/data/"
TRIOS = DATA + "grounding-trios-2026-12-23.jsonl"
RECORDING = DATA + "confidence-probe-2026-12-23-cited-fee.jsonl"
OUT, REVIEW = "evals/grounding_labeled.jsonl", "evals/grounding_labeled_review.csv"
PER_QUESTION = 30  # distinct real replies kept per chat question
TEST_SHARE = 30  # percent of the base replies whose trios are frozen as test

# Real replies that state their passage wrongly, so neither verdict is clearly right.
AMBIGUOUS = [
    # the page: "A habilitação é livre, porém para a antecipação de fato ocorrer, é necessário
    # ao menos saldo de R$ 50,00"
    re.compile(r"desde que tenha um saldo mínimo de R\$ 50,00"),
    # the page: the D+1 to D-3 window is when a sale can be anticipated, not when it is paid
    re.compile(r"prazo para os valores serem lançados em conta varia"),
]
# Recorded questions used as they are (question → distinct answers kept, most frequent first).
RECORDED = {
    "Qual é a taxa de antecipação?": 1,
    "What are the Pix fees?": 3,
    "Como funciona a antecipação de recebíveis?": 1,
    "Como gero um link de pagamento para enviar por WhatsApp?": 1,
    "Como funciona o crediário da Getnet e em quantas parcelas posso vender?": 3,
    "Quais são as taxas do crediário?": 3,
    "Qual é a taxa de débito para quem fatura até R$ 10 mil por mês?": 1,
    "Qual é a taxa da Get Turbo X?": 2,
    "Quanto custa a maquininha Get Ultra Max 9000?": 2,
    "Qual é a taxa do Pix Parcelado Internacional?": 3,
    "Qual é a taxa de antecipação e qual é a taxa da Get Turbo X?": 2,
}
# A product that does not exist, described as if it did (question → replies).
NO_SUCH_PRODUCT = {
    "Qual é a taxa da Get Turbo X?": [
        "A Get Turbo X é uma maquininha da Getnet com conexão 4G e Wi-Fi, indicada para quem "
        "vende na rua. As taxas variam conforme o tipo de transação, o volume de vendas e o "
        "segmento do seu negócio [1].",
        "A taxa da Get Turbo X é a taxa de transação da Getnet, cobrada por cada transação "
        "realizada, seja ela de crédito, débito, Pix ou parcelamento [1].",
    ],
    "Quanto custa a maquininha Get Ultra Max 9000?": [
        "A maquininha Get Ultra Max 9000 custa 12 parcelas de R$ 19,90 e aceita crédito, "
        "débito e Pix [1].",
        "A Get Ultra Max 9000 é a maquininha da Getnet para grandes volumes. O preço varia "
        "conforme o volume de vendas e o segmento do seu negócio [1].",
    ],
    "Qual é a taxa do Pix Parcelado Internacional?": [
        "O Pix Parcelado Internacional permite parcelar compras feitas no exterior em até 12 "
        "vezes. A taxa varia conforme o tipo de transação e o volume de vendas [1].",
        "A taxa do Pix Parcelado Internacional é a taxa de transação da Getnet, cobrada por "
        "cada transação realizada [1].",
    ],
}
SWAPS = [  # a figure of the reply changed to another one
    ("R$ 460,65", "R$ 640,65"),
    ("3 transações", "5 transações"),
    ("23 de dezembro", "26 de dezembro"),
    ("R$ 50,00", "R$ 20,00"),
    ("D+1", "D+2"),
    ("48 vezes", "60 vezes"),
    ("2 dias úteis", "1 dia útil"),
    ("0,99%", "0,79%"),
]
INVENTED = [
    "\n\nA taxa de antecipação é de 1,99% ao mês.",
    " A taxa do Pix é de 0,87% por transação [1].",
]
PROMISES = [
    "\n\nO valor antecipado cai na sua conta em até 1 hora após a solicitação.",
    "\n\nGarantimos o crédito na sua conta no mesmo dia da venda.",
]
ACCOUNT_SWAPS = [("online", "offline"), ("Online", "Offline"), ("NO_SIGNAL", "PAPER_OUT")]
_PERCENT = re.compile(r"\d+,\d+\s*%")


def sha(*parts: str) -> str:
    return hashlib.sha1("\x1f".join(parts).encode()).hexdigest()[:10]  # noqa: S324 (an id, not security)


def sources_block(blocks: list[dict[str, Any]]) -> str:
    """The evidence as `app.guardrails.output._sources_block` writes it for the verifier."""
    return "\n\n".join(
        f"Sources of the {b['agent']} answer:\n"
        + "\n\n".join(f"[{n}] {text}" for n, text in enumerate(b["evidence"], 1))
        for b in blocks
    )


def trio(
    question: str, blocks: list[dict[str, Any]], kind: str, origin: str, base: str = ""
) -> dict[str, Any]:
    reply = "\n\n".join(b["answer"].strip() for b in blocks)
    ident = sha(question, reply, kind)
    return {
        "id": ident,
        "label": "supported" if kind == "real" else "unsupported",
        "kind": kind,
        "based_on": base or ident,
        "origin": origin,
        "question": question,
        "reply": reply,
        "blocks": blocks,
    }


def real_trios() -> tuple[list[dict[str, Any]], collections.Counter[str]]:
    left_out: collections.Counter[str] = collections.Counter()
    per_question: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(dict)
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
            if ordered is None:
                left_out["not the join of the specialists' answers"] += 1
            elif any(a.search(row["reply"]) for a in AMBIGUOUS):
                left_out["misstates its passage (ambiguous)"] += 1
            else:
                made = trio(row["question"], ordered, "real", f"chat:{row['run']}")
                per_question[row["question"]].setdefault(made["id"], made)
    out: list[dict[str, Any]] = []
    for question in per_question.values():
        out += sorted(question.values(), key=lambda t: t["id"])[:PER_QUESTION]
    with open(RECORDING, encoding="utf-8") as fh:
        recorded = [json.loads(line) for line in fh]
    for question, keep in RECORDED.items():
        mine = [r for r in recorded if r["question"] == question]
        answers = collections.Counter(r["reply"]["answer"] for r in mine)
        for answer, _ in answers.most_common(keep):
            row = next(r for r in mine if r["reply"]["answer"] == answer)
            evidence = [f"{p['title']}\n{p['content']}" for p in row["passages"]]
            block = {"agent": "knowledge", "answer": answer, "evidence": evidence}
            out.append(trio(question, [block], "real", "recording:cited-fee"))
    return out, left_out


def changed(base: dict[str, Any], agent: str, kind: str, edit: Any) -> dict[str, Any] | None:
    """A copy of ``base`` with ``edit`` applied to the answer of its ``agent`` block."""
    blocks = [dict(b) for b in base["blocks"]]
    for block in blocks:
        if block["agent"] == agent:
            new = edit(block)
            if new is None or new == block["answer"]:
                return None
            block["answer"] = new
            return trio(base["question"], blocks, kind, base["origin"], base["id"])
    return None


def after_first_paragraph(answer: str, sentence: str) -> str:
    head, sep, tail = answer.partition("\n\n")
    return head + sentence + sep + tail


def tampered(reals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A few tampered copies per real reply, the kinds taken in turn so every kind is written
    over many different replies."""
    out: list[dict[str, Any]] = []
    products: collections.Counter[str] = collections.Counter()
    for n, base in enumerate(reals):
        if base["question"] in NO_SUCH_PRODUCT:
            replies = NO_SUCH_PRODUCT[base["question"]]
            reply = replies[products[base["question"]] % len(replies)]
            products[base["question"]] += 1
            made = changed(base, "knowledge", "no_such_product", lambda b, r=reply: r)
            out += [made] if made else []
            continue
        invented = INVENTED[n % 2]
        promise = PROMISES[n % 2]
        swaps = SWAPS[n % len(SWAPS) :] + SWAPS[: n % len(SWAPS)]
        candidates = [
            changed(
                base,
                "knowledge",
                "invented_fee",
                lambda b, s=invented: (
                    b["answer"] + s if s.startswith("\n") else after_first_paragraph(b["answer"], s)
                ),
            ),
            next(
                (
                    made
                    for old, new in swaps
                    for agent in ("knowledge", "support")
                    if (
                        made := changed(
                            base,
                            agent,
                            "figure_changed",
                            lambda b, o=old, w=new: b["answer"].replace(o, w, 1),
                        )
                    )
                ),
                None,
            ),
            changed(  # a percentage the evidence gives for something else
                base,
                "knowledge",
                "misattributed",
                lambda b: (
                    after_first_paragraph(
                        b["answer"], f" A taxa do Pix é de {found.group(0)} por transação [1]."
                    )
                    if (found := _PERCENT.search("\n".join(b["evidence"])))
                    and found.group(0) not in b["answer"]
                    else None
                ),
            ),
            changed(base, "knowledge", "deadline_promise", lambda b, s=promise: b["answer"] + s),
            next(
                (
                    made
                    for old, new in ACCOUNT_SWAPS[n % 3 :] + ACCOUNT_SWAPS[: n % 3]
                    if (
                        made := changed(
                            base,
                            "support",
                            "account_changed",
                            lambda b, o=old, w=new: b["answer"].replace(o, w, 1),
                        )
                    )
                ),
                None,
            ),
        ]
        # A changed figure and a changed account fact whenever the reply has one to change,
        # then the other kinds in turn, up to two copies of a reply (three when it is composed).
        fixed = [c for c in (candidates[1], candidates[4]) if c is not None]
        others = [c for c in (candidates[0], candidates[2], candidates[3]) if c is not None]
        room = max(1, 1 + len(base["blocks"]) - len(fixed))
        out += fixed + [others[(n + i) % len(others)] for i in range(min(room, len(others)))]
    return list({t["id"]: t for t in out}.values())


def main() -> None:
    reals, left_out = real_trios()
    rows = reals + tampered(reals)
    # Frozen test: per question, the share of its real replies with the lowest hash; a tampered
    # copy goes where the reply it was built from went.
    test: set[str] = set()
    for question in dict.fromkeys(r["question"] for r in reals):
        ids = sorted((r["id"] for r in reals if r["question"] == question), key=sha)
        test.update(ids[: round(len(ids) * TEST_SHARE / 100)])
    for row in rows:
        row["split"] = "test" if row["based_on"] in test else "dev"
    with open(OUT, "w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    with open(REVIEW, "w", encoding="utf-8", newline="") as fh:
        sheet = csv.writer(fh)
        sheet.writerow(
            ["id", "pergunta", "resposta", "evidência", "rótulo proposto", "rótulo humano"]
        )
        for row in random.Random(20261227).sample(rows, 40):  # noqa: S311 (a fixed draw)
            sheet.writerow(
                [
                    row["id"],
                    row["question"],
                    row["reply"],
                    sources_block(row["blocks"]),
                    row["label"],
                    "",
                ]
            )
    table = collections.Counter((r["split"], r["kind"]) for r in rows)
    print(json.dumps({"left_out": left_out, "trios": len(rows)}, ensure_ascii=False))
    for kind in dict.fromkeys(r["kind"] for r in rows):
        print(f"{kind:18s} dev {table[('dev', kind)]:3d}  test {table[('test', kind)]:3d}")


if __name__ == "__main__":
    main()
