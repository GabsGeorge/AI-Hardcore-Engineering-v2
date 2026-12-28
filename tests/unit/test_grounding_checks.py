"""Checks of one answer against its own evidence (REQ-GR-04): the figures and the names, by
code, and the sentences, with the words the model says it copied verified by code."""

from __future__ import annotations

import pytest

from app.guardrails.grounding import (
    sentences,
    unknown_names,
    unsupported,
    unsupported_figures,
)
from tests.fakes import FakeLLM

pytestmark = pytest.mark.req("REQ-GR-04")

MDR = (
    "Taxas Getnet: Entenda nosso MDR\n"
    "3.Taxa de Antecipação: Aplicada quando você opta por antecipar os recebíveis das vendas "
    "realizadas. Todas as vendas no Crediário são pagas em até 2 dias úteis.\n"
    "Uma agenda fica disponível para antecipação entre D+1 (um dia útil após a data da venda) "
    "e até D-3. Débito: 0,99% para quem fatura até R$ 10.000 por mês; 2,80% + 0,90 por "
    "transação no crédito à vista."
)
ACCOUNT = (
    "(account data from tool get_settlement_schedule)\n"
    '[{"sale_date": "2026-12-22", "expected_date": "2026-12-23", "amount_cents": 46065, '
    '"status": "scheduled", "transaction_count": 3}]'
)


@pytest.mark.parametrize(
    "answer",
    [
        "A taxa de débito é de 0.99% para quem fatura até R$ 10 mil [1].",
        "As vendas no Crediário são pagas em até 2 dias úteis [1].",
        "A agenda fica disponível a partir de 1 dia útil após a venda, entre D+1 e D-3 [1].",
        "No crédito à vista são 2,80% mais R$ 0,90 por transação [1].",
        "1. Abra o aplicativo.\n2. Toque em Antecipação [1][2].",
    ],
)
def test_figures_of_the_evidence_are_supported_however_they_are_written(answer: str) -> None:
    assert unsupported_figures(answer, [MDR]) == []


@pytest.mark.parametrize(
    ("answer", "missing"),
    [
        ("A taxa de antecipação é de 1,99% ao mês.", ["1.99%"]),
        ("O valor cai em até 1 hora.", ["1 hour"]),  # "1" is in the evidence, "1 hora" is not
        ("As vendas são pagas em até 3 dias úteis [1].", ["3 day"]),
        ("A agenda abre em D+2 [1].", ["D+2"]),
        ("A taxa custa R$ 2,00 por transação.", ["R$ 2"]),  # a bare "2" is not an amount
        ("A taxa de débito é de 0,99% para até 48 parcelas.", ["48"]),
    ],
)
def test_a_figure_the_evidence_does_not_have_is_reported(answer: str, missing: list[str]) -> None:
    assert unsupported_figures(answer, [MDR]) == missing


def test_account_amounts_are_in_cents_and_dates_are_iso() -> None:
    said = "A venda de 22/12/2026 cai em 23 de dezembro de 2026: R$ 460,65 em 3 transações."
    assert unsupported_figures(said, [ACCOUNT]) == []
    assert unsupported_figures(said.replace("460,65", "640,65"), [ACCOUNT]) == ["R$ 640.65"]
    assert unsupported_figures(said.replace("3 transações", "5 transações"), [ACCOUNT]) == ["5"]


def test_a_figure_of_the_question_is_not_a_claim_of_the_answer() -> None:
    asked = "A taxa de 1,49% vale para a Get Ultra Max 9000?"
    said = "Não encontrei a taxa de 1,49% nem a Get Ultra Max 9000 nas fontes."
    assert unsupported_figures(said, [MDR], asked) == []


def test_a_deadline_without_a_number_is_a_deadline() -> None:
    assert unsupported_figures("Garantimos o crédito no mesmo dia da venda.", [MDR]) == ["0 day"]
    assert unsupported_figures("O valor cai na hora.", [MDR]) == ["0 hour"]
    assert unsupported_figures("O Pix cai no mesmo dia.", ["Com Pix, receba no mesmo dia."]) == []
    assert unsupported_figures("Confira o valor na hora da venda.", [MDR]) == []


def test_an_answer_is_cut_into_lines_sentences_and_clauses() -> None:
    answer = "A venda cai hoje. O valor é de R$ 460,65.\n\n1. Abra o app.\n- Status: online"
    assert sentences(answer) == [
        "A venda cai hoje.",
        "O valor é de R$ 460,65.",
        "1. Abra o app.",
        "- Status: online",
    ]
    assert sentences("As taxas fazem parte do MDR, mas o valor não está especificado.") == [
        "As taxas fazem parte do MDR,",
        "mas o valor não está especificado.",
    ]


TERMINALS = (
    "(account data from tool diagnose_terminal)\n"
    '[{"terminal_id": "T1988-02", "model": "Get Mini", "status": "offline", '
    '"last_error": "NO_SIGNAL"}]'
)


def test_a_code_or_a_name_the_evidence_never_writes_is_reported() -> None:
    said = 'A máquina "Get Mini" (ID: T1988-02) apresentou o erro PAPER_OUT.'
    assert unknown_names(said, [TERMINALS]) == ["PAPER_OUT"]
    assert unknown_names(said.replace("PAPER_OUT", "NO_SIGNAL"), [TERMINALS]) == []
    # the word that opens the phrase is not part of the name
    assert unknown_names("Para Get Turbo X não há taxa.", [MDR]) == ["Get Turbo X"]
    assert unknown_names("O Crediário aparece em Taxas Getnet.", [MDR]) == []


ANSWER = "A taxa de antecipação é aplicada quando você antecipa os recebíveis [1]. Veja no app."
COPIED = "Aplicada quando você opta por antecipar os recebíveis"


def _lines(*lines: dict[str, object]) -> dict[str, object]:
    return {"lines": [{"line": n, **line} for n, line in enumerate(lines, 1)]}


FACT = {"kind": "fact", "source_words": COPIED, "supported": True}
NO_FACT = {"kind": "no_fact", "supported": True}


async def test_facts_copied_from_the_evidence_and_sentences_without_a_fact_stand(
    fake_llm: FakeLLM,
) -> None:
    fake_llm.script(output_guard=[_lines(FACT, NO_FACT)])
    assert await unsupported("Qual é a taxa de antecipação?", ANSWER, [MDR]) is None
    prompt = fake_llm.prompts("output_guard")
    assert "L1: A taxa de antecipação é aplicada" in prompt
    assert "Qual é a taxa de antecipação?" not in prompt  # the model never sees the question


@pytest.mark.parametrize(
    ("lines", "why"),
    [
        ([{**FACT, "supported": False}, NO_FACT], "unsupported"),
        # words the model says it copied and the evidence does not have
        (
            [{**FACT, "source_words": "A antecipação custa caro em qualquer banco"}, NO_FACT],
            "not_in_sources",
        ),
        ([{**FACT, "source_words": ""}, NO_FACT], "not_in_sources"),
    ],
)
async def test_a_fact_the_evidence_does_not_state_fails(
    fake_llm: FakeLLM, lines: list[dict[str, object]], why: str
) -> None:
    fake_llm.script(output_guard=[_lines(*lines)])
    assert await unsupported("Qual é a taxa de antecipação?", ANSWER, [MDR]) == why


async def test_a_sentence_the_model_skipped_fails(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[{"lines": [{"line": 2, **NO_FACT}]}])
    assert await unsupported("?", ANSWER, [MDR]) == "not_judged"


async def test_a_figure_the_evidence_does_not_have_fails_without_asking_the_model(
    fake_llm: FakeLLM,
) -> None:
    assert await unsupported("?", "A taxa é de 1,99% ao mês.", [MDR]) == "figure"
    assert fake_llm.calls == []


DEBIT = "A taxa é de 0,99% no débito."
SAME = {"statements": [{"statement": 1, "same": True}]}


async def test_a_sentence_with_a_fee_cannot_be_declared_without_a_fact(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[_lines(NO_FACT), SAME])
    assert await unsupported("?", DEBIT, [MDR]) == "figure_without_fact"
    # unless the fee is the one the merchant wrote in the question
    fake_llm.script(output_guard=[_lines(NO_FACT), SAME])
    assert await unsupported("A taxa de 0,99% vale?", DEBIT, [MDR]) is None


async def test_a_fee_that_measures_another_thing_in_the_evidence_fails(fake_llm: FakeLLM) -> None:
    fact = {**FACT, "source_words": "Débito: 0,99% para quem fatura até R$ 10.000 por mês"}
    fake_llm.script(output_guard=[_lines(fact), {"statements": [{"statement": 1, "same": False}]}])
    assert await unsupported("?", DEBIT, [MDR]) == "measure"
    assert "F1: A taxa é de 0,99% no débito." in fake_llm.prompts("output_guard")


PIX = (
    "Pix — Getnet (https://example.test/pix)\n"
    "O Pix é cobrado por transação.\n"
    "A taxa do Pix por transação depende do plano contratado.\n"
    "Consulte o aplicativo.\n"
    "Fale com a central.\n"
    "Veja o extrato.\n"
    "Acompanhe as vendas.\n"
    "Débito: 0,99% para quem fatura até R$ 10.000 por mês."
)


async def test_a_fee_written_far_from_the_passage_of_its_sentence_fails(fake_llm: FakeLLM) -> None:
    """The fee of one product stated as the fee of another: the number is on the page, away from
    the passage the sentence is about."""
    fact = {**FACT, "source_words": "A taxa do Pix por transação depende do plano contratado"}
    fake_llm.script(output_guard=[_lines(fact), SAME])
    said = "A taxa do Pix é de 0,99% por transação [1]."
    assert await unsupported("?", said, [PIX]) == "figure_elsewhere"


async def test_a_product_the_evidence_never_names_fails(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[_lines(FACT)])
    assert await unsupported("?", "A Get Turbo X tem taxa zero [1].", [MDR]) == "name"
