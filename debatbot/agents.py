"""Les agents. Chacun possède son prompt système et construit SA vue de la mémoire partagée.

  PositionsAgent  — transforme un sujet libre en deux camps argumentés (JSON structuré).
  DebaterAgent    — persona A ou B : ses propres interventions sont vues comme `assistant`, tout le reste
                    (adversaire, modérateur, arbitre) comme `user` → vraie conversation contradictoire.
  ArbiterAgent    — lit le débat comme un transcript neutre ; points d'étape, réponses, synthèse.
  AnalystAgent    — garde-fou : évalue chaque intervention (JSON) et alimente le registre d'arguments.
  SummarizerAgent — replie les anciennes interventions dans le résumé progressif.
"""
from __future__ import annotations

import re

from . import prompts as P
from .llm import ChatResult, OllamaClient, TokenCallback
from .memory import SPEECH_KINDS, DebateMemory, Turn, estimate_messages, merge_same_role


class BaseAgent:
    def __init__(self, client: OllamaClient, cfg: dict, positions: dict | None, settings):
        self.client = client
        self.cfg = cfg
        self.llm = cfg["llm"]
        self.positions = positions
        self.s = settings

    @property
    def topic(self) -> str:
        # Toujours la formulation de l'utilisateur : une reformulation par le modèle peut glisser vers un
        # autre type de question (« quelles limites… ? ») et avantager un camp.
        return self.s.topic

    def temp(self, key: str) -> float:
        return float(self.llm.get("temperature", {}).get(key, 0.7))

    def max_tokens(self, key: str) -> int:
        return int(self.llm.get("max_tokens", {}).get(key, 700))


# ═════════════════════════════════════════════════════════════════════════════
class PositionsAgent(BaseAgent):
    STRAWMAN_RE = re.compile(
        r"\b(excessi\w*|aveugle\w*|totale?s?|sans (aucune )?limite\w*|à outrance|"
        r"trop (contraignant|restricti|lourd|strict|rigide|sévère|laxiste|permissi)\w*)\b",
        re.IGNORECASE)
    SIDE_RE = re.compile(r"\b(pour|contre|oui|non)\b", re.IGNORECASE)

    def problems(self, data: dict) -> list[str]:
        """Contrôle par code des consignes que les modèles locaux ignorent souvent."""
        found = []
        for camp in ("A", "B"):
            c = data[camp]
            m = self.STRAWMAN_RE.search(c["thesis"] + " " + c["label"])
            if m:
                found.append(f"la thèse du camp {camp} se définit contre une caricature (« {m.group(0)} ») : "
                             "reformule-la comme une proposition positive")
            if self.SIDE_RE.search(c["label"]):
                found.append(f"le label du camp {camp} contient « pour/contre/oui/non »")
        if data["A"]["name"].strip().lower() == data["B"]["name"].strip().lower():
            found.append("les deux personas ont le même nom")
        return found

    async def generate(self) -> dict:
        messages = [
            {"role": "system", "content": P.POSITIONS_SYSTEM.format(language=self.s.language)},
            {"role": "user", "content": P.POSITIONS_USER.format(topic=self.s.topic)},
        ]
        for attempt in range(2):
            data, result = await self.client.chat_json(
                messages, P.POSITIONS_SCHEMA, model=self.llm["model"],
                temperature=self.temp("positions"), max_tokens=self.max_tokens("positions"),
            )
            issues = self.problems(data)
            if not issues or attempt == 1:
                break
            messages = messages[:2] + [
                {"role": "assistant", "content": result.text},
                {"role": "user", "content": "Corrige ta proposition, en gardant tout le reste de qualité : "
                                            + " ; ".join(issues) + ". Renvoie l'objet JSON complet corrigé."},
            ]
        for camp in ("A", "B"):
            c = data[camp]
            c["key_points"] = [k for k in c.get("key_points", []) if k.strip()][:4]
            c["tone"] = self.s.tone_for(camp)
        if data["A"]["name"].strip().lower() == data["B"]["name"].strip().lower():
            data["B"]["name"] += " (B)"
        data["original_topic"] = self.s.topic
        return data


# ═════════════════════════════════════════════════════════════════════════════
class DebaterAgent(BaseAgent):
    def __init__(self, camp: str, *args):
        super().__init__(*args)
        self.camp = camp
        self.opp = "B" if camp == "A" else "A"

    @property
    def me(self) -> dict:
        return self.positions[self.camp]

    @property
    def other(self) -> dict:
        return self.positions[self.opp]

    def system_prompt(self) -> str:
        me, other = self.me, self.other
        return P.DEBATER_SYSTEM.format(
            name=me["name"], role=me["role"], topic=self.topic, label=me["label"], thesis=me["thesis"],
            angle=me["angle"], key_points="\n".join(f"- {k}" for k in me["key_points"]),
            concession=me["concession"], opp_name=other["name"], opp_role=other["role"],
            opp_label=other["label"], opp_thesis=other["thesis"],
            tone=self.cfg["tones"][self.s.tone_for(self.camp)], language=self.s.language, words=self.s.turn_words,
        )

    def instruction(self, kind: str, question: str | None) -> str:
        opp_name = self.other["name"]
        return {
            "opening": P.TURN_OPENING,
            "reply": P.TURN_FIRST_REPLY,
            "rebuttal": P.TURN_REBUTTAL,
            "closing": P.TURN_CLOSING,
            "answer": P.TURN_ANSWER,
        }[kind].format(opp_name=opp_name, question=question or "")

    def _history(self, memory: DebateMemory) -> list[dict]:
        """Vue du débat propre à cet agent (rôles assistant/user)."""
        msgs = []
        for t in memory.raw_window():
            if t.speaker == self.camp and t.kind in SPEECH_KINDS:
                msgs.append({"role": "assistant", "content": t.text})
            else:
                msgs.append({"role": "user", "content": f"[{memory.label(t, self.positions)}]\n{t.text}"})
        return msgs

    def build_messages(self, memory: DebateMemory, kind: str, round_: int, question: str | None,
                       retry_reasons: list[str] | None) -> list[dict]:
        me, other = self.me, self.other
        intro = f"Le débat « {self.topic} » commence. Modérateur : bienvenue à {me['name']} et {other['name']}."
        if memory.summary:
            intro += f"\n\n[RÉSUMÉ DES ÉCHANGES PLUS ANCIENS]\n{memory.summary}"

        notes = "".join(f"[À PRENDRE EN COMPTE] {n}\n" for n in memory.pending_notes[self.camp])
        own = memory.ledger[self.camp]
        opp = memory.ledger[self.opp]
        own_claims = ("[TES ARGUMENTS DÉJÀ AVANCÉS — ne les répète pas tels quels]\n"
                      + "\n".join(f"- {c}" for c in own) + "\n") if own and kind != "closing" else ""
        opp_claims = (f"[ARGUMENTS DE {other['name'].upper()} À TRAITER]\n"
                      + "\n".join(f"- {c}" for c in opp[-5:]) + "\n") if opp and kind in ("rebuttal", "reply") else ""
        # Anti-formules : on montre à l'agent comment il a déjà commencé ses interventions.
        openings = [" ".join(t.text.split()[:10]) + "…" for t in memory.speeches(self.camp)[-3:]]
        own_openings = ("[TES DÉBUTS D'INTERVENTION PRÉCÉDENTS — commence autrement, sans reprendre ces tournures]\n"
                        + "\n".join(f"- {o}" for o in openings) + "\n") if openings else ""
        phase = {"closing": "conclusion", "answer": "question du modérateur"}.get(kind, f"tour {round_}/{self.s.rounds}")
        retry_note = P.RETRY_NOTE.format(reasons="; ".join(retry_reasons), opp_name=other["name"]) if retry_reasons else ""
        wrapper = P.TURN_WRAPPER.format(
            topic=self.topic, name=me["name"], thesis=me["thesis"], notes=notes, own_claims=own_claims,
            opp_claims=opp_claims, own_openings=own_openings, phase=phase, instruction=self.instruction(kind, question),
            retry_note=retry_note, language=self.s.language,
        )
        messages = [{"role": "system", "content": self.system_prompt()},
                    {"role": "user", "content": intro}]
        messages += self._history(memory)
        messages.append({"role": "user", "content": wrapper})
        return merge_same_role(messages)

    def prompt_budget(self) -> int:
        return int(self.llm.get("num_ctx", 8192)) - self.max_tokens("turn") - 256

    async def speak(self, messages: list[dict], on_token: TokenCallback) -> ChatResult:
        return await self.client.chat(
            messages, model=self.llm["model"], temperature=self.temp("debater"),
            max_tokens=self.max_tokens("turn"), think=self.llm.get("think", False), on_token=on_token,
        )


# ═════════════════════════════════════════════════════════════════════════════
class ArbiterAgent(BaseAgent):
    @property
    def model(self) -> str:
        return self.llm.get("arbiter_model") or self.llm["model"]

    def system_prompt(self) -> str:
        a, b = self.positions["A"], self.positions["B"]
        return P.ARBITER_SYSTEM.format(
            topic=self.topic, crux=self.positions.get("crux", ""),
            a_name=a["name"], a_role=a["role"], a_label=a["label"], a_thesis=a["thesis"],
            b_name=b["name"], b_role=b["role"], b_label=b["label"], b_thesis=b["thesis"],
            verdict_rule=P.VERDICT_ALLOWED if self.s.verdict else P.VERDICT_FORBIDDEN,
            language=self.s.language,
        )

    def _context_block(self, memory: DebateMemory, full: bool) -> str:
        parts = []
        if full:
            turns = memory.windowable()
            parts.append("[TRANSCRIPT INTÉGRAL DU DÉBAT]\n" + memory.transcript_text(turns, self.positions))
        else:
            if memory.summary:
                parts.append("[RÉSUMÉ DES ÉCHANGES PLUS ANCIENS]\n" + memory.summary)
            parts.append("[DERNIERS ÉCHANGES, MOT POUR MOT]\n"
                         + memory.transcript_text(memory.raw_window(), self.positions))
        # Le registre (reformulations) n'est utile que si le transcript est résumé ; avec le transcript intégral,
        # il pousse l'arbitre à citer des reformulations comme des citations.
        for camp in ("A", "B") if not full else ():
            if memory.ledger[camp]:
                parts.append(f"[REGISTRE DES ARGUMENTS — {self.positions[camp]['name']}]\n"
                             + "\n".join(f"- {c}" for c in memory.ledger[camp]))
        if memory.fallacies:
            parts.append("[SOPHISMES POSSIBLES RELEVÉS PAR L'ANALYSTE — citations vérifiées, à confirmer ou écarter]\n"
                         + "\n".join(f"- {f['name']} (tour {f['round']}) — {f['type']} : « {f['quote']} » — {f['why']}"
                                     for f in memory.fallacies[-10:]))
        if memory.dubious_facts:
            parts.append("[AFFIRMATIONS PRÉCISES NON SOURCÉES RELEVÉES PAR L'ANALYSTE — possibles inventions]\n"
                         + "\n".join(f"- {d['name']} (tour {d['round']}) : {d['fact']}" for d in memory.dubious_facts[-10:]))
        return "\n\n".join(parts)

    def build_messages(self, memory: DebateMemory, instruction: str, max_tokens: int) -> list[dict]:
        budget = int(self.llm.get("num_ctx", 8192)) - max_tokens - 256
        for full in (True, False):
            messages = [
                {"role": "system", "content": self.system_prompt()},
                {"role": "user", "content": self._context_block(memory, full) + "\n\n" + instruction},
            ]
            if estimate_messages(messages, memory.cpt) <= budget:
                return messages
        return messages

    async def run(self, memory: DebateMemory, kind: str, on_token: TokenCallback, *, round_: int = 0,
                  question: str | None = None) -> tuple[ChatResult, list[dict]]:
        a, b = self.positions["A"], self.positions["B"]
        if kind == "checkpoint":
            instruction, mt = P.ARBITER_CHECKPOINT.format(round=round_, rounds=self.s.rounds), self.max_tokens("checkpoint")
        elif kind == "arbiter_answer":
            instruction, mt = P.ARBITER_ANSWER.format(question=question), self.max_tokens("checkpoint")
        else:
            instruction = P.ARBITER_SYNTHESIS.format(
                a_name=a["name"], b_name=b["name"],
                verdict_section=P.VERDICT_SECTION_ON if self.s.verdict else P.VERDICT_SECTION_OFF)
            mt = self.max_tokens("synthesis")
        messages = self.build_messages(memory, instruction, mt)
        think = bool(self.llm.get("arbiter_think", False)) and kind == "synthesis"
        result = await self.client.chat(messages, model=self.model, temperature=self.temp("arbiter"),
                                        max_tokens=mt, think=think, on_token=on_token)
        return result, messages

    @staticmethod
    def extract_question(checkpoint_text: str) -> str | None:
        m = re.search(r"Question à creuser\**\s*[—:–-]*\s*(.+)", checkpoint_text, flags=re.IGNORECASE | re.DOTALL)
        if not m:
            return None
        return m.group(1).strip().split("\n\n")[0].strip(" *") or None


# ═════════════════════════════════════════════════════════════════════════════
class AnalystAgent(BaseAgent):
    async def analyze(self, turn: Turn, text: str, opp_text: str | None) -> dict:
        me = self.positions[turn.speaker]
        other = self.positions["B" if turn.speaker == "A" else "A"]
        messages = [
            {"role": "system", "content": P.ANALYST_SYSTEM.format(language=self.s.language)},
            {"role": "user", "content": P.ANALYST_USER.format(
                topic=self.topic, name=me["name"], thesis=me["thesis"], opp_name=other["name"],
                opp_text=(opp_text or "(aucun — c'est la première intervention)")[:2500], text=text[:3500])},
        ]
        data, _ = await self.client.chat_json(
            messages, P.ANALYST_SCHEMA, model=self.llm["model"],
            temperature=self.temp("analyst"), max_tokens=self.max_tokens("analysis"),
        )
        return data


# ═════════════════════════════════════════════════════════════════════════════
class SummarizerAgent(BaseAgent):
    async def summarize(self, memory: DebateMemory, turns: list[Turn]) -> ChatResult:
        messages = [
            {"role": "system", "content": P.SUMMARIZER_SYSTEM.format(language=self.s.language)},
            {"role": "user", "content": P.SUMMARIZER_USER.format(
                topic=self.topic, previous=memory.summary or "(aucun)",
                new_turns=memory.transcript_text(turns, self.positions), words=memory.summary_words,
                name_a=self.positions["A"]["name"], name_b=self.positions["B"]["name"])},
        ]
        return await self.client.chat(
            messages, model=self.llm["model"], temperature=self.temp("analyst"),
            max_tokens=self.max_tokens("summary"), think=False,
        )
