"""Services API: the Services page (viewer reads, operator changes) and `avm service` (agent token, its own host
only). A service's probes are check rows; adding, moving or removing one re-renders the host's AVM_WATCH_* settings
like any check change (routes_checks)."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import checks as ck
from . import services as sv
from .auth import Identity
from .config import settings
from .core import db, hub, require_agent, require_operator, require_same_origin, require_viewer
from .db import HostRow
from .routes_checks import ALERT_MODE, _agent_mode, _clean, _operator_mode
from .routes_ops import tracked_public

log = logging.getLogger("avalon.services")
router = APIRouter(prefix="/api/v1")

NOTIFY = r"^(none|new|self|tracked:\d+)$"
AGENT_MAX_MUTE_SEC = 4 * 3600.0   # planned work by a session; an operator may mute for up to services.MAX_MUTE_SEC
URL = r"^https?://\S+$"


class ProbeIn(BaseModel):
    kind: str = Field(pattern=r"^(" + "|".join(ck.KINDS) + r")$")
    target: str = Field(min_length=1, max_length=400)
    label: Optional[str] = Field(default=None, max_length=120)
    optional: bool = False


class LinkIn(BaseModel):
    label: str = Field(default="", max_length=40)
    url: str = Field(pattern=URL, max_length=400)


class ServiceIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=40)
    title: Optional[str] = Field(default=None, max_length=80)
    description: Optional[str] = Field(default=None, max_length=600)
    url: Optional[str] = Field(default=None, max_length=400)          # "" clears it
    links: Optional[list[LinkIn]] = Field(default=None, max_length=8)
    category: Optional[str] = Field(default=None, max_length=40)
    notify: Optional[str] = Field(default=None, pattern=NOTIFY)
    notify_cwd: Optional[str] = Field(default=None, max_length=500)
    notify_log: Optional[bool] = None
    cooldown_min: Optional[float] = Field(default=None, ge=ck.MIN_COOLDOWN_MIN, le=7 * 1440)
    daily_cap: Optional[int] = Field(default=None, ge=1, le=48)
    grace_sec: Optional[float] = Field(default=None, ge=0, le=3600)
    session: Optional[dict] = None       # avm: the calling Claude session, for notify=self
    alert_mode: Optional[str] = Field(default=None, pattern=ALERT_MODE)   # operator routes only above plan
    confirm_full: bool = False
    probes: Optional[list[ProbeIn]] = Field(default=None, max_length=24)   # new checks to add as its probes
    adopt: Optional[list[int]] = Field(default=None, max_length=48)        # existing check ids to make its probes
    adopt_optional: Optional[list[int]] = Field(default=None, max_length=48)   # ... as optional probes
    drop: Optional[list[int]] = Field(default=None, max_length=48)         # probes to make standalone checks again


class MuteIn(BaseModel):
    seconds: float = Field(ge=0, le=sv.MAX_MUTE_SEC)   # 0 lifts it
    note: Optional[str] = Field(default=None, max_length=200)


def _online(h: HostRow, now: float) -> bool:
    return bool(h.enabled and h.last_seen and now - h.last_seen <= settings.offline_after_sec)


async def _host(name: str) -> HostRow:
    h = await run_in_threadpool(db.host_by_name, name)
    if not h:
        raise HTTPException(404, "no such host")
    return h


async def _service(sid: int, host: Optional[HostRow] = None) -> tuple[dict, HostRow]:
    s = await run_in_threadpool(db.service_get, sid)
    if not s or (host is not None and s["host_id"] != host.id):
        raise HTTPException(404, "no such service" + (" on this host" if host is not None else ""))
    h = host or await run_in_threadpool(db.host_by_id, s["host_id"])
    if not h:
        raise HTTPException(404, "no such host")
    return s, h


async def _one(h: HostRow, sid: int) -> dict:
    now = time.time()
    h = await run_in_threadpool(db.host_by_id, h.id) or h
    for d in await run_in_threadpool(sv.describe, db, h, now, _online(h, now)):
        if d["id"] == sid:
            return d
    raise HTTPException(404, "no such service")


async def _fields(host: HostRow, body: ServiceIn, owner: Optional[str]) -> dict:
    f: dict[str, Any] = {}
    for k in ("title", "description", "category"):
        v = getattr(body, k)
        if v is not None:
            f[k] = v.strip() or None
    if body.url is not None:
        u = body.url.strip()
        if u and not u.lower().startswith(("http://", "https://")):
            raise HTTPException(422, "a service url starts with http:// or https://")
        f["url"] = u or None
    if body.links is not None:
        f["links"] = json.dumps([{"label": x.label.strip(), "url": x.url} for x in body.links]) if body.links else None
    if body.notify_cwd is not None:
        f["notify_cwd"] = body.notify_cwd.strip() or None
    if body.notify_log is not None:
        f["notify_log"] = 1 if body.notify_log else 0
    for k in ("cooldown_min", "daily_cap", "grace_sec"):
        if getattr(body, k) is not None:
            f[k] = getattr(body, k)
    if body.notify is not None:
        if body.notify == "none":
            f["notify"] = None
        elif body.notify == "self":
            s = body.session or {}
            if not s.get("key"):
                raise HTTPException(422, "notify=self needs the calling Claude session (run avm service add inside one)")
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


async def _changed(h: HostRow, sid: Optional[int] = None, deleted: Optional[int] = None, rerender: bool = False) -> Optional[dict]:
    if rerender:
        rev = await run_in_threadpool(ck.sync_config, db, h.id)
        if rev is not None:
            log.info("checks for %s re-rendered (rev %d)", h.name, rev)
        await hub.broadcast({"type": "check", "check": {"host": h.name}})   # the host page's Checks panel reloads
    if deleted is not None:
        await hub.broadcast({"type": "service_deleted", "id": deleted, "host": h.name})
    if sid is None:
        return None
    d = await _one(h, sid)
    await hub.broadcast({"type": "service", "service": d})
    return d


def _raised_guard(s: dict, body: ServiceIn) -> None:
    """An agent token on a service an operator raised above plan: it may not change who is woken or where, nor what
    the service is made of (its probes are what the alert is for) - the same line as for a raised check."""
    if not s.get("alert_mode") or body.alert_mode == "plan":
        return
    changing = [k for k in ("notify", "notify_cwd") if getattr(body, k) is not None
                and (getattr(body, k) or "").strip() != ((s.get(k) or "none") if k == "notify" else (s.get(k) or ""))]
    changing += [k for k in ("probes", "adopt", "adopt_optional", "drop") if getattr(body, k)]
    if changing:
        raise HTTPException(403, f"this service's alert mode is {s['alert_mode']} (set by an operator): change its "
                                 f"{', '.join(changing)} from the dashboard, or send alert_mode=plan first")


async def _membership(h: HostRow, s: dict, body: ServiceIn, by: str, operator: bool) -> bool:
    """Apply probes/adopt/adopt_optional/drop. Returns whether the host's settings need re-rendering."""
    rows = {r["id"]: r for r in await run_in_threadpool(db.checks_list, h.id)}
    rerender = False
    for cid in body.drop or []:
        r = rows.get(cid)
        if not r or r.get("service_id") != s["id"]:
            raise HTTPException(404, f"check #{cid} is not a probe of {s['name']}")
        await run_in_threadpool(db.check_update, cid, {"service_id": None, "optional": 0})
    for ids, optional in ((body.adopt, 0), (body.adopt_optional, 1)):
        for cid in ids or []:
            r = rows.get(cid)
            if not r:
                raise HTTPException(404, f"no check #{cid} on this host")
            if not operator and r.get("alert_mode"):
                raise HTTPException(403, f"check #{cid}'s alert mode is {r['alert_mode']} (set by an operator): move it from the dashboard")
            other = r.get("service_id")
            if other and other != s["id"] and not operator:
                o = await run_in_threadpool(db.service_get, other)
                if o and o.get("alert_mode"):
                    raise HTTPException(403, f"check #{cid} is a probe of {o['name']}, whose alert mode an operator raised")
            await run_in_threadpool(db.check_update, cid, {"service_id": s["id"], "optional": optional, "open_job": None, "pending": 0})
    for p in body.probes or []:
        key = ck.KINDS[p.kind][0]
        target = _clean(p.target, p.kind)
        if key in ck.SINGLE_KEYS:   # one memory floor per host
            for r in rows.values():
                if r["key"] == key and r["target"] != target:
                    if not operator and r.get("alert_mode"):
                        raise HTTPException(403, "the memory floor's alert mode was raised by an operator: change it from the dashboard")
                    await run_in_threadpool(db.check_delete, r["id"])
        existing = next((r for r in rows.values() if r["key"] == key and r["target"] == target), None)
        if existing and not operator and existing.get("alert_mode"):
            raise HTTPException(403, f"check #{existing['id']}'s alert mode is {existing['alert_mode']} (set by an operator): move it from the dashboard")
        fields: dict[str, Any] = {"service_id": s["id"], "optional": 1 if p.optional else 0}
        if p.label is not None:
            fields["label"] = p.label.strip() or None
        await run_in_threadpool(db.check_add, h.id, key, target, fields, by)
        rerender = True
    return rerender


async def _add(h: HostRow, body: ServiceIn, by: str, owner: Optional[str], operator: bool) -> dict:
    try:
        name = sv.clean_name(body.name or "")
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    mode = _operator_mode(body) if operator else _agent_mode(body, None)
    fields = {**await _fields(h, body, owner), **mode}
    try:
        s = await run_in_threadpool(db.service_add, h.id, name, fields, by)
    except sqlite3.IntegrityError as e:
        raise HTTPException(409, str(e)) from None
    try:
        rerender = await _membership(h, s, body, by, operator)
    except HTTPException:
        await run_in_threadpool(db.service_delete, s["id"], False)   # all or nothing: no half-made service
        await run_in_threadpool(ck.sync_config, db, h.id)
        raise
    log.info("%s added service %s on %s", by, name, h.name)
    return await _changed(h, s["id"], rerender=rerender or bool(body.adopt or body.adopt_optional))


async def _patch(h: HostRow, s: dict, body: ServiceIn, by: str, operator: bool) -> dict:
    if operator:
        mode = _operator_mode(body)
    else:
        if body.alert_mode not in (None, "plan"):
            raise HTTPException(403, "only an operator (the dashboard) can raise a service's alert mode above plan")
        _raised_guard(s, body)
        mode = {"alert_mode": None} if body.alert_mode == "plan" else {}
    fields = {**await _fields(h, body, None), **mode}
    if body.name is not None and body.name.strip() != s["name"]:
        try:
            fields["name"] = sv.clean_name(body.name)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        other = await run_in_threadpool(db.service_by_name, h.id, fields["name"])
        if other and other["id"] != s["id"]:
            raise HTTPException(409, f"this host already has a service named {fields['name']}")
    await run_in_threadpool(db.service_update, s["id"], fields)
    rerender = await _membership(h, s, body, by, operator)
    return await _changed(h, s["id"], rerender=rerender or bool(body.adopt or body.adopt_optional or body.drop))


async def _delete(h: HostRow, s: dict, delete_probes: bool, operator: bool) -> None:
    if not operator and s.get("alert_mode"):
        raise HTTPException(403, f"this service's alert mode is {s['alert_mode']} (set by an operator): remove it from the dashboard")
    if delete_probes and not operator:
        for r in await run_in_threadpool(db.checks_list, h.id):
            if r.get("service_id") == s["id"] and r.get("alert_mode"):
                raise HTTPException(403, f"probe #{r['id']}'s alert mode was raised by an operator: remove it from the dashboard")
    await run_in_threadpool(db.service_delete, s["id"], delete_probes)
    await _changed(h, deleted=s["id"], rerender=True)


async def _mute(h: HostRow, s: dict, body: MuteIn, by: str) -> dict:
    now = time.time()
    until = now + body.seconds if body.seconds else None
    await run_in_threadpool(db.service_update, s["id"], {"muted_until": until})
    what = ("muted until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(until))) if until else "mute lifted"
    await run_in_threadpool(db.service_event, s["id"], "mute", None, f"{what} by {by}" + (f": {body.note.strip()}" if body.note else ""), now)
    return await _changed(h, s["id"])


async def _detail(h: HostRow, sid: int) -> dict:
    d = await _one(h, sid)
    d["events"] = await run_in_threadpool(db.service_events, sid, None, 200)
    return d


# ---------------------------------------------------------------- dashboard
@router.get("/services")
async def services_all(ident: Identity = Depends(require_viewer)):
    """Every service on every host, and per host how many checks stand alone (not a probe of any service)."""
    now = time.time()
    out, hosts = [], []
    for h in await run_in_threadpool(db.list_hosts):
        online = _online(h, now)
        out += await run_in_threadpool(sv.describe, db, h, now, online)
        rows = [r for r in await run_in_threadpool(db.checks_list, h.id) if not r.get("service_id")]
        hosts.append({"name": h.name, "display_name": h.display_name or h.name, "online": online, "enabled": h.enabled,
                      "standalone": len(rows), "standalone_failing": sum(1 for r in rows if r.get("state") == "failing")})
    return {"services": out, "hosts": hosts, "now": now,
            "kinds": [{"kind": k, "key": v[0], "label": v[1], "hint": v[2]} for k, v in ck.KINDS.items()]}


@router.get("/hosts/{name}/services")
async def services_of_host(name: str, ident: Identity = Depends(require_viewer)):
    h = await _host(name)
    now = time.time()
    tracked = await run_in_threadpool(db.tracked_list, h.id)
    rows = [r for r in await run_in_threadpool(db.checks_list, h.id) if not r.get("service_id")]
    claude = (h.last_sample or {}).get("claude") or {}
    return {"host": h.name, "services": await run_in_threadpool(sv.describe, db, h, now, _online(h, now)),
            "standalone": [ck.public(r, h.name) for r in rows],
            "responders": [{"value": f"tracked:{t['id']}", "label": t["name"] or t["key"][:8], "kind": t["kind"], "cwd": t["cwd"]} for t in tracked],
            "can_prompt": bool(claude.get("available")) and claude.get("bin_source") != "desktop"}


@router.get("/services/{sid}")
async def service_detail(sid: int, ident: Identity = Depends(require_viewer)):
    s, h = await _service(sid)
    return await _detail(h, sid)


@router.post("/hosts/{name}/services")
async def service_add(name: str, body: ServiceIn, request: Request, ident: Identity = Depends(require_operator)):
    require_same_origin(request)
    if body.notify == "self":
        raise HTTPException(422, "notify=self is for avm inside a Claude session; pick a tracked agent here")
    return {"ok": True, "service": await _add(await _host(name), body, ident.subject, None, True)}


@router.patch("/services/{sid}")
async def service_patch(sid: int, body: ServiceIn, request: Request, ident: Identity = Depends(require_operator)):
    require_same_origin(request)
    if body.notify == "self":
        raise HTTPException(422, "notify=self is for avm inside a Claude session; pick a tracked agent here")
    s, h = await _service(sid)
    return {"ok": True, "service": await _patch(h, s, body, ident.subject, True)}


@router.delete("/services/{sid}")
async def service_delete(sid: int, request: Request, probes: str = "keep", ident: Identity = Depends(require_operator)):
    require_same_origin(request)
    s, h = await _service(sid)
    await _delete(h, s, probes == "delete", True)
    return {"ok": True}


@router.post("/services/{sid}/mute")
async def service_mute(sid: int, body: MuteIn, request: Request, ident: Identity = Depends(require_operator)):
    require_same_origin(request)
    s, h = await _service(sid)
    return {"ok": True, "service": await _mute(h, s, body, ident.subject)}


# -------------------------------------------------------------------- agent
async def _named(host: HostRow, ref: str) -> dict:
    s = await run_in_threadpool(db.service_get, int(ref)) if ref.isdigit() else await run_in_threadpool(db.service_by_name, host.id, ref)
    if not s or s["host_id"] != host.id:
        raise HTTPException(404, f"no service {ref} on this host")
    return s


@router.get("/agent/services")
async def agent_services(host: HostRow = Depends(require_agent)):
    now = time.time()
    rows = [r for r in await run_in_threadpool(db.checks_list, host.id) if not r.get("service_id")]
    return {"services": await run_in_threadpool(sv.describe, db, host, now, _online(host, now)),
            "standalone": [ck.public(r, host.name) for r in rows]}


@router.get("/agent/services/{ref}")
async def agent_service(ref: str, host: HostRow = Depends(require_agent)):
    s = await _named(host, ref)
    return {"service": await _detail(host, s["id"])}


@router.post("/agent/services")
async def agent_service_add(body: ServiceIn, host: HostRow = Depends(require_agent)):
    owner = (body.session or {}).get("key")
    return {"ok": True, "service": await _add(host, body, f"avm@{host.name}", owner, False)}


@router.patch("/agent/services/{ref}")
async def agent_service_patch(ref: str, body: ServiceIn, host: HostRow = Depends(require_agent)):
    s = await _named(host, ref)
    return {"ok": True, "service": await _patch(host, s, body, f"avm@{host.name}", False)}


@router.delete("/agent/services/{ref}")
async def agent_service_delete(ref: str, probes: str = "keep", host: HostRow = Depends(require_agent)):
    s = await _named(host, ref)
    await _delete(host, s, probes == "delete", False)
    return {"ok": True}


@router.post("/agent/services/{ref}/mute")
async def agent_service_mute(ref: str, body: MuteIn, host: HostRow = Depends(require_agent)):
    """A session about to restart its own service mutes it first. An agent token may not mute a service whose alert
    mode an operator raised (that alert is the operator's)."""
    s = await _named(host, ref)
    if s.get("alert_mode") and body.seconds:
        raise HTTPException(403, f"this service's alert mode is {s['alert_mode']} (set by an operator): mute it from the dashboard")
    if body.seconds > AGENT_MAX_MUTE_SEC:
        raise HTTPException(422, f"avm can mute a service for {AGENT_MAX_MUTE_SEC / 3600:g} h at most (longer: the dashboard)")
    return {"ok": True, "service": await _mute(host, s, body, f"avm@{host.name}")}
