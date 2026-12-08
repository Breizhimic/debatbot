"""Exports Markdown et HTML autonome (même moteur de rendu que l'interface web)."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

from .config import ROOT
from .memory import KIND_LABELS, SPEECH_KINDS

if TYPE_CHECKING:
    from .orchestrator import Debate

CAMP_ICON = {"A": "🔵", "B": "🟠"}
TONE_LABELS = {"academique": "académique", "polemique": "polémique"}


def tone_label(settings: dict) -> str:
    tones = {settings["tone_a"] or settings["tone"], settings["tone_b"] or settings["tone"]}
    if len(tones) == 1:
        return "ton " + TONE_LABELS.get(settings["tone"], settings["tone"])
    a = settings["tone_a"] or settings["tone"]
    b = settings["tone_b"] or settings["tone"]
    return f"ton {TONE_LABELS.get(a, a)} (A) / {TONE_LABELS.get(b, b)} (B)"


def checkpoint_label(every: int) -> str:
    return "point d'étape de l'arbitre après chaque tour" if every == 1 else f"point d'étape de l'arbitre tous les {every} tours"
DEBATE_KINDS = {"opening", "reply", "rebuttal"}


def slugify(text: str, max_len: int = 50) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^\w\s-]", "", text.lower()).strip()
    return re.sub(r"[\s_-]+", "-", text)[:max_len].strip("-") or "debat"


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line.strip() else ">" for line in text.strip().splitlines())


def _demote(text: str) -> str:
    return re.sub(r"^(#{1,5})\s", lambda m: "#" * (len(m.group(1)) + 1) + " ", text, flags=re.MULTILINE)


def render_markdown(debate: "Debate") -> str:
    snap = debate.snapshot()
    pos, s, turns = snap["positions"], snap["settings"], debate.memory.turns
    names = {"A": pos["A"]["name"], "B": pos["B"]["name"]}
    out: list[str] = [f"# ⚔️ {s['topic']}", ""]

    meta = [f"{snap['created_at'].replace('T', ' ')}", f"modèle `{snap['model']}`", f"{s['rounds']} tours", tone_label(s)]
    if s["checkpoint_every"]:
        meta.append(checkpoint_label(s["checkpoint_every"]))
    if s["verdict"]:
        meta.append("verdict demandé")
    meta.append(f"durée {snap['duration_s'] // 60} min {snap['duration_s'] % 60:02d} s")
    if pos.get("reformulated_topic") and pos["reformulated_topic"].strip() != s["topic"].strip():
        out += [f"> Question précisée par le générateur : « {pos['reformulated_topic']} »  "]
    out += [f"> {' · '.join(meta)}", ""]
    if snap["status"]["phase"] in ("stopped", "error"):
        out += [f"> ⚠️ **Débat interrompu** ({snap['status']['phase_label'].lower()})", ""]
    out += [f"**Point de désaccord central :** {pos.get('crux', '')}", "", "## Les deux camps", ""]

    for camp in ("A", "B"):
        c = pos[camp]
        out += [f"### {CAMP_ICON[camp]} Camp {camp} — {c['name']}, {c['role']}", "",
                f"**{c['label']}** — {c['thesis']}", "", f"*Angle :* {c['angle']}", ""]
        out += [f"- {k}" for k in c["key_points"]]
        out += ["", f"*Peut concéder :* {c['concession']}", ""]

    out += ["## Le débat", ""]
    last_sep = None
    synthesis = None
    for t in turns:
        if t.status == "streaming" or not t.text:
            continue
        sep = f"Tour {t.round}" if t.kind in DEBATE_KINDS else ("Conclusions" if t.kind == "closing" else None)
        if sep and sep != last_sep:
            out += [f"### {sep}", ""]
            last_sep = sep
        if t.kind == "synthesis":
            synthesis = t
            continue
        if t.speaker in ("A", "B"):
            out += [f"#### {CAMP_ICON[t.speaker]} {names[t.speaker]} · {KIND_LABELS[t.kind]}", "", t.text.strip(), ""]
            warns = [f"{f['label']}" + (f" ({f['detail']})" if f.get("detail") else "") for f in t.flags]
            if warns:
                out += [f"> 🛡️ *Garde-fous :* {' · '.join(warns)}", ""]
            if t.status == "cancelled":
                out += ["> *(intervention interrompue)*", ""]
        elif t.speaker == "moderator":
            target = {"A": names["A"], "B": names["B"], "both": "aux deux camps", "arbiter": "à l'arbitre"}.get(t.target or "", "")
            title = "❓ Question du modérateur" if t.kind == "question" else "📣 Remarque du modérateur"
            out += [f"#### {title}" + (f" → {target}" if t.kind == "question" else ""), "", _quote(t.text), ""]
        else:
            out += [f"#### ⚖️ Arbitre · {KIND_LABELS[t.kind]}", "", _quote(_demote(t.text)), ""]

    if synthesis:
        out += ["## ⚖️ Synthèse de l'arbitre", "", _demote(synthesis.text.strip()), ""]

    mem = debate.memory
    speeches = [t for t in turns if t.kind in SPEECH_KINDS and t.status == "done"]
    retries = sum(t.retries for t in turns)
    alerts = sum(1 for t in speeches for f in t.flags if f.get("level") == "warn")
    out += ["---", "", "## Annexe — mémoire et garde-fous", "",
            f"- Interventions des débatteurs : {len(speeches)} · régénérations : {retries} · alertes restantes : {alerts}",
            f"- Compressions de mémoire : {mem.compressions} · interventions repliées dans le résumé : {mem.summarized_count}",
            f"- Fenêtre de contexte : {debate.client.num_ctx} tokens", ""]
    if mem.summary:
        out += ["### Résumé progressif (dernier état)", "", mem.summary, ""]
    for camp in ("A", "B"):
        if mem.ledger[camp]:
            out += [f"### Registre des arguments — {names[camp]}", ""] + [f"- {c}" for c in mem.ledger[camp]] + [""]
    return "\n".join(out).rstrip() + "\n"


def render_html(debate: "Debate") -> str:
    static = ROOT / "static"
    css = (static / "style.css").read_text(encoding="utf-8")
    js = (static / "render.js").read_text(encoding="utf-8")
    data = json.dumps(debate.snapshot(), ensure_ascii=False).replace("</", "<\\/")
    title = re.sub(r"[<>&\"]", "", debate.s.topic)
    return f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Débat — {title}</title>
<style>{css}</style>
</head>
<body class="export-page">
<main id="export-root" class="export-main"></main>
<script>{js}</script>
<script>DebatRender.renderExport(document.getElementById("export-root"), {data});</script>
</body>
</html>
"""


def write_exports(debate: "Debate", formats: list[str] | None = None) -> dict[str, str]:
    out_cfg = debate.cfg.get("output", {})
    formats = formats or out_cfg.get("auto_export", ["markdown", "html"])
    export_dir = Path(out_cfg.get("export_dir", "exports"))
    if not export_dir.is_absolute():
        export_dir = ROOT / export_dir
    export_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{debate.created_at:%Y%m%d-%H%M}_{slugify(debate.s.topic)}"
    written = {}
    for fmt in formats:
        if fmt == "markdown":
            path = export_dir / f"{stem}.md"
            path.write_text(render_markdown(debate), encoding="utf-8")
        elif fmt == "html":
            path = export_dir / f"{stem}.html"
            path.write_text(render_html(debate), encoding="utf-8")
        else:
            continue
        written[fmt] = str(path)
    return written
