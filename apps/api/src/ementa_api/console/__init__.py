"""The lawyers' console (F4, ADR 0012): the approvals inbox, a draft with the lawyer's changes
and the run behind it, and the forms that start a brief or a contract review.

Pages are rendered on the server with Jinja2, autoescaped; HTMX swaps the parts that change
(deciding, editing, paging through the inbox, following a run) with no JavaScript build. The
console has no rules of its own. A page is open to a role when the permission matrix grants the
REST route it stands for, and it calls what that route calls: the same `Drafting` desk, the same
check that hides another lawyer's runs (`may_decide`), the same decision with its audit event.

The session is the API's own JWT in an httponly, SameSite=Strict cookie scoped to /console:
scripts on the page cannot read it, and a page on another site cannot make the browser send it.
It lasts `jwt_ttl_minutes`, like a token from POST /v1/auth/token.
"""

import asyncio
import json
import re
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path
from typing import Annotated, Any, Protocol
from urllib.parse import quote

import jwt
from fastapi import APIRouter, Depends, FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup
from pydantic import ValidationError
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ementa.agents.brief_drafting import export_docx
from ementa.documents import MAX_BYTES, DocumentRejectedError, Upload
from ementa.domain.access import (
    APPROVAL_DOCX_ROUTE,
    APPROVAL_ROUTE,
    APPROVALS_ROUTE,
    BRIEFS_ROUTE,
    CONTRACT_REVIEW_ROUTE,
    DECIDE_ROUTE,
    DOCUMENTS_ROUTE,
    can_call_route,
    decides_every_run,
    may_decide,
)
from ementa.users import FirmUser
from ementa_api.approvals import (
    BRIEF_DRAFTING,
    CONTRACT_REVIEW,
    DOCX,
    BriefRequest,
    DecisionIn,
    Drafting,
)
from ementa_api.auth import Role, User, create_access_token, user_from_token
from ementa_api.documents import Intake
from ementa_kit.config import Environment, get_settings
from ementa_kit.hitl import ApprovalDecision
from ementa_kit.hitl.runner import (
    AlreadyDecidedError,
    IdempotencyKeyReusedError,
    UnknownAgentError,
)
from ementa_kit.hitl.store import FINISHED, Approval, ApprovalStatus, Run, RunStatus
from ementa_kit.jobs import QueueUnavailableError

PREFIX = "/console"
SESSION_COOKIE = "ementa_session"
PAGE_SIZE = 25
POLL = "every 2s"
HERE = Path(__file__).parent
BRT = timezone(timedelta(hours=-3), "BRT")  # Brasília time, without daylight saving since 2019

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; object-src 'none'"
)

AGENT_LABELS = {BRIEF_DRAFTING: "Peça", CONTRACT_REVIEW: "Contrato"}
KIND_LABELS = {"brief": "Petição", "contract_report": "Relatório de contrato"}
APPROVAL_LABELS = {
    ApprovalStatus.PENDING: "Pendente",
    ApprovalStatus.APPROVED: "Aprovada",
    ApprovalStatus.EDITED: "Aprovada com edição",
    ApprovalStatus.REJECTED: "Rejeitada",
}
TABS = (
    (ApprovalStatus.PENDING, "Pendentes"),
    (ApprovalStatus.APPROVED, "Aprovadas"),
    (ApprovalStatus.EDITED, "Editadas"),
    (ApprovalStatus.REJECTED, "Rejeitadas"),
)
RUN_LABELS = {
    RunStatus.QUEUED: "Na fila",
    RunStatus.RUNNING: "O agente está trabalhando",
    RunStatus.AWAITING_APPROVAL: "Aguardando a sua aprovação",
    RunStatus.FINALIZED: "Finalizada",
    RunStatus.REJECTED: "Encerrada sem publicar",
    RunStatus.FAILED: "Falhou",
}
ROLE_LABELS = {
    Role.SOCIA: "Sócia",
    Role.ASSOCIADO: "Associado",
    Role.ESTAGIARIO: "Estagiário",
    Role.CONTROLADORIA: "Controladoria",
    Role.DPO: "DPO",
    Role.TI: "TI",
}
CLASS_LABELS = {"public": "Público", "restricted": "Restrito", "secret": "Sigiloso"}
BRIEF_TEMPLATES = (
    ("initial-petition-credit-listing", "Negativação indevida"),
    ("initial-petition-product-defect", "Vício do produto"),
)
REJECTED_FILE = {
    "empty": "O arquivo está vazio ou não tem texto.",
    "too_large": f"O arquivo passa de {MAX_BYTES // (1024 * 1024)} MiB.",
    "unsupported": "Envie um arquivo .md, .txt ou um PDF com texto.",
    "unreadable": "Não deu para ler o arquivo. Um PDF precisa ter camada de texto.",
    "missing": "Escolha o arquivo do contrato.",
}

templates = Jinja2Templates(directory=HERE / "templates")
_markdown = MarkdownIt("commonmark", {"html": False}).enable("table")


class Directory(Protocol):
    """The firm's users, as the console needs them: login and the names on the pages."""

    def authenticate(self, username: str, password: str) -> FirmUser | None: ...

    def names(self, user_ids: Collection[str]) -> dict[str, str]: ...


class LoginRequired(Exception):
    """No session, or one that is no longer valid: the browser goes to the login page."""

    def __init__(self, expired: bool = False) -> None:
        super().__init__("login required")
        self.expired = expired


class PageError(Exception):
    """A request the console turns down with a page that says why, not a JSON problem."""

    def __init__(self, status: int, title: str, detail: str) -> None:
        super().__init__(title)
        self.status = status
        self.title = title
        self.detail = detail


WORDS = re.compile(r"\s+|\S+")
SAME_LINE = 0.5  # how alike two lines must be to show one as an edit of the other


@dataclass(frozen=True)
class Piece:
    kind: str  # "same", "removed" or "added"
    text: str


@dataclass(frozen=True)
class Passage:
    """A stretch of the final text: lines nobody touched (no `pieces`), shown as Markdown, or
    one changed line, shown as its pieces."""

    text: str
    pieces: tuple[Piece, ...] = ()


def tracked_changes(draft: str, final: str) -> list[Passage]:
    """The whole final text, marked the way a word processor tracks changes: each changed line
    shows the words that went out struck through and the words that came in underlined. A line
    too different from the one it replaced shows as one line out and another in."""
    before, after = draft.splitlines(), final.splitlines()
    passages: list[Passage] = []
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            passages.append(Passage("\n".join(after[j1:j2])))
            continue
        old, new = before[i1:i2], after[j1:j2]
        for n in range(max(len(old), len(new))):
            out, came = (old[n] if n < len(old) else ""), (new[n] if n < len(new) else "")
            if out and came and SequenceMatcher(None, out, came).ratio() < SAME_LINE:
                passages += [Passage("", _words(out, "")), Passage(came, _words("", came))]
            else:
                passages.append(Passage(came, _words(out, came)))
    return [p for p in passages if p.text or p.pieces]


def _words(out: str, came: str) -> tuple[Piece, ...]:
    """The words of a changed line: kept, gone and new, in reading order."""
    if not out.strip() and not came.strip():
        return ()
    old, new = WORDS.findall(out), WORDS.findall(came)
    pieces: list[Piece] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            pieces.append(Piece("same", "".join(new[j1:j2])))
            continue
        if i2 > i1:
            pieces.append(Piece("removed", "".join(old[i1:i2])))
        if j2 > j1:
            pieces.append(Piece("added", "".join(new[j1:j2])))
    return tuple(pieces)


def render_markdown(text: str) -> Markup:
    """Markdown from a draft as HTML. Raw HTML in the text is escaped, not rendered, and links
    with a script scheme are dropped: the draft came from a model and a lawyer."""
    return Markup(_markdown.render(text))


def when(moment: datetime | None) -> str:
    if moment is None:
        return ""
    return moment.astimezone(BRT).strftime("%d/%m/%Y às %H:%M")


@cache
def icon(name: str) -> Markup:
    """An icon of the Phosphor set (MIT), inline so it takes the text color."""
    svg = (HERE / "static" / "icons" / f"{name}.svg").read_text(encoding="utf-8")
    return Markup(svg.replace("<svg ", '<svg class="icon" aria-hidden="true" ', 1))


def trace_url(run_id: str) -> str:
    """Grafana Explore on Tempo with the traces of a run: every span of an agent run carries
    the run id as `gen_ai.conversation.id`."""
    query = f'{{ span.gen_ai.conversation.id = "{run_id}" }}'
    panes = {
        "run": {
            "datasource": "tempo",
            "queries": [
                {
                    "refId": "A",
                    "datasource": {"type": "tempo", "uid": "tempo"},
                    "queryType": "traceql",
                    "query": query,
                    "limit": 20,
                }
            ],
            "range": {"from": "now-7d", "to": "now"},
        }
    }
    base = get_settings().grafana_url.rstrip("/")
    encoded = quote(json.dumps(panes, separators=(",", ":")), safe="")
    return f"{base}/explore?schemaVersion=1&orgId=1&panes={encoded}"


templates.env.filters["when"] = when
templates.env.filters["markdown"] = render_markdown
templates.env.globals.update(
    icon=icon,
    agent_labels=AGENT_LABELS,
    kind_labels=KIND_LABELS,
    approval_labels=APPROVAL_LABELS,
    run_labels=RUN_LABELS,
    role_labels=ROLE_LABELS,
    class_labels=CLASS_LABELS,
    tabs=TABS,
    poll=POLL,
)


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def session_user(request: Request) -> User:
    """The lawyer of the session cookie; kept in `request.state.user` for the audit trail."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise LoginRequired()
    try:
        user = user_from_token(token)
    except jwt.ExpiredSignatureError:
        raise LoginRequired(expired=True) from None
    except (jwt.InvalidTokenError, ValueError):
        raise LoginRequired() from None
    request.state.user = user
    return user


def granted(*routes: str) -> Callable[[User], User]:
    """The session user, when the matrix grants their role every REST route the page stands
    for; a page that says so otherwise."""

    def check(user: Annotated[User, Depends(session_user)]) -> User:
        if not all(can_call_route(user.role, route) for route in routes):
            raise PageError(
                403,
                "Esta tela não é do seu papel",
                "A caixa de aprovações e os pedidos de peça e de revisão são da sócia e dos "
                "associados. Os outros papéis usam a pesquisa pela API e pelo MCP.",
            )
        return user

    return check


def nav(user: User) -> dict[str, bool]:
    return {
        "inbox": can_call_route(user.role, APPROVALS_ROUTE),
        "brief": can_call_route(user.role, BRIEFS_ROUTE),
        "contract": can_call_route(user.role, CONTRACT_REVIEW_ROUTE)
        and can_call_route(user.role, DOCUMENTS_ROUTE),
    }


def page(
    request: Request,
    name: str,
    context: Mapping[str, Any],
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HTMLResponse:
    user = getattr(request.state, "user", None)
    full = {"user": user, "nav": nav(user) if isinstance(user, User) else {}, **context}
    response = templates.TemplateResponse(request, name, full, status_code=status)
    for key, value in (headers or {}).items():
        response.headers[key] = value
    return response


def alert(request: Request, title: str, detail: str, status: int) -> HTMLResponse:
    """A message for a request HTMX sent: it lands in the page's alert area, whatever the form
    targeted, and keeps its status (htmx swaps 403, 404, 409, 422 and 503; see base.html)."""
    headers = {"HX-Retarget": "#avisos", "HX-Reswap": "innerHTML"}
    return page(request, "_alert.html", {"title": title, "detail": detail}, status, headers)


def _not_found(what: str) -> PageError:
    return PageError(404, f"{what} não encontrada", "Ela não existe ou não é de uma execução sua.")


def _uuid(value: str, what: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise _not_found(what) from None


async def _visible_approval(desk: Drafting, approval_id: str, user: User) -> Approval:
    approval = await asyncio.to_thread(desk.approval, _uuid(approval_id, "Aprovação"))
    if approval is None or not may_decide(user.role, user.id, approval.requested_by):
        raise _not_found("Aprovação")
    return approval


async def _visible_run(desk: Drafting, run_id: str, user: User) -> Run:
    run = await asyncio.to_thread(desk.run, _uuid(run_id, "Execução"))
    if run is None or not may_decide(user.role, user.id, run.requested_by):
        raise _not_found("Execução")
    return run


def _form_key() -> str:
    """One per form shown: sent back as the Idempotency-Key, so a double submit starts one run."""
    return uuid.uuid4().hex


class ConsoleHeaders:
    """Security headers on every console response. Pure ASGI, like the audit middleware."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == PREFIX or path.startswith(PREFIX + "/")):
            await self.app(scope, receive, send)
            return
        static = path.startswith(PREFIX + "/static/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "same-origin"
                if static:
                    headers["Cache-Control"] = "public, max-age=3600"
                else:
                    headers["Content-Security-Policy"] = CSP
                    headers["X-Frame-Options"] = "DENY"
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_headers)


def install_console(
    app: FastAPI,
    drafting: Callable[[], Drafting],
    documents: Callable[[], Intake],
    directory: Callable[[], Directory],
) -> None:
    """Mount the console on `app`: routes under /console, static files, error pages, headers."""
    app.include_router(console_router(drafting, documents, directory))
    app.mount(f"{PREFIX}/static", StaticFiles(directory=HERE / "static"), name="console-static")
    app.add_middleware(ConsoleHeaders)

    async def to_login(request: Request, exc: Exception) -> Response:
        expired = isinstance(exc, LoginRequired) and exc.expired
        target = f"{PREFIX}/login" + ("?expirou=1" if expired else "")
        if is_htmx(request):
            return Response(status_code=401, headers={"HX-Redirect": target})
        return RedirectResponse(target, status_code=303)

    async def error_page(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, PageError)
        if is_htmx(request):
            return alert(request, exc.title, exc.detail, exc.status)
        return page(request, "error.html", {"title": exc.title, "detail": exc.detail}, exc.status)

    app.add_exception_handler(LoginRequired, to_login)
    app.add_exception_handler(PageError, error_page)


def console_router(
    drafting: Callable[[], Drafting],
    documents: Callable[[], Intake],
    directory: Callable[[], Directory],
) -> APIRouter:
    router = APIRouter(prefix=PREFIX, include_in_schema=False, default_response_class=HTMLResponse)

    async def names(user_ids: Collection[str]) -> dict[str, str]:
        if not user_ids:
            return {}
        return await asyncio.to_thread(directory().names, set(user_ids))

    async def approval_view(approval: Approval, user: User) -> dict[str, Any]:
        desk = drafting()
        run = await asyncio.to_thread(desk.run, approval.thread_id)
        decision = approval.decision
        people = await names(
            {approval.requested_by, *([decision.decided_by] if decision is not None else [])}
        )
        return {
            "approval": approval,
            "run": run,
            "requested_by": people.get(approval.requested_by, approval.requested_by),
            "decided_by": people.get(decision.decided_by, decision.decided_by)
            if decision is not None
            else None,
            "changes": tracked_changes(approval.request.draft, approval.final_text)
            if approval.status is ApprovalStatus.EDITED and approval.final_text is not None
            else None,
            "may_decide": approval.status is ApprovalStatus.PENDING
            and can_call_route(user.role, DECIDE_ROUTE),
            "trace_url": trace_url(approval.thread_id),
            "following": _following(run),
        }

    @router.get("")
    def home() -> RedirectResponse:
        return RedirectResponse(f"{PREFIX}/approvals", status_code=303)

    @router.get("/login")
    def login_form(request: Request, expirou: bool = False) -> HTMLResponse:
        settings = get_settings()
        return page(
            request,
            "login.html",
            {
                "notice": "A sessão expirou. Entre de novo." if expirou else None,
                "demo": settings.env in (Environment.DEV, Environment.CI),
            },
        )

    @router.post("/login")
    async def login(
        request: Request,
        username: Annotated[str, Form(max_length=150)],
        password: Annotated[str, Form(max_length=1024)],
    ) -> Response:
        found = await asyncio.to_thread(directory().authenticate, username.strip(), password)
        settings = get_settings()
        if found is None:
            return page(
                request,
                "login.html",
                {
                    "error": "Usuário ou senha incorretos.",
                    "username": username,
                    "demo": settings.env in (Environment.DEV, Environment.CI),
                },
                status=401,
            )
        user = User(id=found.id, name=found.name, role=found.role)
        request.state.user = user  # the audit event of this login names who logged in
        response = RedirectResponse(f"{PREFIX}/approvals", status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            create_access_token(user),
            max_age=60 * settings.jwt_ttl_minutes,
            path=PREFIX,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https" or settings.is_prod,
        )
        return response

    @router.post("/logout")
    def logout() -> RedirectResponse:
        response = RedirectResponse(f"{PREFIX}/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path=PREFIX, httponly=True, samesite="strict")
        return response

    async def inbox_page(
        user: User, status: ApprovalStatus, cursor: str | None
    ) -> tuple[list[Approval], str | None, dict[str, str]]:
        scope = None if decides_every_run(user.role) else user.id
        after = cursor if cursor and _is_uuid(cursor) else None
        found = await asyncio.to_thread(
            drafting().approvals, status, requested_by=scope, after=after, limit=PAGE_SIZE + 1
        )
        items = found[:PAGE_SIZE]
        more = items[-1].id if len(found) > PAGE_SIZE else None
        return items, more, await names({a.requested_by for a in items})

    @router.get("/approvals")
    async def inbox(
        request: Request,
        user: Annotated[User, Depends(granted(APPROVALS_ROUTE))],
        status: ApprovalStatus = ApprovalStatus.PENDING,
    ) -> HTMLResponse:
        items, more, people = await inbox_page(user, status, None)
        return page(
            request,
            "inbox.html",
            {
                "status": status,
                "items": items,
                "next_cursor": more,
                "people": people,
                "everyone": decides_every_run(user.role),
            },
        )

    @router.get("/approvals/rows")
    async def inbox_rows(
        request: Request,
        user: Annotated[User, Depends(granted(APPROVALS_ROUTE))],
        status: ApprovalStatus = ApprovalStatus.PENDING,
        cursor: str | None = None,
    ) -> HTMLResponse:
        items, more, people = await inbox_page(user, status, cursor)
        return page(
            request,
            "_inbox_rows.html",
            {"status": status, "items": items, "next_cursor": more, "people": people},
        )

    @router.get("/approvals/{approval_id}")
    async def approval_page(
        request: Request,
        approval_id: str,
        user: Annotated[User, Depends(granted(APPROVAL_ROUTE))],
    ) -> HTMLResponse:
        approval = await _visible_approval(drafting(), approval_id, user)
        return page(request, "approval.html", await approval_view(approval, user))

    @router.get("/approvals/{approval_id}/edit")
    async def approval_editor(
        request: Request,
        approval_id: str,
        user: Annotated[User, Depends(granted(DECIDE_ROUTE))],
    ) -> HTMLResponse:
        approval = await _visible_approval(drafting(), approval_id, user)
        if approval.status is not ApprovalStatus.PENDING:
            raise PageError(409, "Esta aprovação já foi decidida", "A decisão é definitiva.")
        return page(request, "_editor.html", {"approval": approval})

    @router.get("/approvals/{approval_id}/sheet")
    async def approval_sheet(
        request: Request,
        approval_id: str,
        user: Annotated[User, Depends(granted(APPROVAL_ROUTE))],
    ) -> HTMLResponse:
        approval = await _visible_approval(drafting(), approval_id, user)
        return page(request, "_sheet.html", await approval_view(approval, user))

    @router.post("/approvals/{approval_id}/decision")
    async def decide(
        request: Request,
        approval_id: str,
        user: Annotated[User, Depends(granted(DECIDE_ROUTE))],
        action: Annotated[str, Form()],
        text: Annotated[str | None, Form()] = None,
        comment: Annotated[str | None, Form()] = None,
    ) -> HTMLResponse:
        desk = drafting()
        approval = await _visible_approval(desk, approval_id, user)
        try:
            body = DecisionIn.model_validate(
                {
                    "action": action,
                    "text": text if action == "edit" else None,
                    "comment": (comment or "").strip() or None,
                }
            )
        except ValidationError:
            message = (
                "A edição precisa do texto editado."
                if action == "edit"
                else "Escolha aprovar, editar ou rejeitar."
            )
            return alert(request, "Decisão incompleta", message, 422)
        decision = ApprovalDecision(
            action=body.action, text=body.text, comment=body.comment, decided_by=user.id
        )
        try:
            decided = await desk.decide(approval.id, decision)
        except AlreadyDecidedError as error:
            label = APPROVAL_LABELS[error.approval.status].lower()
            return alert(
                request,
                "Esta aprovação já foi decidida",
                f"Ela está {label}. A decisão é definitiva; recarregue a página para ver.",
                409,
            )
        except QueueUnavailableError:
            return alert(
                request,
                "A fila está fora do ar",
                "A decisão ficou gravada. Mande a mesma decisão de novo para o agente retomar.",
                503,
            )
        return page(request, "_approval.html", await approval_view(decided.approval, user))

    @router.get("/approvals/{approval_id}/docx")
    async def approval_docx(
        approval_id: str,
        user: Annotated[User, Depends(granted(APPROVAL_DOCX_ROUTE))],
    ) -> Response:
        approval = await _visible_approval(drafting(), approval_id, user)
        final = approval.final_text
        if final is not None and approval.decision is not None:
            data = export_docx(
                approval.request.title,
                final,
                approved_by=approval.decision.decided_by,
                approved_at=approval.decided_at,
            )
        else:
            data = export_docx(approval.request.title, approval.request.draft)
        name = f"ementa-{approval.id}.docx"
        return Response(
            content=data,
            media_type=DOCX,
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @router.get("/runs/{run_id}")
    async def run_page(
        request: Request,
        run_id: str,
        user: Annotated[User, Depends(granted(APPROVALS_ROUTE))],
    ) -> Response:
        desk = drafting()
        run = await _visible_run(desk, run_id, user)
        pending = await _pending(desk, run)
        if pending is not None:
            return RedirectResponse(f"{PREFIX}/approvals/{pending.id}", status_code=303)
        context = _run_view(run)
        if context["finished"]:  # the button goes to the decision, approved, edited or rejected
            context["decided"] = await asyncio.to_thread(desk.last_decided, run.id)
        return page(request, "run.html", context)

    @router.get("/runs/{run_id}/panel")
    async def run_panel(
        request: Request,
        run_id: str,
        user: Annotated[User, Depends(granted(APPROVALS_ROUTE))],
        passos: bool = False,
    ) -> Response:
        """The part of a page that follows a run: the steps on the run page (`passos`), the
        run box beside a draft otherwise."""
        desk = drafting()
        run = await _visible_run(desk, run_id, user)
        pending = await _pending(desk, run)
        if pending is not None:  # the draft is ready, or the agent drafted again after a reject
            return Response(headers={"HX-Redirect": f"{PREFIX}/approvals/{pending.id}"})
        return page(request, "_run_steps.html" if passos else "_run.html", _run_view(run))

    @router.get("/briefs/new")
    def brief_form(
        request: Request, user: Annotated[User, Depends(granted(BRIEFS_ROUTE))]
    ) -> HTMLResponse:
        return page(request, "brief_new.html", _brief_context())

    @router.post("/briefs")
    async def start_brief(
        request: Request,
        user: Annotated[User, Depends(granted(BRIEFS_ROUTE))],
        facts: Annotated[str, Form()] = "",
        template: Annotated[str, Form()] = "",
        form_key: Annotated[str, Form()] = "",
    ) -> Response:
        try:
            body = BriefRequest(facts=facts.strip(), template=template)
        except ValidationError:
            context = _brief_context(facts=facts, template=template, form_key=form_key)
            context["error"] = "Conte os fatos do caso (até 20 mil caracteres) e escolha o modelo."
            return page(request, "brief_new.html", context, status=422)
        request_body = body.model_dump(mode="json") | {"requested_by": user.id}
        context = _brief_context(facts=facts, template=template, form_key=form_key)
        return await _start(
            request, user, BRIEF_DRAFTING, request_body, form_key, "brief_new.html", context
        )

    @router.get("/contracts/new")
    def contract_form(
        request: Request,
        user: Annotated[User, Depends(granted(CONTRACT_REVIEW_ROUTE, DOCUMENTS_ROUTE))],
    ) -> HTMLResponse:
        return page(request, "contract_new.html", {"form_key": _form_key(), "rules_only": True})

    @router.post("/contracts")
    async def start_review(
        request: Request,
        user: Annotated[User, Depends(granted(CONTRACT_REVIEW_ROUTE, DOCUMENTS_ROUTE))],
        file: UploadFile | None = None,
        rules_only: Annotated[str | None, Form()] = None,
        form_key: Annotated[str, Form()] = "",
    ) -> Response:
        only_rules = rules_only is not None
        context: dict[str, Any] = {"form_key": form_key or _form_key(), "rules_only": only_rules}
        try:
            if file is None or not file.filename:
                raise DocumentRejectedError("missing", "No file was sent.")
            data = await file.read(MAX_BYTES + 1)
            upload = Upload.accept(file.filename, file.content_type, data)
        except DocumentRejectedError as error:
            context["error"] = REJECTED_FILE.get(error.reason, str(error))
            return page(request, "contract_new.html", context, status=422)
        try:
            submission = await documents().submit(upload, user.id)
        except QueueUnavailableError:
            context["error"] = "A fila está fora do ar. O arquivo ficou gravado: envie de novo."
            return page(request, "contract_new.html", context, status=503)
        review: dict[str, Any] = {"document_id": submission.document.id}
        if only_rules:
            review["rules_only"] = True
        return await _start(
            request, user, CONTRACT_REVIEW, review, form_key, "contract_new.html", context
        )

    async def _start(
        request: Request,
        user: User,
        agent: str,
        body: Mapping[str, Any],
        form_key: str,
        template: str,
        context: dict[str, Any],
    ) -> Response:
        key = form_key if form_key and form_key.isalnum() and len(form_key) <= 64 else None
        try:
            started = await drafting().start(agent, body, user.id, key)
        except UnknownAgentError:
            context["error"] = "Este agente não está instalado aqui."
            return page(request, template, context, status=503)
        except IdempotencyKeyReusedError:
            context["error"] = "Este formulário já foi enviado com outro conteúdo. Abra de novo."
            context["form_key"] = _form_key()
            return page(request, template, context, status=422)
        except QueueUnavailableError:
            context["error"] = (
                "A fila está fora do ar. O pedido ficou gravado: envie o mesmo formulário de novo."
            )
            return page(request, template, context, status=503)
        return RedirectResponse(f"{PREFIX}/runs/{started.run.id}", status_code=303)

    return router


async def _pending(desk: Drafting, run: Run) -> Approval | None:
    if run.status is not RunStatus.AWAITING_APPROVAL:
        return None
    return await asyncio.to_thread(desk.pending_approval, run.id)


def _following(run: Run | None) -> bool:
    """Whether the page keeps asking for the run: while it is queued or running."""
    return (
        run is not None
        and run.status not in FINISHED
        and run.status is not (RunStatus.AWAITING_APPROVAL)
    )


STEPS = (
    (RunStatus.QUEUED, "Na fila"),
    (RunStatus.RUNNING, "O agente prepara o rascunho"),
    (RunStatus.AWAITING_APPROVAL, "Rascunho pronto para a sua decisão"),
)


def _run_view(run: Run) -> dict[str, Any]:
    """The run and its steps, each one done ("feito"), current ("agora"), where it failed
    ("falhou") or still ahead (""). A finished run has every step behind it."""
    order = [status for status, _ in STEPS]
    if run.status is RunStatus.FAILED:
        current, state = order.index(RunStatus.RUNNING), "falhou"
    elif run.status in order:
        current, state = order.index(run.status), "agora"
    else:
        current, state = len(order), ""
    steps = [
        (label, "feito" if n < current else state if n == current else "")
        for n, (_, label) in enumerate(STEPS)
    ]
    following = _following(run)
    return {
        "run": run,
        "heading": _heading(run, following),
        "steps": steps,
        "finished": run.status in (RunStatus.FINALIZED, RunStatus.REJECTED),
        "following": following,
        "trace_url": trace_url(run.id),
    }


def _heading(run: Run, following: bool) -> str:
    """While the run is under way the page says what the agent does; once it has finished or
    failed, the page is the request the lawyer made."""
    if run.agent == BRIEF_DRAFTING:
        return "Preparando a peça" if following else "Pedido de peça"
    return "Revisando o contrato" if following else "Pedido de revisão de contrato"


def _brief_context(facts: str = "", template: str = "", form_key: str = "") -> dict[str, Any]:
    return {
        "facts": facts,
        "template": template or BRIEF_TEMPLATES[0][0],
        "templates": BRIEF_TEMPLATES,
        "form_key": form_key or _form_key(),
    }


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True
