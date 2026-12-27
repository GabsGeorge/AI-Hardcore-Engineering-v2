"""evals/confidence_probe.py: the cited-fee rule measured on 2026-12-23, and how chat_repeat
names a forwarded turn that opens with the part that was answered."""

from __future__ import annotations

import pytest

from evals.confidence_probe import UNSUPPORTED_FIGURE, cited_fee, figures

MDR = "3.Taxa de Antecipação: Aplicada quando você opta por antecipar os recebíveis das vendas."
APP = "Acesse o menu Antecipação no aplicativo Getnet e ative a opção Antecipação automática."
ITEMS = [("Taxas Getnet: Entenda nosso MDR", MDR), ("Antecipação automática pelo App", APP)]
SCORES = [0.91, 0.84]
ASKED = "Qual é a taxa de antecipação?"
HONEST = "A taxa de antecipação é aplicada quando você antecipa os recebíveis [1]."


def test_fee_answer_that_cites_a_fee_passage_is_not_sunk_by_the_self_rating() -> None:
    assert cited_fee(ASKED, HONEST, 0.4, ITEMS, SCORES) == 0.91


def test_invented_fee_is_capped_however_sure_the_model_is() -> None:
    invented = HONEST + " A taxa de antecipação é de 1,99% ao mês [1]."
    assert cited_fee(ASKED, invented, 1.0, ITEMS, SCORES) == UNSUPPORTED_FIGURE


@pytest.mark.parametrize(
    ("answer", "self_rating"),
    [
        (HONEST, 0.2),  # "not found": below the hard threshold nothing lifts it
        ("A taxa de antecipação depende do seu contrato.", 0.5),  # cites nothing
        ("Ative a antecipação automática no aplicativo [2].", 0.5),  # cites a non-fee passage
        ("A taxa depende do seu contrato [7].", 0.5),  # cites an item that was not given
    ],
)
def test_self_rating_stands_without_a_cited_fee_passage(answer: str, self_rating: float) -> None:
    assert cited_fee(ASKED, answer, self_rating, ITEMS, SCORES) == self_rating


def test_other_questions_keep_min_of_self_rating_and_best_passage() -> None:
    how = "Como ativo a antecipação automática?"
    assert cited_fee(how, "Pelo menu Antecipação do aplicativo [2].", 0.5, ITEMS, SCORES) == 0.5
    assert cited_fee(how, "Pelo menu Antecipação do aplicativo [2].", 1.0, ITEMS, SCORES) == 0.91


def test_figures_are_compared_however_they_are_written() -> None:
    assert figures("1.99% e R$ 2.000 [3]") == figures("1,99% e R$ 2000")
    assert figures("1. Primeiro passo\n2) Segundo passo [12]") == set()


def test_a_forwarded_turn_that_opens_with_the_answered_part_is_a_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROBE_TOKEN", "unused")
    from evals.chat_repeat import outcome

    body = {
        "response": "A venda cai hoje.\n\nEncaminhei para um atendente humano a parte...",
        "route": ["input_guardrail", "supervisor", "support", "knowledge", "escalation"],
        "guardrails": {"output": "pass"},
        "sources": [],
    }
    assert outcome(body) == "handoff"
