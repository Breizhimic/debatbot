# DebatBot

Débat contradictoire entre plusieurs agents, entièrement en local avec Ollama.
À partir d'un sujet, le système construit deux positions argumentées, deux
personnages débattent tour par tour, et un arbitre fait des points d'étape puis
une synthèse : meilleurs arguments, sophismes relevés, désaccords de fond.

![Export d'un débat](docs/apercu.png)

## Fonctionnalités

- Interface web en direct (streaming), avec possibilité d'intervenir à tout moment.
- Mode terminal entièrement automatique, avec export Markdown et HTML.
- Ton réglable pour chaque camp, avec des tons personnalisables dans `config.yaml`.
- Garde-fous contre les dérives des modèles locaux : rappel du sujet à chaque
  tour, détection des répétitions et des confusions de rôle, analyse de
  pertinence, régénération corrective.
- Contre les hallucinations de l'arbitre : une citation qu'il attribue à un
  débatteur est vérifiée mot pour mot dans le texte, sinon elle est signalée.
- Gestion du contexte pour tenir dans 8 000 tokens : fenêtre des derniers
  tours, résumé progressif et registre des arguments de chaque camp.
- Application installable sur téléphone (PWA), qui fonctionne hors ligne sur
  les débats archivés.

## Architecture

```
sujet ─► cadrage (deux positions, deux personas)
            │
            ▼
   orchestrateur ─► agent A ⇄ agent B   (tour par tour, streaming SSE)
            │            │
            │        garde-fous (guards.py)
            ▼
   arbitre : points d'étape, puis synthèse finale ─► export MD / HTML
```

## Stack

Python, FastAPI, Ollama (`qwen3:14b` par défaut), HTML/JS sans framework, SSE.

## Utilisation

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
ollama pull qwen3:14b

.venv\Scripts\python run_web.py
```

puis ouvrir http://127.0.0.1:8787. En ligne de commande :

```bash
.venv\Scripts\python run_cli.py "Faut-il réguler l'IA générative ?" --rounds 4 --tone academique
```

Un débat complet est fourni dans `examples/`.

## Tests

```bash
.venv\Scripts\python -m pytest tests
```

## Documentation

[docs/GUIDE.md](docs/GUIDE.md) : prompts des agents, gestion du contexte,
garde-fous, configuration, limites connues.
