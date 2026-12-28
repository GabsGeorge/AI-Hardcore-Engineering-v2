"""Check of one specialist answer against the evidence that answer was written from (REQ-GR-04).

`unsupported` is what the output guardrail calls, once per answer of the reply. Code decides
wherever code can:

- every percentage, amount in R$, deadline and other number of the answer has to be in its
  evidence or in the merchant's question (`unsupported_figures`), and in the place of the
  evidence the sentence was matched to;
- a code, an id or a name of two or more capitalised words that the evidence never writes fails
  the sentence that states it (`unknown_names`);
- the words the model says it copied from the sources have to be in the sources.

The `output_guard` model answers two narrow questions, in parallel: sentence by sentence,
whether the sentence states a fact and which words of the sources state it
(`prompts/grounding_claims.md`); and, for a sentence with a fee, amount or deadline, what that
figure measures in the source and in the sentence (`prompts/grounding_figures.md`). It never
sees the merchant's question: one verdict for the whole reply, question in hand, replaced
correct replies for not giving the number the question asked for (docs/reports/eval.md,
2026-12-27).
"""

import asyncio
import re
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from app.core.llm import get_model
from app.core.prompts import load_prompt

_NUM = r"\d+(?:[.,]\d+)*"
_MARKER = re.compile(r"\[\d{1,3}\]")
_LIST_NUMBER = re.compile(r"(?m)^\s*\d{1,2}[.)]\s")
_PERCENT = re.compile(rf"({_NUM})\s*%")
_MONEY = re.compile(rf"R\$\s*({_NUM})")
_MIL = re.compile(r"\b(\d{1,3})\s+mil\b")
_CENTS = re.compile(r'_cents"\s*:\s*(\d+)')
_WORDS = {
    "um": "1", "uma": "1", "dois": "2", "duas": "2", "três": "3", "quatro": "4", "cinco": "5",
    "seis": "6", "sete": "7", "oito": "8", "nove": "9", "dez": "10",
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
}  # fmt: skip
_UNITS = {
    "dia": "day", "hora": "hour", "minuto": "minute", "mes": "month", "mês": "month",
    "semana": "week", "ano": "year", "day": "day", "hour": "hour", "minute": "minute",
    "month": "month", "week": "week", "year": "year",
}  # fmt: skip
_PERIOD = re.compile(
    rf"\b({_NUM}|{'|'.join(_WORDS)})\s+"
    r"(dia|hora|minuto|m[eê]s|semana|ano|day|hour|minute|month|week|year)(?:e?s)?\b",
    re.IGNORECASE,
)
# A deadline without a number is a deadline all the same ("cai no mesmo dia", "na hora").
_SAME_DAY = re.compile(r"\b(?:mesmo dia|same day)\b", re.IGNORECASE)
_AT_ONCE = re.compile(
    r"\b(?:na hora(?! d[aeo]s?\b)|imediat\w+|instant\w+|right away|immediately|instantly)\b",
    re.IGNORECASE,
)
_D_OFFSET = re.compile(r"\bD\s*([+-])\s*(\d+)\b")
_NUMBER = re.compile(_NUM)
_THOUSANDS = re.compile(r"\d{1,3}(?:[.,]\d{3})+")


def _canon(number: str) -> str:
    """One spelling per value: "1.99" and "1,99", "2.000" and "2000", "50,00" and "50"."""
    number = _WORDS.get(number.lower(), number)
    if "." in number and "," in number:
        decimal = max(number.rfind("."), number.rfind(","))
        number = re.sub(r"[.,]", "", number[:decimal]) + "." + number[decimal + 1 :]
    elif _THOUSANDS.fullmatch(number):
        number = re.sub(r"[.,]", "", number)
    else:
        number = number.replace(",", ".")
    try:
        return format(Decimal(number).normalize(), "f")
    except InvalidOperation:
        return number


class _Figures:
    """The figures of a text, by kind."""

    def __init__(self, text: str) -> None:
        text = _LIST_NUMBER.sub("", _MARKER.sub("", text))
        text = _MIL.sub(r"\g<1>000", text)  # "R$ 10 mil" is "R$ 10.000"
        self.percents = {_canon(n) for n in _PERCENT.findall(text)}
        self.money = {_canon(n) for n in _MONEY.findall(text)}
        # Account data carries amounts in cents: 46065 is R$ 460,65.
        cents = {format((Decimal(n) / 100).normalize(), "f") for n in _CENTS.findall(text)}
        self.money |= cents
        self.periods = {(_canon(n), _UNITS[unit.lower()]) for n, unit in _PERIOD.findall(text)}
        self.periods |= {("0", "day")} if _SAME_DAY.search(text) else set()
        self.periods |= {("0", "hour")} if _AT_ONCE.search(text) else set()
        self.offsets = {f"D{sign}{n}" for sign, n in _D_OFFSET.findall(text)}
        self.numbers = {_canon(n) for n in _NUMBER.findall(text)} | cents

    def typed(self) -> set[Any]:
        """Fees, amounts and deadlines: the figures that say how much or how long."""
        return self.percents | {f"R$ {n}" for n in self.money} | self.periods | self.offsets


def unsupported_figures(answer: str, evidence: list[str], question: str = "") -> list[str]:
    """Figures the answer states that neither its evidence nor the question has.

    A percentage needs the same percentage, a deadline the same number of the same unit
    ("2 dias" is not supported by a "2" somewhere), an amount the same amount in R$ or in the
    cents of the account data. An amount with cents may also match a bare number of the
    evidence (a page that writes "0,90 por transação"); any other number has to be among the
    numbers of the evidence."""
    said, given = _Figures(answer), _Figures("\n".join([question, *evidence]))
    typed = said.percents | said.money | {n for n, _ in said.periods}
    typed |= {n for o in said.offsets for n in _NUMBER.findall(o)}
    missing = [f"{n}%" for n in sorted(said.percents - given.percents)]
    missing += [
        f"R$ {n}"
        for n in sorted(said.money - given.money)
        if "." not in n or n not in given.numbers
    ]
    missing += [f"{n} {unit}" for n, unit in sorted(said.periods - given.periods)]
    missing += sorted(said.offsets - given.offsets)
    missing += sorted(said.numbers - typed - given.numbers)
    return missing


_CODE = re.compile(r"\b[A-Z][A-Z0-9]*(?:[_-][A-Z0-9]+)+\b")
_NAME = re.compile(r"(?:[A-ZÀ-Ý][\wÀ-ÿ]*|\d+)(?:[ \t]+(?:[A-ZÀ-Ý][\wÀ-ÿ-]*|\d+))+")
_PHRASE_START = re.compile(r"(?<=[.!?:])\s+")
_LIST_MARK = re.compile(r"^[\s\-*\d.)]+")


def unknown_names(statement: str, evidence: list[str]) -> list[str]:
    """Names the statement uses that its evidence never writes: a code or an id (`PAPER_OUT`,
    `T1988-02`) and a name of two or more capitalised words ("Get Turbo X"). The word that opens
    a phrase is capitalised anyway, so it is not counted as part of a name."""
    given = re.sub(r"\s+", " ", " ".join(evidence)).casefold()
    found = _CODE.findall(statement)
    for phrase in _PHRASE_START.split(statement.replace("*", "")):
        phrase = _LIST_MARK.sub("", phrase)
        for match in _NAME.finditer(phrase):
            words = match.group(0).split()[match.start() == 0 :]
            if len(words) > 1:
                found.append(" ".join(words))
    return [name for name in dict.fromkeys(found) if name.casefold() not in given]


_SENTENCE_END = re.compile(
    r"(?<=[^\d\s][.!?])\s+(?=[\"“(*A-ZÀ-Ý0-9-])"
    # a clause that turns the sentence ("..., mas o valor não está especificado") is its own unit
    r"|(?<=,)\s+(?=(?:mas|porém|contudo|entretanto|no entanto|but|however|although)\b)",
    re.IGNORECASE,
)
_WORD = re.compile(r"\w+")
_OBJECTS = re.compile(r"(?<=\}),\s*(?=\{)")
_PAGE_HEADER = re.compile(r"\(https?://\S+\)$")
_COPIED = 0.6  # share of the copied words one piece of the evidence must have


def sentences(answer: str) -> list[str]:
    """The answer cut into the statements that are judged: lines, sentences and clauses."""
    return [
        part.strip()
        for line in answer.splitlines()
        for part in _SENTENCE_END.split(line.strip())
        if _WORD.search(part)
    ]


def _pieces(evidence: list[str]) -> Iterator[tuple[str, str]]:
    """The evidence in small pieces (a line, a sentence of a long line, an object of account
    data), each with its surroundings: the lines around it and the header of its page."""
    for entry in evidence:
        pieces: list[str] = []
        for line in filter(None, map(str.strip, entry.splitlines())):
            if line.startswith("[{"):
                pieces += _OBJECTS.split(line)
            elif len(line) > 300:
                pieces += _SENTENCE_END.split(line)
            else:
                pieces.append(line)
        for i, piece in enumerate(pieces):
            header = next((h for h in reversed(pieces[:i]) if _PAGE_HEADER.search(h)), pieces[0])
            around = pieces[max(i - 3, 0) : i + 2]
            yield piece, "\n".join(around if header in around else [header, *around])


def _keys(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.casefold()) if len(w) > 2 or w.isdigit()}


def _places(query: str, evidence: list[str]) -> list[tuple[float, str]]:
    """Places of the evidence, best first, by the share of the query's words the piece has."""
    wanted = _keys(query)
    ranked = [
        (len(wanted & _keys(piece)) / (len(wanted) or 1), place)
        for piece, place in _pieces(evidence)
    ]
    return sorted((r for r in ranked if r[0]), key=lambda r: -r[0])


class _Line(BaseModel):
    line: int
    kind: Literal["fact", "no_fact"]
    source_words: str = ""
    difference: str = ""
    supported: bool


class Verdicts(BaseModel):
    """Structured output of `prompts/grounding_claims.md`."""

    lines: list[_Line]


class _Measure(BaseModel):
    statement: int
    in_source: str = ""
    in_statement: str = ""
    same: bool


class Measures(BaseModel):
    """Structured output of `prompts/grounding_figures.md`."""

    statements: list[_Measure]


async def _ask(prompt: str, schema: type[BaseModel], content: str) -> Any:
    model = get_model("output_guard").with_structured_output(schema)
    result = await model.ainvoke(
        [SystemMessage(content=load_prompt(prompt)), HumanMessage(content=content)],
        {"metadata": {"prompt": prompt}},  # the span carries the version of this prompt
    )
    if not isinstance(result, schema):
        raise TypeError(f"{prompt}: no structured result")
    return result


async def _same_measure(answer: str, lines: list[str], evidence: list[str]) -> bool:
    """Every fee, amount or deadline of the answer measures in its sentence what it measures
    where the evidence writes it ("40,5% of the sales are Pix" is not a Pix fee of 40,5%)."""
    listed: list[str] = []
    for text in lines:
        typed, words = _Figures(text).typed(), _keys(text)
        found = [
            (len(words & _keys(piece)), place)
            for piece, place in _pieces(evidence)
            if typed & _Figures(piece).typed()
        ]
        if found:  # a figure only the question has is not written anywhere to compare with
            places = [place for _, place in sorted(found, key=lambda f: -f[0])[:3]]
            quoted = "\n".join(f'"""\n{place}\n"""' for place in dict.fromkeys(places))
            listed.append(
                f"F{len(listed) + 1}: {text}\nWhere the sources have its figures:\n{quoted}"
            )
    if not listed:
        return True
    statements = "\n\n".join(listed)
    result = await _ask(
        "grounding_figures",
        Measures,
        f"Whole answer (context only):\n{answer}\n\nStatements:\n{statements}",
    )
    same = {m.statement for m in result.statements if m.same}
    return all(n in same for n in range(1, len(listed) + 1))


async def unsupported(question: str, answer: str, evidence: list[str]) -> str | None:
    """Why the answer is not backed by its evidence, in one word; ``None`` when it stands.

    The question is used only as a place a figure may come from (an answer that corrects the
    fee the merchant wrote repeats it); the model never sees it."""
    if unsupported_figures(answer, evidence, question):
        return "figure"
    lines = sentences(answer)
    if not lines:
        return None
    numbered = "\n".join(f"L{n}: {text}" for n, text in enumerate(lines, 1))
    # Account data one item per line: with the whole list on one line the model compared a
    # terminal with the status of the one beside it.
    sources = "\n\n".join(
        f"[{n}] {_OBJECTS.sub(',\n', text)}" for n, text in enumerate(evidence, 1)
    )
    verdicts, same_measure = await asyncio.gather(
        _ask("grounding_claims", Verdicts, f"Answer:\n{numbered}\n\nSources:\n{sources}"),
        _same_measure(answer, lines, evidence),
    )
    if not same_measure:
        return "measure"
    judged = {v.line: v for v in verdicts.lines}
    for n, text in enumerate(lines, 1):
        verdict = judged.get(n)
        if verdict is None:
            return "not_judged"
        if verdict.kind == "no_fact":
            # A sentence with a figure of its own is a fact, whatever the model called it.
            if _Figures(text).typed() and unsupported_figures(text, [], question):
                return "figure_without_fact"
            continue
        if unknown_names(text, evidence):
            return "name"
        if not verdict.supported:
            return "unsupported"
        pointed = _places(verdict.source_words, evidence)[:1]
        if not pointed or pointed[0][0] < _COPIED:
            return "not_in_sources"
        near = [place for _, place in _places(text, evidence)[:2]]
        if unsupported_figures(text, [pointed[0][1], *near], question):
            return "figure_elsewhere"
    return None
