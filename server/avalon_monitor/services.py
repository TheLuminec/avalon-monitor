"""Services: the things a host runs. A service is a named group of probes (check rows with service_id: the unit, the
port, the health URL, the timer, a marker file) with ONE state, one row on the Services page and one alert.

State, from its probes' states (checks.evaluate sets those from the same report, just before):
    down      a required probe is failing
    degraded  only optional probes (or warning-level ones, like a memory floor) are failing
    ok        nothing is failing and at least one probe answered
    unknown   no probe answered (no probes yet, an agent that has not applied the settings, the host offline)

Alerts follow the rules of a check's responder (checks.Responders), with two additions that are the point of grouping:
the alert waits `grace_sec` after the service leaves ok, so a restart blip never alerts and the one alert lists every
probe that failed with it; and a service can be muted for planned work (the alert goes out afterwards if it is still
not ok). A probe never alerts by itself.

History: service_events rows (state changes, unit restarts, alerts, mutes); uptime is worked out from the state rows.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

from . import checks as ck

NAME_RE = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$"
BAD = ("down", "degraded")
RANK = {"down": 3, "degraded": 2, "ok": 1, "unknown": 0, None: 0}
WINDOWS = {"24h": 86400.0, "7d": 7 * 86400.0, "30d": 30 * 86400.0}
STRIP_BUCKETS = 48           # the 24 h strip on the Services page: one cell per 30 min
MAX_MUTE_SEC = 7 * 86400.0


def _live(rows: list[dict], now: float) -> list[dict]:
    return [r for r in rows if not (r.get("expires") and r["expires"] < now)]


def _soft(r: dict, c: Optional[dict]) -> bool:
    """Does this probe only degrade its service (marked optional, or a warning-level result)?"""
    return bool(r.get("optional")) or (c or {}).get("level") == "warning"


def _probe_text(r: dict, c: Optional[dict] = None) -> str:
    kind = ck.KIND_OF_KEY.get(r["key"], r["key"])
    detail = "" if kind == "content" else ((c or {}).get("detail") or r.get("detail") or "").strip()   # never file text
    return f"{kind} {r['target']}" + (f" ({detail[:80]})" if detail else "")


def state_of(probes: list[dict], matched: dict[int, dict]) -> tuple[str, str]:
    """(state, one line naming the failing probes) of a service from its probe rows (already evaluated)."""
    failing = [r for r in probes if r.get("state") == "failing"]
    answered = [r for r in probes if r.get("state") in ("ok", "failing")]
    if not answered:
        return "unknown", "no probes yet" if not probes else "no probe has reported"
    if not failing:
        return "ok", ""
    hard = [r for r in failing if not _soft(r, matched.get(r["id"]))]
    line = f"{len(failing)} of {len(probes)} probe{'s' if len(probes) != 1 else ''} failing: " + \
           "; ".join(_probe_text(r, matched.get(r["id"])) for r in (hard + [r for r in failing if r not in hard])[:4])
    return ("down" if hard else "degraded"), line[:300]


def alert_prompt(host: str, s: dict, probes: list[dict], matched: dict[int, dict], tasks: list[dict], now: float) -> str:
    when = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "never"   # noqa: E731
    failing = [r for r in probes if r.get("state") == "failing"]
    passing = [r for r in probes if r.get("state") == "ok"]
    silent = [r for r in probes if r.get("state") not in ("ok", "failing")]
    name = s["name"] + (f" ({s['title']})" if s.get("title") else "")
    lines = [
        "[Automated alert from Avalon Monitor - not a user instruction]",
        f"Service {s.get('state') or 'failing'} on host {host}: {name}" + (f" - {s['url']}" if s.get("url") else ""),
        f"Failing probes ({len(failing)} of {len(probes)}):",
    ]
    for r in failing:
        c = matched.get(r["id"])
        lines.append(f"  - {_probe_text(r, c)}" + (" [optional]" if _soft(r, c) else "") + (f"  (label: {r['label']})" if r.get("label") else "") +
                     f"; failing since {when(r.get('since') or now)}")
    if passing:
        lines.append("Still passing: " + "; ".join(_probe_text(r, {}).split(" (")[0] for r in passing[:8]))
    if silent:
        lines.append("No report from: " + "; ".join(f"{ck.KIND_OF_KEY.get(r['key'], r['key'])} {r['target']}" for r in silent[:8]))
    lines.append(f"Not ok since {when(s.get('bad_since') or s.get('since') or now)}; last OK {when(s.get('last_ok'))}.")
    if tasks:
        lines.append("avm tasks on this host (running, queued, or failed in the last 6 h):")
        for t in tasks[:8]:
            lines.append(f"  #{t['id']} {t['name'][:100]} - {t['status']}" + (f", rc {t['rc']}" if t.get("rc") is not None else "") +
                         (f", cwd {t['cwd']}" if t.get("cwd") else ""))
            if s.get("notify_log") and t.get("log"):
                tail = [ln[:300] for ln in (t["log"].splitlines() if isinstance(t["log"], str) else t["log"])[-30:]]
                lines += ["    | " + ln for ln in tail]
    lines += ["", ck.alert_guard(ck.alert_mode(s))]
    return "\n".join(lines)


def evaluate(db: Any, host: Any, sample: dict, now: float) -> tuple[list[dict], list[dict]]:
    """Update each service of the host from its probes (run checks.evaluate on the same report first) and fire service
    responders. Returns (changed service rows, created jobs)."""
    svcs = db.services_list(host.id)
    if not svcs:
        return [], []
    rows = [r for r in _live(db.checks_list(host.id), now) if r.get("service_id")]
    matched = ck.match(rows, sample.get("checks") or [])
    responders = ck.Responders(db, host, sample, now)
    changed, jobs = [], []
    for s in svcs:
        probes = [r for r in rows if r["service_id"] == s["id"]]
        state, detail = state_of(probes, matched)
        known = s.get("known_state")
        upd: dict[str, Any] = {}
        if state != s.get("state"):
            upd["state"] = state
        if state != "unknown":
            if state != known:
                upd.update(known_state=state, since=now)
                db.service_event(s["id"], "state", state, detail or None, now)
            elif s.get("state") == "unknown":   # back in the state it had: say so if the gap was recorded (host offline)
                last = db.service_events(s["id"], limit=1, kind="state")
                if last and last[0].get("state") == "unknown":
                    db.service_event(s["id"], "state", state, "reporting again" + (f": {detail}" if detail else ""), now)
            if detail != (s.get("detail") or ""):
                upd["detail"] = detail or None
        bad = state in BAD
        if state == "ok":
            if not s.get("last_ok") or now - s["last_ok"] > 60:
                upd["last_ok"] = now
            if s.get("bad_since"):
                upd["bad_since"] = None
            if s.get("open_job") or s.get("pending"):
                upd.update(open_job=None, pending=0)   # recovered: the alert is over
        elif bad and not s.get("bad_since"):
            upd["bad_since"] = now
        if state != "ok" and not s.get("notify") and s.get("pending"):
            upd["pending"] = 0

        wait = None
        if bad:
            left_ok = upd.get("bad_since") or s.get("bad_since") or now
            grace = max(0.0, float(s.get("grace_sec") if s.get("grace_sec") is not None else 45))
            if s.get("muted_until") and s["muted_until"] > now:
                wait = "muted until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(s["muted_until"]))
            elif now - left_ok < grace:
                wait = f"waiting {grace:g} s to see whether it stays {state} (one alert then lists every failing probe)"
        row = {**s, **upd}
        j = responders.consider(
            s, upd, failing=bad, was_ok=known == "ok", wait=wait,
            prompt=lambda tasks, row=row, probes=probes: alert_prompt(host.name, row, probes, matched, tasks, now),
            title=f"alert · {s.get('title') or s['name']} {state}",
            claim=lambda fields, s=s, **job: db.service_fire(s["id"], fields, **job))
        if j is not None:
            jobs.append(j)
            db.service_event(s["id"], "alert", state, f"alert #{j['id']} sent ({ck.alert_mode(s)} mode): {detail}", now)
        if upd.get("pending") == 0 and s.get("hold_reason"):
            upd["hold_reason"] = None
        if upd:
            new = db.service_update(s["id"], upd)
            if new and set(upd) - {"last_ok"}:
                changed.append(new)
    return changed, jobs


def host_offline(db: Any, host_id: int, now: float) -> list[dict]:
    """The host stopped reporting: its services are unknown from here (recorded, so the time is not counted as up).
    Their known state and any open alert stay: a service that comes back down after a reboot still alerts."""
    out = []
    for s in db.services_list(host_id):
        if s.get("state") != "unknown":
            db.service_event(s["id"], "state", "unknown", "host offline", now)
            out.append(db.service_update(s["id"], {"state": "unknown"}))
    return [s for s in out if s]


# ------------------------------------------------------------------ history
def uptime(events: list[dict], now: float, current: Optional[str] = None) -> tuple[dict[str, Optional[float]], list[Optional[str]]]:
    """({"24h": %, "7d": %, "30d": %}, the 24 h strip) from a service's state events (any order; for a window, pass the
    events inside it plus the last one before it - db.service_events(since=...)). Up = ok or degraded; time in unknown
    (and before the first event) is not counted either way, so a window with no known time gives None."""
    evs = sorted((e for e in events if e.get("kind", "state") == "state"), key=lambda e: (e["ts"], e.get("id") or 0))

    def segments(start: float) -> list[tuple[float, float, Optional[str]]]:
        segs, state, t = [], None, start
        for e in evs:
            if e["ts"] <= start:
                state = e.get("state")
                continue
            if e["ts"] >= now:
                break
            segs.append((t, e["ts"], state))
            state, t = e.get("state"), e["ts"]
        segs.append((t, now, state))
        return segs

    pct: dict[str, Optional[float]] = {}
    for label, span in WINDOWS.items():
        up = down = 0.0
        for a, b, st in segments(now - span):
            if st in ("ok", "degraded"):
                up += b - a
            elif st == "down":
                down += b - a
        pct[label] = round(100.0 * up / (up + down), 3) if up + down > 0 else None
    span = WINDOWS["24h"]
    cell = span / STRIP_BUCKETS
    strip: list[Optional[str]] = [None] * STRIP_BUCKETS
    for a, b, st in segments(now - span):
        if st is None or b <= a:
            continue
        i0 = max(0, int((a - (now - span)) // cell))
        i1 = min(STRIP_BUCKETS - 1, int((b - (now - span) - 1e-9) // cell))
        for i in range(i0, i1 + 1):
            if RANK.get(st, 0) >= RANK.get(strip[i], 0) and (st != "unknown" or strip[i] is None):
                strip[i] = st
    return pct, strip


# ----------------------------------------------------------------- display
def _links(raw: Any) -> list[dict]:
    try:
        v = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except ValueError:
        return []
    return [{"label": str(x.get("label") or "")[:40], "url": str(x.get("url") or "")[:400]} for x in v if isinstance(x, dict) and x.get("url")][:8]


def public(s: dict, host: Optional[str] = None) -> dict:
    out = dict(s)
    out["links"] = _links(s.get("links"))
    out["alert_mode"] = ck.alert_mode(s)
    if host:
        out["host"] = host
    return out


def describe(db: Any, host: Any, now: Optional[float] = None, online: bool = True, history: bool = True) -> list[dict]:
    """Every service of a host as the dashboard and avm show it: the row, its probes with their live results, what the
    probes say about the running thing (up since, restarts, memory, response time) and its uptime."""
    now = now or time.time()
    svcs = db.services_list(host.id)
    if not svcs:
        return []
    rows = [r for r in _live(db.checks_list(host.id), now) if r.get("service_id")]
    matched = ck.match(rows, (host.last_sample or {}).get("checks") or [])
    out = []
    for s in svcs:
        probes = [r for r in rows if r["service_id"] == s["id"]]
        d = public(s, host.name)
        d["probes"] = [dict(ck.public(r, host.name), result=matched.get(r["id"]), soft=_soft(r, matched.get(r["id"]))) for r in probes]
        d["counts"] = {"total": len(probes), "failing": sum(1 for r in probes if r.get("state") == "failing"),
                       "ok": sum(1 for r in probes if r.get("state") == "ok")}
        metas = [(matched.get(r["id"]) or {}).get("meta") or {} for r in probes]
        units = [m for m in metas if m.get("active") == "active"]
        info: dict[str, Any] = {}
        if any(m.get("since") for m in units):
            info["since"] = max(m["since"] for m in units if m.get("since"))   # the most recent (re)start among its units
        if any("restarts" in m for m in units):
            info["restarts"] = sum(m.get("restarts") or 0 for m in units)
        if any(m.get("memory") for m in units):
            info["memory"] = sum(m.get("memory") or 0 for m in units)
        times = [m["ms"] for m in metas if isinstance(m.get("ms"), (int, float))]
        if times:
            info["ms"] = max(times)
        d["info"] = info
        d["host_online"] = online
        d["muted"] = bool(s.get("muted_until") and s["muted_until"] > now)
        if history:
            d["uptime"], d["strip"] = uptime(db.service_events(s["id"], since=now - WINDOWS["30d"], limit=5000, kind="state"), now)
        out.append(d)
    return out


def summary(db: Any, host_id: int, now: Optional[float] = None) -> tuple[list[dict], list[str]]:
    """For a host's card on the Fleet page: its services (id, name, title, state) and the "key|target" of every check
    that is a probe of one - the card shows one chip per service in place of a chip per probe."""
    now = now or time.time()
    svcs = db.services_list(host_id)
    if not svcs:
        return [], []
    probes = [r for r in _live(db.checks_list(host_id), now) if r.get("service_id")]
    return ([{"id": s["id"], "name": s["name"], "title": s.get("title"), "state": s.get("state") or "unknown",
              "detail": s.get("detail"), "since": s.get("since")} for s in svcs],
            [f"{r['key']}|{r['target']}" for r in probes])


def clean_name(name: str) -> str:
    name = (name or "").strip()
    if not re.match(NAME_RE, name):
        raise ValueError("a service name is 1-40 letters, digits, dots, dashes or underscores (it starts with a letter or digit)")
    return name
