"""Mode terminal, entièrement automatique : affichage en streaming + exports Markdown/HTML.

    python run_cli.py "Faut-il réguler l'IA générative ?"
    python run_cli.py "Le télétravail doit-il devenir la norme ?" --rounds 3 --tone informel --verdict
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import textwrap

from debatbot.config import DebateSettings, load_config
from debatbot.llm import OllamaClient
from debatbot.orchestrator import Debate

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
COLORS = {"A": "\033[94m", "B": "\033[33m", "arbiter": "\033[95m", "moderator": "\033[37m"}
KIND = {"opening": "ouverture", "reply": "première réponse", "rebuttal": "réplique", "closing": "conclusion",
        "answer": "réponse", "checkpoint": "point d'étape", "arbiter_answer": "réponse", "synthesis": "SYNTHÈSE FINALE"}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Débat contradictoire multi-agent (LLM local via Ollama)")
    p.add_argument("topic", help="sujet du débat en langage naturel")
    p.add_argument("--config", help="chemin d'un config.yaml alternatif")
    p.add_argument("--rounds", type=int)
    p.add_argument("--tone", help="ton des deux personas (clé de la section tones)")
    p.add_argument("--tone-a")
    p.add_argument("--tone-b")
    p.add_argument("--checkpoint-every", type=int, help="point d'étape de l'arbitre tous les N tours (0 = aucun)")
    p.add_argument("--no-closing", action="store_true", help="pas de conclusions finales")
    p.add_argument("--verdict", action="store_true", help="l'arbitre tranche explicitement")
    p.add_argument("--model", help="surcharge du modèle Ollama")
    p.add_argument("--export-dir", help="dossier de sortie des exports")
    return p.parse_args()


async def main() -> int:
    args = parse_args()
    cfg = load_config(args.config)
    if args.model:
        cfg["llm"]["model"] = args.model
    if args.export_dir:
        cfg.setdefault("output", {})["export_dir"] = args.export_dir
    settings = DebateSettings.from_config(
        cfg, args.topic, rounds=args.rounds, tone=args.tone, tone_a=args.tone_a, tone_b=args.tone_b,
        checkpoint_every=args.checkpoint_every, closing_statements=False if args.no_closing else None,
        verdict=True if args.verdict else None, mode="auto", review_positions=False,
    )

    client = OllamaClient(cfg["llm"])
    models = sorted({cfg["llm"]["model"], cfg["llm"].get("arbiter_model") or cfg["llm"]["model"]})
    health = await client.health(models)
    if not health["ok"]:
        print(f"✗ {health['error']}")
        await client.close()
        return 1
    if health.get("warning"):
        print(f"{DIM}⚠ {health['warning']}{RESET}")

    debate = Debate(cfg, settings, client)
    queue = debate.subscribe()
    debate.start()
    names = {}
    width = min(100, os.get_terminal_size().columns if sys.stdout.isatty() else 100)
    last_activity = ""
    streaming = False

    while True:
        ev = await queue.get()
        t = ev["type"]
        if t == "positions":
            pos = ev["positions"]
            names = {"A": pos["A"]["name"], "B": pos["B"]["name"], "arbiter": "Arbitre", "moderator": "Modérateur"}
            print(f"\n{BOLD}⚔  {settings.topic}{RESET}")
            print(f"{DIM}Désaccord central : {pos['crux']}{RESET}\n")
            for camp in ("A", "B"):
                c = pos[camp]
                print(f"{COLORS[camp]}{BOLD}Camp {camp} — {c['name']}{RESET}{COLORS[camp]}, {c['role']}{RESET}")
                print(textwrap.fill(f"« {c['label']} » : {c['thesis']}", width, initial_indent="  ", subsequent_indent="  "))
            print()
        elif t == "turn_start":
            turn = ev["turn"]
            color = COLORS.get(turn["speaker"], "")
            label = names.get(turn["speaker"], turn["speaker"])
            print(f"\n{color}{BOLD}── {label} · {KIND.get(turn['kind'], turn['kind'])} (tour {turn['round']}) ──{RESET}")
            streaming = True
        elif t == "token":
            sys.stdout.write(ev["text"])
            sys.stdout.flush()
        elif t == "turn_reset":
            print(f"\n{DIM}↻ régénération : {'; '.join(ev['reasons'])}{RESET}")
        elif t == "turn_end":
            turn = ev["turn"]
            streaming = False
            if turn["speaker"] == "moderator":
                print(f"\n{BOLD}❓ Modérateur :{RESET} {turn['text']}")
            else:
                print()
                for f in turn["flags"]:
                    print(f"{DIM}  {'⚠' if f['level'] == 'warn' else 'ℹ'} {f['label']} {f.get('detail', '')}{RESET}")
        elif t == "status":
            activity = ev["status"]["activity"]
            if activity and activity != last_activity and not streaming:
                print(f"{DIM}… {activity}{RESET}")
            last_activity = activity
        elif t == "done":
            status = ev["status"]
            print(f"\n{BOLD}{status['phase_label']}{RESET}" + (f" — {status['error']}" if status["error"] else ""))
            for fmt, path in status["exports"].items():
                print(f"  {fmt:<9} → {path}")
            break

    await client.close()
    return 0 if debate.phase == "done" else 2


if __name__ == "__main__":
    if os.name == "nt":
        os.system("")  # active les séquences ANSI dans la console Windows
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\nInterrompu.")
        sys.exit(130)
