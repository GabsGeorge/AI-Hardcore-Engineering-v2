"""The grounding check judges each specialist answer of the reply against the text of the
passages and of the account data that answer was written from, and takes out of the reply only
the answer that fails. Title and URL alone, or the reply alone, let invented answers through
(REQ-GR-04)."""

from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.guardrails.output import _UNGROUNDED, _UNGROUNDED_PART, output_guardrail
from tests.fakes import FakeLLM, verifier

pytestmark = pytest.mark.req("REQ-GR-04")

QUESTION = "Como contrato a Get Turbo X?"
PASSAGE = "Para contratar uma maquininha, informe CPF ou CNPJ e escolha o plano no app Getnet."
ABOUT_ANOTHER = "Para contratar o Get Turbo X, cadastre-se no site da Getnet [1]."
BACKED = "Para contratar uma maquininha, informe CPF ou CNPJ no app Getnet [1]."
TERMINAL = '{"terminal_id": "T1988-02", "status": "offline", "last_error": "NO_SIGNAL"}'
DIAGNOSIS = "O terminal T1988-02 está offline (NO_SIGNAL)."


def _state(results: list[dict[str, Any]], reply: str = ABOUT_ANOTHER) -> dict[str, Any]:
    return {
        "messages": [HumanMessage(content=QUESTION, id="h-1"), AIMessage(content=reply, id="a-1")],
        "final_response": reply,
        "language": "pt",
        "results": results,
        "guardrail_flags": [],
        "route_trace": [],
    }


def _result(answer: str = ABOUT_ANOTHER, **extra: Any) -> dict[str, Any]:
    return {
        "subtask_id": "s1",
        "agent": "knowledge",
        "answer": answer,
        "confidence": 0.77,
        "sources": [{"title": "Maquininhas", "url": "https://site.getnet.com.br/x/", "kind": "kb"}],
        "tools_used": [],
        "error": None,
        **extra,
    }


def _support(**extra: Any) -> dict[str, Any]:
    return {
        "subtask_id": "s2",
        "agent": "support",
        "answer": DIAGNOSIS,
        "confidence": 1.0,
        "sources": [],
        "tools_used": [{"name": "diagnose_terminal", "status": "ok", "latency_ms": 5}],
        "error": None,
        "evidence": [f"(account data from tool diagnose_terminal)\n{TERMINAL}"],
        **extra,
    }


async def test_an_answer_about_a_product_the_passages_never_name_is_blocked(
    fake_llm: FakeLLM,
) -> None:
    """The merchant asked about the "Get Turbo X" and the answer describes it from a passage
    about card machines in general. The name is in no passage: refused by code, even with a
    model that finds the statement supported."""
    fake_llm.script(output_guard=[verifier()])
    out = await output_guardrail(
        _state([_result(evidence=[f"Maquininhas — Contratar\n{PASSAGE}"])])
    )
    assert out["guardrail_flags"] == ["output:blocked"]
    assert out["final_response"] == _UNGROUNDED["pt"]


async def test_grounding_check_receives_the_passage_text(fake_llm: FakeLLM) -> None:
    fake_llm.script(output_guard=[verifier()])
    evidence = [f"Maquininhas — Contratar\n{PASSAGE}"]
    out = await output_guardrail(_state([_result(BACKED, evidence=evidence)], BACKED))
    assert out["guardrail_flags"] == ["output:pass"]
    prompt = fake_llm.prompts("output_guard")
    assert PASSAGE in prompt and BACKED in prompt
    # Only the answer and its passages: the question would make the model judge completeness.
    assert QUESTION not in prompt


async def test_an_answer_with_no_passage_text_cannot_be_verified(fake_llm: FakeLLM) -> None:
    """Title and URL are not text to check a statement against: the same answer that passes
    with its passage is refused without it."""
    fake_llm.script(output_guard=[verifier()])
    out = await output_guardrail(_state([_result(BACKED)], BACKED))
    assert out["guardrail_flags"] == ["output:blocked"]


async def test_high_confidence_with_citations_is_still_checked(fake_llm: FakeLLM) -> None:
    """No shortcut: confidence >= 0.70 plus [N] citations must not skip the grounding check."""
    fake_llm.script(output_guard=[verifier(refuse="")])
    evidence = [f"Maquininhas\n{PASSAGE}"]
    out = await output_guardrail(
        _state([_result(BACKED, confidence=0.95, evidence=evidence)], BACKED)
    )
    assert out["guardrail_flags"] == ["output:blocked"]
    assert fake_llm.prompts("output_guard") != ""


async def test_each_answer_of_a_composed_reply_is_checked_against_its_own_evidence(
    fake_llm: FakeLLM,
) -> None:
    """QA-005/QA-010: knowledge + support na mesma resposta. O diagnóstico do terminal é
    conferido contra o que as ferramentas da conta devolveram, e não contra a passagem de
    produto; sem isso ele lia como afirmação sem fonte e a resposta inteira era trocada."""
    fake_llm.script(output_guard=[verifier()])
    knowledge = _result(BACKED, evidence=[f"Maquininhas\n{PASSAGE}"])
    reply = f"{BACKED}\n\n{DIAGNOSIS}"
    out = await output_guardrail(_state([knowledge, _support()], reply))
    assert out["guardrail_flags"] == ["output:pass"]
    assert out["final_response"] == reply
    asked = [text.rsplit("Answer:\n", 1)[1] for _, text in fake_llm.calls]
    [about_product] = [text for text in asked if BACKED in text]
    [about_account] = [text for text in asked if DIAGNOSIS in text]
    assert PASSAGE in about_product and TERMINAL not in about_product
    assert TERMINAL in about_account and PASSAGE not in about_account


async def test_only_the_answer_that_fails_is_taken_out_of_a_composed_reply(
    fake_llm: FakeLLM,
) -> None:
    fake_llm.script(output_guard=[verifier(refuse="contratar")])
    knowledge = _result(BACKED, evidence=[f"Maquininhas\n{PASSAGE}"])
    out = await output_guardrail(_state([knowledge, _support()], f"{BACKED}\n\n{DIAGNOSIS}"))
    # The account diagnosis reaches the merchant; the refused answer is replaced by a notice.
    assert out["final_response"] == f"{DIAGNOSIS}\n\n{_UNGROUNDED_PART['pt']}"
    assert out["guardrail_flags"] == ["output:rewritten"]
    [message] = out["messages"]
    assert message.id == "a-1" and message.content == out["final_response"]


async def test_a_composed_reply_with_every_answer_refused_is_replaced_whole(
    fake_llm: FakeLLM,
) -> None:
    fake_llm.script(output_guard=[verifier(refuse="")])
    knowledge = _result(BACKED, evidence=[f"Maquininhas\n{PASSAGE}"])
    out = await output_guardrail(_state([knowledge, _support()], f"{BACKED}\n\n{DIAGNOSIS}"))
    assert out["guardrail_flags"] == ["output:blocked"]
    assert out["final_response"] == _UNGROUNDED["pt"]


async def test_an_account_fact_the_tool_did_not_return_fails_its_own_answer(
    fake_llm: FakeLLM,
) -> None:
    """The error code is in no account data: the diagnosis is refused by code and the product
    answer, backed by its passage, stays."""
    fake_llm.script(output_guard=[verifier()])
    knowledge = _result(BACKED, evidence=[f"Maquininhas\n{PASSAGE}"])
    wrong = DIAGNOSIS.replace("NO_SIGNAL", "PAPER_OUT")
    out = await output_guardrail(
        _state([knowledge, _support(answer=wrong)], f"{BACKED}\n\n{wrong}")
    )
    assert out["final_response"] == f"{BACKED}\n\n{_UNGROUNDED_PART['pt']}"
    assert out["guardrail_flags"] == ["output:rewritten"]


async def test_a_reply_written_in_other_words_is_checked_whole_against_all_the_evidence(
    fake_llm: FakeLLM,
) -> None:
    """`synthesis_mode = "model"`: the reply is not the answers one after the other."""
    fake_llm.script(output_guard=[verifier()])
    knowledge = _result(BACKED, evidence=[f"Maquininhas\n{PASSAGE}"])
    reply = "Informe CPF ou CNPJ no app Getnet; o terminal T1988-02 está offline (NO_SIGNAL)."
    out = await output_guardrail(_state([knowledge, _support()], reply))
    assert out["guardrail_flags"] == ["output:pass"]
    [asked] = [text for _, text in fake_llm.calls]
    assert PASSAGE in asked and TERMINAL in asked


async def test_support_only_turn_is_still_not_sent_to_the_checker(fake_llm: FakeLLM) -> None:
    support = _support(answer="Seu terminal está offline.", tools_used=[])
    out = await output_guardrail(_state([support], "Seu terminal está offline."))
    assert fake_llm.prompts("output_guard") == ""
    assert out["guardrail_flags"] == ["output:pass"]
