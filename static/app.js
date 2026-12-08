/* DebatBot — interface en direct (SSE + commandes). */
(function () {
  "use strict";
  const R = window.DebatRender;
  const $ = (sel, el = document) => el.querySelector(sel);
  const $$ = (sel, el = document) => [...el.querySelectorAll(sel)];

  const EXAMPLES = [
    "Faut-il réguler l'IA générative ?",
    "Le télétravail doit-il devenir la norme ?",
    "Faut-il interdire les smartphones au collège ?",
    "La croissance économique est-elle compatible avec l'écologie ?",
    "Faut-il instaurer un revenu universel ?",
  ];

  const state = { config: null, id: null, d: null, es: null, lastSep: null, seq: 0 };

  // ── Utilitaires ────────────────────────────────────────────────────────────
  let toastTimer;
  function toast(msg, isError) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.toggle("toast-error", !!isError);
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 4200);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : `HTTP ${res.status}`);
    return data;
  }

  async function cmd(action, extra = {}) {
    if (!state.id) return;
    try {
      const r = await api(`/api/debates/${state.id}/command`, { method: "POST", body: { action, ...extra } });
      // La réponse peut arriver après des événements SSE plus récents : on n'applique que si elle n'est pas périmée.
      if (r.status && r.status.seq >= state.seq) { state.d.status = r.status; renderStatus(); }
      return true;
    } catch (e) {
      toast(e.message, true);
      return false;
    }
  }

  // Suivi du direct : on suit le bas du fil du débat (pas la fin du document, où se trouve le panneau
  // latéral sur écran étroit), en tenant compte de la barre de commandes collante.
  function feedOverflow() {
    const controls = $("#controls");
    const visibleBottom = window.innerHeight - (controls.hidden ? 0 : controls.offsetHeight);
    return $(".debate-main").getBoundingClientRect().bottom - visibleBottom;
  }
  const nearBottom = () => feedOverflow() < 260;
  function follow(wasNear) {
    const overflow = feedOverflow();
    if (wasNear && overflow > 0) window.scrollBy(0, overflow + 12);
  }

  // ── Configuration initiale ─────────────────────────────────────────────────
  async function init() {
    registerServiceWorker();
    $("#btn-retry").addEventListener("click", () => location.reload());
    try {
      state.config = await api("/api/config");
    } catch {
      $("#offline-banner").hidden = false;   // PWA ouverte alors que le PC est éteint ou hors Tailscale
      $("#btn-launch").disabled = true;
      $(".health span").textContent = "Hors ligne";
      $("#health").className = "health health-bad";
      return;
    }
    const { defaults, tones, model, arbiter_model } = state.config;
    $("#model-chip").textContent = model === arbiter_model ? model : `${model} · arbitre ${arbiter_model}`;

    const TONE_NAMES = { academique: "Académique", polemique: "Polémique" };
    const toneOpts = Object.keys(tones).map((k) => `<option value="${k}">${TONE_NAMES[k] || k[0].toUpperCase() + k.slice(1)}</option>`).join("");
    $("#tone").innerHTML = toneOpts;
    $("#tone_a").insertAdjacentHTML("beforeend", toneOpts);
    $("#tone_b").insertAdjacentHTML("beforeend", toneOpts);
    $("#tone").value = defaults.tone;
    const toneHint = () => { $("#tone-hint").textContent = tones[$("#tone").value] || ""; };
    $("#tone").addEventListener("change", toneHint);
    toneHint();

    $("#rounds").value = defaults.rounds;
    $("#rounds-out").textContent = defaults.rounds;
    $("#rounds").addEventListener("input", () => { $("#rounds-out").textContent = $("#rounds").value; });
    $$('input[name="mode"]').forEach((r) => { r.checked = r.value === defaults.mode; });
    $("#checkpoint_every").value = String(Math.min(defaults.checkpoint_every, 3));
    $("#closing_statements").checked = defaults.closing_statements;
    $("#review_positions").checked = defaults.review_positions;
    $("#verdict").checked = defaults.verdict;

    $("#examples").innerHTML = EXAMPLES.map((t) => `<button type="button" class="example">${R.esc(t)}</button>`).join("");
    $("#examples").addEventListener("click", (e) => {
      const b = e.target.closest(".example");
      if (b) { $("#topic").value = b.textContent; $("#topic").focus(); }
    });
    $("#topic").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#setup-form").requestSubmit(); }
    });

    $("#setup-form").addEventListener("submit", launch);
    $("#btn-new").addEventListener("click", showSetup);
    document.addEventListener("click", (e) => {
      const b = e.target.closest("[data-resume]");
      if (b) connect(b.dataset.resume);
    });
    document.addEventListener("visibilitychange", onVisible);
    bindControls();
    checkHealth();

    const m = location.hash.match(/d=([\w-]+)/);
    if (m) { connect(m[1]); return; }
    // Ouverture de l'app (écran d'accueil iPhone) : on reprend directement le débat en cours s'il y en a un.
    const debates = await loadHistory();
    const running = debates.find((d) => d.running);
    if (running) connect(running.id);
  }

  function registerServiceWorker() {
    const secure = location.protocol === "https:" || ["localhost", "127.0.0.1"].includes(location.hostname);
    if ("serviceWorker" in navigator && secure) navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  // iOS suspend la page (et coupe le flux SSE) quand l'app passe en arrière-plan : on se reconnecte au retour.
  function onVisible() {
    if (document.visibilityState !== "visible") return;
    if (!$("#debate").hidden && state.id && (!state.d || state.d.status.running)) connect(state.id, { keepView: true });
    else if (!$("#setup").hidden && state.config) loadHistory();
  }

  const fmtDate = (s) => new Date(s).toLocaleString("fr-FR", { dateStyle: "short", timeStyle: "short" });

  async function loadHistory() {
    const [debates, archives] = await Promise.all([
      api("/api/debates").catch(() => []),
      api("/api/archives").catch(() => []),
    ]);
    const running = debates.find((d) => d.running);
    const card = $("#running-card");
    card.hidden = !running;
    if (running) {
      card.innerHTML = `<div class="running-info"><p class="eyebrow">Débat en cours</p>
          <p class="running-topic">${R.esc(running.topic)}</p>
          <p class="side-meta">${R.esc(running.phase_label)} · tour ${running.round} / ${running.rounds}</p></div>
        <button class="btn btn-primary" type="button" data-resume="${running.id}">Reprendre</button>`;
    }
    const recent = debates.filter((d) => !d.running).slice(0, 10);
    $("#recent").hidden = !recent.length;
    $("#recent-list").innerHTML = recent.map((d) => `<li><button class="history-item" type="button" data-resume="${d.id}">
        <span class="history-title">${R.esc(d.topic)}</span>
        <span class="history-meta">${R.esc(d.phase_label)} · ${fmtDate(d.created_at)}</span></button></li>`).join("");
    $("#archives").hidden = !archives.length;
    $("#archive-list").innerHTML = archives.map((a) => `<li><a class="history-item" href="${a.html}" target="_blank" rel="noopener">
        <span class="history-title">${R.esc(a.title)}${a.example ? ' <span class="tag">exemple</span>' : ""}</span>
        <span class="history-meta">${fmtDate(a.date)}</span></a></li>`).join("");
    return debates;
  }

  async function checkHealth() {
    const el = $("#health");
    try {
      const h = await api("/api/health");
      el.className = "health " + (h.ok ? "health-ok" : "health-bad");
      $("span", el).textContent = h.ok ? "Ollama prêt" : "Ollama indisponible";
      const message = h.ok ? h.warning : h.error;
      $("#health-banner").hidden = !message;
      $("#health-banner").textContent = message || "";
    } catch {
      el.className = "health health-bad";
      $("span", el).textContent = "Serveur ?";
    }
  }

  async function launch(e) {
    e.preventDefault();
    const topic = $("#topic").value.trim();
    if (topic.length < 3) { toast("Écris un sujet de débat.", true); return; }
    if (state.d?.status?.running && !confirm("Un débat est en cours : il sera arrêté. Continuer ?")) return;
    const body = {
      topic,
      rounds: +$("#rounds").value,
      tone: $("#tone").value,
      tone_a: $("#tone_a").value,
      tone_b: $("#tone_b").value,
      mode: $('input[name="mode"]:checked').value,
      checkpoint_every: +$("#checkpoint_every").value,
      closing_statements: $("#closing_statements").checked,
      review_positions: $("#review_positions").checked,
      verdict: $("#verdict").checked,
    };
    $("#btn-launch").disabled = true;
    try {
      const { id } = await api("/api/debates", { method: "POST", body });
      location.hash = `d=${id}`;
      connect(id);
    } catch (err) {
      toast(err.message, true);
    } finally {
      $("#btn-launch").disabled = false;
    }
  }

  function showSetup() {
    if (state.es) state.es.close();
    state.es = null;
    $("#setup").hidden = false;
    $("#debate").hidden = true;
    $("#btn-new").hidden = true;
    document.title = "DebatBot";
    history.replaceState(null, "", location.pathname);
    checkHealth();
    loadHistory();
    window.scrollTo(0, 0);
  }

  // ── Connexion au flux d'événements ─────────────────────────────────────────
  function connect(id, { keepView = false } = {}) {
    if (state.es) state.es.close();
    const resume = keepView && state.id === id && state.d;
    state.id = id;
    if (!resume) {
      state.d = null;
      $("#timeline").innerHTML = "";
      window.scrollTo(0, 0);
    }
    $("#setup").hidden = true;
    $("#debate").hidden = false;
    $("#btn-new").hidden = false;
    if (location.hash !== `#d=${id}`) history.replaceState(null, "", `#d=${id}`);

    const es = new EventSource(`/api/debates/${id}/events`);
    state.es = es;
    es.onopen = () => setLink(true);
    es.onmessage = (msg) => handle(JSON.parse(msg.data));
    es.onerror = async () => {
      if (state.es !== es) return;
      if (state.d && !state.d.status.running) { es.close(); return; }
      setLink(false);
      if (es.readyState !== EventSource.CLOSED) return;      // le navigateur retente tout seul
      const res = await fetch(`/api/debates/${id}`, { cache: "no-store" }).catch(() => null);
      if (res && res.status === 404) {
        toast("Débat introuvable (serveur redémarré ?)", true);
        showSetup();
        return;
      }
      setTimeout(() => { if (state.es === es) connect(id, { keepView: true }); }, 3000);
    };
  }

  function setLink(ok) {
    $("#link-status").hidden = ok;
  }

  function handle(ev) {
    if (ev.type === "snapshot") {
      state.d = ev.debate;
      state.seq = ev.debate.status.seq;
      renderAll();
      if (!state.d.status.running) state.es.close();
      return;
    }
    if (!state.d) return;
    state.seq = ev.seq;
    const d = state.d;
    const near = nearBottom();
    switch (ev.type) {
      case "status":
        d.status = ev.status; renderStatus(); break;
      case "positions":
        d.positions = ev.positions; renderHead(); renderPositions(); break;
      case "turn_start": {
        upsertTurn(ev.turn);
        const el = ensureTurnEl(ev.turn);
        $(".body", el).textContent = "";
        $(".activity", el).textContent = "";
        break;
      }
      case "token": {
        const t = d.turns.find((x) => x.id === ev.id);
        if (!t) break;
        t.text += ev.text;
        const el = turnEl(ev.id);
        if (el) {
          const body = $(".body", el);
          body.append(document.createTextNode(ev.text));
          const act = $(".activity", el);
          if (act.textContent && !act.classList.contains("activity-reset")) act.textContent = "";
        }
        break;
      }
      case "turn_reset": {
        const t = d.turns.find((x) => x.id === ev.id);
        if (t) t.text = "";
        const el = turnEl(ev.id);
        if (el) {
          $(".body", el).textContent = "";
          const act = $(".activity", el);
          act.textContent = "↻ Régénération — " + ev.reasons.join(" ; ");
          act.classList.add("activity-reset");
        }
        break;
      }
      case "activity": {
        const el = turnEl(ev.id);
        if (el) { const act = $(".activity", el); act.classList.remove("activity-reset"); act.textContent = ev.text; }
        break;
      }
      case "turn_end":
        upsertTurn(ev.turn);
        replaceTurnEl(ev.turn);
        renderAlerts();
        break;
      case "memory":
        d.memory = ev.memory; renderMemory(); break;
      case "done":
        d.status = ev.status; renderStatus(); state.es.close(); break;
    }
    follow(near);
  }

  // ── Rendu ──────────────────────────────────────────────────────────────────
  function upsertTurn(turn) {
    const i = state.d.turns.findIndex((t) => t.id === turn.id);
    if (i >= 0) state.d.turns[i] = turn; else state.d.turns.push(turn);
  }
  const turnEl = (id) => $(`#timeline [data-id="${id}"]`);

  function ensureTurnEl(turn) {
    let el = turnEl(turn.id);
    if (el) { el.classList.add("is-streaming"); return el; }
    const key = R.sepKey(turn);
    const tl = $("#timeline");
    if (key && key !== state.lastSep) {
      tl.insertAdjacentHTML("beforeend", R.sepHTML(key, state.d.settings.rounds));
      state.lastSep = key;
    }
    tl.insertAdjacentHTML("beforeend", R.turnHTML(turn, state.d.positions));
    return turnEl(turn.id);
  }

  function replaceTurnEl(turn) {
    const el = turnEl(turn.id);
    if (!el) { ensureTurnEl(turn); return; }
    const tmp = document.createElement("div");
    tmp.innerHTML = R.turnHTML(turn, state.d.positions);
    el.replaceWith(tmp.firstElementChild);
  }

  function renderAll() {
    renderHead();
    renderPositions();
    const tl = $("#timeline");
    tl.innerHTML = "";
    state.lastSep = null;
    for (const t of state.d.turns) {
      const key = R.sepKey(t);
      if (key && key !== state.lastSep) { tl.insertAdjacentHTML("beforeend", R.sepHTML(key, state.d.settings.rounds)); state.lastSep = key; }
      tl.insertAdjacentHTML("beforeend", R.turnHTML(t, state.d.positions));
    }
    renderMemory();
    renderAlerts();
    renderStatus();
  }

  function renderHead() {
    const d = state.d;
    const title = d.settings.topic;
    $("#debate-title").textContent = title;
    document.title = `${title} — DebatBot`;
    const crux = $("#crux");
    crux.hidden = !d.positions?.crux;
    if (d.positions?.crux) crux.innerHTML = `<strong>Point de désaccord central —</strong> ${R.esc(d.positions.crux)}`;
  }

  function renderPositions() {
    const d = state.d;
    $("#positions").innerHTML = d.positions
      ? R.positionsHTML(d.positions, false)
      : `<div class="positions-grid">${["A", "B"].map((c) => `<section class="pos-card side-${c} skeleton"><div class="sk sk-title"></div><div class="sk"></div><div class="sk sk-short"></div></section>`).join("")}</div>`;
    const sel = $("#ask-target");
    if (d.positions) {
      sel.options[1].textContent = `Question à ${d.positions.A.name} (A)`;
      sel.options[2].textContent = `Question à ${d.positions.B.name} (B)`;
    }
  }

  function renderStatus() {
    const d = state.d;
    const s = d.status;
    const running = s.running;
    $("#phase-label").textContent = s.phase === "debate" || s.phase === "closing"
      ? `${s.phase_label} · tour ${s.round} / ${s.rounds}` : s.phase_label;
    $("#phase-line").className = "eyebrow phase-" + s.phase;
    d.settings.rounds = s.rounds;
    renderGauge();

    // progression : tours + conclusions + synthèse
    const total = s.rounds + 2;
    const done = s.phase === "done" ? total : s.phase === "synthesis" ? s.rounds + 1 : s.phase === "closing" ? s.rounds + 0.5 : Math.max(0, s.round - 0.5);
    $("#progress-bar").style.width = `${Math.min(100, (done / total) * 100)}%`;

    // ligne d'activité
    const line = $("#activity-line");
    let activity = s.activity;
    if (s.waiting_for === "paused") activity = "En pause — reprends quand tu veux, ou pose une question.";
    else if (s.waiting_for === "next") activity = "Pas à pas : clique sur « Suivant » pour l'intervention suivante.";
    else if (s.waiting_for === "positions") activity = "Positions prêtes : valide-les ou régénère-les.";
    line.hidden = !running || !activity;
    line.classList.toggle("is-waiting", !!s.waiting_for);
    $("span:last-child", line).textContent = activity || "";

    $("#review").hidden = s.waiting_for !== "positions";

    // commandes
    const debating = running && d.positions && s.waiting_for !== "positions";
    const early = ["positions", "debate", "created"].includes(s.phase);
    $("#controls").hidden = !running;
    const pause = $("#btn-pause");
    pause.textContent = s.paused ? "▶ Reprendre" : "⏸ Pause";
    pause.disabled = !running;
    const next = $("#btn-next");
    next.hidden = s.mode !== "step";
    next.disabled = s.waiting_for !== "next";
    next.classList.toggle("pulse", s.waiting_for === "next");
    $$('input[name="live-mode"]').forEach((r) => { r.checked = r.value === s.mode; r.disabled = !running; });
    $('[data-cmd="checkpoint"]').disabled = !debating || s.phase === "synthesis";
    $('[data-cmd="add_round"]').disabled = !running || !early;
    const fin = $('[data-cmd="finish"]');
    fin.disabled = !running || !early || s.finish_requested;
    fin.textContent = s.finish_requested ? "Conclusion demandée" : "Conclure";
    $('[data-cmd="stop"]').disabled = !running;
    const verdict = $("#live-verdict");
    verdict.checked = s.verdict;
    verdict.disabled = !running || s.phase === "synthesis";
    $$("#ask-form select, #ask-form input, #ask-form button").forEach((x) => { x.disabled = !debating || s.phase === "synthesis"; });

    const note = $("#queue-note");
    note.hidden = !s.queued.length;
    note.textContent = s.queued.length ? `${s.queued.length} intervention(s) en attente — traitée(s) dès la fin de la prise de parole en cours.` : "";

    // fin
    const end = $("#end-card");
    end.hidden = running;
    if (!running) {
      const cls = s.phase === "done" ? "end-ok" : "end-bad";
      const msg = s.phase === "done" ? "Débat terminé." : s.phase === "error" ? `Erreur : ${R.esc(s.error || "")}` : "Débat arrêté.";
      const files = Object.values(s.exports || {}).map((p) => `<code>${R.esc(p)}</code>`).join("<br>");
      end.className = `end-card ${cls}`;
      end.innerHTML = `<p class="end-title">${msg}</p>
        ${files ? `<p class="side-meta">Exports enregistrés :<br>${files}</p>` : ""}
        <div class="row">
          ${d.positions ? `<a class="btn" href="/api/debates/${state.id}/export/html" target="_blank" rel="noopener">Ouvrir l'export HTML</a>
          <a class="btn" href="/api/debates/${state.id}/export/markdown">Télécharger le Markdown</a>` : ""}
          <button class="btn btn-primary" type="button" id="btn-again">Nouveau débat</button>
        </div>`;
      $("#btn-again").addEventListener("click", showSetup);
    }
  }

  function renderGauge() {
    const d = state.d;
    const num = d.status.num_ctx;
    const used = d.status.last_prompt_tokens || d.memory?.last_prompt_tokens || 0;
    const pct = Math.min(100, Math.round((used / num) * 100));
    const bar = $("#ctx-bar");
    bar.style.width = pct + "%";
    bar.className = pct > 85 ? "hot" : pct > 65 ? "warm" : "";
    $("#ctx-text").textContent = used ? `Dernier prompt : ${used.toLocaleString("fr-FR")} / ${num.toLocaleString("fr-FR")} tokens (${pct} %)` : `Fenêtre : ${num.toLocaleString("fr-FR")} tokens`;
  }

  function renderMemory() {
    const d = state.d;
    const m = d.memory || {};
    renderGauge();
    $("#mem-text").textContent = `Mot pour mot : ${m.raw_window ?? 0} intervention(s) (max ${m.keep_last_turns ?? "—"}) · résumées : ${m.summarized_count || 0} · compressions : ${m.compressions || 0}`;
    $("#summary").innerHTML = m.summary ? R.md(m.summary) : `<p class="muted">Aucun résumé pour l'instant : tout l'historique tient dans la fenêtre.</p>`;
    const p = d.positions;
    const ledger = p ? ["A", "B"].filter((c) => m.ledger?.[c]?.length).map((c) =>
      `<div class="ledger side-${c}"><h3>${R.esc(p[c].name)}</h3><ul>${m.ledger[c].map((x) => `<li>${R.esc(x)}</li>`).join("")}</ul></div>`).join("") : "";
    $("#ledger").innerHTML = ledger || `<p class="muted">Rempli par l'analyste après chaque intervention.</p>`;
  }

  function renderAlerts() {
    const d = state.d;
    const items = [];
    for (const t of d.turns) {
      for (const f of t.flags || []) {
        items.push(`<li class="alert-${f.level}"><strong>${R.esc(R.speakerName(t, d.positions))}</strong> · ${R.esc(f.label)}${f.detail ? `<br><span class="muted">${R.esc(f.detail)}</span>` : ""}</li>`);
      }
    }
    $("#alerts").innerHTML = items.length ? `<ul class="alerts">${items.join("")}</ul>` : `<p class="muted">Aucune alerte.</p>`;
  }

  // ── Commandes ──────────────────────────────────────────────────────────────
  function bindControls() {
    document.addEventListener("click", (e) => {
      const b = e.target.closest("[data-cmd]");
      if (!b || b.disabled) return;
      const action = b.dataset.cmd;
      if (action === "stop" && !confirm("Arrêter le débat maintenant ? (un export partiel sera écrit)")) return;
      cmd(action).then((ok) => {
        if (!ok) return;
        if (action === "add_round") toast("Un tour supplémentaire a été ajouté.");
        if (action === "finish") toast("Le tour en cours se termine, puis place aux conclusions.");
        if (action === "checkpoint") toast("L'arbitre interviendra après la prise de parole en cours.");
      });
    });
    $("#btn-pause").addEventListener("click", () => {
      const paused = state.d?.status?.paused;
      cmd(paused ? "resume" : "pause").then((ok) => { if (ok && !paused) toast("Pause après l'intervention en cours."); });
    });
    $$('input[name="live-mode"]').forEach((r) => r.addEventListener("change", () => cmd("set_mode", { mode: r.value })));
    $("#live-verdict").addEventListener("change", (e) => cmd("verdict", { enabled: e.target.checked }));
    $("#ask-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = $("#ask-text").value.trim();
      if (!text) return;
      const target = $("#ask-target").value;
      const ok = target === "interject" ? await cmd("interject", { text }) : await cmd("ask", { text, target });
      if (ok) { $("#ask-text").value = ""; toast("Intervention enregistrée."); }
    });
  }

  init();
})();
