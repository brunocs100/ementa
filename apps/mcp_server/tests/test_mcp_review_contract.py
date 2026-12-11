"""`review_contract` through an in-memory MCP client: the gold rules of a fictitious contract,
the model's criteria with a scripted `fast` model, the output policy and no thread left behind.

The contracts are the fictitious ones of `data/firm/contracts/`. No test calls a real model.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from mcp import Client

from ementa.agents.contract_review import ContractReviewAgent, load_playbook
from ementa.pii import pii_guard
from ementa.services import CONTRACT_PLAYBOOK
from ementa_kit.config import Settings
from ementa_kit.llm import BudgetExceededError, ModelRegistry, ModelSpec, ModelUnavailableError
from ementa_kit.llm.budget import BudgetCap, BudgetWindow
from ementa_mcp.policy import OutputPolicy
from ementa_mcp.server import build_server

ROOT = CONTRACT_PLAYBOOK.parents[3]
GOLD = ROOT / "evals" / "contracts_planted.jsonl"

EXCESSIVE = "das prestações que faltam até o fim do plano"  # academia-01, clause 8


def gold(contract_id: str) -> tuple[Path, set[tuple[str, str]]]:
    for line in GOLD.read_text(encoding="utf-8").splitlines():
        case = json.loads(line)
        if case["id"] == contract_id:
            pairs = {(p["clause"], rule) for p in case["planted"] for rule in p["rules"]}
            return ROOT / case["file"], pairs
    raise LookupError(contract_id)


class Judge(BaseChatModel):
    """Flags the excessive cancellation fee of academia-01 and nothing else."""

    @property
    def _llm_type(self) -> str:
        return "judge"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        findings = []
        if any(EXCESSIVE in m.text for m in messages):
            findings.append(
                {
                    "criterion": "desvantagem-exagerada",
                    "excerpt": "multa equivalente a 50% (cinquenta por cento)",
                    "rationale": "Multa alta demais para quem cancela.",
                    "suggestion": "",
                }
            )
        reply = json.dumps({"findings": findings}, ensure_ascii=False)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(reply))])


def agent(
    saver: InMemorySaver, factory: Callable[[ModelSpec], BaseChatModel] | None = None
) -> ContractReviewAgent:
    def no_model(spec: ModelSpec) -> BaseChatModel:
        raise AssertionError("a rules-only review calls no model")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    return ContractReviewAgent(
        ModelRegistry(settings, factory=factory or no_model),
        load_playbook(CONTRACT_PLAYBOOK),
        saver,
        pii_guard,
    )


def held(saver: InMemorySaver) -> int:
    return len(saver.storage) + len(saver.writes) + len(saver.blobs)


def call(reviewer: ContractReviewAgent, arguments: dict[str, Any], **kwargs: Any) -> Any:
    async def scenario() -> Any:
        server = build_server(contract_reviewer=lambda: reviewer, **kwargs)
        async with Client(server) as client:
            return await client.call_tool("review_contract", arguments)

    return anyio.run(scenario)


def test_review_contract_is_listed_as_read_only() -> None:
    async def scenario() -> Any:
        async with Client(build_server()) as client:
            tools = (await client.list_tools()).tools
            return next(t for t in tools if t.name == "review_contract")

    tool = anyio.run(scenario)
    assert tool.annotations.read_only_hint is True
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.open_world_hint is False
    assert set(tool.input_schema["properties"]) == {"content", "filename", "rules_only"}
    assert tool.input_schema["required"] == ["content"]
    assert "rules_only=true" in (tool.description or "")


def test_rules_only_finds_the_planted_rules_and_the_output_passes_the_policy() -> None:
    path, want = gold("internet-02")  # every planted item of it is a rule of the playbook

    def protect(text: str) -> str:
        return text.replace("PLATAFORMA", "[EMPRESA_1]")

    saver = InMemorySaver()
    result = call(
        agent(saver),
        {"content": path.read_text(encoding="utf-8"), "filename": path.name, "rules_only": True},
        policy=OutputPolicy(lambda: protect),
    )

    assert not result.is_error, result.content
    data = result.structured_content
    assert want <= {(r["clause"], r["rule"]) for r in data["matrix"]}
    assert all(r["source"] == "rule" and r["basis"] for r in data["matrix"])
    assert data["rules_only"] is True and data["model"] is None
    assert data["filename"] == "internet-02.md"
    assert data["data_class"] == "restricted"
    out = json.dumps(data, ensure_ascii=False)
    assert "PLATAFORMA" not in out and "[EMPRESA_1]" in data["draft"]  # passed the policy
    assert data["notice"].startswith("Prévia") and "/v1/contracts/{id}/review" in data["notice"]
    assert held(saver) == 0


def test_full_mode_adds_the_models_findings_and_keeps_no_thread() -> None:
    path, want = gold("academia-01")  # the rules catch all but a criterion, clause 8
    saver = InMemorySaver()

    result = call(
        agent(saver, lambda spec: Judge()),
        {"content": path.read_text(encoding="utf-8"), "filename": path.name},
    )

    assert not result.is_error, result.content
    data = result.structured_content
    assert {(r["clause"], r["rule"]) for r in data["matrix"]} == want
    [criterion] = [r for r in data["matrix"] if r["source"] == "model"]
    assert criterion["clause"] == "8" and criterion["rule"] == "desvantagem-exagerada"
    assert criterion["note"] == "Multa alta demais para quem cancela."
    assert data["rules_only"] is False and data["model"]
    assert data["unreviewed"] == []
    assert "8" in {r["clause"] for r in data["redlines"]}
    assert held(saver) == 0


def test_a_text_without_clauses_is_refused_in_portuguese() -> None:
    saver = InMemorySaver()
    result = call(
        agent(saver), {"content": "Um texto qualquer, sem cláusula numerada.", "rules_only": True}
    )

    assert result.is_error
    assert "Contrato recusado: o texto não tem cláusulas numeradas" in result.content[0].text
    assert held(saver) == 0


def test_bad_arguments_are_refused() -> None:
    reviewer = agent(InMemorySaver())
    content = "## 1. Do objeto\n\n1.1 Acesso à academia."

    assert call(reviewer, {"content": content, "filename": "contrato.pdf"}).is_error
    assert call(reviewer, {"content": "curto"}).is_error
    assert call(reviewer, {"content": content, "thread_id": "t-1"}).is_error


def test_without_a_key_the_error_suggests_rules_only() -> None:
    def keyless(spec: ModelSpec) -> BaseChatModel:
        raise ModelUnavailableError("OPENAI_API_KEY is not set")

    path, _ = gold("academia-01")
    result = call(agent(InMemorySaver(), keyless), {"content": path.read_text(encoding="utf-8")})

    assert result.is_error
    assert "não está configurado" in result.content[0].text
    assert "rules_only=true" in result.content[0].text


def test_a_spent_budget_says_when_the_calls_resume() -> None:
    spent = BudgetExceededError(
        BudgetCap(BudgetWindow.DAY, 2.0), "dev", 2.1, datetime(2026, 11, 16, tzinfo=UTC)
    )

    class SpentJudge(Judge):
        def _generate(self, *args: Any, **kwargs: Any) -> ChatResult:
            raise spent

    saver = InMemorySaver()
    path, _ = gold("academia-01")
    result = call(agent(saver, lambda spec: SpentJudge()), {"content": path.read_text("utf-8")})

    assert result.is_error
    assert "teto de gasto" in result.content[0].text
    assert "16/11/2026 00:00 UTC" in result.content[0].text
    assert held(saver) == 0
