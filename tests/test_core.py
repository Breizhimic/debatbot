"""Tests hors ligne (aucun appel à Ollama) : faux client LLM déterministe.

    .venv\\Scripts\\python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from debatbot import prompts as P  # noqa: E402
from debatbot.config import DebateSettings, load_config  # noqa: E402
from debatbot.export import render_html, render_markdown, write_exports  # noqa: E402
from debatbot.guards import clean_output, heuristic_issues, trim_incomplete, verify_quote  # noqa: E402
from debatbot.llm import ChatResult, _parse_json_object  # noqa: E402
from debatbot.orchestrator import CommandError, Debate  # noqa: E402

POSITIONS = {
    "reformulated_topic": "Faut-il réguler l'IA générative ?",
    "crux": "Précaution contre expérimentation.",
    "A": {"name": "Alice Martin", "role": "juriste", "label": "Encadrer avant de diffuser", "thesis": "Il faut une loi.",
          "angle": "Précaution", "key_points": ["p1", "p2", "p3"], "concession": "c"},
    "B": {"name": "Bruno Petit", "role": "ingénieur", "label": "Apprendre par l'usage", "thesis": "Il faut expérimenter.",
          "angle": "Expérimentation", "key_points": ["p1", "p2", "p3"], "concession": "c"},
}

SPEECH = ("Mon adversaire soutient que la régulation freinerait l'innovation, mais cette crainte repose sur une "
          "confusion entre règles et interdictions. Une règle claire donne au contraire de la visibilité aux "
          "entreprises et protège les citoyens contre les usages les plus dangereux de ces outils. {n}\n\n"
          "Il faut aussi rappeler que la confiance du public est une condition de la diffusion des technologies : "
          "sans garanties sur les données et la transparence, les usages resteront marginaux et contestés. "
          "C'est pourquoi un cadre proportionné aux risques est la voie la plus raisonnable pour tous. {n}")


class FakeClient:
    """Imite OllamaClient : texte en streaming, JSON selon le schéma demandé."""

    def __init__(self, num_ctx: int = 8192, off_topic_first: bool = False):
        self.num_ctx = num_ctx
        self.calls: list[str] = []
        self.off_topic_first = off_topic_first
        self._n = 0

    async def health(self, models):
        return {"ok": True, "models": models, "warning": None}

    async def close(self):
        pass

    async def chat(self, messages, *, model, temperature=0.7, max_tokens=700, think=False, on_token=None):
        self._n += 1
        system = messages[0]["content"]
        if system.startswith("Tu tiens le compte rendu"):
            self.calls.append("summary")
            text = f"Résumé n°{self._n} des échanges."
        elif "ARBITRE" in system:
            self.calls.append("arbiter")
            text = "**Points forts** — A et B.\n**Vigilance** — Rien à signaler.\n**Question à creuser** — Qui contrôle ?"
        else:
            self.calls.append("debater")
            text = SPEECH.format(n=f"Variante {self._n} : " + " ".join(f"mot{self._n}x{i}" for i in range(12)))
        for piece in text.split(" "):
            if on_token:
                await on_token(piece + " ")
        return ChatResult(text=text, prompt_tokens=sum(len(m["content"]) for m in messages) // 4,
                          completion_tokens=len(text) // 4, seconds=0.01)

    async def chat_json(self, messages, schema, *, model, temperature=0.1, max_tokens=400):
        if schema is P.POSITIONS_SCHEMA:
            self.calls.append("positions")
            return copy.deepcopy(POSITIONS), ChatResult(text="{}")
        self.calls.append("analyst")
        text = messages[-1]["content"].split("INTERVENTION À ANALYSER")[1]
        off = self.off_topic_first and self.calls.count("analyst") == 1
        quote = "cette crainte repose sur une confusion entre règles et interdictions"
        return ({"on_topic": 2 if off else 9, "responds_to_opponent": True, "defends_own_side": True,
                 "new_claims": ["Une règle claire donne de la visibilité"], "dubious_facts": [],
                 "fallacies": [{"type": "homme de paille", "quote": quote if quote in text else "citation inventée de toutes pièces ici",
                                "why": "test", "certainty": "flagrant"}],
                 "issue": "hors sujet" if off else ""}, ChatResult(text="{}"))


def make_debate(client, tmp: str, **overrides) -> Debate:
    cfg = load_config()
    cfg["output"]["export_dir"] = tmp
    settings = DebateSettings.from_config(cfg, "Faut-il réguler l'IA générative ?", **overrides)
    return Debate(cfg, settings, client)


class GuardTests(unittest.TestCase):
    def test_verify_quote(self):
        text = "Une règle claire donne au contraire de la visibilité aux entreprises."
        self.assertTrue(verify_quote("donne au contraire de la visibilité", text))
        self.assertTrue(verify_quote("« Une règle claire donne au contraire de la visibilité »", text))
        self.assertFalse(verify_quote("les SUV polluent énormément selon une étude", text))

    def test_clean_and_trim(self):
        self.assertEqual(clean_output("**Alice Martin :** Bonjour à tous.", "Alice Martin"), "Bonjour à tous.")
        self.assertEqual(trim_incomplete("Première phrase complète. Deuxième phrase complète. Et une coupée"),
                         "Première phrase complète. Deuxième phrase complète.")

    def test_role_confusion_and_repetition(self):
        text = SPEECH.format(n="") + "\nBruno Petit : je ne suis pas d'accord."
        issues = heuristic_issues(text, kind="rebuttal", own_name="Alice Martin", opp_name="Bruno Petit",
                                  own_previous=[SPEECH.format(n="")], language="français", cfg={})
        codes = {i.code for i in issues}
        self.assertIn("role_confusion", codes)
        self.assertIn("repetition", codes)

    def test_repeated_opening(self):
        from debatbot.guards import repeated_opening
        prev = ["L'argument central de Clémence Moreau repose sur l'hypothèse selon laquelle les géants dominent."]
        same = "L'argument principal de Clémence Moreau repose sur l'hypothèse selon laquelle un régulateur suffit."
        other = "Imaginons une start-up qui veut entraîner un modèle : où trouve-t-elle les données nécessaires ?"
        names = ["Clémence Moreau", "Thomas Delacroix"]
        self.assertIsNotNone(repeated_opening(same, prev, names))
        self.assertIsNone(repeated_opening(other, prev, names))

    def test_annotate_quotes(self):
        from debatbot.guards import annotate_quotes
        table = ("| Camp | Passage | Problème |\n|---|---|---|\n"
                 "| Alice Martin | « une règle claire donne au contraire de la visibilité » | faiblesse |\n"
                 "| Bruno Petit | « la flexibilité des outils encourage la diversité » | faiblesse |\n"
                 "| Bruno Petit | Il invoque des « initiatives collaboratives » non nommées | exemple invérifiable |")
        speeches = {"Alice Martin": [SPEECH.format(n="")], "Bruno Petit": ["Il faut expérimenter avant d'encadrer."]}
        text, unverified = annotate_quotes(table, speeches)
        self.assertEqual(unverified, 1)
        self.assertIn("non retrouvée", text.splitlines()[3])
        self.assertNotIn("non retrouvée", text.splitlines()[2])
        self.assertNotIn("non retrouvée", text.splitlines()[4])   # expression de 2 mots : pas une citation

    def test_positions_strawman_check(self):
        from debatbot.agents import PositionsAgent
        agent = PositionsAgent(None, load_config(), None, None)
        data = copy.deepcopy(POSITIONS)
        self.assertEqual(agent.problems(data), [])
        data["B"]["thesis"] = "L'IA doit être encouragée sans régulation excessive."
        data["A"]["label"] = "Pour la régulation"
        problems = " ".join(agent.problems(data))
        self.assertIn("caricature", problems)
        self.assertIn("pour/contre", problems)

    def test_json_parsing_validates_nested(self):
        good = '{"reformulated_topic": "q", "crux": "c", "A": %s, "B": %s}'
        camp = '{"name": "n", "role": "r", "label": "l", "thesis": "t", "angle": "a", "key_points": ["x"], "concession": "c"}'
        self.assertIsNotNone(_parse_json_object("Voici : " + good % (camp, camp), P.POSITIONS_SCHEMA))
        self.assertIsNone(_parse_json_object(good % (camp, '{"name": "n"}'), P.POSITIONS_SCHEMA))
        self.assertIsNone(_parse_json_object("pas de json", P.POSITIONS_SCHEMA))


class DebateFlowTests(unittest.TestCase):
    def run_async(self, coro):
        return asyncio.run(coro)

    def test_full_auto_debate_with_compression_and_exports(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                client = FakeClient()
                debate = make_debate(client, tmp, rounds=4, checkpoint_every=2)
                debate.memory.keep_last_turns = 2
                await debate.start()
                self.assertEqual(debate.phase, "done", debate.error)
                kinds = [(t.speaker, t.kind) for t in debate.memory.turns]
                self.assertEqual(kinds[:2], [("A", "opening"), ("B", "reply")])
                self.assertEqual(sum(1 for _, k in kinds if k == "rebuttal"), 6)
                self.assertEqual(sum(1 for _, k in kinds if k == "checkpoint"), 1)   # après tour 2 (pas après le dernier)
                self.assertEqual(kinds[-3:], [("B", "closing"), ("A", "closing"), ("arbiter", "synthesis")])
                self.assertGreater(debate.memory.compressions, 0)
                self.assertTrue(debate.memory.summary.startswith("Résumé"))
                self.assertLessEqual(len(debate.memory.raw_window()), 3)
                # citation vérifiée → retenue ; citation inventée → rejetée
                self.assertTrue(debate.memory.fallacies)
                self.assertTrue(all(f["quote"] != "citation inventée de toutes pièces ici" for f in debate.memory.fallacies))
                md = render_markdown(debate)
                self.assertIn("Synthèse de l'arbitre", md)
                self.assertIn("</script>", render_html(debate))
                files = write_exports(debate)
                self.assertTrue(all(Path(p).exists() for p in files.values()))
        self.run_async(scenario())

    def test_off_topic_triggers_regeneration(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                debate = make_debate(FakeClient(off_topic_first=True), tmp, rounds=1, checkpoint_every=0,
                                     closing_statements=False)
                events = debate.subscribe()
                await debate.start()
                received = []
                while not events.empty():
                    received.append(events.get_nowait())
                types = [e["type"] for e in received]
                self.assertIn("turn_reset", types)
                self.assertEqual(types[-1], "done")
                self.assertFalse(received[-1]["status"]["running"])   # l'UI doit afficher la fin du débat
                self.assertEqual(debate.memory.turns[0].retries, 1)
                self.assertEqual(debate.phase, "done")
        self.run_async(scenario())

    def test_step_mode_questions_and_stop(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                debate = make_debate(FakeClient(), tmp, rounds=3, mode="step", checkpoint_every=0)
                task = debate.start()

                async def until(pred):
                    for _ in range(200):
                        if pred():
                            return
                        await asyncio.sleep(0.01)
                    self.fail("condition jamais atteinte")

                await until(lambda: debate.waiting_for == "positions")
                with self.assertRaises(CommandError):
                    debate.command("ask", text="trop tôt", target="A")
                debate.command("start")
                await until(lambda: debate.waiting_for == "next")
                debate.command("next")
                await until(lambda: debate.waiting_for == "next" and len(debate.memory.speeches("A")) == 1)
                debate.command("ask", text="Et la souveraineté ?", target="both")
                await until(lambda: len([t for t in debate.memory.turns if t.kind == "answer"]) == 2
                            and debate.waiting_for == "next")
                debate.command("interject", text="Restez concrets.")
                debate.command("next")
                await until(lambda: len(debate.memory.speeches("B")) == 2)   # réponse + première intervention
                self.assertEqual(debate.memory.pending_notes["B"], [])           # note consommée par B
                debate.command("stop")
                await task
                self.assertEqual(debate.phase, "stopped")
                self.assertIn("markdown", debate.exports)
        self.run_async(scenario())


if __name__ == "__main__":
    unittest.main(verbosity=2)
