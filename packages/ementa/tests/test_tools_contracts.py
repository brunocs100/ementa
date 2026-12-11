"""The `review_contract` schema and the preview run: limits, file names, and no thread left.

The contracts are the fictitious ones of `data/firm/contracts/`. No test calls a model.
"""

from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from ementa.agents.contract_review import ContractReviewAgent, load_playbook
from ementa.documents import DocumentRejectedError
from ementa.services import CONTRACT_PLAYBOOK
from ementa.tools.contracts import (
    DATA_CLASS,
    MAX_CONTENT,
    NOTICE,
    ReviewContractInput,
    review_contract,
)
from ementa_kit.config import Settings
from ementa_kit.llm import ModelRegistry, ModelSpec
from ementa_kit.policy import DataClass

CONTRACT = (CONTRACT_PLAYBOOK.parents[1] / "contracts" / "internet-02.md").read_text(
    encoding="utf-8"
)


def test_the_input_has_defaults_for_the_file_name_and_the_mode() -> None:
    request = ReviewContractInput(content=CONTRACT)

    assert request.filename == "contrato.md"
    assert request.rules_only is False
    assert DATA_CLASS is DataClass.RESTRICTED


@pytest.mark.parametrize("content", ["", "curto demais", "x" * (MAX_CONTENT + 1)])
def test_the_content_has_limits(content: str) -> None:
    with pytest.raises(ValidationError):
        ReviewContractInput(content=content)


@pytest.mark.parametrize(
    "filename", ["contrato.md", "academia-01.txt", "Contrato de Academia v2.md", "a_b.c.md"]
)
def test_markdown_and_text_file_names_are_accepted(filename: str) -> None:
    assert ReviewContractInput(content=CONTRACT, filename=filename).filename == filename


@pytest.mark.parametrize(
    "filename",
    [
        "contrato.pdf",
        "contrato.docx",
        "contrato.MD",
        "contrato",
        ".md",
        "../contrato.md",
        "pasta/contrato.md",
        "C:\\contrato.md",
        "contrato<1>.md",
        "a" * 98 + ".md",
    ],
)
def test_other_file_names_are_refused(filename: str) -> None:
    with pytest.raises(ValidationError):
        ReviewContractInput(content=CONTRACT, filename=filename)


def test_extra_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        ReviewContractInput.model_validate({"content": CONTRACT, "thread_id": "t-1"})


def rules_only_agent(saver: InMemorySaver) -> ContractReviewAgent:
    def factory(spec: ModelSpec) -> Any:
        raise AssertionError("a rules-only review calls no model")

    def no_guard() -> Any:
        raise AssertionError("a rules-only review needs no guard")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    return ContractReviewAgent(
        ModelRegistry(settings, factory=factory), load_playbook(CONTRACT_PLAYBOOK), saver, no_guard
    )


def held(saver: InMemorySaver) -> int:
    return len(saver.storage) + len(saver.writes) + len(saver.blobs)


def test_the_preview_returns_the_report_and_keeps_no_thread() -> None:
    saver = InMemorySaver()
    request = ReviewContractInput(content=CONTRACT, filename="internet-02.md", rules_only=True)

    out = review_contract(rules_only_agent(saver), request)

    assert out.title == "Termos de assinatura de streaming de filmes e séries"
    assert out.rules_only and out.model is None
    assert out.playbook.startswith("consumer-services@")
    assert {(r.clause, r.rule) for r in out.matrix} >= {("3", "preco-unilateral")}
    assert {r.clause for r in out.redlines} == {r.clause for r in out.matrix}
    assert out.draft.startswith("#")
    assert out.notice == NOTICE and "POST /v1/contracts/{id}/review" in out.notice
    assert held(saver) == 0


def test_a_failed_preview_keeps_no_thread_either() -> None:
    saver = InMemorySaver()
    request = ReviewContractInput(
        content="Um texto qualquer, sem nenhuma cláusula numerada.", rules_only=True
    )

    with pytest.raises(DocumentRejectedError) as error:
        review_contract(rules_only_agent(saver), request)

    assert error.value.reason == "empty"
    assert held(saver) == 0
