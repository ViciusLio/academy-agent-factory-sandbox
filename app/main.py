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
import dashboard_flow as DF  # noqa: E402
import status_lib as ST  # noqa: E402
import intake_flow as F  # noqa: E402
import promote_lib as PL  # noqa: E402
import space_flow as SF  # noqa: E402
import trial_lib as T  # noqa: E402
from intake_lib import MODEL_SYSTEM  # noqa: E402

app = FastAPI(title="Agent factory")
SESSIONS = {}
MAX_SESSIONS = 200
_client = None


def who(request: Request) -> str:
    return request.headers.get("x-forwarded-email") or "unknown"


def ask_model(text, system=None, max_tokens=400):
    global _client
    if _client is None:
        from databricks.sdk import WorkspaceClient

        _client = WorkspaceClient().serving_endpoints.get_open_ai_client()
    r = _client.chat.completions.create(
        model=os.environ["INTAKE_MODEL"],
        messages=[
            {"role": "system", "content": system or MODEL_SYSTEM},
            {"role": "user", "content": text if system else f"Request (data, between the markers):\n<<<\n{text[:2000]}\n>>>"},
        ],
        temperature=0,
        max_tokens=max_tokens,
    )
    return r.choices[0].message.content


def mine(request, session_id):
    s = SESSIONS.get(session_id)
    if not s or s["requested_by"] != who(request):
        raise HTTPException(404, "sessione non trovata")
    return s


def github():
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        raise HTTPException(503, "il token GitHub non è configurato per questa App")
    return C.GitHubRepo(token, os.environ["GITHUB_REPO"])


class Text(BaseModel):
    text: str


class Value(BaseModel):
    session: str
    value: str


@app.get("/health")
def health():
    return {"status": "ok", "app": "agent-factory", "roles_ready": ["intake", "change", "test", "promote"], "request_kinds": ["table", "space", "dashboard"], "model_configured": bool(os.getenv("INTAKE_MODEL")), "github_configured": bool(os.getenv("GITHUB_TOKEN"))}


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


def space_model(system, user):
    return ask_model(user, system=system, max_tokens=1500)


@app.post("/space/start")
def space_start(body: Text, request: Request):
    if len(SESSIONS) >= MAX_SESSIONS:
        SESSIONS.pop(next(iter(SESSIONS)))
    cards = github().source_cards()
    if not cards:
        raise HTTPException(409, "nessuna tabella è stata ancora caricata con la fabbrica")
    s = SF.new_session(who(request))
    SESSIONS[s["id"]] = s
    return SF.submit_text(s, body.text[:2000], space_model, cards)


@app.post("/space/answer")
def space_answer(body: Value, request: Request):
    s = mine(request, body.session)
    if s.get("kind") != "space":
        raise HTTPException(400, "non è una sessione per un agente Genie")
    try:
        return SF.answer(s, body.value[:500], space_model, github().source_cards())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/space/approve")
def space_approve(body: Value, request: Request):
    s = mine(request, body.session)
    if s.get("kind") != "space":
        raise HTTPException(400, "non è una sessione per un agente Genie")
    try:
        return SF.approve(s, body.value, who(request))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/dashboard/start")
def dashboard_start(body: Text, request: Request):
    if len(SESSIONS) >= MAX_SESSIONS:
        SESSIONS.pop(next(iter(SESSIONS)))
    cards = github().source_cards()
    if not cards:
        raise HTTPException(409, "nessuna tabella è stata ancora caricata con la fabbrica")
    s = DF.new_session(who(request))
    SESSIONS[s["id"]] = s
    return DF.submit_text(s, body.text[:2000], space_model, cards)


@app.post("/dashboard/answer")
def dashboard_answer(body: Value, request: Request):
    s = mine(request, body.session)
    if s.get("kind") != "dashboard":
        raise HTTPException(400, "non è una sessione per una dashboard")
    try:
        return DF.answer(s, body.value[:500], space_model, github().source_cards())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/dashboard/approve")
def dashboard_approve(body: Value, request: Request):
    s = mine(request, body.session)
    if s.get("kind") != "dashboard":
        raise HTTPException(400, "non è una sessione per una dashboard")
    try:
        return DF.approve(s, body.value, who(request))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/board")
def board():
    """One row per agent pull request, with its stage read from GitHub only (so it survives an App restart)."""
    gh = github()
    rows = []
    for p in gh.agent_pulls():
        try:
            comments = gh.comments(p["number"])
            rules = None if p["merged"] else gh.rules_state(p["head_sha"])
            st = ST.stage(p, rules, comments)
        except Exception as e:  # noqa: BLE001
            st = {"stage": "unknown", "label": f"could not read GitHub ({type(e).__name__})", "action": None}
        req_id = p["title"].rsplit("(", 1)[-1].rstrip(")") if "(" in p["title"] else ""
        rows.append({"pr": p["number"], "title": p["title"], "kind": ST.kind_of_title(p["title"]), "request_id": req_id, "url": p["url"], **st})
    return {"rows": rows}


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
        raise HTTPException(404 if code == 404 else 502, f"non riesco a leggere la pull request da GitHub (stato {code}, {type(e).__name__})")
    for rid, r in RUNS.items():
        if r["pr"] == body.pr and r["sha"] == sha:
            return {"run_id": rid, "reused": True}
    kind = T.kind_of(card)
    if kind == "dashboard":
        job_id, param = int(os.environ["TEST_DASHBOARD_JOB_ID"]), "dashboard_b64"
    elif kind == "space":
        job_id, param = int(os.environ["TEST_SPACE_JOB_ID"]), "space_b64"
    else:
        job_id, param = int(os.environ["TEST_JOB_ID"]), "card_b64"
    run = workspace().jobs.run_now(job_id=job_id, job_parameters={param: T.card_param(card)})
    RUNS[run.run_id] = {"pr": body.pr, "sha": sha, "card": card, "comment": None, "requested_by": who(request)}
    return {"run_id": run.run_id, "reused": False}


@app.get("/test/status/{run_id}")
def test_status(run_id: int):
    r = RUNS.get(run_id)
    if not r:
        raise HTTPException(404, "esecuzione sconosciuta")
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
        raise HTTPException(404 if code == 404 else 502, f"non riesco a leggere la pull request da GitHub (stato {code}, {type(e).__name__})")
    for rid, r in PROMOS.items():
        if r["pr"] == body.pr and r["sha"] == sha:
            return {"run_id": rid, "reused": True}
    kind = T.kind_of(card)
    if kind == "dashboard":
        job_id, param = int(os.environ["PROMOTE_DASHBOARD_JOB_ID"]), "dashboard_b64"
    elif kind == "space":
        job_id, param = int(os.environ["PROMOTE_SPACE_JOB_ID"]), "space_b64"
    else:
        job_id, param = int(os.environ["PROMOTE_JOB_ID"]), "card_b64"
    run = workspace().jobs.run_now(job_id=job_id, job_parameters={param: T.card_param(card)})
    PROMOS[run.run_id] = {"pr": body.pr, "sha": sha, "card": card, "request_id": request_id, "comment": None, "by": who(request)}
    return {"run_id": run.run_id, "reused": False}


@app.get("/promote/status/{run_id}")
def promote_status(run_id: int):
    r = PROMOS.get(run_id)
    if not r:
        raise HTTPException(404, "esecuzione sconosciuta")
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
        raise HTTPException(400, "la richiesta non è approvata")
    if s.get("change"):
        return s["change"]
    try:
        s["change"] = C.propose(s["request"], github())
    except C.Refused as e:
        raise HTTPException(409, str(e))
    return s["change"]


PAGE = r"""<!doctype html><html lang=it><meta charset=utf-8><title>Fabbrica di agenti</title>
<style>body{font:15px system-ui;max-width:900px;margin:1.5rem auto;padding:0 1rem;color:#14213d}h2{margin:.2rem 0}h3{margin:1.2rem 0 .4rem}
table{border-collapse:collapse;width:100%}td,th{padding:.45rem .5rem;border-bottom:1px solid #dde;text-align:left;vertical-align:top}th{font-size:.8rem;color:#567}
button{padding:.4rem .9rem;margin:.2rem .4rem .2rem 0;cursor:pointer}pre{background:#f4f4f4;padding:.7rem;overflow:auto;white-space:pre-wrap;margin:.4rem 0}
.err{color:#b00}.sys{background:#eef3fb}.tag{display:inline-block;padding:.05rem .5rem;border-radius:1rem;background:#e6ecf7;font-size:.8rem}
.ok{background:#dff3e3}.bad{background:#fbe0e0}input{width:100%;padding:.5rem;box-sizing:border-box}#wiz{display:none;border:1px solid #c8d3ea;border-radius:.4rem;padding:.7rem;margin:.6rem 0}
.k{font-size:.8rem;color:#567}</style>
<h2>Fabbrica di agenti</h2>
<p class=k>Ogni richiesta passa da cinque ruoli: raccolta, modifica (pull request), regole, test, promozione. Una persona approva scrivendo una frase e unisce su GitHub.</p>
<h3>Nuova richiesta</h3>
<div><button id=t>Una tabella</button><button id=s>Un agente Genie (chat sui dati)</button><button id=d>Una dashboard (3 grafici fissi)</button></div>
<div id=wiz><div id=out></div><input id=in placeholder=""><button id=go>Invia</button><button id=cancel>Annulla</button></div>
<h3>Richieste <button id=refresh>Aggiorna</button></h3>
<div id=msg class=k></div>
<table><thead><tr><th>PR</th><th>Cosa</th><th>A che punto è</th><th>Prossimo passo</th></tr></thead><tbody id=rows></tbody></table>
<script>
let sid=null,mode='idle',base=null;const out=document.getElementById('out'),inp=document.getElementById('in'),wiz=document.getElementById('wiz'),msg=document.getElementById('msg');
const INTRO={table:'Descrivi con parole tue la tabella che vuoi caricare.',
 space:'Descrivi l\'agente Genie: quali tabelle, e le domande che farà la gente. Esempio: vendite e magazzino, con le vendite per mese, le vendite per città e i 10 prodotti con meno scorta.',
 dashboard:'Descrivi la dashboard: quali tabelle e i 3 grafici che vuoi. Esempio: vendite e magazzino, con le vendite per mese, le vendite per città e i 10 prodotti con meno scorta.'};
const BASE={table:'/intake/',space:'/space/',dashboard:'/dashboard/'};
function say(t,c){const p=document.createElement('pre');if(c)p.className=c;p.textContent=t;out.appendChild(p)}
function note(t,c){msg.textContent=t;msg.className=c||'k'}
async function call(path,body){try{const r=await fetch(path,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)});
 if(!r.ok){note('Errore '+r.status+': '+(await r.text()),'err');return null}return r.json()}catch(e){note('Errore di rete: '+e,'err');return null}}
async function get(path){try{const r=await fetch(path);if(!r.ok){note('Errore '+r.status+': '+(await r.text()),'err');return null}return r.json()}catch(e){note('Errore di rete: '+e,'err');return null}}
function begin(k){base=BASE[k];mode='start';sid=null;out.innerHTML='';wiz.style.display='block';inp.placeholder='La tua risposta';say(INTRO[k],'sys');inp.focus()}
document.getElementById('t').onclick=()=>begin('table');document.getElementById('s').onclick=()=>begin('space');document.getElementById('d').onclick=()=>begin('dashboard');
document.getElementById('cancel').onclick=()=>{wiz.style.display='none';mode='idle'};
function show(v){sid=v.session;if(v.problems)say('Problemi: '+v.problems.join('; '),'err');if(v.error)say(v.error,'err');
 if(v.status==='collecting'&&v.question){mode='answer';say(v.question.text)}
 else if(v.status==='draft'){mode='approve';say(JSON.stringify(v.request,null,2));say('Per autorizzare il passo successivo scrivi esattamente: '+v.approval_phrase);inp.placeholder='Scrivi qui la frase'}
 else if(v.status==='approved'){mode='done';say('Approvata da '+v.request.approval.by+'. Apro una pull request...');
  call('/change/propose',{session:sid}).then(c=>{if(c){say('Pull request aperta (non unita): '+c.pr_url+'\nLa richiesta ora compare nella tabella qui sotto.','sys');load()}})}}
document.getElementById('go').onclick=async()=>{const t=inp.value.trim();if(!t||mode==='idle'||mode==='done')return;inp.value='';say('> '+t);
 const v=mode==='start'?await call(base+'start',{text:t}):mode==='answer'?await call(base+'answer',{session:sid,value:t}):await call(base+'approve',{session:sid,value:t});if(v)show(v)};
inp.addEventListener('keydown',e=>{if(e.key==='Enter')document.getElementById('go').click()});
async function poll(path,label){for(let i=0;i<90;i++){const s=await get(path);if(!s)return;if(s.status!=='running'){note(label+': '+(s.status==='passed'?'SUPERATO. Il risultato è anche scritto come commento sulla pull request.':'FALLITO. Guarda il commento sulla pull request.'),s.status==='passed'?'k':'err');load();return}
 note(label+': in corso... (da pochi secondi a qualche minuto)');await new Promise(r=>setTimeout(r,8000))}note(label+': ancora in corso, premi Aggiorna più tardi','err')}
async function doTest(pr){note('Avvio il test della pull request '+pr+' (solo ambiente di test)...');const r=await call('/test/run',{pr});if(r)poll('/test/status/'+r.run_id,'Test')}
async function doPromote(pr,rid){const ph=prompt('Per promuovere in produzione scrivi esattamente:\npromuovo '+rid);if(!ph)return;note('Chiedo all\'agente di promozione (controlla unione, test e frase)...');
 const r=await call('/promote/run',{pr,phrase:ph});if(r)poll('/promote/status/'+r.run_id,'Produzione')}
function cell(t){const d=document.createElement('td');if(typeof t==='string')d.textContent=t;else d.appendChild(t);return d}
function btn(label,fn){const b=document.createElement('button');b.textContent=label;b.onclick=fn;return b}
function link(url,label){const a=document.createElement('a');a.href=url;a.target='_blank';a.rel='noopener';a.textContent=label;return a}
async function load(){const d=await get('/board');if(!d)return;const tb=document.getElementById('rows');tb.innerHTML='';
 if(!d.rows.length){tb.appendChild(document.createElement('tr')).appendChild(cell('Ancora nessuna richiesta.'));return}
 for(const r of d.rows){const tr=document.createElement('tr');tr.appendChild(cell(link(r.url,'#'+r.pr)));
  const w=document.createElement('div');w.textContent=r.title.replace(/ \(req-.*\)$/,'');const k=document.createElement('span');k.className='tag';k.textContent=({table:'tabella',space:'agente Genie',dashboard:'dashboard'})[r.kind]||r.kind;w.appendChild(document.createElement('br'));w.appendChild(k);tr.appendChild(cell(w));
  const s=document.createElement('span');s.className='tag '+(r.stage==='promoted'?'ok':/failed|untested/.test(r.stage)?'bad':'');s.textContent=r.label;tr.appendChild(cell(s));
  const a=document.createElement('td');
  if(r.action==='test')a.appendChild(btn('Esegui il test',()=>doTest(r.pr)));
  else if(r.action==='promote')a.appendChild(btn('Promuovi in produzione',()=>doPromote(r.pr,r.request_id)));
  else if(r.action==='open')a.appendChild(link(r.url,'Apri su GitHub'));
  tr.appendChild(a);tb.appendChild(tr)}}
document.getElementById('refresh').onclick=load;load();
</script>"""


@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE


if __name__ == "__main__":
    # Databricks Apps tells the app which port to use through DATABRICKS_APP_PORT.
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("DATABRICKS_APP_PORT", "8000")))
