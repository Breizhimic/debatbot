/* DebatBot — rendu partagé entre l'interface en direct et l'export HTML autonome. */
(function (global) {
  "use strict";

  const KIND = {
    opening: "Ouverture", reply: "Première réponse", rebuttal: "Réplique", closing: "Conclusion",
    answer: "Réponse au modérateur", question: "Question du modérateur", interjection: "Remarque du modérateur",
    checkpoint: "Point d'étape", arbiter_answer: "Réponse de l'arbitre", synthesis: "Synthèse finale",
  };
  const DEBATE_KINDS = new Set(["opening", "reply", "rebuttal"]);

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // ── Markdown minimal (titres, gras/italique, listes, tableaux, citations) ──
  function inline(s) {
    return s
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+?)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*\w])\*(?!\s)([^*]+?)\*(?!\*)/g, "$1<em>$2</em>");
  }
  const LIST_RE = /^\s*([-*+•]|\d+[.)])\s+/;
  const isTableSep = (l) => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(l || "");
  const cells = (l) => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => inline(c.trim()));

  function blocks(lines) {
    let html = "";
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      let m;
      if (!line.trim()) { i++; continue; }
      if ((m = line.match(/^(#{1,6})\s+(.*)$/))) {
        const lvl = Math.min(6, m[1].length + 1);
        html += `<h${lvl}>${inline(m[2])}</h${lvl}>`;
        i++; continue;
      }
      if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) { html += "<hr>"; i++; continue; }
      if (line.includes("|") && isTableSep(lines[i + 1])) {
        const head = cells(line);
        i += 2;
        let rows = "";
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          rows += "<tr>" + cells(lines[i]).map((c) => `<td>${c}</td>`).join("") + "</tr>";
          i++;
        }
        html += `<div class="table-wrap"><table><thead><tr>${head.map((c) => `<th>${c}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>`;
        continue;
      }
      if (/^&gt;\s?/.test(line)) {
        const quoted = [];
        while (i < lines.length && /^&gt;\s?/.test(lines[i])) { quoted.push(lines[i].replace(/^&gt;\s?/, "")); i++; }
        html += `<blockquote>${blocks(quoted)}</blockquote>`;
        continue;
      }
      if (LIST_RE.test(line)) {
        const ordered = /^\s*\d+[.)]\s+/.test(line);
        const items = [];
        while (i < lines.length && LIST_RE.test(lines[i])) {
          let item = lines[i].replace(LIST_RE, "");
          i++;
          while (i < lines.length && lines[i].trim() && !LIST_RE.test(lines[i]) && /^\s{2,}/.test(lines[i])) {
            item += " " + lines[i].trim();
            i++;
          }
          items.push(`<li>${inline(item)}</li>`);
        }
        const tag = ordered ? "ol" : "ul";
        html += `<${tag}>${items.join("")}</${tag}>`;
        continue;
      }
      const para = [line];
      i++;
      while (i < lines.length && lines[i].trim() && !/^(#{1,6}\s|&gt;)/.test(lines[i]) && !LIST_RE.test(lines[i])
             && !(lines[i].includes("|") && isTableSep(lines[i + 1]))) {
        para.push(lines[i]);
        i++;
      }
      html += `<p>${inline(para.join("<br>"))}</p>`;
    }
    return html;
  }
  const md = (src) => blocks(esc(src || "").replace(/\r/g, "").split("\n"));

  // ── Éléments du débat ──────────────────────────────────────────────────────
  const initials = (name) => (name || "?").split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join("").toUpperCase();

  function speakerName(turn, positions) {
    if (turn.speaker === "A" || turn.speaker === "B") return positions?.[turn.speaker]?.name || `Camp ${turn.speaker}`;
    return turn.speaker === "arbiter" ? "Arbitre" : "Modérateur";
  }

  function targetName(target, positions) {
    return { A: positions?.A?.name, B: positions?.B?.name, both: "aux deux camps", arbiter: "à l'arbitre" }[target] || "";
  }

  const FLAG_ICON = { warn: "⚠", info: "ℹ", fallacy: "⚑" };
  function flagsHTML(flags) {
    return (flags || []).map((f) => {
      const level = FLAG_ICON[f.level] ? f.level : "info";
      return `<span class="flag flag-${level}" title="${esc(f.detail || "")}">${FLAG_ICON[level]} ${esc(f.label)}</span>`;
    }).join("");
  }

  function statsText(stats) {
    if (!stats || !stats.completion_tokens) return "";
    return `${stats.completion_tokens} tok · ${stats.seconds}s · ${stats.tok_per_s} tok/s`;
  }

  function turnBody(turn) {
    if (turn.status === "streaming") return esc(turn.text || "");
    return md(turn.text || "") + (turn.status === "cancelled" ? `<p class="cancelled">(intervention interrompue)</p>` : "");
  }

  function turnHTML(turn, positions) {
    const streaming = turn.status === "streaming" ? " is-streaming" : "";
    if (turn.speaker === "moderator") {
      const isQ = turn.kind === "question";
      const to = isQ ? ` → ${esc(targetName(turn.target, positions))}` : "";
      return `<div class="turn turn-mod" data-id="${turn.id}">
        <div class="mod-bubble"><span class="mod-label">${isQ ? "Question du modérateur" : "Remarque du modérateur"}${to}</span>
        <div class="mod-text">${esc(turn.text)}</div></div></div>`;
    }
    if (turn.speaker === "arbiter") {
      const cls = turn.kind === "synthesis" ? "turn-synthesis" : "turn-arbiter";
      return `<article class="turn ${cls}${streaming}" data-id="${turn.id}">
        <header class="turn-head"><span class="arb-mark" aria-hidden="true">⚖</span><span class="who">Arbitre</span>
        <span class="kind">${KIND[turn.kind] || turn.kind}</span><span class="stats">${statsText(turn.stats)}</span></header>
        <div class="body md">${turnBody(turn)}</div><div class="activity"></div></article>`;
    }
    const name = speakerName(turn, positions);
    return `<article class="turn turn-speech side-${turn.speaker}${streaming}" data-id="${turn.id}">
      <div class="avatar" aria-hidden="true">${esc(initials(name))}</div>
      <div class="bubble">
        <header class="turn-head"><span class="who">${esc(name)}</span><span class="kind">${KIND[turn.kind] || turn.kind}</span>
        <span class="stats">${statsText(turn.stats)}</span></header>
        <div class="body md">${turnBody(turn)}</div>
        <div class="flags">${flagsHTML(turn.flags)}</div>
        <div class="activity"></div>
      </div></article>`;
  }

  function sepKey(turn) {
    if (DEBATE_KINDS.has(turn.kind)) return `r${turn.round}`;
    if (turn.kind === "closing") return "closing";
    if (turn.kind === "synthesis") return "synthesis";
    return null;
  }

  function sepHTML(key, rounds) {
    const label = key === "closing" ? "Conclusions" : key === "synthesis" ? "Synthèse de l'arbitre" : `Tour ${key.slice(1)}${rounds ? ` / ${rounds}` : ""}`;
    return `<div class="round-sep" data-sep="${key}"><span>${label}</span></div>`;
  }

  function positionsHTML(p, open) {
    if (!p) return "";
    const card = (camp) => {
      const c = p[camp];
      return `<section class="pos-card side-${camp}">
        <div class="pos-head"><div class="avatar" aria-hidden="true">${esc(initials(c.name))}</div>
          <div class="pos-id"><div class="pos-name">${esc(c.name)}</div><div class="pos-role">${esc(c.role)}</div></div>
          <span class="pos-camp">Camp ${camp}</span></div>
        <div class="pos-label">${esc(c.label)}</div>
        <p class="pos-thesis">${esc(c.thesis)}</p>
        <details${open ? " open" : ""}><summary>Angle, points d'appui, concession</summary>
          <p><strong>Angle :</strong> ${esc(c.angle)}</p>
          <ul>${(c.key_points || []).map((k) => `<li>${esc(k)}</li>`).join("")}</ul>
          <p><strong>Peut concéder :</strong> ${esc(c.concession)}</p>
        </details></section>`;
    };
    return `<div class="positions-grid">${card("A")}${card("B")}</div>`;
  }

  function timelineHTML(turns, positions, rounds) {
    let html = "";
    let last = null;
    for (const t of turns) {
      const key = sepKey(t);
      if (key && key !== last) { html += sepHTML(key, rounds); last = key; }
      html += turnHTML(t, positions);
    }
    return html;
  }

  // ── Export autonome ────────────────────────────────────────────────────────
  function renderExport(root, d) {
    const p = d.positions || {};
    const s = d.settings;
    const turns = d.turns.filter((t) => t.text);
    const toneName = (t) => ({ academique: "académique", polemique: "polémique" }[t] || t);
    const toneA = s.tone_a || s.tone, toneB = s.tone_b || s.tone;
    const tone = toneA === toneB ? `ton ${toneName(toneA)}` : `ton ${toneName(toneA)} (A) / ${toneName(toneB)} (B)`;
    const meta = [d.created_at.replace("T", " "), `modèle ${d.model}`, `${s.rounds} tours`, tone];
    if (s.checkpoint_every) meta.push(s.checkpoint_every === 1 ? "point d'étape après chaque tour" : `point d'étape tous les ${s.checkpoint_every} tours`);
    if (s.verdict) meta.push("verdict demandé");
    if (d.duration_s) meta.push(`durée ${Math.floor(d.duration_s / 60)} min ${String(d.duration_s % 60).padStart(2, "0")} s`);
    const mem = d.memory || {};
    const ledger = ["A", "B"].filter((c) => mem.ledger?.[c]?.length).map((c) =>
      `<h4>${esc(p[c].name)}</h4><ul>${mem.ledger[c].map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`).join("");
    const interrupted = ["stopped", "error"].includes(d.status.phase) ? `<p class="flag flag-warn">Débat interrompu</p>` : "";
    root.innerHTML = `
      <header class="export-head">
        <p class="eyebrow">Débat contradictoire · DebatBot</p>
        <h1>${esc(s.topic)}</h1>
        ${p.reformulated_topic && p.reformulated_topic.trim() !== s.topic.trim() ? `<p class="topic-origin">Question précisée : « ${esc(p.reformulated_topic)} »</p>` : ""}
        <p class="meta">${meta.map(esc).join(" · ")}</p>
        ${interrupted}
        ${p.crux ? `<p class="crux"><strong>Point de désaccord central —</strong> ${esc(p.crux)}</p>` : ""}
      </header>
      ${positionsHTML(p, true)}
      <div class="timeline">${timelineHTML(turns, p, s.rounds)}</div>
      <details class="annex"><summary>Annexe : mémoire des agents</summary>
        <p class="meta">${mem.compressions || 0} compression(s) · ${mem.summarized_count || 0} intervention(s) repliée(s) dans le résumé</p>
        ${mem.summary ? `<h4>Résumé progressif</h4><div class="md">${md(mem.summary)}</div>` : ""}
        ${ledger ? `<h4 class="annex-title">Registre des arguments</h4>${ledger}` : ""}
      </details>`;
  }

  global.DebatRender = { esc, md, KIND, initials, speakerName, targetName, flagsHTML, statsText, turnBody, turnHTML, sepKey, sepHTML, positionsHTML, timelineHTML, renderExport };
})(window);
