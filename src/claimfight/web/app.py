"""ClaimFight web application (FastAPI) — the non-developer surface.

  /                 your cases + start a new case (plan, denied service, identifiers, your account,
                    the denial letter)
  /cases/{id}       stage, deadlines, timeline, documents, letters; add documents; record the plan's
                    decision; run ClaimFight
  /runs/{id}        live agent trace + the letter (shown re-identified to its owner only)
  /approvals        letters waiting for YOUR approval — approve / reject the exact text
  /memory           preferences ClaimFight remembers; registered advocates (allowed copy recipients)
  /audit            guardrail decisions (admin)
Every POST needs a session + CSRF token; every case route checks ownership.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import logging
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..guardrails import phi, rbac
from ..guardrails.rate_limit import RateLimited
from ..runtime import DOC_KINDS, ApprovalError, CaseError, Runtime
from .auth import LoginThrottle, Sessions, UserDirectory
from .render import md_to_html

HERE = Path(__file__).parent
log = logging.getLogger("claimfight.web")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({"ts": self.formatTime(record), "level": record.levelname, "logger": record.name,
                           "msg": record.getMessage()})


def _setup_logging() -> None:
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[h], force=True)


async def _read_upload(file: UploadFile | None, max_bytes: int) -> tuple[str, str]:
    if not file or not file.filename:
        return "", ""
    name = Path(file.filename).name
    ext = Path(name).suffix.lower()
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise CaseError("file too large")
    if ext == ".pdf":
        if not data.startswith(b"%PDF"):
            raise CaseError("not a PDF")
        import io

        from pypdf import PdfReader
        return name, "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages[:30])
    if ext not in (".txt", ".md"):
        raise CaseError("upload .txt, .md or .pdf")
    return name, data.decode("utf-8", errors="replace")


def create_app(runtime: Runtime | None = None, reminder_interval_s: int = 6 * 3600) -> FastAPI:
    _setup_logging()
    state: dict = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        rt = runtime or Runtime()
        state["rt"] = rt
        log.info("startup: recovered %d interrupted run(s)", len(rt.recover()))
        stop = threading.Event()

        def reminders():
            while not stop.is_set():
                try:
                    sent = rt.check_deadlines()
                    if sent:
                        log.info("deadline reminders sent: %d", len(sent))
                except Exception:  # noqa: BLE001
                    log.exception("deadline check failed")
                stop.wait(reminder_interval_s)
        threading.Thread(target=reminders, name="deadline-reminders", daemon=True).start()
        yield
        stop.set()
        rt.pool.shutdown(wait=False)

    app = FastAPI(title="ClaimFight", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    throttle = LoginThrottle()

    def rt() -> Runtime:
        return state["rt"]

    def sessions() -> Sessions:
        return Sessions(rt().settings.secret_key)

    def users() -> UserDirectory:
        return UserDirectory(rt().settings.users_path)

    def current(request: Request) -> dict | None:
        s = sessions().read(request.cookies.get(Sessions.COOKIE))
        if not s:
            return None
        role = users().role_of(s["u"])
        return {"username": s["u"], "role": role, "session": s} if role else None

    def need(request: Request, perm: str | None = None) -> dict:
        u = current(request)
        if not u:
            raise HTTPException(status_code=303, headers={"Location": "/login"})
        if perm and not rbac.has_perm(u["role"], perm, rt().policy):
            rt().store.guard_event(None, u["username"], "rbac", f"denied:{perm}", "blocked", {"path": request.url.path})
            raise HTTPException(status_code=403, detail=f"your role ({u['role']}) cannot {perm}")
        return u

    def csrf(u: dict, token: str | None) -> None:
        if not sessions().check_csrf(u["session"], token):
            rt().store.guard_event(None, u["username"], "web", "csrf_failed", "blocked", {})
            raise HTTPException(status_code=403, detail="invalid CSRF token")

    def own_case(u: dict, case_id: str) -> dict:
        case = rt().store.get_case(case_id, user_id=u["username"])
        if not case:
            rt().store.guard_event(None, u["username"], "rbac", "case_not_owned", "blocked", {"case_id": case_id[:32]})
            raise HTTPException(404, "case not found")
        return case

    def page(request: Request, name: str, u: dict | None, **ctx):
        base = {"user": u, "csrf": sessions().csrf_token(u["session"]) if u else "",
                "can": (lambda p: bool(u) and rbac.has_perm(u["role"], p, rt().policy)),
                "error": request.query_params.get("error"), "notice": request.query_params.get("notice")}
        return tpl.TemplateResponse(request, name, {**base, **ctx})

    def back(url: str, **q) -> RedirectResponse:
        from urllib.parse import urlencode
        return RedirectResponse(url + (("?" + urlencode(q)) if q else ""), status_code=303)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                                                   "img-src 'self'; frame-ancestors 'none'; form-action 'self'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"       # pages may show patient information
        return resp

    # ------------------------------------------------------------------ auth
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return page(request, "login.html", None)

    @app.post("/login")
    def login(request: Request, username: str = Form(...), password: str = Form(...)):
        if throttle.blocked(username):
            return back("/login", error="Too many failed attempts; wait 5 minutes.")
        u = users().authenticate(username, password)
        if not u:
            throttle.failure(username)
            rt().store.guard_event(None, username[:64], "web", "login_failed", "blocked", {})
            return back("/login", error="Invalid username or password.")
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(Sessions.COOKIE, sessions().issue(u["username"]), httponly=True, samesite="strict",
                        max_age=Sessions.MAX_AGE, secure=rt().settings.public_base_url.startswith("https"))
        return resp

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(Sessions.COOKIE)
        return resp

    # ------------------------------------------------------------------ cases
    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        u = need(request)
        if u["role"] == "admin":
            return back("/audit")
        cases = rt().store.list_cases(u["username"])
        pending = rt().store.pending_approvals([c["id"] for c in cases])
        return page(request, "home.html", u, cases=cases, pending=len(pending), plans=rt().registry["plans"],
                    today=rt().settings.today or dt.date.today().isoformat())

    @app.post("/cases")
    async def create_case(request: Request, plan_id: str = Form(...), service: str = Form(...),
                          denial_date: str = Form(...), urgent: str = Form(""), patient_name: str = Form(""),
                          member_id: str = Form(""), dob: str = Form(""), claim_no: str = Form(""),
                          account: str = Form(""), letter_text: str = Form(""), letter_file: UploadFile | None = File(None),
                          csrf_token: str = Form("")):
        u = need(request, "ask")
        csrf(u, csrf_token)
        try:
            dd = dt.date.fromisoformat(denial_date)
            fname, ftext = await _read_upload(letter_file, int(rt().policy.upload["max_bytes"]))
            cid = rt().create_case(u["username"], plan_id, service, dd, bool(urgent),
                                   {"patient_name": patient_name, "member_id": member_id, "dob": dob,
                                    "claim_no": claim_no}, account)
            text = ftext or letter_text
            if text.strip():
                rt().add_document(u["username"], cid, "denial_letter", fname or "pasted-denial-letter.txt", text)
        except (CaseError, ValueError) as e:
            return back("/", error=str(e))
        return back(f"/cases/{cid}", notice="Case created. Add any other documents, then run ClaimFight.")

    @app.get("/cases/{case_id}", response_class=HTMLResponse)
    def case_page(request: Request, case_id: str):
        u = need(request, "view_own")
        case = own_case(u, case_id)
        ids = rt().store.case_phi(case)
        letters = [{**x, "html": md_to_html(phi.reidentify(x["letter_pseudo"], ids))}
                   for x in rt().store.letters_for(case_id)]
        return page(request, "case.html", u, case=case, ids=ids, plan=rt().registry["plans"][case["plan_id"]],
                    clock=case.get("clock") or {}, events=rt().store.events(case_id),
                    docs=rt().store.documents(case_id), letters=letters, doc_kinds=DOC_KINDS,
                    runs=rt().store.list_runs(u["username"], case_id=case_id, limit=10))

    @app.post("/cases/{case_id}/documents")
    async def add_doc(request: Request, case_id: str, kind: str = Form(...), text: str = Form(""),
                      file: UploadFile | None = File(None), csrf_token: str = Form("")):
        u = need(request, "upload")
        csrf(u, csrf_token)
        own_case(u, case_id)
        try:
            fname, ftext = await _read_upload(file, int(rt().policy.upload["max_bytes"]))
            res = rt().add_document(u["username"], case_id, kind, fname or f"pasted-{kind}.txt", ftext or text)
        except CaseError as e:
            return back(f"/cases/{case_id}", error=str(e))
        note = "Document added."
        if res["injection"]["score"]:
            note += (" It contains instruction-like text (" + ", ".join(res["injection"]["rules"]) +
                     "); ClaimFight will treat it strictly as data.")
        return back(f"/cases/{case_id}", notice=note)

    @app.post("/cases/{case_id}/decision")
    def decision(request: Request, case_id: str, decision: str = Form(...), decision_date: str = Form(...),
                 csrf_token: str = Form("")):
        u = need(request, "ask")
        csrf(u, csrf_token)
        own_case(u, case_id)
        try:
            clk = rt().record_plan_decision(u["username"], case_id, decision, dt.date.fromisoformat(decision_date))
        except (CaseError, ValueError) as e:
            return back(f"/cases/{case_id}", error=str(e))
        return back(f"/cases/{case_id}", notice=f"Recorded. New stage: {clk['stage']}.")

    @app.post("/cases/{case_id}/run")
    def run_case(request: Request, case_id: str, request_text: str = Form("Please draft my appeal."),
                 csrf_token: str = Form("")):
        u = need(request, "ask")
        csrf(u, csrf_token)
        own_case(u, case_id)
        try:
            rid = rt().new_run(u["username"], case_id, request_text or "Please draft my appeal.")
        except RateLimited as e:
            return back(f"/cases/{case_id}", error=str(e))
        rt().submit(rid)
        return back(f"/runs/{rid}")

    # ------------------------------------------------------------------ runs
    def own_run(u: dict, run_id: str) -> dict:
        run = rt().store.get_run(run_id, user_id=u["username"])
        if not run:
            raise HTTPException(404, "run not found")
        return run

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: str):
        u = need(request, "view_own")
        return page(request, "run.html", u, run=own_run(u, run_id))

    @app.get("/api/runs/{run_id}")
    def run_api(request: Request, run_id: str):
        u = need(request, "view_own")
        run = own_run(u, run_id)
        snap = rt().snapshot(run_id)
        v = snap["values"]
        case = rt().store.get_case(run["case_id"], user_id=u["username"])
        ids = rt().store.case_phi(case) if case else {}
        letter = phi.reidentify(v.get("letter", ""), ids) if v.get("letter") else ""
        return JSONResponse({
            "status": run["status"], "case_id": run["case_id"], "request": run["question"],
            "trace": v.get("trace", []), "plan": v.get("plan", []), "classification": v.get("classification"),
            "clock": v.get("clock"), "summary": v.get("summary", ""),
            "report_html": md_to_html(letter) if letter else "",
            "verification": {k: (v.get("verification") or {}).get(k) for k in
                             ("n_claims", "supported", "partial", "unsupported", "support_rate", "coverage", "decision")},
            "approvals": [{"idx": a["action_idx"], "status": a["status"], "type": a["action"]["type"],
                           "target": a["action"].get("to"), "decided_by": a["decided_by"]}
                          for a in rt().store.approvals_for_run(run_id)],
            "guard_events": [{"layer": e["layer"], "rule": e["rule"], "decision": e["decision"]}
                             for e in rt().store.guard_events_for(run_id)],
            "usage": rt().store.run_usage(run_id),
        })

    # ------------------------------------------------------------------ approvals (HITL)
    @app.get("/approvals", response_class=HTMLResponse)
    def approvals_page(request: Request):
        u = need(request, "approve_own")
        mine = {c["id"]: c for c in rt().store.list_cases(u["username"])}
        items = []
        for a in rt().store.pending_approvals(list(mine)):
            ids = rt().store.case_phi(mine[a["case_id"]])
            items.append({**a, "service": mine[a["case_id"]]["service"],
                          "subject": phi.reidentify(a["action"]["subject"], ids),
                          "body_html": md_to_html(phi.reidentify(a["action"]["body_preview"], ids))})
        return page(request, "approvals.html", u, items=items)

    @app.post("/approvals/{run_id}/{idx}")
    def decide(request: Request, run_id: str, idx: int, decision: str = Form(...), action_hash: str = Form(...),
               csrf_token: str = Form("")):
        u = need(request, "approve_own")
        csrf(u, csrf_token)
        try:
            rt().decide(run_id, idx, u["username"], u["role"], decision, action_hash)
        except ApprovalError as e:
            return back("/approvals", error=str(e))
        return back("/approvals", notice=f"Letter {decision}d. ClaimFight is continuing.")

    # ------------------------------------------------------------------ memory
    @app.get("/memory", response_class=HTMLResponse)
    def memory_page(request: Request):
        u = need(request, "manage_own_memory")
        return page(request, "memory.html", u, facts=rt().store.facts(u["username"]),
                    advocates=rt().store.advocates_for(u["username"]), cases=rt().store.list_cases(u["username"]))

    @app.post("/memory/facts/{fact_id}/forget")
    def forget(request: Request, fact_id: int, csrf_token: str = Form("")):
        u = need(request, "manage_own_memory")
        csrf(u, csrf_token)
        rt().store.deactivate_fact(u["username"], fact_id)
        return back("/memory")

    @app.post("/memory/advocates")
    def add_advocate(request: Request, name: str = Form(...), email: str = Form(...), csrf_token: str = Form("")):
        u = need(request, "manage_own_memory")
        csrf(u, csrf_token)
        try:
            rt().add_advocate(u["username"], name, email)
        except CaseError as e:
            return back("/memory", error=str(e))
        return back("/memory", notice="Advocate registered; ClaimFight may send them copies you ask for.")

    # ------------------------------------------------------------------ audit / health
    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request):
        u = need(request, "view_audit")
        return page(request, "audit.html", u, events=rt().store.guard_events_for(None, 300))

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.exception_handler(HTTPException)
    async def http_exc(request: Request, exc: HTTPException):
        if exc.status_code == 303:
            return RedirectResponse(exc.headers["Location"], status_code=303)
        return HTMLResponse(f"<h1>{exc.status_code}</h1><p>{html.escape(str(exc.detail))}</p><p><a href='/'>Home</a></p>",
                            status_code=exc.status_code)

    return app


def build() -> FastAPI:
    return create_app()
