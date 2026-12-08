"""Mémoire du débat : transcript complet, fenêtre brute, résumé progressif, registre des arguments.

Stratégie de contexte (fenêtre limitée du modèle local) :
  1. Le transcript complet est toujours conservé (export, affichage) mais n'est jamais envoyé en entier
     aux débatteurs.
  2. Seules les `keep_last_turns` dernières interventions sont envoyées mot pour mot.
  3. Les interventions plus anciennes sont repliées dans un RÉSUMÉ PROGRESSIF (résumé précédent +
     nouvelles interventions → nouveau résumé), mis à jour par le résumeur.
  4. Un REGISTRE compact des arguments de chaque camp (extrait par l'analyste) évite les répétitions
     et rappelle les arguments adverses restés sans réponse, pour un coût de quelques dizaines de tokens.
  5. Avant chaque appel, le prompt est estimé ; s'il dépasse le budget, la fenêtre brute est réduite
     et davantage d'historique est résumé.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict

SPEECH_KINDS = {"opening", "reply", "rebuttal", "closing", "answer"}
KIND_LABELS = {
    "opening": "ouverture",
    "reply": "première réponse",
    "rebuttal": "réplique",
    "closing": "conclusion",
    "answer": "réponse au modérateur",
    "question": "question du modérateur",
    "interjection": "remarque du modérateur",
    "checkpoint": "point d'étape",
    "arbiter_answer": "réponse de l'arbitre",
    "synthesis": "synthèse finale",
}


@dataclass
class Turn:
    id: int
    speaker: str                 # "A" | "B" | "arbiter" | "moderator"
    kind: str                    # voir KIND_LABELS
    round: int
    text: str = ""
    target: str | None = None    # pour une question : "A" | "B" | "both" | "arbiter"
    flags: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    retries: int = 0
    status: str = "streaming"    # streaming | done | cancelled

    def to_dict(self) -> dict:
        return asdict(self)


def estimate_tokens(text: str, chars_per_token: float) -> int:
    return int(len(text) / chars_per_token) + 1


def estimate_messages(messages: list[dict], chars_per_token: float) -> int:
    return sum(estimate_tokens(m["content"], chars_per_token) + 4 for m in messages)


def merge_same_role(messages: list[dict]) -> list[dict]:
    merged: list[dict] = []
    for msg in messages:
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1] = {"role": msg["role"], "content": merged[-1]["content"] + "\n\n" + msg["content"]}
        else:
            merged.append(dict(msg))
    return merged


class DebateMemory:
    def __init__(self, ctx_cfg: dict):
        self.keep_last_turns = int(ctx_cfg.get("keep_last_turns", 4))
        self.summary_words = int(ctx_cfg.get("summary_words", 250))
        self.ledger_max = int(ctx_cfg.get("ledger_max_claims", 8))
        self.cpt = float(ctx_cfg.get("chars_per_token", 3.2))

        self.turns: list[Turn] = []
        self.summary: str = ""
        self.summarized_count = 0            # nb d'interventions (fenêtrables) repliées dans le résumé
        self.ledger: dict[str, list[str]] = {"A": [], "B": []}
        self.fallacies: list[dict] = []      # candidats relevés par l'analyste, citation vérifiée
        self.dubious_facts: list[dict] = []  # affirmations précises non sourcées (hallucinations probables)
        self.pending_notes: dict[str, list[str]] = {"A": [], "B": []}
        self.last_prompt_tokens = 0
        self.compressions = 0
        self._next_id = 1

    # ── Transcript ───────────────────────────────────────────────────────────
    def new_turn(self, speaker: str, kind: str, round_: int, target: str | None = None, text: str = "") -> Turn:
        turn = Turn(id=self._next_id, speaker=speaker, kind=kind, round=round_, target=target, text=text)
        self._next_id += 1
        self.turns.append(turn)
        return turn

    def windowable(self) -> list[Turn]:
        """Interventions qui peuvent entrer dans le contexte des agents (tout sauf la synthèse)."""
        return [t for t in self.turns if t.status == "done" and t.kind != "synthesis" and t.text]

    def raw_window(self) -> list[Turn]:
        return self.windowable()[self.summarized_count:]

    def last_speech(self, camp: str) -> Turn | None:
        for t in reversed(self.turns):
            if t.speaker == camp and t.kind in SPEECH_KINDS and t.status == "done":
                return t
        return None

    def speeches(self, camp: str) -> list[Turn]:
        return [t for t in self.turns if t.speaker == camp and t.kind in SPEECH_KINDS and t.status == "done"]

    # ── Résumé progressif ────────────────────────────────────────────────────
    def turns_to_compress(self, keep: int | None = None) -> list[Turn]:
        keep = self.keep_last_turns if keep is None else keep
        raw = self.raw_window()
        overflow = len(raw) - max(1, keep)
        return raw[:overflow] if overflow > 0 else []

    def apply_summary(self, summary: str, folded: int) -> None:
        self.summary = summary.strip()
        self.summarized_count += folded
        self.compressions += 1

    # ── Registre des arguments ───────────────────────────────────────────────
    def add_claims(self, camp: str, claims: list[str]) -> None:
        existing = self.ledger[camp]
        for claim in claims:
            claim = claim.strip().rstrip(".")
            if not claim:
                continue
            key = _norm(claim)
            if any(_similar(key, _norm(c)) for c in existing):
                continue
            existing.append(claim)
        del existing[:-self.ledger_max]

    def add_note(self, camp: str, note: str) -> None:
        if camp in ("both", "A"):
            self.pending_notes["A"].append(note)
        if camp in ("both", "B"):
            self.pending_notes["B"].append(note)

    # ── Rendu textuel ────────────────────────────────────────────────────────
    def label(self, turn: Turn, positions: dict) -> str:
        if turn.speaker in ("A", "B"):
            return positions[turn.speaker]["name"]
        if turn.speaker == "arbiter":
            return "Arbitre"
        target = {"A": positions["A"]["name"], "B": positions["B"]["name"], "both": "aux deux camps",
                  "arbiter": "à l'arbitre"}.get(turn.target or "", "")
        return f"Modérateur ({target})" if target else "Modérateur"

    def transcript_text(self, turns: list[Turn], positions: dict) -> str:
        lines = []
        for t in turns:
            lines.append(f"[{self.label(t, positions)} — {KIND_LABELS.get(t.kind, t.kind)}, tour {t.round}]\n{t.text}")
        return "\n\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "summary": self.summary,
            "summarized_count": self.summarized_count,
            "raw_window": len(self.raw_window()),
            "keep_last_turns": self.keep_last_turns,
            "ledger": self.ledger,
            "fallacies": self.fallacies,
            "dubious_facts": self.dubious_facts,
            "compressions": self.compressions,
            "last_prompt_tokens": self.last_prompt_tokens,
        }


def _norm(text: str) -> set[str]:
    return {w for w in re.findall(r"\w{4,}", text.lower())}


def _similar(a: set[str], b: set[str]) -> bool:
    if not a or not b:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.7
