"""The lawyers' console (ADR 0012) over HTTP: login, the inbox, a decision sent by HTMX and the
forms that start a run, on a fake graph and the in-memory stores, like the REST tests.

The queue runs each leg at once with the real runner, as the worker would, unless a test holds
it. No model, no database. Every name, CPF and contract here is fictitious.
"""

import asyncio
import hashlib
import json
import math
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any, TypedDict
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from docx import Document as Docx
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.memory import InMemoryStore

from ementa.agents.legal_research import ResearchAnswer
from ementa.documents import Document, Submission, Upload
from ementa.pii import pii_guard
from ementa.users import FirmUser
from ementa_api.app import create_app
from ementa_api.auth import ALGORITHM, ISSUER, Role, User, create_access_token, signing_key
from ementa_api.console import CSP, SESSION_COOKIE, trace_url, tracked_changes, when
from ementa_kit.audit import AuditEvent, MemoryAuditLog, canonical
from ementa_kit.config import get_settings
from ementa_kit.hitl import ApprovalRequest, ask_for_approval
from ementa_kit.hitl.runner import DECISION_EVENT, DraftingIntake, DraftingRunner
from ementa_kit.hitl.store import Approval, ApprovalStatus, MemoryDraftingStore, RunStatus
from ementa_kit.jobs import Job, JobStatus, QueueUnavailableError
from ementa_kit.memory import Episode, Episodes, LocalEmbeddings
from ementa_kit.policy import DataClass

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
FACTS = "Banco cobrou tarifa de pacote de serviços sem contrato assinado. Caso fictício."
CONTRACT = "# Contrato de academia de teste\n\nCláusula 1ª. Contrato fictício, para os testes.\n"
ASSOCIADO = User(id="u-associado", name="Rafael Moreira", role=Role.ASSOCIADO)
OUTRO = User(id="u-outro", name="Bruna Teixeira", role=Role.ASSOCIADO)
SOCIA = User(id="u-socia", name="Helena Duarte", role=Role.SOCIA)
LOGINS = {"associado": ASSOCIADO, "outro": OUTRO, "socia": SOCIA}
HX = {"HX-Request": "true"}


class Draft(TypedDict, total=False):
    facts: str
    draft: str
    final: str | None


class FakeAgent:
    """Drafts from the request, asks for approval, finalizes what the lawyer let through."""

    def __init__(self, agent_id: str, kind: str) -> None:
        self.id = agent_id
        self.kind = kind
        graph = StateGraph(Draft)
        graph.add_node("write", self.write)
        graph.add_node("review", self.review)
        graph.add_edge(START, "write")
        graph.add_edge("write", "review")
        graph.add_edge("review", END)
        self.graph: CompiledStateGraph[Any, Any, Any, Any] = graph.compile(
            checkpointer=InMemorySaver()
        )

    def write(self, state: Draft) -> Draft:
        return {"draft": f"Rascunho: {state['facts']}"}

    def review(self, state: Draft) -> Draft:
        request = ApprovalRequest(
            agent=self.id,
            kind=self.kind,
            title="Peça fictícia",
            draft=state["draft"],
            summary="Confira os fatos.",
        )
        decision = ask_for_approval(request)
        if decision.action == "reject":
            return {"final": None}
        return {"final": decision.text if decision.action == "edit" else state["draft"]}

    def example_query(self, request: Mapping[str, Any]) -> str:
        return str(request.get("facts", ""))

    def build_input(
        self, request: Mapping[str, Any], examples: Sequence[Episode]
    ) -> dict[str, Any]:
        return {"facts": request.get("facts") or f"contrato {request['document_id']}"}

    def result(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return {"text": values.get("final")}


class FakeJobs:
    def __init__(self) -> None:
        self.jobs: dict[tuple[str, str], Job] = {}

    def submit(self, kind: str, subject: str, requested_by: str) -> Job:
        job = self.jobs.get((kind, subject))
        if job is None or job.status is JobStatus.FAILED:
            job = Job(
                id=job.id if job else str(uuid.uuid4()),
                kind=kind,
                subject=subject,
                requested_by=requested_by,
                status=JobStatus.QUEUED,
                attempts=0,
                error=None,
                result=None,
                created_at=NOW,
                updated_at=NOW,
                started_at=None,
                finished_at=None,
            )
            self.jobs[(kind, subject)] = job
        return job

    def finish(self, job_id: str, status: JobStatus) -> None:
        for key, job in self.jobs.items():
            if job.id == job_id:
                self.jobs[key] = replace(job, status=status)


@dataclass
class InlineQueue:
    """Runs each leg at once with the runner, as the worker would. Held, it keeps the legs
    until `release`, so a page can see a run still in the queue."""

    runner: DraftingRunner
    jobs: FakeJobs
    down: bool = False
    held: bool = False
    waiting: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def enqueue(self, kind: str, job_id: str, **kwargs: Any) -> bool:
        if self.down:
            raise QueueUnavailableError("Redis did not take the job")
        if self.held:
            self.waiting.append((job_id, kwargs))
            return True
        await asyncio.to_thread(self.run, job_id, kwargs)
        return True

    def run(self, job_id: str, leg: Mapping[str, Any]) -> None:
        self.runner.advance(leg["run_id"], leg.get("approval_id"))
        self.jobs.finish(job_id, JobStatus.SUCCEEDED)

    def release(self) -> None:
        self.held = False
        for job_id, leg in self.waiting:
            self.run(job_id, leg)
        self.waiting.clear()


class HashEmbedder:
    model_name = "hash"
    dim = 64

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for word in re.findall(r"\w+", text.lower()):
            vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % self.dim] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]


class Uploads:
    """The document intake: keeps each upload as a document of who sent it."""

    def __init__(self) -> None:
        self.documents: dict[str, Document] = {}

    async def submit(self, upload: Upload, user_id: str) -> Submission:
        document = Document(
            id=str(uuid.uuid4()),
            uploaded_by=user_id,
            owner_id=user_id,
            acl=[user_id],
            secrecy_level=DataClass.RESTRICTED,
            sha256=upload.sha256,
            filename=upload.filename,
            media_type=upload.media_type,
            size_bytes=len(upload.content),
            chunks=None,
            created_at=NOW,
            indexed_at=None,
        )
        self.documents[document.id] = document
        job = Job(
            str(uuid.uuid4()),
            "ingest_document",
            document.id,
            user_id,
            JobStatus.QUEUED,
            0,
            None,
            None,
            NOW,
            NOW,
            None,
            None,
        )
        return Submission(job, document, duplicate=False)

    def job(self, job_id: str) -> Job | None:
        return None

    def get(self, document_id: str) -> Document | None:
        return self.documents.get(document_id)


class Directory:
    """The firm's users for the console: the demo password is the username plus -demo."""

    def authenticate(self, username: str, password: str) -> FirmUser | None:
        user = LOGINS.get(username)
        if user is None or password != f"{username}-demo":
            return None
        return FirmUser(user.id, username, user.name, user.role)

    def names(self, user_ids: Collection[str]) -> dict[str, str]:
        people = {u.id: u.name for u in LOGINS.values()}
        return {i: people[i] for i in user_ids if i in people}


class NoResearch:
    def ask(self, question: str) -> ResearchAnswer:
        raise AssertionError("not used here")


@dataclass
class Firm:
    store: MemoryDraftingStore
    queue: InlineQueue
    audit: MemoryAuditLog
    uploads: Uploads
    intake: DraftingIntake

    def browser(self, user: User | None = None, token: str | None = None) -> TestClient:
        """A browser on the console, with the session cookie of `user` (or `token`) if given."""
        app = create_app(
            researcher=NoResearch,
            chunks=lambda: 1,
            audit=lambda: self.audit,
            documents=lambda: self.uploads,
            drafting=lambda: self.intake,
            firm_documents=lambda: self.uploads,
            directory=Directory,
        )
        session = token or (create_access_token(user) if user is not None else None)
        return TestClient(
            app,
            raise_server_exceptions=False,
            follow_redirects=False,
            cookies={SESSION_COOKIE: session} if session else None,
        )

    def pending(self) -> Approval:
        [approval] = self.store.approvals(ApprovalStatus.PENDING)
        return approval

    def events(self) -> list[AuditEvent]:
        return [record.event for record in self.audit.records]


def firm() -> Firm:
    embeddings = LocalEmbeddings(HashEmbedder())
    memory = InMemoryStore(
        index={"dims": HashEmbedder.dim, "embed": embeddings, "fields": ["text"]}
    )
    store, jobs, audit = MemoryDraftingStore(), FakeJobs(), MemoryAuditLog()
    installed = {
        "brief_drafting": FakeAgent("brief_drafting", "brief"),
        "contract_review": FakeAgent("contract_review", "contract_report"),
    }
    runner = DraftingRunner(installed, store, Episodes(memory, pii_guard, subject_key=b"test"))
    queue = InlineQueue(runner, jobs)
    intake = DraftingIntake(store, jobs, queue, audit, agents=list(installed))
    return Firm(store, queue, audit, Uploads(), intake)


def start_brief(http: TestClient, facts: str = FACTS, key: str | None = None) -> str:
    """Send the brief form; the run id the console sends the browser to."""
    response = http.post(
        "/console/briefs",
        data={
            "facts": facts,
            "template": "initial-petition-credit-listing",
            "form_key": key or uuid.uuid4().hex,
        },
    )
    assert response.status_code == 303, response.text
    return str(response.headers["location"]).removeprefix("/console/runs/")


def test_login_opens_a_session_in_an_httponly_strict_cookie_scoped_to_the_console() -> None:
    f = firm()
    http = f.browser()

    form = http.get("/console/login")
    wrong = http.post("/console/login", data={"username": "associado", "password": "chute"})
    right = http.post(
        "/console/login", data={"username": "associado", "password": "associado-demo"}
    )
    inbox = http.get("/console/approvals")

    assert form.status_code == 200 and "Entrar no console" in form.text
    assert wrong.status_code == 401
    assert "Usuário ou senha incorretos." in wrong.text
    assert "set-cookie" not in wrong.headers
    assert (right.status_code, right.headers["location"]) == (303, "/console/approvals")
    cookie = right.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    ttl = 60 * get_settings().jwt_ttl_minutes
    for flag in ("HttpOnly", "Path=/console", "SameSite=strict", f"Max-Age={ttl}"):
        assert flag in cookie
    assert "Secure" not in cookie  # plain http here; https or prod marks it Secure
    assert inbox.status_code == 200
    assert "Rafael Moreira" in inbox.text and "Associado" in inbox.text
    logins = [(e.actor, e.outcome) for e in f.events() if e.resource == "POST /console/login"]
    assert logins == [(None, "denied"), (ASSOCIADO.id, "ok")]
    for event in f.events():
        assert b"chute" not in canonical(event) and b"associado-demo" not in canonical(event)


def test_without_a_session_a_page_goes_to_the_login_and_htmx_gets_a_redirect_header() -> None:
    f = firm()
    http = f.browser()

    page = http.get("/console/approvals")
    fragment = http.get("/console/approvals/rows", headers=HX)

    assert (page.status_code, page.headers["location"]) == (303, "/console/login")
    assert fragment.status_code == 401
    assert fragment.headers["HX-Redirect"] == "/console/login"


def test_an_expired_session_says_so_on_the_login_page() -> None:
    f = firm()
    now = datetime.now(UTC)
    claims = {
        "iss": ISSUER,
        "sub": ASSOCIADO.id,
        "name": ASSOCIADO.name,
        "role": ASSOCIADO.role.value,
        "iat": now - timedelta(hours=1),
        "exp": now - timedelta(minutes=1),
    }
    expired = jwt.encode(claims, signing_key(), algorithm=ALGORITHM)

    old = f.browser(token=expired).get("/console/approvals")
    forged = f.browser(token="nao-e-um-token").get("/console/approvals")
    login = f.browser().get(old.headers["location"])

    assert (old.status_code, old.headers["location"]) == (303, "/console/login?expirou=1")
    assert forged.headers["location"] == "/console/login"
    assert "A sessão expirou. Entre de novo." in login.text


def test_logout_drops_the_session_cookie() -> None:
    out = firm().browser(ASSOCIADO).post("/console/logout")

    assert (out.status_code, out.headers["location"]) == (303, "/console/login")
    assert out.headers["set-cookie"].startswith(f"{SESSION_COOKIE}=")
    assert "Max-Age=0" in out.headers["set-cookie"]
    assert "Path=/console" in out.headers["set-cookie"]


@pytest.mark.parametrize("role", [Role.ESTAGIARIO, Role.CONTROLADORIA, Role.DPO, Role.TI])
def test_roles_that_do_not_draft_get_a_page_that_says_so(role: Role) -> None:
    f = firm()
    run_id = start_brief(f.browser(ASSOCIADO))
    approval_id = f.pending().id
    http = f.browser(User(id=f"u-{role}", name="Pessoa Fictícia", role=role))

    pages = [
        http.get("/console/approvals"),
        http.get(f"/console/approvals/{approval_id}"),
        http.get(f"/console/runs/{run_id}"),
        http.get("/console/briefs/new"),
        http.get("/console/contracts/new"),
    ]
    decided = http.post(
        f"/console/approvals/{approval_id}/decision", data={"action": "approve"}, headers=HX
    )

    assert [p.status_code for p in pages] == [403] * 5
    assert all("Esta tela não é do seu papel" in p.text for p in pages)
    assert decided.status_code == 403
    assert decided.headers["HX-Retarget"] == "#avisos"
    assert f.pending().decision is None


def test_an_associado_sees_only_their_own_drafts_and_the_socia_sees_the_whole_firm() -> None:
    f = firm()
    start_brief(f.browser(ASSOCIADO))
    approval_id = f.pending().id
    other, socia = f.browser(OUTRO), f.browser(SOCIA)

    others_inbox = other.get("/console/approvals")
    hidden = other.get(f"/console/approvals/{approval_id}")
    unknown = other.get(f"/console/approvals/{uuid.uuid4()}")
    malformed = other.get("/console/approvals/123.456.789-09")
    firm_inbox = socia.get("/console/approvals")

    assert "Os rascunhos das execuções que você pediu." in others_inbox.text
    assert "Nada esperando a sua decisão" in others_inbox.text
    assert hidden.status_code == unknown.status_code == malformed.status_code == 404
    assert "Aprovação não encontrada" in hidden.text
    assert hidden.text == unknown.text  # nothing tells another's draft from no draft
    assert "123.456.789-09" not in malformed.text
    assert "Os rascunhos de todo o escritório." in firm_inbox.text
    assert f'href="/console/approvals/{approval_id}"' in firm_inbox.text
    assert "Rafael Moreira" in firm_inbox.text  # who asked for it, by name


def test_a_draft_is_shown_as_markdown_with_its_html_escaped() -> None:
    f = firm()
    facts = "**Fatos** fictícios <script>alert('x')</script> [veja](javascript:alert(1))"
    start_brief(f.browser(ASSOCIADO), facts)

    page = f.browser(ASSOCIADO).get(f"/console/approvals/{f.pending().id}")

    assert page.status_code == 200
    assert "<strong>Fatos</strong>" in page.text
    assert "&lt;script&gt;" in page.text and "<script>alert" not in page.text
    assert 'href="javascript:' not in page.text
    assert '<p class="carimbo">Minuta</p>' in page.text


def test_a_brief_goes_from_the_form_to_an_approved_docx_in_the_console() -> None:
    """ADR 0012: the brief stops at the interrupt, shows up in the inbox, is edited and approved
    in the console, and the thread resumes with the lawyer's text."""
    f = firm()
    http = f.browser(ASSOCIADO)

    form = http.get("/console/briefs/new")
    key = re.search(r'name="form_key" value="(\w+)"', form.text)
    assert key is not None
    started = http.post(
        "/console/briefs",
        data={
            "facts": FACTS,
            "template": "initial-petition-product-defect",
            "form_key": key.group(1),
        },
    )
    run_id = started.headers["location"].removeprefix("/console/runs/")
    to_draft = http.get(started.headers["location"])
    approval = f.pending()
    inbox = http.get("/console/approvals")
    sheet = http.get(f"/console/approvals/{approval.id}")
    editor = http.get(f"/console/approvals/{approval.id}/edit", headers=HX)
    edited = f"Rascunho: {FACTS}\nPede a devolução em dobro da tarifa."
    decided = http.post(
        f"/console/approvals/{approval.id}/decision",
        data={"action": "edit", "text": edited, "comment": "Faltava o pedido."},
        headers=HX,
    )
    docx = http.get(f"/console/approvals/{approval.id}/docx")
    back = http.get(f"/console/runs/{run_id}")  # the browser's back button after deciding

    run = f.store.run(run_id)
    assert started.status_code == 303 and run is not None
    assert (run.input["template"], run.input["requested_by"]) == (
        "initial-petition-product-defect",
        ASSOCIADO.id,
    )
    assert (to_draft.status_code, to_draft.headers["location"]) == (
        303,
        f"/console/approvals/{approval.id}",
    )
    assert f'href="/console/approvals/{approval.id}"' in inbox.text
    assert "Minuta" in sheet.text and f"Rascunho: {FACTS}" in sheet.text
    assert editor.status_code == 200 and "<html" not in editor.text
    assert f"Rascunho: {FACTS}</textarea>" in editor.text

    assert decided.status_code == 200
    assert "<html" not in decided.text and 'id="aprovacao"' in decided.text
    assert "Aprovada com edição" in decided.text
    assert '<p class="mudou"><ins>Pede a devolução em dobro da tarifa.</ins></p>' in decided.text
    assert f"Rascunho: {FACTS}" in decided.text  # the whole text, not only what changed
    assert "Faltava o pedido." in decided.text
    assert "Minuta" not in decided.text
    final = f.store.run(run_id)
    assert final is not None and final.status is RunStatus.FINALIZED
    assert final.result == {"text": edited}  # the thread resumed with the lawyer's text
    [event] = [e for e in f.events() if e.action == DECISION_EVENT]
    assert (event.actor, event.details["action"]) == (ASSOCIADO.id, "edit")
    requests = [e.resource for e in f.events() if e.action == "http.request"]
    assert "POST /console/approvals/{approval_id}/decision" in requests
    assert "<h1>Pedido de peça</h1>" in back.text
    to_decision = f'<a class="botao" href="/console/approvals/{approval.id}">Ver a decisão</a>'
    assert to_decision in back.text

    assert docx.status_code == 200
    assert docx.headers["content-disposition"] == (
        f'attachment; filename="ementa-{approval.id}.docx"'
    )
    document = Docx(BytesIO(docx.content))
    text = "\n".join(p.text for p in document.paragraphs)
    header = "\n".join(p.text for s in document.sections for p in s.header.paragraphs)
    assert "Pede a devolução em dobro da tarifa." in text
    assert f"Aprovado por {ASSOCIADO.name} em " in header


def test_a_second_decision_is_refused_in_the_alert_area() -> None:
    f = firm()
    http = f.browser(ASSOCIADO)
    start_brief(http)
    approval_id = f.pending().id
    http.post(
        f"/console/approvals/{approval_id}/decision",
        data={"action": "reject", "comment": "Refazer."},
        headers=HX,
    )

    again = http.post(
        f"/console/approvals/{approval_id}/decision", data={"action": "approve"}, headers=HX
    )
    editor = http.get(f"/console/approvals/{approval_id}/edit", headers=HX)
    page = http.get(f"/console/approvals/{approval_id}")

    assert again.status_code == 409
    assert (again.headers["HX-Retarget"], again.headers["HX-Reswap"]) == ("#avisos", "innerHTML")
    assert "Esta aprovação já foi decidida" in again.text and "rejeitada" in again.text
    assert editor.status_code == 409
    assert "Rejeitada: nada foi publicado." in page.text
    assert 'name="action"' not in page.text  # nothing left to decide
    assert "Refazer." in page.text
    assert len([e for e in f.events() if e.action == DECISION_EVENT]) == 1


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"action": "edit", "text": "  "}, "A edição precisa do texto editado."),
        ({"action": "aprovar"}, "Escolha aprovar, editar ou rejeitar."),
    ],
    ids=["edit-blank", "unknown-action"],
)
def test_a_decision_out_of_shape_comes_back_as_an_alert(data: dict[str, str], message: str) -> None:
    f = firm()
    http = f.browser(ASSOCIADO)
    start_brief(http)

    response = http.post(f"/console/approvals/{f.pending().id}/decision", data=data, headers=HX)

    assert response.status_code == 422
    assert response.headers["HX-Retarget"] == "#avisos"
    assert message in response.text
    assert f.pending().decision is None


def test_with_the_queue_down_the_decision_is_kept_and_the_same_one_again_resumes() -> None:
    f = firm()
    http = f.browser(ASSOCIADO)
    run_id = start_brief(http)
    approval_id = f.pending().id
    f.queue.down = True

    down = http.post(
        f"/console/approvals/{approval_id}/decision", data={"action": "approve"}, headers=HX
    )
    f.queue.down = False
    again = http.post(
        f"/console/approvals/{approval_id}/decision", data={"action": "approve"}, headers=HX
    )

    assert down.status_code == 503
    assert "A fila está fora do ar" in down.text
    assert again.status_code == 200 and "Aprovada" in again.text
    run = f.store.run(run_id)
    assert run is not None and run.status is RunStatus.FINALIZED


def test_the_run_page_follows_the_run_and_opens_the_draft_when_it_is_ready() -> None:
    f = firm()
    http = f.browser(ASSOCIADO)
    f.queue.held = True
    run_id = start_brief(http)

    queued = http.get(f"/console/runs/{run_id}")
    polled = http.get(f"/console/runs/{run_id}/panel?passos=1", headers=HX)
    f.queue.release()
    ready = http.get(f"/console/runs/{run_id}/panel?passos=1", headers=HX)

    assert queued.status_code == 200
    assert '<li class="agora" aria-current="step">Na fila</li>' in queued.text
    assert f'hx-get="/console/runs/{run_id}/panel?passos=1"' in queued.text
    assert polled.status_code == 200 and "<html" not in polled.text
    assert ready.headers["HX-Redirect"] == f"/console/approvals/{f.pending().id}"
    resources = [e.resource for e in f.events()]
    assert "GET /console/runs/{run_id}" in resources
    assert "GET /console/runs/{run_id}/panel" not in resources  # polling stays out of the trail


@pytest.mark.parametrize(
    ("status", "steps", "following"),
    [
        (
            RunStatus.RUNNING,
            [
                "<h1>Preparando a peça</h1>",
                "O rascunho abre aqui quando ficar pronto.",
                '<li class="feito">Na fila</li>',
                '<li class="agora" aria-current="step">O agente prepara o rascunho</li>',
            ],
            True,
        ),
        (
            RunStatus.FAILED,
            [
                "<h1>Pedido de peça</h1>",
                '<li class="feito">Na fila</li>',
                '<li class="falhou">O agente prepara o rascunho</li>',
                "A execução falhou",
                "O agente parou antes de entregar o rascunho.",
                "Detalhe técnico: <code>ModelUnavailableError after 5 tries</code>",
            ],
            False,
        ),
        (
            RunStatus.FINALIZED,
            [
                "<h1>Pedido de peça</h1>",
                '<li class="feito">Rascunho pronto para a sua decisão</li>',
                "Esta execução já terminou",
            ],
            False,
        ),
    ],
    ids=["running", "failed", "finalized"],
)
def test_the_steps_show_where_the_run_is(
    status: RunStatus, steps: list[str], following: bool
) -> None:
    f = firm()
    http = f.browser(ASSOCIADO)
    f.queue.held = True
    run_id = start_brief(http)
    f.store.update_run(run_id, status, error="ModelUnavailableError after 5 tries")

    page = http.get(f"/console/runs/{run_id}")

    assert page.status_code == 200
    for step in steps:
        assert step in page.text
    assert ("hx-trigger" in page.text) is following
    assert ("ficar pronto" in page.text) is following  # a finished run waits for nothing


def test_a_contract_upload_starts_a_review_and_rules_only_goes_with_it() -> None:
    f = firm()
    http = f.browser(ASSOCIADO)

    form = http.get("/console/contracts/new")
    only_rules = http.post(
        "/console/contracts",
        files={"file": ("contrato.md", CONTRACT.encode(), "text/markdown")},
        data={"rules_only": "on", "form_key": "a1"},
    )
    with_model = http.post(
        "/console/contracts",
        files={"file": ("outro.md", (CONTRACT + "Outra via.\n").encode(), "text/markdown")},
        data={"form_key": "b2"},
    )

    assert 'type="checkbox" checked' in form.text  # rules only by default: no model, no cost
    assert only_rules.status_code == with_model.status_code == 303
    runs = [
        f.store.run(r.headers["location"].removeprefix("/console/runs/"))
        for r in (only_rules, with_model)
    ]
    first, second = runs
    assert first is not None and second is not None
    assert (first.agent, second.agent) == ("contract_review", "contract_review")
    assert first.input["rules_only"] is True
    assert "rules_only" not in second.input
    assert {first.input["document_id"], second.input["document_id"]} == set(f.uploads.documents)
    assert all(d.owner_id == ASSOCIADO.id for d in f.uploads.documents.values())


@pytest.mark.parametrize(
    ("upload", "message"),
    [
        (("vazio.md", b"", "text/markdown"), "O arquivo está vazio ou não tem texto."),
        (("foto.png", b"\x89PNG\r\n", "image/png"), "Envie um arquivo .md, .txt ou um PDF"),
        (None, "Escolha o arquivo do contrato."),
    ],
    ids=["empty", "unsupported", "missing"],
)
def test_a_file_that_cannot_be_reviewed_comes_back_with_the_reason(
    upload: tuple[str, bytes, str] | None, message: str
) -> None:
    f = firm()

    response = f.browser(ASSOCIADO).post(
        "/console/contracts",
        files={"file": upload} if upload else None,
        data={"rules_only": "on", "form_key": "c3"},
    )

    assert response.status_code == 422
    assert message in response.text
    assert 'type="checkbox" checked' in response.text  # the choice is kept
    assert f.store.runs == {} and f.uploads.documents == {}


def test_a_brief_without_facts_comes_back_with_what_was_chosen() -> None:
    f = firm()

    response = f.browser(ASSOCIADO).post(
        "/console/briefs",
        data={"facts": "   ", "template": "initial-petition-product-defect", "form_key": "d4"},
    )

    assert response.status_code == 422
    assert "Conte os fatos do caso" in response.text
    assert '<option value="initial-petition-product-defect" selected>' in response.text
    assert 'value="d4"' in response.text
    assert f.store.runs == {}


def test_the_same_form_sent_twice_starts_one_run() -> None:
    f = firm()
    http = f.browser(ASSOCIADO)

    first = start_brief(http, key="e5")
    again = start_brief(http, key="e5")
    reused = http.post(
        "/console/briefs",
        data={
            "facts": "Outros fatos fictícios.",
            "template": "initial-petition-credit-listing",
            "form_key": "e5",
        },
    )

    assert first == again and len(f.store.runs) == 1
    assert reused.status_code == 422
    assert "Este formulário já foi enviado com outro conteúdo." in reused.text
    assert 'value="e5"' not in reused.text  # a new key for what was typed now


def test_pages_forbid_framing_and_caching_and_static_files_are_cached_and_not_audited() -> None:
    f = firm()
    http = f.browser(ASSOCIADO)

    page = http.get("/console/approvals")
    css = http.get("/console/static/console.css")
    script = http.get("/console/static/htmx.min.js")
    health = http.get("/healthz")

    assert page.headers["content-security-policy"] == CSP
    assert (page.headers["x-frame-options"], page.headers["cache-control"]) == ("DENY", "no-store")
    assert css.status_code == script.status_code == 200
    assert css.headers["cache-control"] == "public, max-age=3600"
    assert "content-security-policy" not in css.headers
    assert page.headers["x-content-type-options"] == css.headers["x-content-type-options"]
    assert css.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in health.headers
    assert [e.resource for e in f.events()] == ["GET /console/approvals"]


def test_tracked_changes_mark_the_words_that_went_out_and_came_in() -> None:
    draft = "# Pedidos\n\n1. danos morais de R$ 10.000,00;\n2. custas.\nLinha tirada."
    final = "# Pedidos\n\n1. danos morais de R$ 15.000,00;\n2. custas.\n3. honorários de 20%."

    changes = tracked_changes(draft, final)

    assert [(p.text, [(x.kind, x.text) for x in p.pieces]) for p in changes] == [
        ("# Pedidos\n", []),
        (
            "1. danos morais de R$ 15.000,00;",
            [
                ("same", "1. danos morais de R$ "),
                ("removed", "10.000,00;"),
                ("added", "15.000,00;"),
            ],
        ),
        ("2. custas.", []),
        ("", [("removed", "Linha tirada.")]),
        ("3. honorários de 20%.", [("added", "3. honorários de 20%.")]),
    ]


def test_the_trace_link_opens_tempo_on_the_spans_of_the_run() -> None:
    run_id = str(uuid.uuid4())

    url = trace_url(run_id)

    assert url.startswith(get_settings().grafana_url.rstrip("/") + "/explore?")
    [panes] = parse_qs(urlsplit(url).query)["panes"]
    [query] = json.loads(panes)["run"]["queries"]
    assert query["query"] == f'{{ span.gen_ai.conversation.id = "{run_id}" }}'
    assert query["datasource"] == {"type": "tempo", "uid": "tempo"}


def test_dates_are_shown_in_brasilia_time() -> None:
    assert when(datetime(2026, 12, 11, 15, 5, tzinfo=UTC)) == "11/12/2026 às 12:05"
    assert when(None) == ""
