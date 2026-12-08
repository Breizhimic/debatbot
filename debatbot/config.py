"""Chargement de config.yaml et paramètres propres à chaque débat."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "config.yaml"


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


@dataclass
class DebateSettings:
    """Réglages d'un débat : valeurs de config.yaml, surchargées par l'UI ou la CLI."""

    topic: str
    rounds: int = 4
    tone: str = "academique"
    tone_a: str | None = None
    tone_b: str | None = None
    mode: str = "auto"              # auto | step
    checkpoint_every: int = 2
    closing_statements: bool = True
    verdict: bool = False
    review_positions: bool = False
    language: str = "français"
    turn_words: int = 220
    first_speaker: str = "A"

    @classmethod
    def from_config(cls, cfg: dict, topic: str, **overrides: Any) -> "DebateSettings":
        d, p, a = cfg.get("debate", {}), cfg.get("personas", {}), cfg.get("arbiter", {})
        base = dict(
            topic=topic,
            rounds=d.get("rounds", 4),
            tone=p.get("tone", "academique"),
            tone_a=p.get("tone_a"),
            tone_b=p.get("tone_b"),
            mode=d.get("mode", "auto"),
            checkpoint_every=a.get("checkpoint_every", 2),
            closing_statements=d.get("closing_statements", True),
            verdict=d.get("verdict", False),
            review_positions=d.get("review_positions", False),
            language=d.get("language", "français"),
            turn_words=d.get("turn_words", 220),
            first_speaker=d.get("first_speaker", "A"),
        )
        base.update({k: v for k, v in overrides.items() if v is not None})
        s = cls(**base)
        s.rounds = max(1, min(int(s.rounds), 12))
        s.checkpoint_every = max(0, int(s.checkpoint_every))
        s.mode = s.mode if s.mode in ("auto", "step") else "auto"
        s.first_speaker = "B" if s.first_speaker == "B" else "A"
        tones = cfg.get("tones", {})
        for attr in ("tone", "tone_a", "tone_b"):
            val = getattr(s, attr)
            if val and val not in tones:
                raise ValueError(f"Ton inconnu : {val!r} (disponibles : {', '.join(tones)})")
        return s

    def tone_for(self, camp: str) -> str:
        return (self.tone_a if camp == "A" else self.tone_b) or self.tone

    def to_dict(self) -> dict:
        return asdict(self)
