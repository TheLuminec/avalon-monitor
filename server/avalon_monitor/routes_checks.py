"""Checks API: the host page's Checks panel (viewer) and `avm check` (agent token, its own host only).
Every change re-renders the host's AVM_WATCH_* settings from its check rows (see checks.py)."""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import checks as ck
from . import services as sv
from .auth import Identity
from .config import settings
from .core import db, hub, require_agent, require_same_origin, require_operator, require_viewer
from .db import HostRow
from .routes_ops import JOB_MODES, tracked_public

log = logging.getLogger("avalon.checks")
router = APIRouter(prefix="/api/v1")

# The non-check host settings the panel edits (every key of the UI's SETTING_LABELS: the panel sends them all, and the
# checklist must show the current AVM_DATA_USE, or saving another setting would erase a sticky data-use flag).
SETTING_KEYS = ("AVM_COMMIT_WARN_PCT", "AVM_TAILSCALE_MIN", "AVM_DATA_USE", "AVM_PROCESSES", "AVM_TAGS")
ALERT_MODE = r"^(" + "|".join(JOB_MODES) + r")$"   # the modes a dashboard prompt may use (routes_ops.JOB_MODES)
# what an agent token may not change on a check an operator raised above plan: who is woken, where, and for what
OPERATOR_ONLY_WHEN_RAISED = ("target", "notify", "notify_cwd")


class CheckIn(BaseModel):
    kind: str = Field(pattern=r"^(" + "|".join(ck.KINDS) + r")$")
    target: str = Field(min_length=1, max_length=400)
    label: Optional[str] = Field(default=None, max_length=120)
    ttl_sec: Optional[float] = Field(default=None, gt=0, le=90 * 86400)
    notify: Optional[str] = Field(default=None, pattern=r"^(none|new|self|tracked:\d+)$")
    notify_cwd: Optional[str] = Field(default=None, max_length=500)
    notify_log: Optional[bool] = None
    cooldown_min: Optional[float] = Field(default=None, ge=ck.MIN_COOLDOWN_MIN, le=7 * 1440)
    daily_cap: Optional[int] = Field(default=None, ge=1, le=48)
    session: Optional[dict] = None       # avm: the calling Claude session (key, session_id, kind, name, cwd) for notify=self
    alert_mode: Optional[str] = Field(default=None, pattern=ALERT_MODE)   # operator routes only above plan
    confirm_full: bool = False           # alert_mode=full, as for a dashboard prompt
    service: Optional[str] = Field(default=None, max_length=40)   # make it a probe of this service (name or id) of the host
    optional: Optional[bool] = None      # as a probe: failing only degrades the service


class CheckPatch(BaseModel):
    target: Optional[str] = Field(default=None, min_length=1, max_length=400)
    label: Optional[str] = Field(default=None, max_length=120)
    ttl_sec: Optional[float] = Field(default=None, ge=0, le=90 * 86400)   # 0 clears the expiry
    notify: Optional[str] = Field(default=None, pattern=r"^(none|new|self|tracked:\d+)$")
    notify_cwd: Optional[str] = Field(default=None, max_length=500)
    notify_log: Optional[bool] = None
    cooldown_min: Optional[float] = Field(default=None, ge=ck.MIN_COOLDOWN_MIN, le=7 * 1440)
    daily_cap: Optional[int] = Field(default=None, ge=1, le=48)
    session: Optional[dict] = None
    alert_mode: Optional[str] = Field(default=None, pattern=ALERT_MODE)
    confirm_full: bool = False
    service: Optional[str] = Field(default=None, max_length=40)   # name or id; "" or "none" makes it stand alone again
    optional: Optional[bool] = None


def _clean(target: str, kind: str) -> str:
    t = target.strip()
    if "," in t:
        raise HTTPException(422, "a check target cannot contain a comma (agents read the settings as comma lists)")
    if kind == "memory":
        try:
            float(t)
        except ValueError:
            raise HTTPException(422, "memory floor is a number of GB, e.g. 8") from None
    return t


async def _fields(host: HostRow, body: Any, owner: Optional[str]) -> dict:
    """Editable columns from a CheckIn/CheckPatch; resolves notify=self to the caller's tracked session."""
    f: dict[str, Any] = {}
    if body.label is not None:
        f["label"] = body.label.strip() or None
    if body.ttl_sec is not None:
        f["expires"] = (time.time() + body.ttl_sec) if body.ttl_sec else None
    if body.notify_cwd is not None:
        f["notify_cwd"] = body.notify_cwd.strip() or None
    if body.notify_log is not None:
        f["notify_log"] = 1 if body.notify_log else 0
    if body.cooldown_min is not None:
        f["cooldown_min"] = body.cooldown_min
    if body.daily_cap is not None:
        f["daily_cap"] = body.daily_cap
    if body.notify is not None:
        if body.notify == "none":
            f["notify"] = None
        elif body.notify == "self":
            s = body.session or {}
            if not s.get("key"):
                raise HTTPException(422, "notify=self needs the calling Claude session (run avm check add inside one)")
            t = await run_in_threadpool(db.tracked_add, host.id, s["key"], s, f"avm@{host.name}")
            await hub.broadcast({"type": "claude_tracked", "row": tracked_public(t)})
            f["notify"] = f"tracked:{t['id']}"
            f.setdefault("notify_cwd", s.get("cwd"))
        elif body.notify.startswith("tracked:"):
            t = await run_in_threadpool(db.tracked_get, int(body.notify.split(":")[1]))
            if not t or t["host_id"] != host.id:
                raise HTTPException(422, "that tracked session is not on this host")
            f["notify"] = body.notify
        else:
            f["notify"] = "new"
    if owner:
        f["owner"] = owner
    return f


async def _service_fields(host: HostRow, body: Any, row: Optional[dict], operator: bool) -> dict:
    """service_id/optional from a CheckIn/CheckPatch. An agent token may not move a check whose alert mode an operator
    raised (in a service it stops alerting by itself), nor change what a raised service is made of."""
    if body.service is None and body.optional is None:
        return {}
    f: dict[str, Any] = {}
    cur = (row or {}).get("service_id")
    new = cur
    if body.service is not None:
        ref = body.service.strip()
        if ref.lower() in ("", "none"):
            new = None
        else:
            s = await run_in_threadpool(db.service_get, int(ref)) if ref.isdigit() else await run_in_threadpool(db.service_by_name, host.id, ref)
            if not s or s["host_id"] != host.id:
                raise HTTPException(404, f"no service {ref} on this host (avm service add {ref} first)")
            new = s["id"]
        f["service_id"] = new
    if body.optional is not None:
        f["optional"] = 1 if body.optional and new else 0
    elif new is None:
        f["optional"] = 0
    if not operator:
        if row is not None and row.get("alert_mode") and (new != cur):
            raise HTTPException(403, f"this check's alert mode is {row['alert_mode']} (set by an operator): move it from the dashboard")
        for sid in {x for x in (cur, new) if x and (new != cur or body.optional is not None)}:
            s = await run_in_threadpool(db.service_get, sid)
            if s and s.get("alert_mode"):
                raise HTTPException(403, f"service {s['name']}'s alert mode is {s['alert_mode']} (set by an operator): change its probes from the dashboard")
    if new and new != cur:
        f.update(open_job=None, pending=0)   # the service alerts from here on
    return f


async def _service_changed(host_id: int, *sids: Optional[int]) -> None:
    """Tell dashboards about the services a check change touched (its probes list, and soon its state)."""
    ids = {x for x in sids if x}
    if not ids:
        return
    h = await run_in_threadpool(db.host_by_id, host_id)
    if not h:
        return
    now = time.time()
    online = bool(h.enabled and h.last_seen and now - h.last_seen <= settings.offline_after_sec)
    for d in await run_in_threadpool(sv.describe, db, h, now, online):
        if d["id"] in ids:
            await hub.broadcast({"type": "service", "service": d})


def _operator_mode(body: Any) -> dict:
    """Alert mode: the alert_mode column from an operator's CheckIn/CheckPatch ({} when the body has none, so a save
    without it keeps the current mode). plan is stored as NULL; full needs confirm_full, as for a dashboard prompt."""
    if body.alert_mode is None:
        return {}
    if body.alert_mode == "full" and not body.confirm_full:
        raise HTTPException(422, "alert mode full requires confirm_full=true")
    return {"alert_mode": None if body.alert_mode == "plan" else body.alert_mode}


def _agent_mode(body: Any, row: Optional[dict]) -> dict:
    """Alert mode: what an agent token (avm check add/set) may do to it. It can't raise a check above plan (403), can
    lower one to plan by sending plan, and leaves it alone otherwise. On a check an operator raised it also can't
    change the target, the responder or its working dir (403), or a session could point a raised alert at itself."""
    if body.alert_mode not in (None, "plan"):
        raise HTTPException(403, "only an operator (the dashboard) can raise a check's alert mode above plan")
    if row is not None and row.get("alert_mode") and body.alert_mode is None:
        sent = {k: getattr(body, k, None) for k in OPERATOR_ONLY_WHEN_RAISED}
        same = {"target": (sent["target"] or "").strip() == row["target"],
                "notify": sent["notify"] == (row.get("notify") or "none"),   # "self" never counts as the same
                "notify_cwd": (sent["notify_cwd"] or "").strip() == (row.get("notify_cwd") or "")}
        changing = [k for k in OPERATOR_ONLY_WHEN_RAISED if sent[k] is not None and not same[k]]
        if changing:
            raise HTTPException(403, f"this check's alert mode is {row['alert_mode']} (set by an operator): change its "
                                     f"{', '.join(changing)} from the dashboard, or send alert_mode=plan first")
    return {"alert_mode": None} if body.alert_mode == "plan" else {}


async def _changed(host_id: int, name: str, row: Optional[dict] = None, deleted: Optional[int] = None) -> None:
    rev = await run_in_threadpool(ck.sync_config, db, host_id)
    if rev is not None:
        log.info("checks for %s re-rendered (rev %d)", name, rev)
    if row is not None:
        await hub.broadcast({"type": "check", "check": ck.public(row, name)})
    if deleted is not None:
        await hub.broadcast({"type": "check_deleted", "id": deleted, "host": name})


async def _add(host: HostRow, body: CheckIn, by: str, owner: Optional[str], operator: bool) -> dict:
    key = ck.KINDS[body.kind][0]
    target = _clean(body.target, body.kind)
    rows = await run_in_threadpool(db.checks_list, host.id)
    if operator:
        mode = _operator_mode(body)
    else:   # avm check add on an existing key+target updates that row: the same limits as avm check set
        mode = _agent_mode(body, next((r for r in rows if r["key"] == key and r["target"] == target), None))
        for r in rows:   # replacing an operator-raised memory floor is changing its target
            if key in ck.SINGLE_KEYS and r["key"] == key and r["target"] != target and r.get("alert_mode") and body.alert_mode is None:
                raise HTTPException(403, f"the memory floor's alert mode is {r['alert_mode']} (set by an operator): "
                                         "change it from the dashboard")
    if key in ck.SINGLE_KEYS:   # one memory floor per host: replace the old one
        for r in rows:
            if r["key"] == key and r["target"] != target:
                await run_in_threadpool(db.check_delete, r["id"])
    existing = next((r for r in rows if r["key"] == key and r["target"] == target), None)
    fields = {**await _fields(host, body, owner), **mode, **await _service_fields(host, body, existing, operator)}
    state = {k: fields.pop(k) for k in ("open_job", "pending") if k in fields}
    row = await run_in_threadpool(db.check_add, host.id, key, target, fields, by)
    if state:
        row = await run_in_threadpool(db.check_update, row["id"], state) or row
    log.info("%s added check %s %s on %s", by, body.kind, target, host.name)
    await _changed(host.id, host.name, row)
    await _service_changed(host.id, row.get("service_id"), (existing or {}).get("service_id"))
    return ck.public(row, host.name)


async def _patch(host: HostRow, cid: int, body: CheckPatch, host_only: bool) -> dict:
    """host_only: the agent-token route (its own host only, and the agent's limits on alert mode)."""
    row = await run_in_threadpool(db.check_get, cid)
    if not row or row["host_id"] != host.id:
        raise HTTPException(404, "no such check" + (" on this host" if host_only else ""))
    mode = _agent_mode(body, row) if host_only else _operator_mode(body)
    before = row.get("service_id")
    fields = {**await _fields(host, body, None), **mode, **await _service_fields(host, body, row, not host_only)}
    if body.target is not None:
        fields["target"] = _clean(body.target, ck.KIND_OF_KEY.get(row["key"], ""))
        if host_only and before and fields["target"] != row["target"]:
            s = await run_in_threadpool(db.service_get, before)
            if s and s.get("alert_mode"):
                raise HTTPException(403, f"service {s['name']}'s alert mode is {s['alert_mode']} (set by an operator): change its probes from the dashboard")
    try:
        row = await run_in_threadpool(db.check_update, cid, fields)
    except Exception as e:   # unique (host, key, target)
        raise HTTPException(409, f"cannot update: {e}") from None
    await _changed(host.id, host.name, row)
    await _service_changed(host.id, before, row.get("service_id"))
    return ck.public(row, host.name)


async def _delete(host: HostRow, cid: int) -> None:
    row = await run_in_threadpool(db.check_delete, cid, host.id)
    if not row:
        raise HTTPException(404, "no such check on this host")
    await _changed(host.id, host.name, deleted=cid)
    await _service_changed(host.id, row.get("service_id"))


async def _host(name: str) -> HostRow:
    h = await run_in_threadpool(db.host_by_name, name)
    if not h:
        raise HTTPException(404, "no such host")
    return h


async def _check_host(cid: int) -> HostRow:
    row = await run_in_threadpool(db.check_get, cid)
    if not row:
        raise HTTPException(404, "no such check")
    h = await run_in_threadpool(db.host_by_id, row["host_id"])
    if not h:
        raise HTTPException(404, "no such host")
    return h


# ---------------------------------------------------------------- dashboard
@router.get("/hosts/{name}/checklist")
async def checklist(name: str, ident: Identity = Depends(require_viewer)):
    """Everything the Checks panel shows: rows with live results, rule checks the hub adds, responder targets."""
    h = await _host(name)
    rows = await run_in_threadpool(db.checks_list, h.id)
    results = (h.last_sample or {}).get("checks") or []
    matched = ck.match(rows, results)
    used = {id(c) for c in matched.values()}
    tracked = await run_in_threadpool(db.tracked_list, h.id)
    claude = (h.last_sample or {}).get("claude") or {}
    return {
        "host": h.name,
        "checks": [dict(ck.public(r, h.name), result=matched.get(r["id"])) for r in rows],
        "services": [{"id": s["id"], "name": s["name"], "title": s.get("title"), "state": s.get("state") or "unknown"}
                     for s in await run_in_threadpool(db.services_list, h.id)],
        "other_results": [c for c in results if id(c) not in used],   # hub rules (gpu stall, duplicate agent) and unmatched
        "kinds": [{"kind": k, "key": v[0], "label": v[1], "hint": v[2]} for k, v in ck.KINDS.items()],
        "settings": {k: (h.check_config or {}).get(k, "") for k in SETTING_KEYS},
        "rev": h.check_rev, "agent_rev": (h.last_sample or {}).get("config_rev"),
        "responders": [{"value": f"tracked:{t['id']}", "label": t["name"] or t["key"][:8], "kind": t["kind"], "cwd": t["cwd"]} for t in tracked],
        "can_prompt": bool(claude.get("available")) and claude.get("bin_source") != "desktop",
    }


@router.post("/hosts/{name}/checklist")
async def checklist_add(name: str, body: CheckIn, request: Request, ident: Identity = Depends(require_operator)):
    require_same_origin(request)
    if body.notify == "self":
        raise HTTPException(422, "notify=self is for avm inside a Claude session; pick a tracked agent here")
    return {"ok": True, "check": await _add(await _host(name), body, ident.subject, None, True)}


@router.patch("/checklist/{cid}")
async def checklist_patch(cid: int, body: CheckPatch, request: Request, ident: Identity = Depends(require_operator)):
    require_same_origin(request)
    return {"ok": True, "check": await _patch(await _check_host(cid), cid, body, False)}


@router.delete("/checklist/{cid}")
async def checklist_delete(cid: int, request: Request, ident: Identity = Depends(require_operator)):
    require_same_origin(request)
    await _delete(await _check_host(cid), cid)
    return {"ok": True}


@router.put("/hosts/{name}/check-settings")
async def check_settings(name: str, request: Request, ident: Identity = Depends(require_operator)):
    """The few non-check host settings (commit warning %, Tailscale floor, data-use, top processes, tags); check rows
    are untouched. "" removes a setting (for AVM_DATA_USE that means auto: see datause.py; "off" lifts it)."""
    require_same_origin(request)
    body = await request.json()
    if not isinstance(body, dict) or any(k not in SETTING_KEYS for k in body):
        raise HTTPException(422, f"settable here: {', '.join(SETTING_KEYS)}")
    h = await _host(name)
    # only the keys in the body change (a partial body never drops AVM_DATA_USE or another setting it leaves out)
    rev = await run_in_threadpool(ck.put_settings, db, h, body, ident.subject)
    return {"ok": True, "rev": rev}


# -------------------------------------------------------------------- agent
@router.get("/agent/checks")
async def agent_checks(host: HostRow = Depends(require_agent)):
    rows = await run_in_threadpool(db.checks_list, host.id)
    matched = ck.match(rows, (host.last_sample or {}).get("checks") or [])
    return {"checks": [dict(ck.public(r, host.name), result=matched.get(r["id"])) for r in rows]}


@router.post("/agent/checks")
async def agent_check_add(body: CheckIn, host: HostRow = Depends(require_agent)):
    owner = (body.session or {}).get("key")
    return {"ok": True, "check": await _add(host, body, f"avm@{host.name}", owner, False)}


@router.patch("/agent/checks/{cid}")
async def agent_check_patch(cid: int, body: CheckPatch, host: HostRow = Depends(require_agent)):
    return {"ok": True, "check": await _patch(host, cid, body, True)}


@router.delete("/agent/checks/{cid}")
async def agent_check_delete(cid: int, host: HostRow = Depends(require_agent)):
    await _delete(host, cid)
    return {"ok": True}
