// Services page: what every host runs. A service is a named group of probes (unit, port, health URL, timer, file)
// with one state, one row here and one alert. Rows open into the probes, the history and the settings.
import { $, h, fmt, state, api, post, toast, on, navigate, guard, canChange, MODE_RANK } from "./core.js?v=1.20.0";

const RANK = { down: 0, degraded: 1, unknown: 2, ok: 3 };
const STATE_CHIP = { ok: "ok", degraded: "warn", down: "bad", unknown: "" };
const MUTES = [["1800", "30 min"], ["7200", "2 h"], ["28800", "8 h"], ["86400", "1 day"]];

// What a service's row says: "unknown" while its host is not reporting, whatever the last report said.
export const shownState = (s) => (!s.host_online ? "unknown" : s.state || "unknown");

export async function loadServices(force = false) {
  if (state.servicesLoaded && !force) return state.servicesInfo;
  const r = await api("/api/v1/services");
  state.services = new Map(r.services.map((s) => [s.id, s]));
  state.servicesInfo = { hosts: r.hosts, kinds: r.kinds };
  state.servicesLoaded = true;
  return state.servicesInfo;
}

// For the sidebar badge and the Alerts page: services that are down or degraded on a reporting host.
export function serviceProblems() {
  return [...(state.services?.values() || [])].filter((s) => ["down", "degraded"].includes(shownState(s)));
}

function probeLabel(p) {
  const t = p.target || "";
  if (p.kind === "unit" || p.kind === "job") return t.replace(/::idle$/, "").replace(/^(system|user(@[^:]+)?):/, "").replace(/\.service$/, "");
  if (p.kind === "tcp") return ":" + t.split(":").pop();
  if (p.kind === "http") return t.split("::")[0].replace(/^https?:\/\//, "").replace(/\/$/, "");
  if (p.kind === "memory") return `${t} GB free`;
  if (p.kind === "process") return t;
  return t.split("::")[0].replace(/:\d+$/, "").split(/[\\/]/).filter(Boolean).pop() || t;
}
const probeClass = (p) => (p.state === "ok" ? "ok" : p.state === "failing" ? (p.soft ? "warn" : "bad") : "");

function strip(s) {
  const cells = s.strip || [];
  const el = h("div", { class: "svc-strip", title: "the last 24 hours, 30 minutes a cell: green ok, amber degraded, red down, grey no report" });
  for (const c of cells) el.append(h("i", { class: c || "none" }));
  return el;
}

function facts(s, now) {
  const out = [];
  const st = shownState(s), i = s.info || {};
  if (st !== "unknown" && s.since) out.push(`${st} for ${fmt.dur(now - s.since)}`);
  if (!s.host_online) out.push("host offline");
  if (i.since) out.push(`running ${fmt.dur(now - i.since)}`);
  if (i.restarts) out.push(`${i.restarts} restart${i.restarts === 1 ? "" : "s"}`);
  if (i.memory) out.push(fmt.bytes(i.memory, 0));
  if (i.ms != null) out.push(`${Math.round(i.ms)} ms`);
  return out;
}

const linesOf = (links) => (links || []).map((l) => (l.label ? `${l.label}=${l.url}` : l.url)).join("\n");
function parseLinks(text) {
  const out = [];
  for (const raw of text.split("\n")) {
    const line = raw.trim(); if (!line) continue;
    const m = line.match(/^([^=]*?)=(https?:\/\/\S+)$/);
    if (m) out.push({ label: m[1].trim(), url: m[2] });
    else if (/^https?:\/\/\S+$/.test(line)) out.push({ label: "", url: line });
    else throw new Error(`"${line}" is not label=https://… (one link per line)`);
  }
  return out;
}

// The fields shared by "add a service" and a service's settings.
function serviceForm(s, hostInfo, submit, cancel) {
  const inp = (value, placeholder, cls = "") => h("input", { type: "text", value: value || "", placeholder, spellcheck: "false", class: cls });
  const name = inp(s?.name, "short name, e.g. qslicer", "mono");
  const title = inp(s?.title, "title, e.g. Quantum Program Slicer (optional)");
  const desc = inp(s?.description, "what it is, in a line (optional)");
  const url = inp(s?.url, "https://… where people reach it (optional)", "mono");
  const category = inp(s?.category, "category, e.g. public, internal, system");
  const links = h("textarea", { rows: "2", placeholder: "links, one per line: repo=https://…", spellcheck: "false", class: "mono" }, linesOf(s?.links));
  const resp = h("select", { title: "prompted (read-only) when the service leaves ok" }, h("option", { value: "none" }, "no responder"),
    ...(hostInfo?.responders || []).map((r) => h("option", { value: r.value }, `wake ${r.label}`)), h("option", { value: "new" }, "new read-only session"));
  resp.value = s?.notify || "none";
  if (resp.value !== (s?.notify || "none")) { resp.append(h("option", { value: s.notify }, "tracked agent (gone)")); resp.value = s.notify; }
  const cwd = inp(s?.notify_cwd, "working dir for a new session", "mono");
  const withLog = h("input", { type: "checkbox" }); withLog.checked = !!s?.notify_log;
  const num = (value, min, max, title, width) => h("input", { type: "number", min: String(min), max: String(max), value, title, style: `width:${width}px` });
  const grace = num(s?.grace_sec ?? 45, 0, 3600, "seconds it must stay not-ok before the alert goes out: a restart blip never alerts, and one alert lists every failing probe", 70);
  const cooldown = num(s?.cooldown_min ?? 30, 5, 10080, "minutes between alerts", 70);
  const cap = num(s?.daily_cap ?? 6, 1, 48, "alerts per rolling 24 h at most", 60);
  const alertMode = guard(h("select", { title: "permission mode of the alert prompt; held, not lowered, if the host's agent allows less" },
    ...Object.keys(MODE_RANK).map((m) => h("option", { value: m }, m))));
  alertMode.value = s?.alert_mode || "plan";
  const go = async () => {
    let parsed;
    try { parsed = parseLinks(links.value); } catch (e) { toast(e.message, true); links.focus(); return; }
    const body = { name: name.value.trim(), title: title.value.trim(), description: desc.value.trim(), url: url.value.trim(), category: category.value.trim(),
      links: parsed, notify: resp.value, notify_cwd: cwd.value.trim(), notify_log: withLog.checked, grace_sec: Number(grace.value) || 0,
      cooldown_min: Number(cooldown.value) || 30, daily_cap: Number(cap.value) || 6, alert_mode: alertMode.value };
    if (!body.name) { name.focus(); return; }
    if (alertMode.value === "full") {
      if (s?.alert_mode !== "full" && !confirm("Alerts from this service will run with FULL ACCESS (no permission prompts) when the host allows it. Continue?")) return;
      body.confirm_full = true;
    }
    await submit(body);
  };
  return h("div", { class: "check-form svc-form" },
    h("div", { class: "row1" }, name, title, category),
    h("div", { class: "row1 two" }, desc, url),
    links,
    h("div", { class: "row2" }, h("label", {}, "responder ", resp), cwd,
      h("label", { title: "add related avm task log tails to the alert prompt (leave off for data-use-agreement data)" }, withLog, " with log tails"),
      h("label", { title: grace.title }, "grace ", grace, " s"), h("label", {}, "cooldown ", cooldown, " min"), h("label", {}, "cap ", cap, " per 24 h"),
      h("label", {}, "Alert mode ", alertMode), h("span", { class: "spacer" }),
      cancel ? h("button", { class: "btn small", onclick: cancel }, "Cancel") : null,
      guard(h("button", { class: "btn small primary", onclick: go }, s ? "Save" : "Add service"))));
}

async function buildDetail(s, view) {
  const box = h("div", { class: "svc-detail", "data-id": s.id });
  let d, hostInfo;
  try {
    [d, hostInfo] = await Promise.all([api(`/api/v1/services/${s.id}`), api(`/api/v1/hosts/${encodeURIComponent(s.host)}/services`)]);
  } catch (e) { box.append(h("div", { class: "muted" }, e.message)); return box; }
  const now = Date.now() / 1000;
  const reload = () => view.reload(true);
  const call = async (fn, done) => { try { await fn(); if (done) toast(done); await reload(); } catch (e) { toast(e.message, true); } };
  const patch = (body, done = "Saved") => call(() => post(`/api/v1/services/${s.id}`, body, "PATCH"), done);

  // probes
  const tbody = h("tbody");
  for (const p of d.probes) {
    const r = p.result;
    tbody.append(h("tr", { class: p.state === "failing" ? "failing" : "" },
      h("td", {}, h("span", { class: "chip " + probeClass(p) }, p.state || "unknown")),
      h("td", {}, h("div", {}, h("b", {}, p.kind_label), " ", h("code", { title: p.target }, p.kind === "memory" ? `${p.target} GB` : p.target)), p.label ? h("div", { class: "muted small" }, p.label) : null),
      h("td", {}, h("div", { class: "muted" }, (r?.detail ?? p.detail ?? "") || (p.state ? "—" : "no report yet (an agent older than 1.20 ignores http probes)")),
        p.since ? h("div", { class: "small muted" }, `${p.state} for ${fmt.dur(now - p.since)}`) : null),
      h("td", { class: "nowrap" }, h("label", { class: "small", title: "an optional probe only degrades the service when it fails; a required one makes it down" },
        (() => { const cb = guard(h("input", { type: "checkbox" })); cb.checked = !!p.optional; cb.onchange = () => call(() => post(`/api/v1/checklist/${p.id}`, { optional: cb.checked }, "PATCH")); return cb; })(), " optional")),
      h("td", { class: "r nowrap" },
        guard(h("button", { class: "btn small", title: "keep the check, standing alone on the host's page (it alerts by itself again if it has a responder)", onclick: () => patch({ drop: [p.id] }, "Probe detached") }, "Detach")),
        guard(h("button", { class: "iconbtn small", title: "remove this probe", onclick: () => { if (confirm(`Remove the ${p.kind_label} probe on ${p.target}?`)) call(() => post(`/api/v1/checklist/${p.id}`, undefined, "DELETE"), "Probe removed"); } }, "×")))));
  }
  const kinds = state.servicesInfo?.kinds || [];
  const kind = h("select", {}, ...kinds.map((k) => h("option", { value: k.kind }, k.label)));
  kind.value = "unit";
  const hint = () => kinds.find((k) => k.kind === kind.value)?.hint || "";
  const target = h("input", { type: "text", placeholder: hint(), spellcheck: "false", class: "mono" });
  kind.onchange = () => { target.placeholder = hint(); };
  const label = h("input", { type: "text", placeholder: "label (optional)" });
  const optional = h("input", { type: "checkbox" });
  const addProbe = () => { if (!target.value.trim()) { target.focus(); return; } patch({ probes: [{ kind: kind.value, target: target.value.trim(), label: label.value.trim() || null, optional: optional.checked }] }, "Probe added; the agent picks it up on its next report"); };
  target.onkeydown = (e) => { if (e.key === "Enter") addProbe(); };
  const adopt = h("select", {}, h("option", { value: "" }, hostInfo.standalone.length ? "adopt a standalone check…" : "no standalone checks on this host"),
    ...hostInfo.standalone.map((c) => h("option", { value: c.id }, `#${c.id} ${c.kind} ${c.target}${c.label ? " - " + c.label : ""}`.slice(0, 90))));
  adopt.onchange = () => { if (adopt.value) patch({ adopt: [Number(adopt.value)] }, "Check adopted as a probe"); };
  const probes = h("div", { class: "svc-block" }, h("h4", {}, "Probes", h("span", { class: "muted head-note" }, "a failing required probe makes the service down; a failing optional one, degraded")),
    d.probes.length ? h("div", { class: "table-wrap" }, h("table", { class: "checks-table" }, h("thead", {}, h("tr", {}, h("th", {}, "State"), h("th", {}, "Probe"), h("th", {}, "Result"), h("th", {}), h("th", {}))), tbody))
      : h("div", { class: "muted", style: "padding:6px 0" }, "No probes yet: add its unit, its port and its health URL below, or adopt checks this host already has."),
    canChange() ? h("div", { class: "check-form" }, h("div", { class: "row1" }, kind, target, label),
      h("div", { class: "row2" }, h("label", {}, optional, " optional"), h("button", { class: "btn small primary", onclick: addProbe }, "Add probe"), h("span", { class: "spacer" }), adopt)) : null);

  // alerts and mute
  const respName = !d.notify ? "nobody" : d.notify === "new" ? "a new read-only session" : (hostInfo.responders.find((x) => x.value === d.notify)?.label || "tracked agent (gone)");
  const alertLine = h("div", { class: "svc-alertline" }, h("span", {}, `Alerts go to ${respName}`,
    d.notify ? ` · after ${d.grace_sec} s not ok · cooldown ${d.cooldown_min} min · ≤${d.daily_cap} per 24 h${d.alert_mode !== "plan" ? ` · ${d.alert_mode} mode` : ""}` : " - set a responder in the settings to be told when it goes down"),
    d.open_job ? h("a", { class: "chip warn", href: `#/agents/${encodeURIComponent(d.host)}?job=${d.open_job}` }, `alert #${d.open_job}`) : null,
    d.pending ? h("span", { class: "chip", title: d.hold_reason || "" }, `alert held: ${d.hold_reason || "pending"}`) : null,
    !hostInfo.can_prompt && d.notify ? h("span", { class: "chip" }, "no Claude Code CLI on this host to prompt") : null,
    h("span", { class: "spacer" }),
    d.muted ? h("span", { class: "chip warn" }, `muted until ${fmt.when(d.muted_until)}`) : null,
    d.muted ? guard(h("button", { class: "btn small", onclick: () => call(() => post(`/api/v1/services/${s.id}/mute`, { seconds: 0 }), "Mute lifted") }, "Unmute"))
      : guard((() => { const sel = h("select", { title: "planned work: no alert until then (it goes out afterwards if the service is still not ok)" }, h("option", { value: "" }, "mute alerts for…"), ...MUTES.map(([v, l]) => h("option", { value: v }, l)));
        sel.onchange = () => { if (sel.value) call(() => post(`/api/v1/services/${s.id}/mute`, { seconds: Number(sel.value) }), "Muted"); }; return sel; })()));

  // history
  const up = d.uptime || {};
  const hist = h("div", { class: "svc-block" }, h("h4", {}, "History", h("span", { class: "muted head-note" },
    Object.entries(up).map(([k, v]) => `${k} ${v == null ? "—" : v.toFixed(v >= 99.995 || v === 0 ? 0 : 2) + "%"}`).join(" · ") + " up (time without reports is not counted)")),
    d.events.length ? h("div", { class: "svc-events" }, ...d.events.slice(0, 40).map((e) => h("div", { class: "ev " + (e.kind === "state" ? e.state || "" : e.kind) },
      h("span", { class: "when num" }, fmt.when(e.ts)), h("span", { class: "chip " + (e.kind === "state" ? STATE_CHIP[e.state] ?? "" : e.kind === "alert" ? "warn" : "") }, e.kind === "state" ? e.state : e.kind),
      h("span", { class: "muted" }, e.detail || ""))))
      : h("div", { class: "muted", style: "padding:6px 0" }, "Nothing yet: state changes, restarts, alerts and mutes are listed here."));

  // settings
  const settings = h("details", { class: "svc-settings" }, h("summary", {}, "Settings"),
    serviceForm(d, hostInfo, (body) => patch(body)),
    guard(h("button", { class: "btn small danger", onclick: async () => {
      if (!confirm(`Remove the service ${d.name}?`)) return;
      const also = d.probes.length && confirm(`Also remove its ${d.probes.length} probe${d.probes.length === 1 ? "" : "s"}?\n\nOK: remove them too.  Cancel: keep them as standalone checks.`);
      try { await post(`/api/v1/services/${s.id}?probes=${also ? "delete" : "keep"}`, undefined, "DELETE"); toast("Service removed"); view.open = null; navigate("#/services"); await view.reload(true); }
      catch (e) { toast(e.message, true); }
    } }, "Remove service")));
  const about = [d.description ? h("span", {}, d.description) : null,
    d.url ? h("a", { class: "ext", href: d.url, target: "_blank", rel: "noopener noreferrer" }, d.url.replace(/^https?:\/\//, "") + " ↗") : null,
    ...d.links.map((l) => h("a", { class: "ext", href: l.url, target: "_blank", rel: "noopener noreferrer" }, (l.label || l.url.replace(/^https?:\/\//, "")) + " ↗")),
    h("span", { class: "muted small" }, `on ${d.host} · added ${fmt.when(d.created)}${d.created_by ? " by " + d.created_by : ""}`)].filter(Boolean);
  box.append(h("div", { class: "svc-about" }, ...about), alertLine, probes, hist, settings);
  return box;
}

export async function renderServices({ open = null } = {}) {
  const app = $("#app"); app.innerHTML = "";
  state.view = "services";
  const view = { open: open ? Number(open) : null, filter: { host: "", state: "", q: "" }, detail: null, adding: false };
  state.servicesView = view;
  const list = h("div", { class: "svc-list" });
  const summary = h("span", { class: "muted" });
  let info = { hosts: [], kinds: [] };
  try { info = await loadServices(true); } catch (e) { app.append(h("div", { class: "empty" }, e.message)); return; }
  if (state.servicesView !== view) return;

  const hostSel = h("select", { title: "host" }, h("option", { value: "" }, "all hosts"), ...info.hosts.map((x) => h("option", { value: x.name }, x.display_name)));
  const stateSel = h("select", { title: "state" }, h("option", { value: "" }, "any state"), h("option", { value: "bad" }, "not ok"), h("option", { value: "ok" }, "ok"));
  const search = h("input", { type: "search", placeholder: "filter…", style: "width:150px" });
  hostSel.onchange = () => { view.filter.host = hostSel.value; draw(); };
  stateSel.onchange = () => { view.filter.state = stateSel.value; draw(); };
  search.oninput = () => { view.filter.q = search.value.trim().toLowerCase(); draw(); };

  // add a service: pick the host, fill the form; probes are added on its row afterwards
  const addBox = h("div", { class: "svc-add", style: "display:none" });
  const addBtn = guard(h("button", { class: "btn small primary", onclick: async () => {
    view.adding = true; addBox.style.display = ""; addBox.innerHTML = "";
    const hosts = info.hosts.filter((x) => x.enabled);
    const pick = h("select", {}, ...hosts.map((x) => h("option", { value: x.name }, x.display_name)));
    pick.value = view.filter.host || hosts.find((x) => x.online)?.name || hosts[0]?.name || "";
    const formHolder = h("div");
    const build = async () => {
      let hostInfo = { responders: [] };
      try { hostInfo = await api(`/api/v1/hosts/${encodeURIComponent(pick.value)}/services`); } catch (_) { /* the form still works */ }
      formHolder.replaceChildren(serviceForm(null, hostInfo, async (body) => {
        try { const r = await post(`/api/v1/hosts/${encodeURIComponent(pick.value)}/services`, body); toast("Service added - now add its probes"); close(); view.open = r.service.id; navigate(`#/services/${r.service.id}`); await view.reload(true); }
        catch (e) { toast(e.message, true); }
      }, close));
    };
    const close = () => { view.adding = false; addBox.style.display = "none"; addBox.innerHTML = ""; };
    pick.onchange = build;
    addBox.append(h("div", { class: "svc-add-head" }, h("b", {}, "New service on "), pick), formHolder);
    await build();
  } }, "+ Add service"));

  function row(s, now) {
    const st = shownState(s);
    const isOpen = view.open === s.id;
    const head = h("div", { class: "svc-head", onclick: (e) => { if (e.target.closest("a, button, select, input")) return; view.open = isOpen ? null : s.id; view.detail = null; navigate(isOpen ? "#/services" : `#/services/${s.id}`); } },
      h("span", { class: "svc-dot " + st, title: st }),
      h("div", { class: "svc-name" }, h("div", {}, h("b", {}, s.title || s.name), s.title ? h("code", { class: "muted" }, s.name) : null,
        s.url ? h("a", { class: "ext", href: s.url, target: "_blank", rel: "noopener noreferrer", title: s.url }, "↗") : null),
        h("div", { class: "muted small" }, [s.host, ...facts(s, now)].join(" · "))),
      h("div", { class: "svc-probes" }, ...s.probes.map((p) => h("span", { class: "chip " + (s.host_online ? probeClass(p) : ""), title: `${p.kind_label}: ${p.target}${p.optional ? " (optional)" : ""}\n${p.result?.detail ?? p.detail ?? ""}` }, h("b", {}, p.kind + " "), probeLabel(p))),
        s.probes.length ? null : h("span", { class: "muted small" }, "no probes yet")),
      h("div", { class: "svc-side" }, strip(s),
        h("div", { class: "small muted num", title: "share of the last 7 days it was up (ok or degraded); time without reports is not counted" }, s.uptime?.["7d"] == null ? "—" : `${s.uptime["7d"].toFixed(s.uptime["7d"] >= 99.995 ? 0 : 2)}% · 7 d`)),
      h("div", { class: "svc-state" }, h("span", { class: "chip " + (STATE_CHIP[st] ?? "") }, st),
        s.muted ? h("span", { class: "chip warn", title: `alerts muted until ${fmt.when(s.muted_until)}` }, "muted") : null,
        s.open_job ? h("a", { class: "chip warn", href: `#/agents/${encodeURIComponent(s.host)}?job=${s.open_job}`, title: "the alert sent for this failure" }, `alert #${s.open_job}`)
          : s.pending ? h("span", { class: "chip", title: s.hold_reason || "" }, "alert held") : null));
    const card = h("div", { class: `card svc ${st}${isOpen ? " open" : ""}`, "data-id": s.id }, head);
    if (st !== "ok" && st !== "unknown" && s.detail) head.after(h("div", { class: "svc-why" }, s.detail));
    if (isOpen) {
      if (view.detail && Number(view.detail.dataset.id) === s.id) card.append(view.detail);
      else { const ph = h("div", { class: "svc-detail muted" }, "loading…"); card.append(ph); buildDetail(s, view).then((el) => { if (state.servicesView === view && view.open === s.id) { view.detail = el; ph.replaceWith(el); } }); }
    }
    return card;
  }

  function draw() {
    const now = Date.now() / 1000;
    const all = [...state.services.values()];
    const f = view.filter;
    const shown = all.filter((s) => (!f.host || s.host === f.host) && (!f.state || (f.state === "ok") === (shownState(s) === "ok"))
      && (!f.q || [s.name, s.title, s.description, s.category, s.host, ...s.probes.map((p) => p.target)].join(" ").toLowerCase().includes(f.q)));
    const n = (st) => all.filter((s) => shownState(s) === st).length;
    summary.textContent = all.length ? `${all.length} service${all.length === 1 ? "" : "s"}` + ["down", "degraded", "unknown"].map((st) => (n(st) ? ` · ${n(st)} ${st}` : "")).join("") + (n("down") + n("degraded") + n("unknown") ? "" : " · all ok") : "";
    list.innerHTML = "";
    const groups = new Map();
    for (const s of shown) { const k = (s.category || "").trim().toLowerCase() || "other"; (groups.get(k) || groups.set(k, []).get(k)).push(s); }
    const worst = (g) => Math.min(...g.map((s) => RANK[shownState(s)] ?? 2));
    for (const [cat, g] of [...groups].sort((a, b) => worst(a[1]) - worst(b[1]) || (a[0] === "other") - (b[0] === "other") || a[0].localeCompare(b[0]))) {
      if (groups.size > 1 || cat !== "other") list.append(h("div", { class: "svc-cat" }, cat, h("span", { class: "muted" }, `${g.length}`)));
      for (const s of g.sort((a, b) => (RANK[shownState(a)] ?? 2) - (RANK[shownState(b)] ?? 2) || (a.title || a.name).localeCompare(b.title || b.name))) list.append(row(s, now));
    }
    if (!all.length) list.append(h("div", { class: "empty" }, "No services yet. A service groups the checks of one thing a host runs - its unit, its port, its health URL - into one state and one alert. Add one here, or from a session on the host: ",
      h("code", {}, "avm service add qslicer --unit system:qslicer.service --tcp 127.0.0.1:8095 --http https://qslicer.example.org/ --notify self")));
    else if (!shown.length) list.append(h("div", { class: "empty" }, "No service matches the filter."));
    const alone = info.hosts.filter((x) => x.standalone && (!f.host || x.name === f.host));
    if (alone.length) list.append(h("div", { class: "svc-alone muted small" }, "Standalone checks (not part of a service): ",
      ...alone.flatMap((x, i) => [i ? " · " : "", h("a", { href: `#/host/${encodeURIComponent(x.name)}` }, `${x.display_name} ${x.standalone}${x.standalone_failing ? ` (${x.standalone_failing} failing)` : ""}`)])));
  }

  // Never rebuild an open row under someone's hands: a refresh that was not asked for waits while a field in the page has focus.
  view.reload = async (force = false) => {
    const ae = document.activeElement;
    if (!force && (view.adding || (list.contains(ae) && ae.matches("input, select, textarea")) || list.querySelector(".svc-settings[open]"))) return;
    try { info = await loadServices(true); } catch (_) { return; }
    if (state.servicesView !== view) return;
    if (force) view.detail = null;
    else if (view.detail && view.open) { const s = state.services.get(view.open); if (s) { const keep = view.detail; buildDetail(s, view).then((el) => { if (state.servicesView === view && view.detail === keep) { view.detail = el; keep.replaceWith(el); } }); } }
    draw();
    document.dispatchEvent(new CustomEvent("avm-badges"));
  };
  view.redraw = () => { const ae = document.activeElement; if (!(list.contains(ae) && ae.matches("input, select, textarea")) && !list.querySelector(".svc-settings[open]")) draw(); };
  view.setOpen = (id) => { view.open = id ? Number(id) : null; if (!view.open) view.detail = null; draw(); };

  app.append(h("div", { class: "page-head" }, h("h2", {}, "Services"), summary, h("div", { class: "filters" }, search, hostSel, stateSel, addBtn)), addBox, list);
  draw();
  if (view.open) $(`.svc[data-id="${view.open}"]`)?.scrollIntoView({ block: "nearest" });
}

// Live: a changed service replaces its row; the page also refreshes the numbers (response time, memory, uptime) by itself.
on("service", (s) => { if (!state.services) state.services = new Map(); state.services.set(s.id, s); if (state.view === "services") state.servicesView?.redraw(); document.dispatchEvent(new CustomEvent("avm-badges")); });
on("service_deleted", (m) => { state.services?.delete(m.id); if (state.view === "services") state.servicesView?.redraw(); document.dispatchEvent(new CustomEvent("avm-badges")); });
on("host", (host) => {   // a host going offline or coming back changes what its services' rows say
  let changed = false;
  for (const s of state.services?.values() || []) if (s.host === host.name && s.host_online !== (host.status === "online")) { s.host_online = host.status === "online"; changed = true; }
  if (changed) { if (state.view === "services") state.servicesView?.redraw(); document.dispatchEvent(new CustomEvent("avm-badges")); }
});
setInterval(() => { if (state.view === "services" && state.servicesView && !document.hidden) state.servicesView.reload(); }, 15000);
