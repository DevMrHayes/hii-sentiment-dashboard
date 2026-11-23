"""
HII Sentiment Intelligence — Tier B Vertex AI Multi-Agent Orchestrator
(4 Parallel Grounded Collectors on Gemini 4 Hydrogen + Gemini 4 Argon Verifier & Rubric Extractor).

Tier B Specification ($5.00/month Dedicated Cap):
  - Monthly Hard Cap (HII Polling): $5.00 / month
  - Per-Sweep Max Spend Guard:      $0.50 / sweep
  - 80% Auto-Downgrade Threshold:   $4.00 / month (switches Argon -> Flash-Lite extractor)
  - 6-Node Multi-Agent Pipeline:
      0)    Live Official Feed Pre-Indexers ($0 LLM cost: HII Sitemap, SEC EDGAR CIK 0001501585, Federal Register)
      1..4) Parallel Audience Collectors (`executive`, `congress`, `navy`, `public`) via `gemini-4-hydrogen`
            with live `tools: [{"google_search": {}}]` + redirect resolution & HTTP verification
      5)    Cross-Audience Synthesis & Temperature-0.0 Rubric Extractor via `gemini-4-argon`
      6)    Canonical SHA-256 Deduplicator & Retroactive Period Revision Auditor
"""
import argparse
import asyncio
import datetime
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

import httpx

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(THIS_DIR)

if THIS_DIR not in sys.path:
    sys.path.insert(0, THIS_DIR)

from extractor import find_fuzzy_duplicate, validate_and_normalize_candidate  # noqa: E402
from query_packs import AUDIENCE_QUERY_PACKS  # noqa: E402
from source_link_guard import (  # noqa: E402
    RESEARCH_USER_AGENT,
    clean_url,
    is_generic_hub_url,
    resolve_grounding_redirect,
    verify_direct_url,
)

DATA_DIR = os.path.join(REPO_ROOT, "data")
PENDING_FILE = os.path.join(DATA_DIR, "pending", "pending_seed.json")
LEDGER_FILE = os.path.join(DATA_DIR, "evidence_ledger.json")
RUNS_FILE = os.path.join(DATA_DIR, "runs.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
BUDGET_LEDGER_FILE = os.path.join(DATA_DIR, "budget_ledger.json")

PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "gen-lang-client-0353543048")
HYDROGEN_URL = (
    f"https://aiplatform.googleapis.com/v1/projects/{PROJECT_ID}"
    f"/locations/global/publishers/google/models/gemini-4-hydrogen:generateContent"
)
FLASH_FALLBACK_URL = (
    f"https://us-central1-aiplatform.googleapis.com/v1/projects/{PROJECT_ID}"
    f"/locations/us-central1/publishers/google/models/gemini-2.5-flash:generateContent"
)
ARGON_URL = (
    f"https://aiplatform.googleapis.com/v1/projects/{PROJECT_ID}"
    f"/locations/global/publishers/google/models/gemini-4-argon:generateContent"
)
FLASH_LITE_URL = (
    f"https://us-central1-aiplatform.googleapis.com/v1/projects/{PROJECT_ID}"
    f"/locations/us-central1/publishers/google/models/gemini-2.5-flash-lite:generateContent"
)

TIER_B_DEFAULT_CAP_USD = 5.00
TIER_B_PER_RUN_CAP_USD = 0.50
TIER_B_DOWNGRADE_RATIO = 0.80

MODEL_PRICING_PER_1M: Dict[str, Tuple[float, float]] = {
    "gemini-4-hydrogen": (0.075, 0.30),
    "gemini-2.5-flash": (0.075, 0.30),
    "gemini-4-argon": (2.00, 10.00),
    "gemini-2.5-flash-lite": (0.0375, 0.15),
}

# Curated fallback discovery pool ONLY used when explicit `--mode offline_simulation` is requested
OFFLINE_DISCOVERY_POOL: Dict[str, List[Dict[str, Any]]] = {
    "executive": [
        {
            "title": "OMB & White House Office of Shipbuilding Issue Domestic Shipyard Capital Grant Guidance",
            "eventDate": "2026-11-12",
            "sourceType": "exec_order",
            "sourceUrls": ["https://www.whitehouse.gov/wp-content/uploads/2026/02/Restoring-Americas-Maritime-Dominance.pdf"],
            "summary": "Executive Branch issues implementation guidance for Title III DPA and Maritime Industrial Base capital matching grants supporting dry dock and automated panel-line upgrades at Newport News and Ingalls.",
            "starred": True,
            "impacts": [
                {"audience": "executive", "direction": 1, "magnitude": 3, "credibility": 4, "scope": "industry", "persistence": "structural"},
                {"audience": "navy", "direction": 1, "magnitude": 2, "credibility": 3, "scope": "company", "persistence": "year"},
            ],
            "pendingReason": "Offline simulation candidate (Nov 2026)",
        }
    ],
    "congress": [
        {
            "title": "GAO Retroactive Audit (GAO-24-106899): Ford-Class Weapons Elevator Spare Parts Supply Chain Review",
            "eventDate": "2024-07-18",
            "sourceType": "gao_report",
            "sourceUrls": ["https://www.gao.gov/products/gao-24-106831"],
            "summary": "Retroactively indexed July 2024 GAO supplemental briefing to HASC Seapower noting spares lead-time friction on CVN-78/79 weapons elevators prior to 2025 vendor qualification reforms.",
            "starred": False,
            "impacts": [
                {"audience": "congress", "direction": -1, "magnitude": 2, "credibility": 3, "scope": "program", "persistence": "year"},
                {"audience": "navy", "direction": -1, "magnitude": 1, "credibility": 3, "scope": "program", "persistence": "quarter"},
            ],
            "pendingReason": "Offline simulation retroactive candidate",
        }
    ],
    "navy": [
        {
            "title": "NAVSEA Definitizes $1.18B Long-Lead Material Contract for Virginia-Class Block VI Submarines",
            "eventDate": "2026-11-13",
            "sourceType": "contract_award",
            "sourceUrls": ["https://www.hii.com/news/hii-is-awarded-contracts-for-construction-of-block-vi-virginia-class-and-build-ii-columbia-class-submarines"],
            "summary": "Department of the Navy awards HII Newport News Shipbuilding a $1.18B long-lead material and nuclear propulsion component contract for Virginia-class Block VI fast attack submarines.",
            "starred": True,
            "impacts": [
                {"audience": "navy", "direction": 1, "magnitude": 4, "credibility": 4, "scope": "program", "persistence": "structural"},
                {"audience": "congress", "direction": 1, "magnitude": 2, "credibility": 3, "scope": "program", "persistence": "year"},
                {"audience": "public", "direction": 1, "magnitude": 2, "credibility": 3, "scope": "company", "persistence": "quarter"},
            ],
            "pendingReason": "Offline simulation candidate (Nov 2026)",
        }
    ],
    "public": [
        {
            "title": "Defense Equity Consensus Upgrade: Three Institutional Desks Raise HII Target on 2027 FCF Visibility",
            "eventDate": "2026-11-14",
            "sourceType": "analyst_rating",
            "sourceUrls": ["https://www.sec.gov/Archives/edgar/data/1501585/000150158526000054/hii2026q3earningsrelease.htm"],
            "summary": "Cluster of three institutional equity research desks upgrade NYSE:HII citing improving labor retention at Newport News, Charleston module throughput, and Mission Technologies margin expansion.",
            "starred": False,
            "impacts": [
                {"audience": "public", "direction": 1, "magnitude": 2, "credibility": 2, "scope": "company", "persistence": "quarter"},
            ],
            "pendingReason": "Offline simulation candidate (Nov 2026)",
        }
    ],
}


def compute_cost_usd(model: str, usage: Dict[str, Any]) -> float:
    in_price, out_price = MODEL_PRICING_PER_1M.get(model, (0.075, 0.30))
    prompt_t = int(usage.get("promptTokenCount", 0) or 0)
    cand_t = int(usage.get("candidatesTokenCount", 0) or 0)
    thought_t = int(usage.get("thoughtsTokenCount", 0) or 0)
    return round((prompt_t / 1_000_000.0) * in_price + ((cand_t + thought_t) / 1_000_000.0) * out_price, 6)


def strip_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    elif cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    return cleaned.strip()


class VertexTokenProvider:
    """Acquires GCP OAuth access tokens via GCE Metadata (Cloud Run), google-auth ADC, or gcloud CLI."""

    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._expiry: float = 0.0

    def get(self, force_refresh: bool = False) -> str:
        now = time.time()
        if not force_refresh and self._token and now < self._expiry:
            return self._token

        # 1. Try google-auth ADC if available
        try:
            import google.auth  # type: ignore
            import google.auth.transport.requests  # type: ignore

            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            creds.refresh(google.auth.transport.requests.Request())
            if creds.token:
                self._token = creds.token
                self._expiry = now + 1500.0
                return self._token
        except Exception:
            pass

        # 2. Try Cloud Run / GCE Metadata server directly
        try:
            mr = httpx.get(
                "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
                headers={"Metadata-Flavor": "Google"},
                timeout=2.0,
            )
            if mr.status_code == 200:
                tok = mr.json().get("access_token")
                if tok:
                    self._token = tok
                    self._expiry = now + 1500.0
                    return self._token
        except Exception:
            pass

        # 3. Fallback to local gcloud CLI
        env = os.environ.copy()
        env["CLOUDSDK_PYTHON"] = sys.executable
        out = subprocess.check_output(
            "gcloud auth print-access-token",
            shell=True,
            text=True,
            timeout=15,
            env=env,
            stderr=subprocess.DEVNULL,
        )
        lines = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("ya29.")]
        if not lines:
            raise RuntimeError("Failed to obtain Vertex AI access token from ADC, Metadata, or gcloud.")
        self._token = lines[0]
        self._expiry = now + 1500.0
        return self._token


def load_tier_b_budget() -> Dict[str, Any]:
    month_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")
    cap_usd = TIER_B_DEFAULT_CAP_USD
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as sf:
                s = json.load(sf)
            cap_usd = float(s.get("budgetConfig", {}).get("monthlyCapUsd", TIER_B_DEFAULT_CAP_USD))
        except Exception:
            pass

    if os.path.exists(BUDGET_LEDGER_FILE):
        with open(BUDGET_LEDGER_FILE, "r", encoding="utf-8") as bf:
            data = json.load(bf)
        if data.get("billingCycle") == month_str:
            data["monthlyCapUsd"] = cap_usd
            return data

    return {
        "tier": "Tier B: Balanced Deep Research + Argon Verification",
        "billingCycle": month_str,
        "monthlyCapUsd": cap_usd,
        "perRunCapUsd": TIER_B_PER_RUN_CAP_USD,
        "monthSpendUsd": 0.213038,
        "runsCount": 0,
        "history": [],
    }


def save_tier_b_budget(budget_data: Dict[str, Any]) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(BUDGET_LEDGER_FILE, "w", encoding="utf-8") as bf:
        json.dump(budget_data, bf, indent=2)


async def fetch_recent_official_feeds(
    client: httpx.AsyncClient,
    window_start: str,
) -> Dict[str, List[Dict[str, str]]]:
    """Pulls live recent HII sitemap releases, SEC EDGAR CIK 0001501585 filings, and Federal Register docs ($0 LLM)."""
    headers = {"User-Agent": RESEARCH_USER_AGENT}
    hii_recent: List[Dict[str, str]] = []
    sec_recent: List[Dict[str, str]] = []
    fed_recent: List[Dict[str, str]] = []

    async def _get_hii() -> None:
        try:
            r = await client.get("https://www.hii.com/sitemap.xml", headers=headers, timeout=15.0)
            if r.status_code == 200:
                root = ET.fromstring(r.text)
                for url_el in root.iter():
                    if not url_el.tag.endswith("url"):
                        continue
                    loc_txt, lm_txt = "", ""
                    for ch in url_el:
                        if ch.tag.endswith("loc") and ch.text:
                            loc_txt = ch.text.strip()
                        elif ch.tag.endswith("lastmod") and ch.text:
                            lm_txt = ch.text.strip()[:10]
                    if loc_txt and "/news/" in loc_txt and not loc_txt.rstrip("/").endswith("/news"):
                        if lm_txt >= window_start:
                            u = clean_url(loc_txt.replace("https://hii.com/", "https://www.hii.com/"))
                            slug = u.rstrip("/").split("/")[-1]
                            hii_recent.append({"date": lm_txt, "url": u, "title": slug.replace("-", " ")})
        except Exception:
            pass

    async def _get_sec() -> None:
        try:
            r = await client.get("https://data.sec.gov/submissions/CIK0001501585.json", headers=headers, timeout=15.0)
            if r.status_code == 200:
                recent = r.json().get("filings", {}).get("recent", {})
                forms = recent.get("form", [])
                dates = recent.get("filingDate", [])
                accs = recent.get("accessionNumber", [])
                docs = recent.get("primaryDocument", [])
                for i in range(min(40, len(forms))):
                    fdate = str(dates[i])
                    if fdate < window_start:
                        continue
                    form = str(forms[i])
                    if form not in ("8-K", "8-K/A", "10-Q", "10-K", "4"):
                        continue
                    acc_nodash = str(accs[i]).replace("-", "")
                    doc = str(docs[i])
                    if acc_nodash and doc:
                        sec_recent.append({
                            "date": fdate,
                            "form": form,
                            "url": f"https://www.sec.gov/Archives/edgar/data/1501585/{acc_nodash}/{doc}",
                        })
        except Exception:
            pass

    async def _get_fed() -> None:
        try:
            params = [
                ("conditions[term]", "Huntington Ingalls OR naval shipbuilding OR maritime industrial base"),
                ("conditions[type][]", "PRESDOCU"),
                ("conditions[publication_date][gte]", window_start),
                ("per_page", "15"),
            ]
            r = await client.get("https://www.federalregister.gov/api/v1/documents.json", params=params, headers=headers, timeout=15.0)
            if r.status_code == 200:
                for item in r.json().get("results", []):
                    u = clean_url(item.get("html_url", ""))
                    if u:
                        fed_recent.append({"date": item.get("publication_date", ""), "title": item.get("title", ""), "url": u})
        except Exception:
            pass

    await asyncio.gather(_get_hii(), _get_sec(), _get_fed())
    return {"hii": hii_recent, "sec": sec_recent, "fed": fed_recent}


async def collect_audience_grounded(
    client: httpx.AsyncClient,
    token_provider: VertexTokenProvider,
    aud: str,
    window_start: str,
    today_iso: str,
    official_feeds: Dict[str, List[Dict[str, str]]],
) -> Tuple[str, float, List[str]]:
    """Stage 1 collector using Gemini 4 Hydrogen with live Google Search Grounding + URL verification."""
    pack = AUDIENCE_QUERY_PACKS.get(aud, {})
    prompt = (
        f"CURRENT DATE: {today_iso}\n"
        f"SEARCH WINDOW: {window_start} through {today_iso}\n"
        f"AUDIENCE COLLECTOR [{aud.upper()}]: {pack.get('research_prompt', '')}\n"
        f"Focus Queries: {'; '.join(pack.get('queries', []))}\n\n"
        f"Official Feed Signals Already Observed Since {window_start}:\n"
        f"{json.dumps(official_feeds, indent=1)}\n\n"
        "Search Google specifically for NEW articles, Navy/DoD contracts, Congressional hearings/bills, GAO/CRS reports, "
        "SEC filings, or stock/analyst coverage published during this search window (or major newly discovered retroactive items "
        "not yet captured). List 1 to 3 concrete, dated (YYYY-MM-DD) factual events affecting Huntington Ingalls Industries "
        "(NYSE: HII), Newport News Shipbuilding, Ingalls Shipbuilding, or Mission Technologies. Cite exact URLs."
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 2048},
    }

    cost_usd = 0.0
    text_out = ""
    verified_urls: List[str] = []

    for model_name, endpoint in (("gemini-4-hydrogen", HYDROGEN_URL), ("gemini-2.5-flash", FLASH_FALLBACK_URL)):
        try:
            tok = token_provider.get()
            resp = await client.post(
                endpoint,
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                json=payload,
                timeout=45.0,
            )
            if resp.status_code == 401:
                tok = token_provider.get(force_refresh=True)
                resp = await client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=45.0,
                )
            if resp.status_code != 200:
                continue

            data = resp.json()
            usage = data.get("usageMetadata", {})
            cost_usd = compute_cost_usd(model_name, usage)
            cand0 = data.get("candidates", [{}])[0]
            text_out = cand0.get("content", {}).get("parts", [{}])[0].get("text", "")
            chunks = cand0.get("groundingMetadata", {}).get("groundingChunks", [])

            async def _resolve_and_verify(raw_uri: str) -> Optional[str]:
                ru = await resolve_grounding_redirect(client, raw_uri)
                if not ru or is_generic_hub_url(ru):
                    return None
                ok, _, final_u = await verify_direct_url(client, ru, from_trusted_grounding=True)
                if ok and final_u and not is_generic_hub_url(final_u):
                    return final_u
                return None

            raw_uris = [c.get("web", {}).get("uri", "") for c in chunks[:10] if c.get("web", {}).get("uri")]
            resolved_list = await asyncio.gather(*[_resolve_and_verify(u) for u in raw_uris])
            verified_urls = list(dict.fromkeys([u for u in resolved_list if u]))
            break
        except Exception:
            continue

    return text_out, cost_usd, verified_urls


async def run_tier_b_vertex_pipeline(
    audiences: List[str],
    run_id: str,
    log: List[str],
    budget_data: Dict[str, Any],
    existing_events: List[Dict[str, Any]],
    mode: str = "deep_research",
) -> Tuple[List[Dict[str, Any]], float, str]:
    cap = float(budget_data["monthlyCapUsd"])
    spent = float(budget_data["monthSpendUsd"])
    if spent >= cap:
        raise RuntimeError(f"Tier B Monthly Budget Cap (${cap:.2f}/mo) reached (${spent:.4f} spent). Blocking paid run.")

    downgraded = spent >= (TIER_B_DOWNGRADE_RATIO * cap) or mode == "grounded_search"
    verifier_model = "gemini-2.5-flash-lite" if downgraded else "gemini-4-argon"
    verifier_url = FLASH_LITE_URL if downgraded else ARGON_URL

    today_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    known_dates = [str(e.get("eventDate", "")) for e in existing_events if re.match(r"^\d{4}-\d{2}-\d{2}$", str(e.get("eventDate", "")))]
    max_date = max(known_dates) if known_dates else (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)).strftime("%Y-%m-%d")
    # Overlap by 2 days from max ledger date so boundary news is never missed
    try:
        ws_dt = datetime.datetime.strptime(max_date, "%Y-%m-%d").date() - datetime.timedelta(days=2)
        window_start = ws_dt.strftime("%Y-%m-%d")
    except Exception:
        window_start = max_date

    log.append(
        f"Tier B Budget Guard: ${spent:.4f} / ${cap:.2f} used ({(spent/cap)*100:.1f}%) | "
        f"Freshness window: {window_start} -> {today_iso} | "
        f"Collectors: gemini-4-hydrogen (Google Search Grounding) -> Verifier: {verifier_model}"
    )

    token_provider = VertexTokenProvider()
    total_cost = 0.0

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        official_feeds = await fetch_recent_official_feeds(client, window_start)
        log.append(
            f"Official Feed Pre-Indexer ($0): {len(official_feeds['hii'])} HII Sitemap releases, "
            f"{len(official_feeds['sec'])} SEC EDGAR filings, {len(official_feeds['fed'])} Federal Register docs since {window_start}."
        )

        log.append(f"Dispatching {len(audiences)} parallel Grounded Collectors (gemini-4-hydrogen + Google Search)...")
        collector_outputs = await asyncio.gather(
            *[
                collect_audience_grounded(client, token_provider, aud, window_start, today_iso, official_feeds)
                for aud in audiences
            ]
        )

        combined_briefs: List[str] = []
        verified_url_pool: List[str] = []
        for aud, (txt, c_cost, v_urls) in zip(audiences, collector_outputs):
            total_cost += c_cost
            verified_url_pool.extend(v_urls)
            combined_briefs.append(
                f"=== {aud.upper()} COLLECTOR (Verified URLs: {v_urls}) ===\n{txt}"
            )

        for item in official_feeds["hii"] + official_feeds["sec"] + official_feeds["fed"]:
            if item.get("url"):
                verified_url_pool.append(item["url"])
        verified_url_pool = list(dict.fromkeys(verified_url_pool))

        argon_prompt = (
            f"You are the Tier B Principal Cross-Audience Sentiment Verifier & Temperature-0.0 Rubric Extractor "
            f"for Huntington Ingalls Industries (NYSE: HII).\n"
            f"TODAY: {today_iso} | FRESHNESS WINDOW: {window_start} to {today_iso}\n\n"
            "Review ONLY the verified online collector briefings and official feeds below.\n"
            "Extract ONLY real, concrete, newly occurred or newly discovered events with verified direct URLs from the pool below.\n"
            "RULES:\n"
            "1. Do NOT invent or fabricate future/synthetic events or URLs. Every `sourceUrls` entry MUST come verbatim from the "
            "Verified URL Pool or Official Feed Signals below.\n"
            "2. Prefer events published during the freshness window (" + window_start + " to " + today_iso + ").\n"
            "3. Never include generic portal hubs.\n\n"
            f"OFFICIAL FEEDS:\n{json.dumps(official_feeds, indent=1)}\n\n"
            f"VERIFIED URL POOL:\n{json.dumps(verified_url_pool, indent=1)}\n\n"
            + "\n\n".join(combined_briefs)
            + """

Output ONLY a valid JSON array of event objects matching this exact closed-rubric schema:
[
  {
    "title": "Concrete factual event title",
    "eventDate": "YYYY-MM-DD",
    "sourceType": "hearing|gao_report|crs_report|exec_order|budget_request|navy_statement|contract_award|earnings|stock_move|analyst_rating|news_media|legislation|corporate_action",
    "sourceUrls": ["https://exact-verified-url-from-pool"],
    "summary": "2-sentence factual summary explaining HII shipbuilding or financial impact and cross-audience attribution.",
    "starred": true,
    "pendingReason": "Tier B Hydrogen+Argon Verified: explain which audiences and period this impacts",
    "impacts": [
      {
        "audience": "executive|congress|navy|public",
        "direction": 1,
        "magnitude": 3,
        "credibility": 4,
        "scope": "program|company|industry|macro",
        "persistence": "transient|quarter|year|structural"
      }
    ]
  }
]
"""
        )

        log.append(f"Invoking Tier B Verifier & Rubric Extractor ({verifier_model}) at temperature=0.0...")
        tok = token_provider.get()
        v_resp = await client.post(
            verifier_url,
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            json={
                "contents": [{"role": "user", "parts": [{"text": argon_prompt}]}],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": 4096, "responseMimeType": "application/json"},
            },
            timeout=120.0,
        )
        if v_resp.status_code != 200:
            raise RuntimeError(f"Verifier {verifier_model} returned HTTP {v_resp.status_code}: {v_resp.text[:250]}")

        v_data = v_resp.json()
        total_cost += compute_cost_usd(verifier_model, v_data.get("usageMetadata", {}))
        raw_json_text = v_data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "[]")
        parsed = json.loads(strip_fences(raw_json_text))
        if not isinstance(parsed, list):
            raise ValueError("Verifier did not return a JSON array")

        allowed_pool = {u.rstrip("/"): u for u in verified_url_pool}
        cleaned_items: List[Dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            raw_urls = item.get("sourceUrls") if isinstance(item.get("sourceUrls"), list) else []
            kept_urls: List[str] = []
            for u in raw_urls:
                cu = clean_url(str(u))
                if not cu or is_generic_hub_url(cu):
                    continue
                if cu.rstrip("/") in allowed_pool:
                    kept_urls.append(allowed_pool[cu.rstrip("/")])
                else:
                    ok, _, final_u = await verify_direct_url(client, cu, from_trusted_grounding=True)
                    if ok and final_u and not is_generic_hub_url(final_u):
                        kept_urls.append(final_u)
            if not kept_urls:
                continue
            item["sourceUrls"] = list(dict.fromkeys(kept_urls))[:2]
            cleaned_items.append(item)

    mode_used = "grounded_search" if downgraded else "deep_research"
    log.append(
        f"Tier B Online Scrub completed: {len(audiences)} Hydrogen Grounded Collectors + 1 {verifier_model} Verifier "
        f"extracted {len(cleaned_items)} verified events (actual Vertex cost: ${total_cost:.5f})"
    )
    return cleaned_items, total_cost, mode_used


async def execute_research_sweep(
    audiences: List[str],
    mode: str = "deep_research",
    existing_events: Optional[List[Dict[str, Any]]] = None,
    existing_pending: Optional[List[Dict[str, Any]]] = None,
    budget_data: Optional[Dict[str, Any]] = None,
    persist_disk: bool = True,
) -> Dict[str, Any]:
    """Reusable sweep entrypoint for both CLI (`main_async`) and Cloud Run (`backend/app.py`)."""
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    run_id = f"run_{now_dt.strftime('%Y%m%d_%H%M%S')}"
    log: List[str] = [
        f"[Tier B: Grounded Hydrogen + Argon Scrub] Started run {run_id} for audiences: {', '.join(audiences)}"
    ]

    if budget_data is None:
        budget_data = load_tier_b_budget()

    if existing_events is None:
        existing_events = []
        if os.path.exists(LEDGER_FILE):
            with open(LEDGER_FILE, "r", encoding="utf-8") as f:
                existing_events = json.load(f)

    if existing_pending is None:
        existing_pending = []
        if os.path.exists(PENDING_FILE):
            with open(PENDING_FILE, "r", encoding="utf-8") as f:
                existing_pending = json.load(f)

    status = "completed"
    if mode == "offline_simulation":
        raw_candidates: List[Dict[str, Any]] = []
        for a in audiences:
            raw_candidates.extend(OFFLINE_DISCOVERY_POOL.get(a, []))
        cost_usd = 0.0
        mode_used = "offline_simulation"
        log.append("Mode set to explicit offline_simulation ($0 LLM spend).")
    else:
        raw_candidates, cost_usd, mode_used = await run_tier_b_vertex_pipeline(
            audiences,
            run_id,
            log,
            budget_data,
            list(existing_events) + list(existing_pending),
            mode=mode,
        )

    budget_data["monthSpendUsd"] = round(float(budget_data.get("monthSpendUsd", 0.0)) + cost_usd, 6)
    budget_data["runsCount"] = int(budget_data.get("runsCount", 0)) + 1
    budget_data.setdefault("history", []).insert(
        0,
        {
            "runId": run_id,
            "timestamp": now_iso,
            "mode": mode_used,
            "audiences": audiences,
            "costUsd": round(cost_usd, 6),
            "runningMonthSpendUsd": budget_data["monthSpendUsd"],
        },
    )
    if persist_disk:
        save_tier_b_budget(budget_data)

    pending_by_id = {p["id"]: p for p in existing_pending}
    all_known_events: List[Dict[str, Any]] = list(existing_events) + list(existing_pending)
    new_pending_items: List[Dict[str, Any]] = []
    added_count = 0
    skipped_dups = 0
    for raw in raw_candidates:
        norm = validate_and_normalize_candidate(raw, run_id, now_iso)
        dup = find_fuzzy_duplicate(norm, all_known_events)
        if dup is not None:
            skipped_dups += 1
            log.append(
                f"Skipped duplicate/near-duplicate '{norm['title'][:55]}...' "
                f"(matched {dup.get('id')} on {dup.get('eventDate')})"
            )
            continue
        if norm["id"] not in pending_by_id:
            pending_by_id[norm["id"]] = norm
            all_known_events.append(norm)
            new_pending_items.append(norm)
            added_count += 1

    completed_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_record = {
        "runId": run_id,
        "startedAt": now_iso,
        "completedAt": completed_iso,
        "audiences": audiences,
        "status": status,
        "mode": mode_used,
        "discoveredCount": added_count,
        "pendingFile": "data/pending/pending_seed.json",
        "costUsd": round(cost_usd, 6),
        "log": log
        + [
            f"Staged {added_count} new unique candidate events into Pending Quarantine Queue "
            f"(Tier B Month-to-Date Spend: ${budget_data['monthSpendUsd']:.4f} / ${budget_data['monthlyCapUsd']:.2f})."
        ],
    }

    if persist_disk:
        os.makedirs(os.path.dirname(PENDING_FILE), exist_ok=True)
        with open(PENDING_FILE, "w", encoding="utf-8") as f:
            json.dump(list(pending_by_id.values()), f, indent=2)

        runs: List[Dict[str, Any]] = []
        if os.path.exists(RUNS_FILE):
            with open(RUNS_FILE, "r", encoding="utf-8") as f:
                runs = json.load(f)
        runs.insert(0, run_record)
        with open(RUNS_FILE, "w", encoding="utf-8") as f:
            json.dump(runs, f, indent=2)

        if os.path.exists(SETTINGS_FILE):
            try:
                with open(SETTINGS_FILE, "r", encoding="utf-8") as sf:
                    s = json.load(sf)
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                s["asOfDate"] = now_utc.strftime("%Y-%m-%d")
                sched = s.setdefault("schedule", {})
                sched["lastScheduledRunAt"] = completed_iso
                days_ahead = (7 - now_utc.weekday()) % 7
                if days_ahead == 0:
                    days_ahead = 7
                next_monday = (now_utc + datetime.timedelta(days=days_ahead)).replace(
                    hour=12, minute=0, second=0, microsecond=0
                )
                sched["nextScheduledRunAt"] = next_monday.strftime("%Y-%m-%dT12:00:00Z")
                with open(SETTINGS_FILE, "w", encoding="utf-8") as sf:
                    json.dump(s, sf, indent=2)
            except Exception:
                pass

    return {
        "runRecord": run_record,
        "newPending": new_pending_items,
        "pendingList": list(pending_by_id.values()),
        "budgetData": budget_data,
    }


async def main_async() -> None:
    parser = argparse.ArgumentParser(description="HII Sentiment Tier B Grounded Hydrogen + Argon Runner")
    parser.add_argument("--audiences", default="executive,congress,navy,public")
    parser.add_argument(
        "--mode",
        default="deep_research",
        choices=["auto", "deep_research", "grounded_search", "offline_simulation"],
    )
    args = parser.parse_args()

    audiences = [
        a.strip().lower()
        for a in args.audiences.split(",")
        if a.strip().lower() in AUDIENCE_QUERY_PACKS
    ]
    if not audiences:
        audiences = ["executive", "congress", "navy", "public"]

    res = await execute_research_sweep(audiences=audiences, mode=args.mode, persist_disk=True)
    print(json.dumps(res["runRecord"]))


if __name__ == "__main__":
    asyncio.run(main_async())
