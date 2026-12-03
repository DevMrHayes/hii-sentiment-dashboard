"""
Cloud Run Live Research & Ledger State API for HII Sentiment Intelligence.

Routes:
  - GET  /api/health
  - GET  /api/state                    (authenticated approved user)
  - POST /api/research/run             (admin only -> starts async Vertex scrub job, returns 202 {jobId})
  - GET  /api/research/status/{jobId}  (authenticated user -> polls live job status & final state)
  - POST /api/cron/monday-sweep        (Cloud Scheduler OIDC or admin -> scheduled Monday sweep)
  - POST /api/state/sync               (admin only -> persists UI approvals/edits/weights to Firestore)
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import firebase_admin
from fastapi import FastAPI, Header, HTTPException, Request, Response
from firebase_admin import auth as fb_auth
from firebase_admin import firestore as fb_firestore
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

ROOT_DIR = Path(__file__).resolve().parent.parent
RESEARCH_DIR = ROOT_DIR / "research"
DATA_DIR = ROOT_DIR / "data"

if str(RESEARCH_DIR) not in sys.path:
    sys.path.insert(0, str(RESEARCH_DIR))

from run_research import (  # noqa: E402
    TIER_B_DEFAULT_CAP_USD,
    execute_research_sweep,
    load_tier_b_budget,
)

PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "gen-lang-client-0353543048")
ADMIN_EMAIL = "hayesorhaze@gmail.com"
STATE_COLLECTION = "hii_sentiment_system"
STATE_DOC_ID = "ledger_state"
BUDGET_DOC_ID = "budget_ledger"
JOB_DOC_ID = "active_job"

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": PROJECT_ID})

db = fb_firestore.client()
app = FastAPI(title="HII Sentiment Research API", version="1.1.0")

# Keep strong references to background tasks so Python GC doesn't cancel them mid-flight
_BG_TASKS: set[asyncio.Task[Any]] = set()


def _load_json(path: Path, default: Any) -> Any:
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def _seed_state_from_disk() -> Dict[str, Any]:
    return {
        "events": _load_json(DATA_DIR / "evidence_ledger.json", []),
        "pending": _load_json(DATA_DIR / "pending" / "pending_seed.json", []),
        "catalysts": _load_json(DATA_DIR / "catalysts.json", []),
        "settings": _load_json(DATA_DIR / "settings.json", {}),
        "revisions": _load_json(DATA_DIR / "revisions.json", []),
        "runs": _load_json(DATA_DIR / "runs.json", []),
        "snapshots": _load_json(DATA_DIR / "snapshots.json", []),
    }


def _get_or_init_state() -> Dict[str, Any]:
    ref = db.collection(STATE_COLLECTION).document(STATE_DOC_ID)
    snap = ref.get()
    if snap.exists:
        data = snap.to_dict() or {}
        if isinstance(data.get("events"), list) and len(data["events"]) > 0:
            return data
    seed = _seed_state_from_disk()
    ref.set(seed)
    return seed


def _save_state(state: Dict[str, Any]) -> None:
    db.collection(STATE_COLLECTION).document(STATE_DOC_ID).set(state)


def _get_or_init_budget(state: Dict[str, Any]) -> Dict[str, Any]:
    ref = db.collection(STATE_COLLECTION).document(BUDGET_DOC_ID)
    snap = ref.get()
    month_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")
    cap = float(state.get("settings", {}).get("budgetConfig", {}).get("monthlyCapUsd", TIER_B_DEFAULT_CAP_USD))
    if snap.exists:
        b = snap.to_dict() or {}
        if b.get("billingCycle") == month_str:
            b["monthlyCapUsd"] = cap
            return b
    b = load_tier_b_budget()
    b["monthlyCapUsd"] = cap
    ref.set(b)
    return b


def _save_budget(budget_data: Dict[str, Any]) -> None:
    db.collection(STATE_COLLECTION).document(BUDGET_DOC_ID).set(budget_data)


def _save_job(job_data: Dict[str, Any]) -> None:
    db.collection(STATE_COLLECTION).document(JOB_DOC_ID).set(job_data)


def _get_job() -> Optional[Dict[str, Any]]:
    snap = db.collection(STATE_COLLECTION).document(JOB_DOC_ID).get()
    return snap.to_dict() if snap.exists else None


def _format_budget_status(budget_data: Dict[str, Any]) -> Dict[str, Any]:
    cap = float(budget_data.get("monthlyCapUsd", TIER_B_DEFAULT_CAP_USD))
    spent = float(budget_data.get("monthSpendUsd", 0.0))
    return {
        "monthlyCapUsd": cap,
        "totalSpendUsd": round(spent, 6),
        "remainingUsd": round(max(0.0, cap - spent), 6),
        "circuitBreaker": "TRIPPED" if spent >= cap else ("AUTO-DOWNGRADE (80%)" if spent >= 0.8 * cap else "ACTIVE (TIER B)"),
    }


async def _safe_json_body(request: Request) -> Dict[str, Any]:
    try:
        raw = await request.body()
        if not raw or not raw.strip():
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _verify_firebase_user(authorization: Optional[str], require_admin: bool = False) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Firebase Bearer token")
    token = authorization.split(" ", 1)[1].strip()
    try:
        decoded = fb_auth.verify_id_token(token)
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"Invalid Firebase token: {exc}") from exc

    email = str(decoded.get("email", "")).lower().strip()
    if not email or not decoded.get("email_verified", False):
        raise HTTPException(status_code=403, detail="Verified email required")

    if email == ADMIN_EMAIL:
        return email

    user_snap = db.collection("hii_sentiment_users").document(email).get()
    if not user_snap.exists:
        raise HTTPException(status_code=403, detail="User is not approved for HII Sentiment Intelligence")
    role = str((user_snap.to_dict() or {}).get("role", "viewer")).lower()
    if require_admin and role != "admin":
        raise HTTPException(status_code=403, detail="Administrator role required")
    return email


def _verify_cron_or_admin(authorization: Optional[str]) -> Tuple[str, bool]:
    """Returns (caller_email, is_scheduler_oidc)."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization header")
    token = authorization.split(" ", 1)[1].strip()
    try:
        return _verify_firebase_user(authorization, require_admin=True), False
    except HTTPException:
        pass
    try:
        info = google_id_token.verify_oauth2_token(token, google_requests.Request())
        email = str(info.get("email", "")).lower()
        if (email.endswith(".gserviceaccount.com") and PROJECT_ID in email) or email.endswith("@appspot.gserviceaccount.com"):
            return email, True
        if email == ADMIN_EMAIL:
            return email, False
        raise HTTPException(status_code=403, detail=f"Unauthorized OIDC caller: {email}")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"Invalid OIDC/Firebase token: {exc}") from exc


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {"ok": True, "service": "hii-research-api", "project": PROJECT_ID}


@app.get("/api/state")
def get_state(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    _verify_firebase_user(authorization, require_admin=False)
    state = _get_or_init_state()
    budget = _get_or_init_budget(state)
    return {"state": state, "budget": _format_budget_status(budget)}


@app.post("/api/state/sync")
async def sync_state(request: Request, authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    _verify_firebase_user(authorization, require_admin=True)
    body = await _safe_json_body(request)
    new_state = body.get("state")
    if not isinstance(new_state, dict) or not isinstance(new_state.get("events"), list):
        raise HTTPException(status_code=400, detail="Invalid state payload")
    _save_state(new_state)
    budget = _get_or_init_budget(new_state)
    return {"ok": True, "state": new_state, "budget": _format_budget_status(budget)}


async def _run_sweep_common(audiences: List[str], mode: str, is_cron: bool) -> Dict[str, Any]:
    state = _get_or_init_state()
    budget = _get_or_init_budget(state)
    cap = float(state.get("settings", {}).get("budgetConfig", {}).get("monthlyCapUsd", TIER_B_DEFAULT_CAP_USD))
    budget["monthlyCapUsd"] = cap
    spent = float(budget.get("monthSpendUsd", 0.0))
    if spent >= cap and mode != "offline_simulation":
        raise HTTPException(
            status_code=429,
            detail=f"Monthly HII Sentiment Polling budget cap (${cap:.2f}) reached.",
        )

    auto_downgrade = bool(state.get("settings", {}).get("budgetConfig", {}).get("autoDowngradeAt80Pct", True))
    effective_mode = "grounded_search" if (auto_downgrade and spent >= 0.8 * cap and mode != "offline_simulation") else mode

    res = await execute_research_sweep(
        audiences=audiences,
        mode=effective_mode,
        existing_events=state.get("events", []),
        existing_pending=state.get("pending", []),
        budget_data=budget,
        persist_disk=False,
    )

    state["pending"] = res["pendingList"]
    runs = list(state.get("runs", []))
    runs.insert(0, res["runRecord"])
    state["runs"] = runs[:50]

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_iso = res["runRecord"]["completedAt"]
    settings = state.setdefault("settings", {})
    settings["asOfDate"] = now_utc.strftime("%Y-%m-%d")
    sched = settings.setdefault("schedule", {})
    if is_cron or sched.get("enabled", True):
        sched["lastScheduledRunAt"] = now_iso
        days_ahead = (7 - now_utc.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        next_monday = (now_utc + datetime.timedelta(days=days_ahead)).replace(hour=12, minute=0, second=0, microsecond=0)
        sched["nextScheduledRunAt"] = next_monday.strftime("%Y-%m-%dT12:00:00Z")

    _save_state(state)
    _save_budget(res["budgetData"])
    return {
        "state": state,
        "budget": _format_budget_status(res["budgetData"]),
        "runRecord": res["runRecord"],
    }


def _launch_async_sweep(audiences: List[str], mode: str, is_cron: bool) -> Dict[str, Any]:
    existing_job = _get_job()
    if existing_job and existing_job.get("status") == "running":
        started_str = str(existing_job.get("startedAt", ""))
        try:
            started_dt = datetime.datetime.fromisoformat(started_str.replace("Z", "+00:00"))
            age_sec = (datetime.datetime.now(datetime.timezone.utc) - started_dt).total_seconds()
            if age_sec < 240:
                return existing_job
        except Exception:
            pass

    job_id = f"job_{uuid.uuid4().hex[:12]}"
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    job_doc: Dict[str, Any] = {
        "jobId": job_id,
        "status": "running",
        "progressPct": 20,
        "startedAt": now_iso,
        "audiences": audiences,
        "mode": mode,
        "isCron": is_cron,
        "message": "Running official feed indexers + 4 parallel Gemini 4 Hydrogen Google Search Grounding collectors…",
    }
    _save_job(job_doc)

    async def _worker() -> None:
        try:
            result = await _run_sweep_common(audiences=audiences, mode=mode, is_cron=is_cron)
            _save_job({
                "jobId": job_id,
                "status": "completed",
                "progressPct": 100,
                "startedAt": now_iso,
                "completedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "runRecord": result["runRecord"],
                "budget": result["budget"],
            })
        except Exception as exc:
            _save_job({
                "jobId": job_id,
                "status": "error",
                "progressPct": 0,
                "startedAt": now_iso,
                "error": str(exc),
            })

    task = asyncio.create_task(_worker())
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return job_doc


@app.post("/api/research/run")
async def run_research(request: Request, response: Response, authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    _verify_firebase_user(authorization, require_admin=True)
    body = await _safe_json_body(request)
    audiences = body.get("audiences") or ["executive", "congress", "navy", "public"]
    mode = str(body.get("mode") or "deep_research")
    state = _get_or_init_state()
    budget = _get_or_init_budget(state)
    cap = float(state.get("settings", {}).get("budgetConfig", {}).get("monthlyCapUsd", TIER_B_DEFAULT_CAP_USD))
    if float(budget.get("monthSpendUsd", 0.0)) >= cap and mode != "offline_simulation":
        raise HTTPException(status_code=429, detail=f"Monthly HII Sentiment Polling budget cap (${cap:.2f}) reached.")
    response.status_code = 202
    return _launch_async_sweep(audiences=audiences, mode=mode, is_cron=False)


@app.get("/api/research/status/{job_id}")
def get_research_status(job_id: str, authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    _verify_firebase_user(authorization, require_admin=False)
    job = _get_job()
    if not job or job.get("jobId") != job_id:
        raise HTTPException(status_code=404, detail="Research job not found")
    if job.get("status") == "completed":
        state = _get_or_init_state()
        budget = _get_or_init_budget(state)
        return {
            **job,
            "state": state,
            "budget": _format_budget_status(budget),
        }
    return job


@app.post("/api/cron/monday-sweep")
async def cron_monday_sweep(request: Request, response: Response, authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    _, is_scheduler = _verify_cron_or_admin(authorization)
    body = await _safe_json_body(request)
    state = _get_or_init_state()
    sched = state.get("settings", {}).get("schedule", {})
    audiences = body.get("audiences") or sched.get("audiences") or ["executive", "congress", "navy", "public"]
    mode = str(body.get("mode") or sched.get("mode") or "deep_research")
    if is_scheduler:
        # Cloud Scheduler talks directly to Cloud Run with a 300s deadline
        return await _run_sweep_common(audiences=audiences, mode=mode, is_cron=True)
    # Browser calls go through Firebase Hosting (60s proxy limit) -> async 202 + polling
    response.status_code = 202
    return _launch_async_sweep(audiences=audiences, mode=mode, is_cron=True)
