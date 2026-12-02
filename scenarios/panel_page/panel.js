// Demo page of the stand (spec.md §8.1). Talks only to this panel's own /api/ endpoints;
// every number on the map comes from the frames the panel built from a real act result.
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v === null || v === undefined ? "—" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

  // ---- map geometry ----
  // Badges sit above a node's top edge, right-aligned, and never wider than `bw` (text
  // beyond it is cut with "…", the full text in a tooltip); edges enter the lower lane's
  // nodes left of that space, so neither a badge nor the packet covers a node's text.
  // Edge labels sit in the gaps between nodes.
  const H = 62;
  const NODES = {
    client: { x: 16, y: 140, w: 150, role: "user", t: "Сотрудник", s: "браузер", ic: "user" },
    app: { x: 256, y: 140, w: 160, role: "app", t: "Приложение", s: "FastAPI", ic: "code", port: "app" },
    gw: { x: 506, y: 140, w: 180, role: "gw", t: "LiteLLM Proxy", s: "ключи · retry · fallback", ic: "shield", ui: "gw" },
    primary: { x: 796, y: 48, w: 160, role: "prov", t: "primary", s: "mock · /v1", ic: "cpu", ui: "mock" },
    backup: { x: 796, y: 140, w: 160, role: "prov", t: "backup", s: "mock · /backup/v1", ic: "cpu", ui: "mock" },
    real: { x: 796, y: 232, w: 160, role: "prov", t: "Реальная LLM", s: "профиль выключен", ic: "cloud" },
    phoenix: { x: 236, y: 360, w: 200, bw: 124, role: "obs", t: "Phoenix", s: "трассы", ic: "eye", ui: "phoenix", port: "phoenix" },
    pg: { x: 506, y: 360, w: 180, bw: 114, role: "store", t: "PostgreSQL", s: "ключи · расходы", ic: "db", ui: "gw" },
    alerts: { x: 796, y: 360, w: 160, bw: 114, role: "alert", t: "Алерты", s: "webhook", ic: "bell", ui: "alerts", port: "alerts" },
  };
  const EDGES = {
    client_app: { d: "M166 171 L256 171", label: "обращение", lx: 211, ly: 171 },
    app_gw: { d: "M416 171 L506 171", label: "вирт. ключ", lx: 461, ly: 171 },
    gw_primary: { d: "M686 152 C741 152 741 79 796 79" },
    gw_backup: { d: "M686 171 L796 171", label: "fallback", lx: 741, ly: 171 },
    gw_real: { d: "M686 190 C741 190 741 263 796 263", off: true },
    app_phoenix: { d: "M270 202 L270 360", label: "OTLP", lx: 270, ly: 280 },
    gw_phoenix: { d: "M530 202 C530 290 300 290 300 360" },
    gw_pg: { d: "M560 202 L560 360", label: "расход", lx: 560, ly: 236 },
    gw_alerts: { d: "M650 202 C650 290 830 290 830 360", label: "webhook", lx: 740, ly: 288 },
  };
  // Session 1 shows what belongs to session 2 dimmed (spec.md §8.1, owner 2026-11-14): these
  // nodes and the edges into them carry data-s2; panel.css greys them while the map root has
  // data-session="1". Presentation only: frames, captions and values are not touched.
  const S2_NODES = ["phoenix", "alerts"];
  const S2_EDGES = ["app_phoenix", "gw_phoenix", "gw_alerts"];
  const s2 = (on) => (on ? ' data-s2=""' : "");
  const CHAR_W = 6.7;   // monospace advance of an 11px badge character
  const ICONS = {
    user: '<circle cx="9" cy="6" r="3.2"/><path d="M3 16c0-3.3 2.7-5.5 6-5.5s6 2.2 6 5.5"/>',
    code: '<path d="M6 5L2 9l4 4M12 5l4 4-4 4"/>',
    shield: '<path d="M9 2l6 2.5v4.5c0 3.6-2.6 6.3-6 7.5-3.4-1.2-6-3.9-6-7.5V4.5z"/>',
    cpu: '<rect x="4" y="4" width="10" height="10" rx="1.5"/><path d="M7 1v3M11 1v3M7 14v3M11 14v3M1 7h3M1 11h3M14 7h3M14 11h3"/>',
    cloud: '<path d="M5 14h8.5a3.5 3.5 0 0 0 .3-7A5 5 0 0 0 4.2 8.2 3 3 0 0 0 5 14z"/>',
    eye: '<path d="M1.5 9S4.5 3.5 9 3.5 16.5 9 16.5 9 13.5 14.5 9 14.5 1.5 9 1.5 9z"/><circle cx="9" cy="9" r="2.3"/>',
    db: '<ellipse cx="9" cy="4.5" rx="6" ry="2.3"/><path d="M3 4.5v9c0 1.3 2.7 2.3 6 2.3s6-1 6-2.3v-9M3 9c0 1.3 2.7 2.3 6 2.3s6-1 6-2.3"/>',
    bell: '<path d="M4.5 12.5V8a4.5 4.5 0 0 1 9 0v4.5l1.5 1.5H3zM7.5 16a1.6 1.6 0 0 0 3 0"/>',
  };
  const CAT = { booking: "Бронирование", payment: "Оплата", account: "Аккаунт", technical: "Техническая проблема" };
  const PRI = { high: "Высокий", medium: "Средний", low: "Низкий" };
  const UI_LINKS = [["gw", "LiteLLM Admin UI"], ["phoenix", "Phoenix"], ["mock", "Mock: счётчики"], ["alerts", "Алерты"]];

  // ---- state ----
  let CAT_DATA = null;          // /api/scenarios
  const S = {
    id: null,                   // scenario picked and set up
    session: null,              // number of the bar group it was picked from
    ready: false,               // setup() done
    runs: [],                   // per act: {frames, result, verdict, comparison}
    view: 0,                    // act shown on the map
    i: -1,                      // frame shown
    busy: false,
    playing: false,
    timer: null,
  };

  // ---- api ----
  async function api(method, path) {
    const response = await fetch(path, { method, headers: { Accept: "application/json" } });
    let body = {};
    try { body = await response.json(); } catch (_) { body = {}; }
    if (!response.ok) throw new Error(body.error || ("HTTP " + response.status));
    return body;
  }

  // ---- drawing ----
  function drawMap() {
    let edges = "", labels = "";
    for (const [id, e] of Object.entries(EDGES)) {
      edges += `<path id="e-${id}" d="${e.d}" class="edge${e.off ? " off" : ""}"${s2(S2_EDGES.includes(id))} marker-end="url(#arr)"/>`;
      if (e.label) {
        const w = e.label.length * 6.4 + 12;
        labels += `<g class="elabel"${s2(S2_EDGES.includes(id))}><rect x="${e.lx - w / 2}" y="${e.ly - 9}" width="${w}" height="18" rx="9"/>` +
          `<text x="${e.lx}" y="${e.ly + 3.5}" text-anchor="middle">${esc(e.label)}</text></g>`;
      }
    }
    $("edges").innerHTML = edges;
    $("labels").innerHTML = labels;
    let nodes = "", tags = "";
    for (const [id, n] of Object.entries(NODES)) {
      const url = nodeUrl(id);
      let sub = n.s;
      if (n.port && CAT_DATA) sub += " · :" + CAT_DATA.ports[n.port];
      if (id === "real" && CAT_DATA && CAT_DATA.real_profile) sub = "support-real";
      nodes += `<g id="n-${id}" class="node r-${n.role}${url ? " link" : ""}" tabindex="0" role="${url ? "link" : "img"}"` +
        ` aria-label="${esc(n.t)}${url ? " — открыть интерфейс" : ""}" data-node="${id}"${s2(S2_NODES.includes(id))}>` +
        `<title>${esc(n.t)}${url ? " — открыть: " + esc(url) : ""}</title>` +
        `<rect class="box-n" x="${n.x}" y="${n.y}" width="${n.w}" height="${H}" rx="10"/>` +
        `<g class="ic" transform="translate(${n.x + 12},${n.y + 12})">${ICONS[n.ic]}</g>` +
        `<text class="t" x="${n.x + 38}" y="${n.y + 26}">${esc(n.t)}</text>` +
        `<text class="s" x="${n.x + 14}" y="${n.y + 48}">${esc(sub)}</text></g>`;
      // Top right inside the node: clear of the title, the subtitle, the badge above the
      // node and the edges that enter its top edge.
      if (S2_NODES.includes(id)) tags += `<text class="s2tag" x="${n.x + n.w - 10}" y="${n.y + 22}" text-anchor="end">занятие 2</text>`;
    }
    $("nodes").innerHTML = nodes;
    $("s2tags").innerHTML = tags;
    for (const g of $("nodes").querySelectorAll(".node")) {
      const open = () => { const url = nodeUrl(g.dataset.node); if (url) window.open(url, "_blank", "noopener"); };
      g.addEventListener("click", open);
      g.addEventListener("keydown", (ev) => { if (ev.key === "Enter") open(); });
    }
  }
  function nodeUrl(id) {
    const n = NODES[id];
    return n.ui && CAT_DATA ? CAT_DATA.ui[n.ui] : null;
  }
  function edgeEl(id) { return document.getElementById("e-" + id); }

  function paint(fr) {
    for (const [id, e] of Object.entries(EDGES)) {
      let cls = "edge" + (e.off && !(id === "gw_real" && CAT_DATA && CAT_DATA.real_profile) ? " off" : "");
      let m = "arr";
      if (fr) {
        if (fr.lit.includes(id)) { cls += " lit"; m = "arr-lit"; }
        if (fr.ok.includes(id)) { cls += " ok"; m = "arr-ok"; }
        if (fr.err.includes(id)) { cls += " err"; m = "arr-err"; }
      }
      const el = edgeEl(id);
      el.setAttribute("class", cls);
      el.setAttribute("marker-end", `url(#${m})`);
    }
    for (const id of Object.keys(NODES)) {
      let st = (fr && fr.nodes[id]) || "";
      if (id === "real" && !(CAT_DATA && CAT_DATA.real_profile)) st = "off";
      const g = document.getElementById("n-" + id);
      const link = nodeUrl(id) ? " link" : "";
      g.setAttribute("class", `node r-${NODES[id].role}${link}` + (st && st !== "idle" ? ` st-${st}` : ""));
    }
    let badges = "";
    if (fr) {
      for (const [id, b] of Object.entries(fr.badges)) {
        const n = NODES[id];
        const room = Math.floor(((n.bw || n.w) - 14) / CHAR_W);
        const shown = b.text.length > room ? b.text.slice(0, room - 1) + "…" : b.text;
        const w = shown.length * CHAR_W + 14, x = n.x + n.w - w, y = n.y - 23;
        badges += `<g class="nbadge nb-${esc(b.kind)}"${s2(S2_NODES.includes(id))}><title>${esc(b.text)}</title>` +
          `<rect x="${x}" y="${y}" width="${w}" height="20" rx="9"/>` +
          `<text x="${x + w / 2}" y="${y + 14}" text-anchor="middle">${esc(shown)}</text></g>`;
      }
    }
    $("badges").innerHTML = badges;
  }

  let raf = null;
  function runPacket(fr) {
    const c = $("packet");
    cancelAnimationFrame(raf);
    if (!fr || !fr.packet) { c.setAttribute("cx", -20); c.setAttribute("cy", -20); return; }
    const id = fr.packet.edge, back = fr.packet.back, p = edgeEl(id);
    c.toggleAttribute("data-s2", S2_EDGES.includes(id));
    const color = fr.err.includes(id) ? "var(--err)" : fr.ok.includes(id) ? "var(--ok)" : "var(--accent)";
    c.setAttribute("fill", color);
    const L = p.getTotalLength();
    const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const dur = reduce ? 1 : 750, t0 = performance.now();
    const tick = (now) => {
      const k = Math.min(1, (now - t0) / dur);
      const e = k < 0.5 ? 2 * k * k : 1 - Math.pow(-2 * k + 2, 2) / 2;
      const pt = p.getPointAtLength((back ? 1 - e : e) * L);
      c.setAttribute("cx", pt.x); c.setAttribute("cy", pt.y);
      if (k < 1) raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
  }

  // ---- scenario bar ----
  function renderScenBar() {
    $("scen").innerHTML = CAT_DATA.sessions.map((s, k) => ({ ...s, session: k + 1 })).map((s) =>
      `<div class="sess"><h2>${esc(s.name)}</h2><div class="list">` +
      s.items.map((it) => `<button class="sbtn" data-id="${esc(it.id)}" data-session="${esc(s.session)}" aria-pressed="${it.id === S.id}"` +
        `${it.available ? "" : " disabled title=\"Сценарий появится на следующих шагах\""}><b>${esc(it.id)}</b>${esc(it.label)}</button>`).join("") +
      "</div></div>").join("");
    for (const b of $("scen").querySelectorAll(".sbtn")) b.addEventListener("click", () => pick(b.dataset.id, Number(b.dataset.session)));
  }

  function scenario() { return S.id ? CAT_DATA.scenarios[S.id] : null; }
  // The short Russian name of a scenario, as the scenario bar shows it.
  function barLabel(id) {
    for (const s of CAT_DATA.sessions) for (const it of s.items) if (it.id === id) return it.label;
    return null;
  }
  // An act's name without its leading number ("2 · Полный ответ" → "Полный ответ").
  function actTitle(a) { return a.name.replace(/^\d+\s*·\s*/, ""); }
  function actMeta(k) { return scenario().acts[k]; }

  // `session` is the number of the bar group the scenario was picked from; the map root
  // carries it so panel.css dims the session 2 nodes in session 1.
  async function pick(id, session = S.session) {
    if (S.busy) return;
    stop();
    Object.assign(S, { id, session, ready: false, runs: [], view: 0, i: -1 });
    $("map").setAttribute("data-session", String(session));
    renderScenBar();
    renderScenario();
    await busy("Подготовка стенда: setup() сценария", async () => {
      await api("POST", `/api/scenarios/${id}/setup`);
      S.ready = true;
    });
    renderScenario();
  }

  function renderScenario() {
    const sc = scenario();
    $("mockBadge").hidden = !sc.imitation;
    $("mockBadge").textContent = sc.imitation || "";
    $("mapTitle").textContent = `${sc.id} · ${barLabel(sc.id) || sc.title}`;
    renderActs();
    showAct(S.view);
  }

  function renderActs() {
    const sc = scenario();
    if (sc.acts.length < 2) { $("acts").innerHTML = ""; return; }
    $("acts").innerHTML = sc.acts.map((a, k) => {
      const done = k < S.runs.length, reachable = k <= S.runs.length;
      return `<button class="act${done ? " done" : ""}" data-k="${k}" aria-pressed="${k === S.view}"${reachable ? "" : " disabled"}>${esc(a.name)}</button>`;
    }).join("");
    for (const b of $("acts").querySelectorAll(".act")) {
      b.addEventListener("click", () => { if (!S.busy) { stop(); S.view = Number(b.dataset.k); renderActs(); showAct(S.view); } });
    }
  }

  // ---- app view ----
  function renderTicket(ticketId) {
    const sel = $("ticket");
    sel.innerHTML = CAT_DATA.fixtures.map((f) =>
      `<option value="${esc(f.ticket_id)}"${f.ticket_id === ticketId ? "" : " disabled"}>${esc(f.ticket_id)} · ${esc(f.text.slice(0, 48))}…</option>`).join("");
    sel.value = ticketId;
    const f = CAT_DATA.fixtures.find((x) => x.ticket_id === ticketId);
    $("text").value = f ? f.text : "";
  }

  function renderSettings(a) {
    $("settings").innerHTML =
      `<dt>Команда</dt><dd>${esc(a.team)}</dd><dt>Модель</dt><dd>${esc(a.model)}</dd>` +
      `<dt>Вызов</dt><dd>${esc(a.call)}</dd>` +
      `<dt>Путь</dt><dd>${a.direct ? "запрос напрямую в шлюз" : "через приложение"}</dd>` +
      `<dt>Провайдер</dt><dd>${scenario().imitation ? "mock (имитация)" : "mock"}</dd>`;
  }

  function errorText(v) {
    const t = v.upstream_type || "";
    if (t === "budget_exceeded") return "Исчерпан бюджет команды на модели. Обратитесь к владельцу бюджета или обработайте обращение вручную.";
    if (v.upstream_status === 429 && t !== "all_deployments_in_cooldown") return "Превышен лимит запросов к моделям. Повторите через минуту.";
    if (v.upstream_status === 401 || v.upstream_status === 403) return "У приложения нет доступа к модели. Сообщите администратору сервиса.";
    if (t === "bad_output") return "Модель вернула ответ, который не удалось разобрать. Обработайте обращение вручную.";
    return "Сервис моделей сейчас недоступен. Повторите через минуту или обработайте обращение вручную.";
  }

  function renderResult(v) {
    if (!v) { $("result").innerHTML = '<div class="empty">Обрабатывается…</div>'; return; }
    const counter = v.counter ? `<div class="note">${esc(v.counter)}</div>` : "";
    if (v.kind === "direct") {
      const ok = v.status === 200;
      $("result").innerHTML = `<div class="directbox"><strong>Запрос напрямую в шлюз</strong> — приложение в этом шаге не участвует.<br>` +
        `Шлюз ответил HTTP ${esc(v.status)}${ok ? ", модель " + esc(v.model) + (v.served_by ? " (" + esc(v.served_by) + ")" : "") : ", " + esc(v.error_type)}.</div>` + counter;
    } else if (v.kind === "answer") {
      // A brief record without the classification (a series' step) shows what it has,
      // never empty chips.
      let html = v.category
        ? `<div class="chips"><span class="chip">Категория: ${esc(CAT[v.category] || v.category)}</span>` +
          `<span class="chip ${esc(v.priority)}">Приоритет: ${esc(PRI[v.priority] || v.priority)}</span></div>`
        : `<div class="box">Обращение обработано: HTTP ${esc(v.status)}${v.model ? ", модель " + esc(v.model) : ""}.</div>`;
      if (!v.brief) {
        html += `<h4>Краткое содержание</h4><div class="box">${esc(v.summary)}</div>`;
        if (v.suggested_reply) html += `<h4>Черновик ответа</h4><div class="box">${esc(v.suggested_reply)}</div>`;
        html += '<div class="note">Ответ проверяет сотрудник перед отправкой</div>';
      }
      $("result").innerHTML = html + counter;
    } else {
      $("result").innerHTML = `<div class="errbox"><strong>Обращение не обработано.</strong><br>${esc(errorText(v))}</div>` + counter;
    }
    renderTech(v);
  }

  function renderTech(v) {
    const rows = [];
    const add = (k, val) => { if (val !== null && val !== undefined && val !== "") rows.push(`<dt>${esc(k)}</dt><dd>${val}</dd>`); };
    add("HTTP", esc(v.status));
    add("обращение", esc(v.ticket_id));
    add("модель", v.model ? esc(v.model) + (v.served_by ? ` (${esc(v.served_by)})` : "") : null);
    add("request ID", v.request_id ? esc(v.request_id) : null);
    if (v.usage) add("токены", `${esc(v.usage.prompt_tokens)} вход / ${esc(v.usage.completion_tokens)} выход`);
    if (typeof v.cost_usd === "number") add("стоимость", `$${esc(v.cost_usd.toFixed(6).replace(/0+$/, "").replace(/\.$/, ""))} (тестовые цены шлюза)`);
    if (v.error_type) add("ошибка", esc(v.error_type));
    if (v.upstream_status) add("ответ шлюза", `${esc(v.upstream_status)} ${esc(v.upstream_type)}`);
    if (v.gateway) {
      add("x-litellm-model-group", esc(v.gateway.model_group));
      add("x-litellm-attempted-retries", esc(v.gateway.attempted_retries));
      add("x-litellm-attempted-fallbacks", esc(v.gateway.attempted_fallbacks));
    }
    if (v.headers) for (const [k, val] of Object.entries(v.headers)) add(k, esc(val));
    const trace = v.trace_url || (v.request_id ? `/api/trace/${encodeURIComponent(v.request_id)}` : null);
    if (trace) add("трасса", `<a href="${esc(trace)}" target="_blank" rel="noopener">открыть в Phoenix</a>`);
    $("techkv").innerHTML = rows.join("") || "<dt>—</dt><dd>появятся после ответа</dd>";
  }

  // ---- acts and frames ----
  function run() { return S.runs[S.view] || null; }
  function frames() { const r = run(); return r ? r.frames : []; }

  function showAct(k) {
    const a = actMeta(k);
    $("question").hidden = false;
    $("qtext").textContent = a.question;
    renderTicket(a.ticket);
    renderSettings(a);
    $("verdict").hidden = true; $("compare").hidden = true;
    if (run()) { show(frames().length - 1, false); updSend(); return; }
    S.i = -1;
    paint(null); runPacket(null); renderCards([]);
    $("direct").setAttribute("hidden", "");
    $("result").innerHTML = '<div class="empty">Нажмите «Обработать обращение»</div>';
    $("techkv").innerHTML = "<dt>—</dt><dd>появятся после ответа</dd>";
    setCaption(S.ready ? "Стенд подготовлен. Задайте вопрос залу и отправьте обращение" : "Подготовка стенда…");
    updStep(); updSend();
  }

  // A wait is its own step: its caption already names it, nothing is appended.
  function setCaption(text, wait) {
    $("caption").textContent = text;
    $("caption").classList.toggle("wait", Boolean(wait));
  }

  // The form shows the ticket of the request the step is about: the one whose answer
  // the step leads to (the next view at or after it), else the last answered one, else
  // the act's own ticket. An act may send other tickets than the one it prepares.
  function stepTicket(all, i) {
    const ticketAt = (k) => (all[k].view && all[k].view.ticket_id) || null;
    for (let k = i; k < all.length; k++) if (ticketAt(k)) return ticketAt(k);
    for (let k = i - 1; k >= 0; k--) if (ticketAt(k)) return ticketAt(k);
    return actMeta(S.view).ticket;
  }

  function show(i, animate = true) {
    const all = frames(), fr = all[i];
    S.i = i;
    paint(fr);
    if (animate) runPacket(fr); else runPacket(null);
    setCaption(fr.caption, fr.wait);
    const cards = new Map();
    let view = null;
    for (let k = 0; k <= i; k++) {
      for (const c of all[k].cards) { cards.delete(c.label); cards.set(c.label, c); }
      if (all[k].view) view = all[k].view;
    }
    renderCards([...cards.values()].slice(-4));
    renderTicket(stepTicket(all, i));
    renderResult(view);
    if (!view) $("techkv").innerHTML = "<dt>—</dt><dd>появятся после ответа</dd>";
    // An SVG element has no `hidden` property: toggle the attribute itself. A frame of a
    // request through the app inside a direct act (D06 act 3) is marked `path: "app"`.
    $("direct").toggleAttribute("hidden", !actMeta(S.view).direct || fr.path === "app");
    const r = run();
    if (r.verdict && i === all.length - 1) renderVerdict(r.verdict); else $("verdict").hidden = true;
    if (r.comparison && i === all.length - 1) renderComparison(r.comparison); else $("compare").hidden = true;
    updStep();
  }

  function renderCards(list) {
    $("cards").innerHTML = list.map((c) =>
      `<div class="card ${esc(c.kind)}"><div class="v">${esc(c.value)}</div><div class="l">${esc(c.label)}</div></div>`).join("");
  }

  function renderVerdict(v) {
    const box = $("verdict");
    box.className = "verdict " + (v.passed ? "pass" : "fail");
    box.innerHTML = `<h4>Итог сценария: ${esc(v.outcome)}</h4><ul>` +
      v.expectations.map((e) => `<li class="${e.ok ? "ok" : "bad"}"><span class="m">${e.ok ? "[ ok ]" : "[FAIL]"}</span>${esc(e.text)}` +
        e.details.map((d) => `<div class="d">→ ${esc(d)}</div>`).join("") + "</li>").join("") +
      v.other.map((d) => `<li class="bad"><span class="m">[FAIL]</span>${esc(d)}</li>`).join("") + "</ul>";
    box.hidden = false;
  }

  // The scenario's «Сравнение» after the last act of its pair (Sab-5): the CLI table's
  // cells as they are, an act not yet run is dashes.
  function renderComparison(c) {
    const box = $("compare");
    const align = (i) => (c.numeric[i] ? ' class="n"' : "");
    box.innerHTML = `<h4>${esc(c.title)}</h4><table><thead><tr>` +
      c.headers.map((h, i) => `<th${align(i)}>${esc(h)}</th>`).join("") + "</tr></thead><tbody>" +
      c.rows.map((r) => "<tr>" + r.map((v, i) => `<td${align(i)}>${esc(v)}</td>`).join("") + "</tr>").join("") +
      "</tbody></table>" + c.notes.map((n) => `<p>${esc(n)}</p>`).join("");
    box.hidden = false;
  }

  function updStep() {
    const n = frames().length;
    $("stepno").textContent = n ? `шаг ${S.i + 1} / ${n}` : "";
    $("prev").disabled = S.busy || S.i <= 0;
    $("next").disabled = S.busy || !n || S.i >= n - 1;
    $("play").disabled = S.busy || !n;
    $("play").textContent = S.playing ? "❚❚ Пауза" : "▶ Дальше сам";
  }

  function updSend() {
    const sc = scenario(), btn = $("send");
    if (!sc) { btn.disabled = true; btn.textContent = "Выберите сценарий"; return; }
    const next = S.runs.length;
    if (!S.ready) { btn.disabled = true; btn.textContent = "Подготовка стенда…"; return; }
    if (next >= sc.acts.length) {
      btn.disabled = S.busy; btn.textContent = "Сценарий пройден · подготовить заново"; return;
    }
    btn.disabled = S.busy;
    btn.textContent = S.view === next ? "Обработать обращение" : `К акту ${next + 1} · ${actTitle(sc.acts[next])}`;
  }

  async function send() {
    const sc = scenario();
    if (!sc || S.busy) return;
    if (S.runs.length >= sc.acts.length) { await pick(sc.id); return; }
    const k = S.runs.length;
    if (S.view !== k) { stop(); S.view = k; renderActs(); showAct(k); return; }
    const a = actMeta(k);
    stop();
    renderResult(null);
    paint({ lit: a.direct ? [] : ["client_app"], ok: [], err: [], nodes: a.direct ? { gw: "active" } : { client: "active", app: "active" }, badges: {} });
    setCaption(a.direct ? "Запрос напрямую в шлюз выполняется на стенде…" : "Обращение обрабатывается на стенде…");
    await busy(a.wait ? `Выполняется на стенде · ${a.wait}` : "Выполняется на стенде…", async () => {
      const out = await api("POST", `/api/scenarios/${sc.id}/acts/${k}`);
      S.runs[k] = { frames: out.frames, result: out.result, verdict: out.verdict || null, comparison: out.comparison || null };
    });
    renderActs();
    if (S.runs[k]) { show(0); play(); } else showAct(k);
    updSend();
  }

  async function busy(text, work) {
    S.busy = true;
    $("progress").hidden = false; $("progressText").textContent = text;
    const old = document.querySelector(".alertbox"); if (old) old.remove();
    updSend(); updStep();
    try { await work(); } catch (err) {
      const box = document.createElement("div");
      box.className = "alertbox"; box.textContent = err.message;
      $("progress").after(box);
    } finally {
      S.busy = false; $("progress").hidden = true; updSend(); updStep();
    }
  }

  function next() { const n = frames().length; if (S.i < n - 1) show(S.i + 1); else stop(); }
  function prev() { if (S.i > 0) show(S.i - 1); }
  function play() {
    if (!frames().length) return;
    S.playing = true; updStep(); clearInterval(S.timer);
    S.timer = setInterval(() => { if (S.i >= frames().length - 1) { stop(); return; } next(); }, 2200);
  }
  function stop() { S.playing = false; clearInterval(S.timer); updStep(); }

  $("send").addEventListener("click", send);
  $("next").addEventListener("click", () => { stop(); next(); });
  $("prev").addEventListener("click", () => { stop(); prev(); });
  $("play").addEventListener("click", () => { if (S.playing) stop(); else play(); });
  document.addEventListener("keydown", (ev) => {
    if (ev.target.closest("select,textarea,input")) return;
    if (ev.key === "ArrowRight") { ev.preventDefault(); $("next").click(); }
    else if (ev.key === "ArrowLeft") { ev.preventDefault(); $("prev").click(); }
    else if (ev.key === " ") { ev.preventDefault(); $("play").click(); }
  });

  // ---- start ----
  api("GET", "/api/scenarios").then((data) => {
    CAT_DATA = data;
    drawMap(); paint(null); renderScenBar(); updStep(); updSend();
    $("uis").innerHTML = "<span>Интерфейсы:</span>" + UI_LINKS.map(([k, label]) =>
      `<a href="${esc(data.ui[k])}" target="_blank" rel="noopener">${esc(label)}</a>`).join("");
    renderTicket(data.fixtures[0].ticket_id);
  }).catch((err) => { setCaption("Панель не получила список сценариев: " + err.message); });
})();
