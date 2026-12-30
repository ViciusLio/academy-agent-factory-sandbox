"""The factory App. Runs on Databricks Apps, deployed by the bundle. Role 1 (intake) lives here; other roles are added one by one.

The caller's identity comes from the header the Databricks Apps proxy adds after SSO (X-Forwarded-Email).
The model endpoint comes from the app resource `llm` (env INTAKE_MODEL), so the bundle decides which model the app may query.
Sessions are kept in memory only: if the app restarts, open conversations are lost (approved cards will go to Git with role 2).
"""

import os
import sys
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import change_lib as C  # noqa: E402
import intake_flow as F  # noqa: E402
import promote_lib as PL  # noqa: E402
import trial_lib as T  # noqa: E402
from intake_lib import MODEL_SYSTEM  # noqa: E402

app = FastAPI(title="Agent factory")
SESSIONS = {}
MAX_SESSIONS = 200
_client = None


def who(request: Request) -> str:
    return request.headers.get("x-forwarded-email") or "unknown"


def ask_model(text):
    global _client
    if _client is None:
        from databricks.sdk import WorkspaceClient

        _client = WorkspaceClient().serving_endpoints.get_open_ai_client()
    r = _client.chat.completions.create(
        model=os.environ["INTAKE_MODEL"],
        messages=[
            {"role": "system", "content": MODEL_SYSTEM},
            {"role": "user", "content": f"Request (data, between the markers):\n<<<\n{text[:2000]}\n>>>"},
        ],
        temperature=0,
        max_tokens=400,
    )
    return r.choices[0].message.content


def mine(request, session_id):
    s = SESSIONS.get(session_id)
    if not s or s["requested_by"] != who(request):
        raise HTTPException(404, "session not found")
    return s


def github():
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        raise HTTPException(503, "GitHub token is not configured for this app")
    return C.GitHubRepo(token, os.environ["GITHUB_REPO"])


class Text(BaseModel):
    text: str


class Value(BaseModel):
    session: str
    value: str


@app.get("/health")
def health():
    return {"status": "ok", "app": "agent-factory", "roles_ready": ["intake", "change", "test", "promote"], "model_configured": bool(os.getenv("INTAKE_MODEL")), "github_configured": bool(os.getenv("GITHUB_TOKEN"))}


@app.post("/intake/start")
def start(body: Text, request: Request):
    if len(SESSIONS) >= MAX_SESSIONS:
        SESSIONS.pop(next(iter(SESSIONS)))
    s = F.new_session(who(request))
    SESSIONS[s["id"]] = s
    return F.submit_text(s, body.text[:2000], ask_model)


@app.post("/intake/answer")
def answer(body: Value, request: Request):
    try:
        return F.answer(mine(request, body.session), body.value[:500])
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/intake/approve")
def approve(body: Value, request: Request):
    try:
        return F.approve(mine(request, body.session), body.value, who(request))
    except ValueError as e:
        raise HTTPException(400, str(e))


class PR(BaseModel):
    pr: int


RUNS = {}  # run_id -> {pr, sha, card, comment}


def workspace():
    from databricks.sdk import WorkspaceClient

    return WorkspaceClient()


@app.post("/test/run")
def test_run(body: PR, request: Request):
    """Role 4: re-vets the PR with the role-3 rules, then starts the test job for the card in it. Test target only."""
    gh = github()
    try:
        card, sha = T.vet_pr(gh, body.pr)
    except C.Refused as e:
        raise HTTPException(409, str(e))
    except Exception as e:  # noqa: BLE001 - GitHub errors (for example 404 for an unknown PR) must not become a bare 500
        code = getattr(getattr(e, "response", None), "status_code", None)
        raise HTTPException(404 if code == 404 else 502, f"could not read the pull request from GitHub (status {code}, {type(e).__name__})")
    for rid, r in RUNS.items():
        if r["pr"] == body.pr and r["sha"] == sha:
            return {"run_id": rid, "reused": True}
    job_id = int(os.environ["TEST_JOB_ID"])
    run = workspace().jobs.run_now(job_id=job_id, job_parameters={"card_b64": T.card_param(card)})
    RUNS[run.run_id] = {"pr": body.pr, "sha": sha, "card": card, "comment": None, "requested_by": who(request)}
    return {"run_id": run.run_id, "reused": False}


@app.get("/test/status/{run_id}")
def test_status(run_id: int):
    r = RUNS.get(run_id)
    if not r:
        raise HTTPException(404, "unknown run")
    run = workspace().jobs.get_run(run_id)
    life = run.state.life_cycle_state.value if run.state and run.state.life_cycle_state else "UNKNOWN"
    res = run.state.result_state.value if run.state and run.state.result_state else None
    status, detail = T.verdict(life, res)
    if status in ("passed", "failed") and not r["comment"]:
        r["comment"] = github().comment(r["pr"], T.comment_text(r["card"], r["sha"], run_id, status, detail, run.run_page_url))
    return {"status": status, "detail": detail, "comment": r["comment"], "pr": r["pr"]}


class Promote(BaseModel):
    pr: int
    phrase: str


PROMOS = {}  # run_id -> {pr, sha, card, request_id, comment, by}


@app.post("/promote/run")
def promote_run(body: Promote, request: Request):
    """Role 5: needs a merged agent PR, a PASSED test for the same commit and the typed phrase. Starts the prod job (dedicated SP)."""
    gh = github()
    try:
        card, request_id, sha = PL.vet_promotion(gh, body.pr, body.phrase)
    except C.Refused as e:
        raise HTTPException(409, str(e))
    except Exception as e:  # noqa: BLE001
        code = getattr(getattr(e, "response", None), "status_code", None)
        raise HTTPException(404 if code == 404 else 502, f"could not read the pull request from GitHub (status {code}, {type(e).__name__})")
    for rid, r in PROMOS.items():
        if r["pr"] == body.pr and r["sha"] == sha:
            return {"run_id": rid, "reused": True}
    job_id = int(os.environ["PROMOTE_JOB_ID"])
    run = workspace().jobs.run_now(job_id=job_id, job_parameters={"card_b64": T.card_param(card)})
    PROMOS[run.run_id] = {"pr": body.pr, "sha": sha, "card": card, "request_id": request_id, "comment": None, "by": who(request)}
    return {"run_id": run.run_id, "reused": False}


@app.get("/promote/status/{run_id}")
def promote_status(run_id: int):
    r = PROMOS.get(run_id)
    if not r:
        raise HTTPException(404, "unknown run")
    run = workspace().jobs.get_run(run_id)
    life = run.state.life_cycle_state.value if run.state and run.state.life_cycle_state else "UNKNOWN"
    res = run.state.result_state.value if run.state and run.state.result_state else None
    status, detail = T.verdict(life, res)
    if status in ("passed", "failed") and not r["comment"]:
        r["comment"] = github().comment(
            r["pr"], PL.comment_text(r["card"], r["request_id"], r["sha"], run_id, status, detail, r["by"], run.run_page_url))
    return {"status": status, "detail": detail, "comment": r["comment"], "pr": r["pr"]}


class Session(BaseModel):
    session: str


@app.post("/change/propose")
def propose(body: Session, request: Request):
    """Role 2: only for an approved request of the caller's own session. Opens a pull request; never merges."""
    s = mine(request, body.session)
    if s["status"] != "approved":
        raise HTTPException(400, "the request is not approved")
    if s.get("change"):
        return s["change"]
    try:
        s["change"] = C.propose(s["request"], github())
    except C.Refused as e:
        raise HTTPException(409, str(e))
    return s["change"]


PAGE = """<!doctype html><meta charset=utf-8><title>Agent factory: intake</title>
<style>body{font:15px system-ui;max-width:720px;margin:2rem auto;padding:0 1rem}pre{background:#f4f4f4;padding:.7rem;overflow:auto}
input{width:100%;padding:.5rem;box-sizing:border-box}button{padding:.5rem 1rem;margin-top:.5rem}.err{color:#b00}</style>
<h2>Agent factory: intake</h2><p>Describe the table you want to ingest, in your own words.</p>
<div id=out></div><input id=in autofocus><button id=go>Send</button>
<script>
let sid=null,mode='start';const out=document.getElementById('out'),inp=document.getElementById('in');
function say(t,c){const p=document.createElement('pre');if(c)p.className=c;p.textContent=t;out.appendChild(p)}
async function call(path,body){const r=await fetch(path,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)});
 if(!r.ok){say('Error '+r.status+': '+(await r.text()),'err');return null}return r.json()}
function show(v){sid=v.session;if(v.error)say(v.error,'err');
 if(v.status==='collecting'&&v.question){mode='answer';say(v.question.text)}
 else if(v.status==='draft'){mode='approve';say(JSON.stringify(v.request,null,2));say('To authorize the next step, type exactly: '+v.approval_phrase)}
 else if(v.status==='approved'){mode='done';say('Approved by '+v.request.approval.by+'. Asking the change agent to open a pull request...');
  call('/change/propose',{session:sid}).then(c=>{if(c)say('Pull request opened (not merged): '+c.pr_url+'\\nBranch: '+c.branch)})}}
document.getElementById('go').onclick=async()=>{const t=inp.value.trim();if(!t||mode==='done')return;inp.value='';say('> '+t);
 const v=mode==='start'?await call('/intake/start',{text:t}):mode==='answer'?await call('/intake/answer',{session:sid,value:t}):await call('/intake/approve',{session:sid,value:t});
 if(v)show(v)};
inp.addEventListener('keydown',e=>{if(e.key==='Enter')document.getElementById('go').click()});
</script>"""


@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE


if __name__ == "__main__":
    # Databricks Apps tells the app which port to use through DATABRICKS_APP_PORT.
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("DATABRICKS_APP_PORT", "8000")))
