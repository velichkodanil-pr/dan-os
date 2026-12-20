"""R16 Railway fleet watch: «a bot went down» on the owner's wrist.

Every FLEET_POLL_MIN minutes one GraphQL query lists every service of every
project in the workspace with its latest deployment. A latest deployment
that is FAILED (build broke) or CRASHED (process died) pages once per
deployment (attention kind railway.down, P1); the next good deployment of
the same service says it recovered (railway.up, P2). Cron services that exit
cleanly end as SUCCESS and never page.

The token is a Railway ACCOUNT token (Workspace = «No workspace») in the
RAILWAY_API_TOKEN variable — never logged. Read-only: this module never
redeploys or restarts anything.
"""
from __future__ import annotations

import json
import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

URL = "https://backboard.railway.app/graphql/v2"
STATE_KEY = "fleet_state"
BAD = {"FAILED", "CRASHED"}
GOOD = {"SUCCESS", "SLEEPING"}

QUERY = """query { me { workspaces { projects { edges { node { name
  services { edges { node { id name
    serviceInstances { edges { node { environmentId
      latestDeployment { id status createdAt } } } } } } } } } } } } }"""


def enabled() -> bool:
    return bool(settings.railway_api_token and settings.fleet_poll_min > 0)


def parse(data: dict) -> list[dict]:
    """Pure: GraphQL answer → [{key, project, service, deployment, status}]."""
    out = []
    ignore = {x.strip().casefold() for x in settings.fleet_ignore.split(",") if x.strip()}
    for ws in ((data or {}).get("me") or {}).get("workspaces") or []:
        for pe in ((ws.get("projects") or {}).get("edges") or []):
            proj = pe.get("node") or {}
            for se in ((proj.get("services") or {}).get("edges") or []):
                svc = se.get("node") or {}
                if (svc.get("name") or "").casefold() in ignore:
                    continue
                for ie in ((svc.get("serviceInstances") or {}).get("edges") or []):
                    inst = ie.get("node") or {}
                    dep = inst.get("latestDeployment") or {}
                    if not dep.get("id"):
                        continue
                    out.append({"key": f"{svc.get('id')}:{inst.get('environmentId')}",
                                "project": proj.get("name") or "?",
                                "service": svc.get("name") or "?",
                                "deployment": dep["id"],
                                "status": (dep.get("status") or "").upper()})
    return out


def diff(state: dict, services: list[dict]) -> tuple[list[dict], list[dict], dict]:
    """Pure: (went_down, recovered, new_state). The first run only records
    the fleet: a service that was already broken before DAN.OS looked pages
    once, a healthy one says nothing."""
    first = not state
    down, up, new = [], [], {}
    for s in services:
        prev = state.get(s["key"]) or {}
        rec = {"bad": prev.get("bad", False), "alerted": prev.get("alerted", "")}
        if s["status"] in BAD:
            if rec["alerted"] != s["deployment"]:
                down.append(s)
                rec["alerted"] = s["deployment"]
            rec["bad"] = True
        elif s["status"] in GOOD:
            if rec["bad"] and not first:
                up.append(s)
            rec["bad"] = False
            rec["alerted"] = ""
        new[s["key"]] = rec
    return down, up, new


async def fetch() -> list[dict]:
    headers = {"Authorization": f"Bearer {settings.railway_api_token}",
               "Content-Type": "application/json",
               "User-Agent": "curl/8.5.0"}   # Cloudflare refuses some client UAs
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(URL, headers=headers, json={"query": QUERY})
    if r.status_code != 200:
        raise RuntimeError(f"railway api {r.status_code}")
    body = r.json()
    if body.get("errors"):
        msg = str((body["errors"][0] or {}).get("message", ""))[:120]
        raise RuntimeError(f"railway api error: {msg}")
    return parse(body.get("data") or {})


async def tick() -> None:
    """Scheduler job. Silent unless something changed."""
    from app import db as database
    from app.core import attention
    from app.models import AppState
    if not enabled():
        return
    services = await fetch()
    async with database.session() as db:
        row = await db.get(AppState, STATE_KEY)
        try:
            state = json.loads(row.value) if row and row.value else {}
        except ValueError:
            state = {}
        down, up, new = diff(state, services)
        row = row or AppState(key=STATE_KEY)
        row.value = json.dumps(new)
        db.add(row)
        await db.commit()
    if not state:
        logger.info("fleet: watching %d services", len(services))
    for s in down:
        what = "деплой не зібрався" if s["status"] == "FAILED" else "впав"
        await attention.emit("railway.down", f"🛑 {s['service']}: {what}",
                             f"Railway · {s['project']}. Логи — railway.com.",
                             dedupe=s["deployment"])
    for s in up:
        await attention.emit("railway.up", f"✅ {s['service']} знову працює",
                             f"Railway · {s['project']}", dedupe=s["deployment"])
