"""Schema of `review_contract`: the `contract_review` agent as a read-only preview over MCP."""

import uuid

from langgraph.checkpoint.base import BaseCheckpointSaver
from pydantic import BaseModel, ConfigDict, Field

from ementa.agents.contract_review import ContractReport, ContractReviewAgent, RiskRow
from ementa.tools.research import RemovedOut
from ementa_kit.policy import DataClass

DATA_CLASS = DataClass.RESTRICTED

MIN_CONTENT = 20
MAX_CONTENT = 200_000
MAX_FILENAME = 100
FILENAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 ._-]*\.(?:md|txt)$"

DESCRIPTION = (
    "Revisa um contrato de consumo de serviços com o playbook do escritório (agente "
    "contract_review): aponta as cláusulas de risco numa matriz (cláusula, regra, gravidade e "
    "fundamento no CDC ou em súmula do STJ, conferido no corpus) e sugere a redação nova de cada "
    "cláusula apontada. Recebe o texto do contrato em Markdown ou texto simples, com as cláusulas "
    "numeradas. Com rules_only=true só as regras do playbook rodam: sem modelo e sem custo. É uma "
    "prévia só de leitura: nada é gravado e nada entra na caixa de aprovações. A saída é rascunho "
    "para o advogado conferir."
)

NOTICE = (
    "Prévia para conferência do advogado responsável. Não é aconselhamento jurídico e nada foi "
    "finalizado nem gravado. Para aprovar o relatório e exportar o DOCX, envie o contrato pelo "
    "console da Ementa ou por POST /v1/contracts/{id}/review."
)


class ReviewContractInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(
        min_length=MIN_CONTENT,
        max_length=MAX_CONTENT,
        description="Texto do contrato, em Markdown ou texto simples, com as cláusulas numeradas",
    )
    filename: str = Field(
        default="contrato.md",
        max_length=MAX_FILENAME,
        pattern=FILENAME_PATTERN,
        description="Nome do arquivo, terminado em .md ou .txt",
    )
    rules_only: bool = Field(
        default=False, description="Só as regras do playbook, sem modelo e sem custo"
    )


class RedlineOut(BaseModel):
    clause: str
    clause_title: str
    original: str = Field(description="Texto atual da cláusula")
    suggested: str = Field(description="Redação sugerida")


class ReviewContractOutput(BaseModel):
    title: str
    filename: str
    playbook: str = Field(description="id@versão do playbook")
    model: str | None = Field(description="Modelo dos critérios; None quando só as regras rodaram")
    rules_only: bool
    matrix: list[RiskRow] = Field(description="Matriz de risco: uma linha por cláusula e regra")
    redlines: list[RedlineOut]
    unreviewed: list[str] = Field(description="Cláusulas que o modelo não avaliou")
    removed: list[RemovedOut] = Field(description="Citações e achados que o verificador tirou")
    draft: str = Field(description="O relatório em Markdown")
    notice: str = NOTICE
    data_class: DataClass = DATA_CLASS

    @classmethod
    def from_report(cls, report: ContractReport) -> "ReviewContractOutput":
        return cls(
            title=report.title,
            filename=report.filename,
            playbook=report.playbook,
            model=report.model,
            rules_only=report.rules_only,
            matrix=report.matrix,
            redlines=[
                RedlineOut(
                    clause=r.clause,
                    clause_title=r.clause_title,
                    original=r.original,
                    suggested=r.suggested,
                )
                for r in report.redlines
            ],
            unreviewed=report.unreviewed,
            removed=report.removed,
            draft=report.draft,
        )


def review_contract(
    agent: ContractReviewAgent, request: ReviewContractInput
) -> ReviewContractOutput:
    """Runs the review up to the lawyer's approval, reads the report and deletes the run's
    thread, even when the review fails: nobody resumes a preview, so nothing of it is kept.

    Raises what `ContractReviewAgent.review` raises: DocumentRejectedError, ModelUnavailableError
    and BudgetExceededError."""
    thread = f"preview-{uuid.uuid4()}"
    try:
        run = agent.review(
            request.content, request.filename, thread_id=thread, rules_only=request.rules_only
        )
    finally:
        checkpointer = agent.graph.checkpointer
        if isinstance(checkpointer, BaseCheckpointSaver):
            checkpointer.delete_thread(thread)
    return ReviewContractOutput.from_report(run.report)
