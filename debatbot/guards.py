"""Garde-fous anti-dérive.

Trois niveaux, du moins cher au plus cher :
  1. Prévention : rappel du sujet + de la position à CHAQUE tour (voir prompts.TURN_WRAPPER).
  2. Heuristiques locales (0 appel LLM) : longueur, langue, répétition, confusion de rôle.
  3. Contrôle LLM structuré (analyste, sortie JSON) : pertinence /10, réponse à l'adversaire,
     changement de camp, faits précis non sourcés (hallucinations probables).
Un problème « bloquant » déclenche une régénération (jusqu'à `max_retries`) avec une note corrective ;
au-delà, l'intervention est conservée mais marquée d'une alerte visible.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict

_FR_STOPWORDS = {
    "le", "la", "les", "de", "des", "du", "un", "une", "et", "est", "que", "qui", "dans", "pour", "pas",
    "ne", "en", "au", "aux", "ce", "cette", "ces", "il", "elle", "nous", "vous", "on", "sur", "par",
    "plus", "mais", "ou", "son", "sa", "ses", "leur", "leurs", "avec", "sont", "être", "fait", "comme",
}


@dataclass
class Issue:
    code: str
    label: str
    detail: str = ""
    blocking: bool = True

    def to_flag(self) -> dict:
        d = asdict(self)
        d["level"] = "warn" if self.blocking else "info"
        return d


def words(text: str) -> list[str]:
    return re.findall(r"[\wÀ-ÿ'’-]+", text.lower())


def clean_output(text: str, own_name: str) -> str:
    """Retire les préfixes que les petits modèles ajoutent souvent (« **Nom :** », « [Nom] »…)."""
    text = text.strip().strip('"').strip()
    patterns = [
        rf"^\*{{0,2}}\[?{re.escape(own_name)}\]?\*{{0,2}}\s*(\([^)]*\))?\s*[:：—-]\s*\*{{0,2}}\s*",
        r"^\*{0,2}(Réplique|Réponse|Ouverture|Conclusion|Discours d'ouverture)[^:\n]{0,40}:\*{0,2}\s*",
        r"^#+\s.*\n+",
    ]
    for pat in patterns:
        text = re.sub(pat, "", text, count=1, flags=re.IGNORECASE)
    return text.strip()


def trim_incomplete(text: str) -> str:
    """Si la génération a été coupée par la limite de tokens, termine à la dernière phrase complète."""
    match = list(re.finditer(r"[.!?…»](\s|$)", text))
    if match and match[-1].end() > len(text) * 0.6:
        return text[: match[-1].end()].strip()
    return text.rstrip() + " […]"


def _trigrams(text: str) -> set[tuple[str, ...]]:
    w = [x for x in words(text) if x not in _FR_STOPWORDS]
    return {tuple(w[i:i + 3]) for i in range(len(w) - 2)}


def repetition_score(text: str, previous: list[str]) -> float:
    current = _trigrams(text)
    if not current:
        return 0.0
    best = 0.0
    for prev in previous:
        other = _trigrams(prev)
        if other:
            best = max(best, len(current & other) / min(len(current), len(other)))
    return best


def _opening_signature(text: str, ignore: set[str]) -> set[str]:
    content = [w for w in words(text)[:14] if w not in _FR_STOPWORDS and w not in ignore]
    return set(content[:6])


def repeated_opening(text: str, previous: list[str], names: list[str]) -> str | None:
    """Renvoie le début d'une intervention précédente qui commence de la même façon (formule figée), sinon None."""
    ignore = {w for n in names for w in words(n)}
    current = _opening_signature(text, ignore)
    for prev in previous:
        other = _opening_signature(prev, ignore)
        common = current & other
        if len(common) >= 3 and len(common) / len(current | other) >= 0.5:
            return " ".join(prev.split()[:9]) + "…"
    return None


def heuristic_issues(
    text: str,
    *,
    kind: str,
    own_name: str,
    opp_name: str,
    own_previous: list[str],
    language: str,
    cfg: dict,
    previous_openings: list[str] | None = None,
) -> list[Issue]:
    issues: list[Issue] = []
    wc = len(words(text))
    min_words = int(cfg.get("min_words", 50))
    if kind in ("closing", "answer"):
        min_words = min_words // 2
    if wc < min_words:
        issues.append(Issue("too_short", "Intervention trop courte", f"{wc} mots"))

    # Confusion de rôle : le modèle écrit la réplique de l'adversaire ou de l'arbitre.
    role_pat = rf"(^|\n)\s*\*{{0,2}}\[?({re.escape(opp_name)}|Arbitre|Modérateur)\]?\*{{0,2}}\s*[:：]"
    if re.search(role_pat, text, flags=re.IGNORECASE):
        issues.append(Issue("role_confusion", "Confusion de rôle", "l'agent parle au nom d'un autre intervenant"))

    if language.lower().startswith("fr") and wc >= 20:
        ratio = sum(1 for w in words(text) if w in _FR_STOPWORDS) / wc
        if ratio < 0.08:
            issues.append(Issue("language", "Langue inattendue", f"ratio de mots-outils français {ratio:.2f}"))

    threshold = float(cfg.get("repetition_threshold", 0.35))
    rep = repetition_score(text, own_previous)
    if rep >= threshold:
        issues.append(Issue("repetition", "Répétition d'une intervention précédente", f"recouvrement {rep:.0%}"))

    if cfg.get("opening_check", True) and previous_openings:
        same = repeated_opening(text, previous_openings, [own_name, opp_name])
        if same:
            issues.append(Issue("stock_opening", "Formule d'ouverture répétée",
                                f"commence comme « {same} » — change de construction dès la première phrase"))
    return issues


def annotate_quotes(markdown: str, speeches_by_name: dict[str, list[str]]) -> tuple[str, int]:
    """Dans les tableaux de l'arbitre, marque les citations « … » introuvables dans les interventions du camp cité."""
    unverified = 0
    out = []
    for line in markdown.splitlines():
        if line.lstrip().startswith("|") and "«" in line:
            cells = line.split("|")
            camp_cell = cells[1] if len(cells) > 1 else ""
            texts = next((t for name, t in speeches_by_name.items() if name.lower() in camp_cell.lower()),
                         [x for t in speeches_by_name.values() for x in t])

            def check(match: re.Match) -> str:
                nonlocal unverified
                if len(words(match.group(1))) < 4 or any(verify_quote(match.group(1), t) for t in texts):
                    return match.group(0)
                unverified += 1
                return match.group(0) + " ⚠ *citation non retrouvée mot pour mot*"

            line = re.sub(r"«\s*([^»]{8,})\s*»", check, line)
        out.append(line)
    return "\n".join(out), unverified


def _norm_quote(text: str) -> str:
    text = text.lower().replace("’", "'").replace("«", "").replace("»", "").replace('"', "")
    return re.sub(r"\s+", " ", re.sub(r"[^\w' ]", " ", text)).strip()


def verify_quote(quote: str, text: str) -> bool:
    """Vérifie qu'une citation attribuée par un LLM existe vraiment dans le texte (anti-hallucination)."""
    q, t = _norm_quote(quote), _norm_quote(text)
    if len(q.split()) < 4:
        return False
    if q in t:
        return True
    qw, tw = q.split(), t.split()
    q3 = {tuple(qw[i:i + 3]) for i in range(len(qw) - 2)}
    t3 = {tuple(tw[i:i + 3]) for i in range(len(tw) - 2)}
    return bool(q3) and len(q3 & t3) / len(q3) >= 0.6


def analysis_issues(analysis: dict, *, kind: str, has_opponent_text: bool, cfg: dict) -> list[Issue]:
    issues: list[Issue] = []
    score = int(analysis.get("on_topic", 10))
    if score < int(cfg.get("min_on_topic", 6)):
        issues.append(Issue("off_topic", "Hors sujet", f"pertinence {score}/10 — {analysis.get('issue', '')}".strip(" —")))
    if kind in ("reply", "rebuttal") and has_opponent_text and not analysis.get("responds_to_opponent", True):
        issues.append(Issue("no_rebuttal", "Ne répond pas à l'adversaire", analysis.get("issue", "")))
    if not analysis.get("defends_own_side", True):
        issues.append(Issue("side_switch", "Changement de camp", analysis.get("issue", "")))
    facts = [f for f in analysis.get("dubious_facts") or [] if f.strip()]
    if facts:
        issues.append(Issue("dubious_facts", "Faits précis non sourcés", " · ".join(facts), blocking=False))
    return issues
