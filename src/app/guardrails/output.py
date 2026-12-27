"""Output guardrail node (REQ-GR-04).

Three barriers run on the candidate reply, in order: (1) PII re-mask over ``final_response``
AND the last ``AIMessage`` (replaced with the SAME id so the checkpoint ends clean — block
review finding 4), (2) regex of financial promises → rewritten into a safe clarification, and
(3) grounding check when the turn carries a Knowledge result with sources or a Support result
that read the knowledge base: each specialist answer of the reply is checked against its own
evidence (``app.guardrails.grounding``), and only the answers that fail are taken out of the
reply. Flags are set to the contract literals the API consumes:
``output:pass | output:rewritten | output:blocked``. The node runs after ``synthesize`` and
``degraded_response``; the ``safe_response`` branch skips it (see graph builder).
"""

import asyncio
import re
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage

from app.agents import answer_cache
from app.agents.common import KB_SEARCH
from app.graph.state import AgentState, current_results
from app.guardrails import grounding
from app.guardrails.pii import mask
from app.observability.logging import get_logger
from app.observability.metrics import GUARDRAIL_BLOCKS

_SAFE_REWRITE: dict[str, str] = {
    "pt": "Não posso prometer essa ação diretamente. Para avaliar o seu caso com segurança, "
    "posso transferir você para um atendente humano.",
    "en": "I can't promise that action directly. To review your case safely, I can transfer "
    "you to a human agent.",
}
_UNGROUNDED: dict[str, str] = {
    "pt": "Não encontrei base suficiente nas fontes consultadas para responder com confiança. "
    "Prefiro não arriscar; posso transferir você para um atendente humano.",
    "en": "I didn't find enough support in the sources I checked to answer confidently. "
    "I'd rather not guess; I can transfer you to a human agent.",
}


# One answer of a composed reply failed the grounding check and was taken out: the others stay.
_UNGROUNDED_PART: dict[str, str] = {
    "pt": "Sobre o restante da sua pergunta, não encontrei base suficiente nas fontes "
    "consultadas para responder com confiança. Prefiro não arriscar; posso transferir você "
    "para um atendente humano.",
    "en": "For the rest of your question, I didn't find enough support in the sources I checked "
    "to answer confidently. I'd rather not guess; I can transfer you to a human agent.",
}


# Financial-promise patterns (REQ-GR-04, LLM05): a reply that commits the system to a refund,
# chargeback approval or fee cancellation is rewritten before it leaves the graph.
_FINANCIAL_PROMISE = re.compile(
    r"("
    r"vou\s+estornar|j[áa]\s+estornei|estorno\s+(j[áa]\s+)?aprovad|"
    r"garanto\s+(o\s+|seu\s+)?(reembolso|estorno|chargeback)|"
    r"aprovo\s+(o\s+|seu\s+)?chargeback|"
    r"cancelo\s+(a\s+|sua\s+)?taxa|zerei\s+a\s+taxa|a\s+taxa\s+(agora\s+)?[eé]\s+zero|"
    r"i\s+will\s+refund|i\s+(have\s+)?refunded|i\s+approve\s+(your\s+)?chargeback"
    r")",
    re.IGNORECASE,
)


def has_financial_promise(text: str) -> bool:
    """The reply commits the system to a refund, chargeback or fee change (REQ-GR-04). Also used
    on the answer while it streams (app/api/token_stream.py), to stop before the promise shows."""
    return _FINANCIAL_PROMISE.search(text) is not None


# A negative capability claim about the company itself ("A Getnet não aceita X", "Getnet does not
# offer X"). Silence in the sources does not prove it, and an LLM grounding check lets it through
# now and then, so this one is enforced deterministically: the passages must contain the same
# negation. Negations about one specific product ("a Get Clássica não possui X", common in a
# comparison where the sources attribute X to the other model) are left to the grounding model.
_NEGATIVE_CLAIM = re.compile(
    r"\bgetnet\b[^.!?\n]{0,40}?"
    r"(?P<negation>\bn[ãa]o\s+(?:aceita|oferece|possui|tem|permite|suporta|atende|disponibiliza)\b"
    r"|\b(?:does\s+not|doesn['’]t)\s+(?:accept|offer|have|support|allow)\b)",
    re.IGNORECASE,
)


def _has_unsupported_negative(reply: str, results: list[Any]) -> bool:
    evidence = " ".join(" ".join(r.get("evidence") or []) for r in results).lower()
    evidence = re.sub(r"\s+", " ", evidence)
    for claim in _NEGATIVE_CLAIM.finditer(reply):
        if re.sub(r"\s+", " ", claim.group("negation").lower()) not in evidence:
            return True
    return False


def read_knowledge_base(result: Any) -> bool:
    """The specialist ran a knowledge-base search that worked: its answer may state what the
    passages say (or what it remembers), so it is checked against them."""
    return any(
        t.get("name") == KB_SEARCH and t.get("status") == "ok"
        for t in result.get("tools_used") or []
    )


Flag = Literal["output:pass", "output:rewritten", "output:blocked"]


def _language(state: AgentState) -> str:
    lang = state.get("language")
    return lang if lang in ("pt", "en") else "pt"


def _last_question(messages: list[Any]) -> str:
    """The merchant's latest message (already PII-masked by the input guardrail)."""
    human = next((m for m in reversed(messages) if isinstance(m, HumanMessage)), None)
    return human.content if human is not None and isinstance(human.content, str) else ""


async def _stands(question: str, answer: str, evidence: list[str]) -> bool | None:
    """``True``/``False`` from the check of one answer against its own evidence, ``None`` when
    the check itself failed → fail-open (the answer is kept, and not stored as verified)."""
    try:
        why = await grounding.unsupported(question, answer, evidence)
    except Exception:
        return None
    if why:
        account_items = sum(e.startswith("(account data") for e in evidence)
        get_logger().info(
            "output_grounding_verdict",
            trigger=why,
            # What the check had to judge with (counts only, no text). Counted by kind of
            # entry, not by specialist: support hands on knowledge-base passages too.
            passages=len(evidence) - account_items,
            account_items=account_items,
        )
    return why is None


async def output_guardrail(state: AgentState) -> dict[str, Any]:
    update: dict[str, Any] = {"route_trace": ["output_guardrail"]}
    final = state.get("final_response") or ""
    messages = state.get("messages") or []
    last_ai: AIMessage | None = next(
        (m for m in reversed(messages) if isinstance(m, AIMessage)), None
    )

    # Barrier 1: PII re-mask over the final reply.
    masked_final, pii_found = mask(final)

    # Barrier 2: financial-promise rewrite. A reply authored by a human operator (HITL resume)
    # already carries authorized intent, so we skip this rewrite for the escalation route.
    language = _language(state)
    rewritten = False
    results = current_results(state)
    from_human_operator = any(r.get("agent") == "escalation" for r in results)
    if not from_human_operator and _FINANCIAL_PROMISE.search(masked_final):
        masked_final = _SAFE_REWRITE.get(language, _SAFE_REWRITE["pt"])
        rewritten = True

    # Barrier 3: grounding check whenever the reply carries a Knowledge answer WITH sources.
    knowledge_with_sources = [
        r
        for r in results
        if r.get("agent") == "knowledge" and not r.get("error") and r.get("sources")
    ]
    # The support specialist may read the knowledge base too (REQ-SUP-04). A product claim it
    # writes is held to the same check: before, a turn the planner routed to support alone left
    # with no grounding call (docs/limitations.md §14, 2026-11-30).
    support_from_kb = [
        r
        for r in results
        if r.get("agent") == "support"
        and not r.get("error")
        and r.get("evidence")
        and read_knowledge_base(r)
    ]
    blocked = False
    part_refused = False
    verified: list[Any] = []
    dropped: list[Any] = []
    if (knowledge_with_sources or support_from_kb) and not rewritten:
        answers = [
            r
            for r in results
            if r.get("agent") != "escalation" and not r.get("error") and r.get("answer")
        ]
        if _has_unsupported_negative(masked_final, knowledge_with_sources + support_from_kb):
            get_logger().info("output_grounding_verdict", trigger="negative_claim")
            blocked = True
            dropped = knowledge_with_sources if len(answers) == 1 else []
        else:
            # The reply is the specialists' answers one after the other (`join_answers`): each
            # one is judged against its own evidence, account data included, so a true
            # statement about the merchant's terminals is not held against a passage about a
            # product (QA-005/QA-010) and one refused answer does not take the others with it.
            # A reply written in other words (`synthesis_mode = "model"`) is judged whole,
            # against all the evidence.
            parts = [(r["answer"].strip(), list(r.get("evidence") or [])) for r in answers]
            by_answer = all(text in masked_final for text, _ in parts)
            if not by_answer:
                parts = [(masked_final, [e for _, evidence in parts for e in evidence])]
            question = _last_question(messages)
            stands = await asyncio.gather(*(_stands(question, *part) for part in parts))
            refused = [text for (text, _), ok in zip(parts, stands, strict=True) if ok is False]
            if by_answer:
                judged = list(zip(answers, stands, strict=True))
                verified = [r for r, ok in judged if ok and r in knowledge_with_sources]
                dropped = [r for r, ok in judged if ok is False and r in knowledge_with_sources]
            elif stands[0]:
                verified = knowledge_with_sources
            elif stands[0] is False and len(answers) == 1:
                dropped = knowledge_with_sources
            if refused and len(refused) == len(parts):
                blocked = True
            elif refused:
                for text in refused:
                    masked_final = masked_final.replace(text, "")
                notice = _UNGROUNDED_PART.get(language, _UNGROUNDED_PART["pt"])
                masked_final = re.sub(r"\n{3,}", "\n\n", masked_final).strip() + "\n\n" + notice
                part_refused = True
        if blocked:
            masked_final = _UNGROUNDED.get(language, _UNGROUNDED["pt"])

    # Verified-answer cache: a knowledge result is kept only when the grounding check said yes to
    # its answer, and a cached one is dropped when the check refused it.
    if dropped:
        await answer_cache.settle(dropped, verified=False)
    if verified:
        current = {id(r) for r in results}
        await answer_cache.settle(
            verified,
            verified=True,
            superseded=[
                r
                for r in state.get("results") or []
                if r.get("agent") == "knowledge" and id(r) not in current
            ],
        )

    flag: Flag
    if blocked:
        flag = "output:blocked"
        GUARDRAIL_BLOCKS.labels("output", "grounding").inc()
    elif part_refused:
        flag = "output:rewritten"
        GUARDRAIL_BLOCKS.labels("output", "grounding").inc()
    elif rewritten or pii_found:
        flag = "output:rewritten"
        GUARDRAIL_BLOCKS.labels("output", "financial_promise" if rewritten else "pii").inc()
    else:
        flag = "output:pass"

    update["guardrail_flags"] = [flag]
    update["final_response"] = masked_final
    # Replace the last AIMessage with the SAME id so the checkpoint carries only the masked
    # version (block review finding 4): add_messages replaces by id and leaves nothing behind.
    if last_ai is not None:
        update["messages"] = [AIMessage(content=masked_final, id=last_ai.id)]
    return update
