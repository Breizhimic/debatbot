"""Orchestrateur : boucle de débat, commandes utilisateur, diffusion d'événements.

Déroulé :
  positions → [validation] → tours 1..N (A puis B, points d'étape de l'arbitre tous les k tours)
            → conclusions → synthèse de l'arbitre → exports

Entre deux interventions, une « porte » (_gate) traite les commandes en attente (questions, remarques,
point d'étape à la demande), la pause, et le mode pas-à-pas.
Les événements sont poussés dans une file par abonné (page web via SSE, ou terminal via la CLI).
"""
from __future__ import annotations

import asyncio
import logging
import traceback
import uuid
from collections import deque
from datetime import datetime

from .agents import AnalystAgent, ArbiterAgent, DebaterAgent, PositionsAgent, SummarizerAgent
from .config import DebateSettings
from .guards import (Issue, analysis_issues, annotate_quotes, clean_output, heuristic_issues, trim_incomplete,
                     verify_quote)
from .llm import LLMError, OllamaClient
from .memory import DebateMemory, Turn, estimate_messages

log = logging.getLogger("debatbot")

PHASE_LABELS = {
    "created": "En attente",
    "positions": "Génération des positions",
    "debate": "Débat",
    "closing": "Conclusions",
    "synthesis": "Synthèse de l'arbitre",
    "done": "Terminé",
    "stopped": "Arrêté",
    "error": "Erreur",
}


class CommandError(ValueError):
    pass


class Debate:
    def __init__(self, cfg: dict, settings: DebateSettings, client: OllamaClient):
        self.id = uuid.uuid4().hex[:10]
        self.cfg = cfg
        self.s = settings
        self.client = client
        self.memory = DebateMemory(cfg.get("context", {}))
        self.positions: dict | None = None
        self.created_at = datetime.now()
        self.finished_at: datetime | None = None

        self.phase = "created"
        self.activity = ""
        self.round = 0
        self.paused = False
        self.finish_requested = False
        self.waiting_for: str | None = None     # None | "positions" | "next" | "paused"
        self.step_budget = 0
        self.error: str | None = None
        self.exports: dict[str, str] = {}

        self.inbox: deque[dict] = deque()
        self._decision: str | None = None
        self._wake = asyncio.Event()
        self._subscribers: set[asyncio.Queue] = set()
        self._seq = 0
        self._task: asyncio.Task | None = None
        self._finished = False

    # ═════════════════════════════════════════════════════════════════════════
    #  Événements
    # ═════════════════════════════════════════════════════════════════════════
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        q.put_nowait({"type": "snapshot", "debate": self.snapshot()})
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def emit(self, type_: str, **data) -> None:
        self._seq += 1
        event = {"type": type_, "seq": self._seq, **data}
        for q in list(self._subscribers):
            q.put_nowait(event)

    def status(self) -> dict:
        return {
            "seq": self._seq,          # permet au client d'ignorer un état plus ancien que le dernier événement reçu
            "phase": self.phase,
            "phase_label": "Positions à valider" if self.waiting_for == "positions"
                           else PHASE_LABELS.get(self.phase, self.phase),
            "activity": self.activity,
            "round": self.round,
            "rounds": self.s.rounds,
            "mode": self.s.mode,
            "paused": self.paused,
            "waiting_for": self.waiting_for,
            "verdict": self.s.verdict,
            "finish_requested": self.finish_requested,
            "queued": [c["action"] for c in self.inbox],
            "num_ctx": self.client.num_ctx,
            "last_prompt_tokens": self.memory.last_prompt_tokens,
            "running": self.running,
            "error": self.error,
            "exports": self.exports,
        }

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "created_at": self.created_at.isoformat(timespec="seconds"),
            "duration_s": round(((self.finished_at or datetime.now()) - self.created_at).total_seconds()),
            "model": self.cfg["llm"]["model"],
            "arbiter_model": self.cfg["llm"].get("arbiter_model") or self.cfg["llm"]["model"],
            "settings": self.s.to_dict(),
            "positions": self.positions,
            "turns": [t.to_dict() for t in self.memory.turns],
            "memory": self.memory.to_dict(),
            "status": self.status(),
        }

    def _set(self, phase: str | None = None, activity: str | None = None) -> None:
        if phase is not None:
            self.phase = phase
        if activity is not None:
            self.activity = activity
        self.emit("status", status=self.status())

    @property
    def running(self) -> bool:
        # `_finished` est posé dans le `finally` de run() : la tâche n'y est pas encore « done »,
        # mais l'événement final doit déjà annoncer que le débat est terminé.
        return self._task is not None and not self._task.done() and not self._finished

    # ═════════════════════════════════════════════════════════════════════════
    #  Commandes utilisateur (appelées depuis la page web ou la CLI)
    # ═════════════════════════════════════════════════════════════════════════
    def command(self, action: str, **kw) -> dict:
        if not self.running and action not in ("export",):
            raise CommandError("Ce débat n'est plus en cours.")
        if action == "stop":
            self._task.cancel()
        elif action == "pause":
            self.paused = True
        elif action == "resume":
            self.paused = False
        elif action == "next":
            self.step_budget = 1
        elif action == "set_mode":
            if kw.get("mode") not in ("auto", "step"):
                raise CommandError("Mode invalide.")
            self.s.mode = kw["mode"]
        elif action in ("start", "regenerate_positions"):
            if self.waiting_for != "positions":
                raise CommandError("Les positions ne sont pas en attente de validation.")
            self._decision = "start" if action == "start" else "regenerate"
        elif action == "finish":
            self.finish_requested = True
        elif action == "add_round":
            if self.phase not in ("positions", "debate", "created"):
                raise CommandError("Trop tard pour ajouter un tour.")
            self.s.rounds += 1
            self.finish_requested = False
        elif action == "verdict":
            if self.phase == "synthesis":
                raise CommandError("La synthèse est déjà en cours.")
            self.s.verdict = bool(kw.get("enabled"))   # objet partagé avec l'arbitre
        elif action in ("ask", "interject", "checkpoint"):
            if self.positions is None or self.waiting_for == "positions":
                raise CommandError("Attends que le débat ait commencé.")
            if self.phase in ("synthesis",):
                raise CommandError("La synthèse finale est en cours.")
            text = (kw.get("text") or "").strip()
            if action != "checkpoint" and not text:
                raise CommandError("Le texte est vide.")
            if len(text) > 1000:
                raise CommandError("Texte trop long (1000 caractères max).")
            target = kw.get("target", "both")
            if action == "ask" and target not in ("A", "B", "both", "arbiter"):
                raise CommandError("Destinataire invalide.")
            self.inbox.append({"action": action, "text": text, "target": target})
        else:
            raise CommandError(f"Commande inconnue : {action}")
        self._wake.set()
        self.emit("status", status=self.status())
        return {"ok": True, "status": self.status()}

    # ═════════════════════════════════════════════════════════════════════════
    #  Boucle principale
    # ═════════════════════════════════════════════════════════════════════════
    def start(self) -> asyncio.Task:
        self._task = asyncio.create_task(self.run(), name=f"debate-{self.id}")
        return self._task

    async def run(self) -> None:
        try:
            await self._phase_positions()
            await self._phase_debate()
            await self._phase_finale()
            self._set("done", "Débat terminé — synthèse disponible.")
        except asyncio.CancelledError:
            for t in self.memory.turns:
                if t.status == "streaming":
                    t.status = "cancelled"
                    self.emit("turn_end", turn=t.to_dict())
            self._set("stopped", "Débat arrêté par l'utilisateur.")
        except LLMError as exc:
            self.error = str(exc)
            self._set("error", f"Erreur LLM : {exc}")
        except Exception as exc:  # noqa: BLE001 — on veut remonter toute erreur à l'UI
            log.error("Erreur inattendue\n%s", traceback.format_exc())
            self.error = f"{exc.__class__.__name__}: {exc}"
            self._set("error", f"Erreur inattendue : {self.error}")
        finally:
            self.paused = False
            self.waiting_for = None
            self.finished_at = datetime.now()
            self._finished = True
            if self.positions:
                from .export import write_exports
                try:
                    self.exports = write_exports(self)
                except Exception as exc:  # noqa: BLE001
                    log.error("Export impossible : %s", exc)
            self.emit("done", status=self.status())

    # ── Positions ────────────────────────────────────────────────────────────
    def _build_agents(self) -> None:
        args = (self.client, self.cfg, self.positions, self.s)
        self.debaters = {"A": DebaterAgent("A", *args), "B": DebaterAgent("B", *args)}
        self.arbiter = ArbiterAgent(*args)
        self.analyst = AnalystAgent(*args)
        self.summarizer = SummarizerAgent(*args)

    async def _phase_positions(self) -> None:
        while True:
            self._set("positions", f"Génération de deux positions argumentées avec {self.cfg['llm']['model']}…")
            self.positions = await PositionsAgent(self.client, self.cfg, None, self.s).generate()
            self._build_agents()
            self.emit("positions", positions=self.positions)
            if not (self.s.review_positions or self.s.mode == "step"):
                return
            self._decision = None
            self._set(activity="Positions prêtes : valide-les ou régénère-les.")
            while self._decision is None:
                await self._wait("positions")
            if self._decision == "start":
                return

    # ── Tours de débat ───────────────────────────────────────────────────────
    @property
    def order(self) -> list[str]:
        return ["A", "B"] if self.s.first_speaker == "A" else ["B", "A"]

    async def _phase_debate(self) -> None:
        self._set("debate", "")
        while self.round < self.s.rounds and not self.finish_requested:
            self.round += 1
            for i, camp in enumerate(self.order):
                await self._gate()
                kind = "opening" if self.round == 1 and i == 0 else ("reply" if self.round == 1 else "rebuttal")
                await self._debater_turn(camp, kind)
            every = self.s.checkpoint_every
            if every and self.round % every == 0 and self.round < self.s.rounds and not self.finish_requested:
                await self._gate()
                await self._arbiter_turn("checkpoint")

    async def _phase_finale(self) -> None:
        if self.s.closing_statements:
            self._set("closing", "")
            for camp in reversed(self.order):          # celui qui a ouvert conclut en dernier
                await self._gate()
                await self._debater_turn(camp, "closing")
        await self._gate()
        self._set("synthesis", "")
        await self._arbiter_turn("synthesis")

    # ── Porte entre deux interventions ───────────────────────────────────────
    async def _gate(self) -> None:
        while True:
            if self.inbox:
                await self._process(self.inbox.popleft())
                continue
            if self.paused:
                await self._wait("paused")
                continue
            if self.s.mode == "step" and self.step_budget <= 0:
                await self._wait("next")
                continue
            break
        self.step_budget = 0

    async def _wait(self, reason: str) -> None:
        self.waiting_for = reason
        self._wake.clear()
        self._set(activity=self.activity if reason == "positions" else "")
        await self._wake.wait()
        self.waiting_for = None
        self._set()

    async def _process(self, cmd: dict) -> None:
        action, text, target = cmd["action"], cmd.get("text", ""), cmd.get("target", "both")
        if action == "checkpoint":
            if self.memory.speeches("A") or self.memory.speeches("B"):
                await self._arbiter_turn("checkpoint")
            return
        kind = "question" if action == "ask" else "interjection"
        turn = self.memory.new_turn("moderator", kind, self.round, target=target, text=text)
        turn.status = "done"
        self.emit("turn_end", turn=turn.to_dict())
        if action == "interject":
            self.memory.add_note("both", f"Le modérateur a fait cette remarque, tiens-en compte : « {text} »")
            return
        for tgt in (["A", "B"] if target == "both" else [target]):
            if tgt == "arbiter":
                await self._arbiter_turn("arbiter_answer", question=text)
            else:
                await self._debater_turn(tgt, "answer", question=text)

    # ═════════════════════════════════════════════════════════════════════════
    #  Interventions
    # ═════════════════════════════════════════════════════════════════════════
    async def _debater_turn(self, camp: str, kind: str, question: str | None = None) -> Turn:
        agent = self.debaters[camp]
        name = agent.me["name"]
        guards_cfg = self.cfg.get("guards", {})
        retries_left = int(guards_cfg.get("max_retries", 1)) if guards_cfg.get("enabled", True) else 0
        opp_last = self.memory.last_speech(agent.opp)
        all_own = [t.text for t in self.memory.speeches(camp)]
        own_previous = all_own if kind != "closing" else []

        turn = self.memory.new_turn(camp, kind, self.round)
        reasons: list[str] | None = None
        while True:
            messages = await self._fit_context(agent, kind, question, reasons)
            turn.text, turn.status = "", "streaming"
            self.memory.last_prompt_tokens = estimate_messages(messages, self.memory.cpt)
            self.emit("turn_start", turn=turn.to_dict())
            self._set(activity=f"{name} prend la parole…")

            async def on_token(piece: str) -> None:
                turn.text += piece
                self.emit("token", id=turn.id, text=piece)

            result = await agent.speak(messages, on_token)
            self.memory.last_prompt_tokens = result.prompt_tokens or self.memory.last_prompt_tokens
            text = clean_output(result.text, name)
            if result.truncated:
                text = trim_incomplete(text)

            issues, analysis = await self._check(turn, agent, text, kind, opp_last, own_previous, all_own)
            blocking = [i for i in issues if i.blocking]
            if blocking and retries_left > 0:
                retries_left -= 1
                turn.retries += 1
                reasons = [f"{i.label} ({i.detail})" if i.detail else i.label for i in blocking]
                self.emit("turn_reset", id=turn.id, reasons=reasons)
                continue
            break

        turn.text = text
        turn.flags = [i.to_flag() for i in issues]
        if turn.retries:
            turn.flags.append({"code": "retried", "label": f"Régénérée ×{turn.retries}", "level": "info",
                               "detail": "; ".join(reasons or []), "blocking": False})
        turn.stats = result.stats
        turn.status = "done"
        if analysis:
            if kind != "answer":
                self.memory.add_claims(camp, analysis.get("new_claims") or [])
            self._record_fallacies(turn, name, analysis.get("fallacies") or [])
            for fact in analysis.get("dubious_facts") or []:
                if fact.strip():
                    self.memory.dubious_facts.append({"camp": camp, "name": name, "round": turn.round, "fact": fact.strip()})
        self.memory.pending_notes[camp].clear()
        self.emit("turn_end", turn=turn.to_dict())
        self.emit("memory", memory=self.memory.to_dict())
        self._set(activity="")
        return turn

    def _record_fallacies(self, turn: Turn, name: str, candidates: list[dict]) -> None:
        """Garde les sophismes jugés flagrants dont la citation existe réellement dans l'intervention."""
        accepted = {"flagrant"} if self.cfg.get("guards", {}).get("fallacy_flagrant_only", True) else {"flagrant", "discutable"}
        for f in candidates[:1]:
            quote = (f.get("quote") or "").strip().strip("«»\" ")
            if f.get("certainty") not in accepted:
                continue
            if not verify_quote(quote, turn.text):
                log.info("Sophisme ignoré (citation introuvable) : %s", quote[:80])
                continue
            self.memory.fallacies.append({"camp": turn.speaker, "name": name, "round": turn.round,
                                          "turn_id": turn.id, "type": f.get("type", "").strip(),
                                          "quote": quote, "why": f.get("why", "").strip()})
            turn.flags.append({"code": "fallacy", "label": f"Sophisme possible : {f.get('type', '').strip()}",
                               "detail": f"« {quote} » — {f.get('why', '').strip()}", "level": "fallacy",
                               "blocking": False})

    async def _check(self, turn: Turn, agent: DebaterAgent, text: str, kind: str, opp_last: Turn | None,
                     own_previous: list[str], all_own: list[str]) -> tuple[list[Issue], dict | None]:
        g = self.cfg.get("guards", {})
        if not g.get("enabled", True):
            return [], None
        issues = heuristic_issues(text, kind=kind, own_name=agent.me["name"], opp_name=agent.other["name"],
                                  own_previous=own_previous, language=self.s.language, cfg=g,
                                  previous_openings=all_own)
        analysis = None
        if g.get("llm_check", True):
            self.emit("activity", id=turn.id, text="Contrôle anti-dérive…")
            self._set(activity=f"Contrôle anti-dérive de l'intervention de {agent.me['name']}…")
            try:
                analysis = await self.analyst.analyze(turn, text, opp_last.text if opp_last else None)
                issues += analysis_issues(analysis, kind=kind, has_opponent_text=opp_last is not None, cfg=g)
            except LLMError as exc:
                issues.append(Issue("check_failed", "Contrôle LLM indisponible", str(exc)[:120], blocking=False))
        return issues, analysis

    async def _arbiter_turn(self, kind: str, question: str | None = None) -> Turn:
        turn = self.memory.new_turn("arbiter", kind, self.round)
        self.emit("turn_start", turn=turn.to_dict())
        label = {"checkpoint": "Point d'étape de l'arbitre…", "arbiter_answer": "L'arbitre répond…",
                 "synthesis": "L'arbitre rédige la synthèse finale…"}[kind]
        self._set(activity=label)

        async def on_token(piece: str) -> None:
            turn.text += piece
            self.emit("token", id=turn.id, text=piece)

        result, messages = await self.arbiter.run(self.memory, kind, on_token, round_=self.round, question=question)
        turn.text = trim_incomplete(result.text) if result.truncated else result.text
        if kind == "synthesis":
            speeches = {self.positions[c]["name"]: [t.text for t in self.memory.speeches(c)] for c in ("A", "B")}
            turn.text, unverified = annotate_quotes(turn.text, speeches)
            if unverified:
                turn.flags.append({"code": "unverified_quotes", "label": f"{unverified} citation(s) non retrouvée(s)",
                                   "detail": "L'arbitre a cité des passages absents du débat (paraphrase ou invention).",
                                   "level": "warn", "blocking": False})
        turn.stats = result.stats
        turn.status = "done"
        self.memory.last_prompt_tokens = result.prompt_tokens or estimate_messages(messages, self.memory.cpt)
        if kind == "checkpoint":
            q = ArbiterAgent.extract_question(turn.text)
            if q:
                self.memory.add_note("both", f"L'arbitre demande de traiter cette question : {q}")
        self.emit("turn_end", turn=turn.to_dict())
        self.emit("memory", memory=self.memory.to_dict())
        self._set(activity="")
        return turn

    # ── Gestion du contexte ──────────────────────────────────────────────────
    async def _fit_context(self, agent: DebaterAgent, kind: str, question: str | None,
                           reasons: list[str] | None) -> list[dict]:
        await self._compress(self.memory.turns_to_compress())
        keep = self.memory.keep_last_turns
        while True:
            messages = agent.build_messages(self.memory, kind, self.round, question, reasons)
            raw = len(self.memory.raw_window())
            if estimate_messages(messages, self.memory.cpt) <= agent.prompt_budget() or raw <= 1:
                return messages
            keep = max(1, min(keep, raw) - 1)
            log.info("Budget de contexte dépassé : fenêtre brute réduite à %d interventions", keep)
            await self._compress(self.memory.turns_to_compress(keep))

    async def _compress(self, turns: list[Turn]) -> None:
        if not turns:
            return
        self._set(activity=f"Compression de la mémoire : {len(turns)} intervention(s) → résumé progressif…")
        result = await self.summarizer.summarize(self.memory, turns)
        summary = trim_incomplete(result.text) if result.truncated else result.text
        self.memory.apply_summary(summary, len(turns))
        self.emit("memory", memory=self.memory.to_dict())


class DebateManager:
    """Registre des débats du serveur ; un seul débat actif à la fois (un seul GPU)."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.client = OllamaClient(cfg["llm"])
        self.debates: dict[str, Debate] = {}

    def create(self, settings: DebateSettings) -> Debate:
        for d in self.debates.values():
            if d.running:
                d.command("stop")
        debate = Debate(self.cfg, settings, self.client)
        self.debates[debate.id] = debate
        debate.start()
        return debate

    def get(self, debate_id: str) -> Debate | None:
        return self.debates.get(debate_id)

    async def close(self) -> None:
        for d in self.debates.values():
            if d.running:
                d._task.cancel()
        await self.client.close()
