# DebatBot

Débat contradictoire multi-agent, **100 % local et gratuit** (Ollama).
Tu donnes un sujet ; le système construit deux positions argumentées, deux personas débattent tour par tour,
un arbitre fait des points d'étape puis une synthèse équilibrée (meilleurs arguments, sophismes, désaccords de fond).

Interface web en direct, avec intervention possible à tout moment, plus un mode terminal entièrement automatique.

---

## Démarrage

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python run_web.py
```

→ ouvre http://127.0.0.1:8787

Mode terminal (automatique, streaming + exports) :

```bash
.venv\Scripts\python run_cli.py "Faut-il réguler l'IA générative ?" --rounds 4 --tone academique
```

Options CLI : `--rounds`, `--tone`, `--tone-a`, `--tone-b`, `--checkpoint-every`, `--no-closing`, `--verdict`,
`--model`, `--export-dir`, `--config`.

Prérequis : Ollama lancé, modèle présent (`ollama pull qwen3:14b`).

## Accès depuis l'iPhone (Tailscale + PWA)

DebatBot tourne en service sur le PC et reste accessible **uniquement dans ton tailnet**, en HTTPS :

**https://mon-pc.tailnet-xxxx.ts.net:8787**

Installer l'app sur l'iPhone (une fois) :
1. App Tailscale connectée sur l'iPhone.
2. Ouvrir l'adresse ci-dessus **dans Safari**.
3. Bouton Partager → **Sur l'écran d'accueil** → Ajouter.

L'icône DebatBot s'ouvre ensuite en plein écran, sans barre Safari. Si un débat est en cours, l'app le reprend
directement. Quand iOS la met en veille, la reconnexion se fait au retour. Si le PC est éteint ou hors
Tailscale, l'interface s'ouvre quand même, depuis le cache, avec un bandeau « DebatBot est injoignable ».
Les débats terminés restent consultables dans **Archives** (exports HTML), même après un redémarrage.

Comment c'est branché :

| Élément | Détail |
|---|---|
| Serveur | `pythonw run_web.py --no-browser`, écoute sur `127.0.0.1:8787` seulement ; logs dans `logs/debatbot.log` |
| Démarrage auto | raccourci `DebatBot.lnk` dans `shell:startup` (même principe que BudgetBot) ; un second lancement sort sans rien faire |
| Exposition | `tailscale serve --bg --https=8787 http://127.0.0.1:8787` : HTTPS avec certificat valide, tailnet uniquement |
| PWA | `manifest.webmanifest`, `sw.js` (coquille en cache, jamais l'API ni le flux SSE), icônes générées par `scripts/make_icons.py` |

Commandes utiles :

```bash
tailscale serve status
```

```bash
tailscale serve --https=8787 off
```

Pour désactiver le démarrage automatique, supprime `DebatBot.lnk` du dossier `shell:startup` (Win+R → `shell:startup`).

>  N'utilise pas `tailscale funnel` pour DebatBot : l'app n'a pas d'authentification, et n'importe qui sur
> Internet pourrait lancer des débats sur ton GPU. `serve` limite l'accès à tes propres appareils.

Tests hors ligne (faux LLM, aucun GPU requis) :

```bash
.venv\Scripts\python -m unittest discover -s tests -v
```

---

## Choix du modèle (RTX 4080 Laptop, 12 Go VRAM)

| Modèle | Taille (Q4_K_M) | Contexte tenable 100 % GPU | Usage |
|---|---|---|---|
| **qwen3:14b**  | 9,3 Go | 8 192 tokens | Meilleur compromis raisonnement / français / vitesse (~20-25 tok/s) |
| qwen3.5:9b | 6,6 Go | ~24k tokens | Plus rapide, plus de contexte, argumentation un peu moins fine |
| qwen2.5:14b | 9,0 Go | 8 192 tokens | Bon français mais moins bon en réfutation serrée |

Calcul du cache KV pour qwen3:14b : 40 couches × 8 têtes KV × 128 dimensions × 2 (K+V) × 2 octets
≈ **160 Ko par token** en fp16. Ton installation Ollama utilise un cache KV quantifié `q8_0` avec flash
attention (vu dans `server.log`) : **680 Mo pour 8 192 tokens**, modèle chargé à 9,7 Go, `100% GPU`.
Il resterait donc de la marge pour `num_ctx: 12288` si tu veux des débats plus longs sans résumé ; au-delà,
une partie bascule sur le CPU et la vitesse chute.

Le mode *thinking* de Qwen3 est désactivé (`think: false`) : il multiplie le temps de réponse par 2 à 4 et
consomme du contexte, pour un gain faible sur de l'argumentation. On peut l'activer pour la seule synthèse
de l'arbitre (`arbiter_think: true`).

>  Si une autre application utilise Ollama avec un autre modèle (ex. `gemma3:12b`), les deux modèles
> ne tiennent pas ensemble en VRAM : Ollama alterne les chargements et chaque intervention peut prendre
> une ou deux minutes au lieu de ~15 s. L'interface affiche une alerte si un autre modèle est chargé.

---

## Architecture

```
                         ┌────────────────────────────┐
   sujet ───────────────►│ PositionsAgent (JSON)      │──► 2 camps : persona, thèse, angle,
                         └────────────────────────────┘    points d'appui, concession, crux
                                        │
                ┌───────────────────────▼────────────────────────┐
                │ Orchestrateur (debatbot/orchestrator.py)        │
                │  boucle : tour r = A puis B                     │
                │  « porte » entre 2 interventions :              │◄── commandes web / CLI
                │   questions, remarques, pause, pas-à-pas        │    (pause, suivant, question,
                └──┬──────────────┬──────────────┬───────────────┘     point d'étape, +1 tour, stop)
                   │              │              │
           ┌───────▼─────┐ ┌──────▼──────┐ ┌─────▼──────────┐
           │ DebaterAgent│ │ DebaterAgent│ │ ArbiterAgent   │  points d'étape tous les k tours,
           │  camp A     │ │  camp B     │ │                │  réponses au public, synthèse
           └───────┬─────┘ └──────┬──────┘ └─────▲──────────┘
                   │  après chaque intervention  │
           ┌───────▼─────────────────────────────┴──────────┐
           │ Garde-fous : heuristiques + AnalystAgent (JSON) │─► régénération si dérive
           │ Mémoire : fenêtre brute + SummarizerAgent       │─► registre d'arguments,
           │           (résumé progressif)                   │   sophismes candidats vérifiés
           └─────────────────────────────────────────────────┘
                                        │ événements (SSE)
                                        ▼
                     page web en direct · exports Markdown / HTML
```

### Les agents et leurs prompts (`debatbot/prompts.py`)

| Agent | Prompt système | Ce qu'il voit |
|---|---|---|
| **Positions** | concepteur de débats impartial ; angles distincts, pas de pour/contre caricatural | le sujet |
| **Débatteur A / B** | persona fictif, thèse, angle, points d'appui, concession possible, ton, 7 règles de contradiction | *sa* vue : ses interventions = `assistant`, adversaire / modérateur / arbitre = `user` |
| **Arbitre** | expert en logique informelle, impartial, pas de verdict sauf demande explicite | transcript neutre (intégral s'il tient, sinon résumé + derniers échanges) + registre + sophismes candidats |
| **Analyste** *(technique)* | contrôleur qualité, sortie JSON | une intervention + le dernier message adverse |
| **Résumeur** *(technique)* | greffier neutre | résumé précédent + interventions à replier |

Chaque débatteur reçoit ainsi une **vraie conversation** : le dernier message adverse est le dernier tour
`user`, suivi de la consigne du tour. Il doit reformuler le point le plus fort de ce message, le réfuter,
puis faire avancer le débat.

### Gestion du contexte (fenêtre de 8k tokens)

1. **Transcript complet** conservé pour l'affichage et l'export, jamais envoyé tel quel aux débatteurs.
2. **Fenêtre brute** : seules les `keep_last_turns` (4) dernières interventions passent mot pour mot.
3. **Résumé progressif** : ce qui sort de la fenêtre est replié par le résumeur (ancien résumé + nouvelles
   interventions → nouveau résumé ≤ 250 mots).
4. **Registre d'arguments** par camp (extrait par l'analyste) : quelques dizaines de tokens qui évitent les
   répétitions (« tes arguments déjà avancés ») et pointent les arguments adverses à traiter.
5. **Contrôle de budget** avant chaque appel : si le prompt estimé dépasse `num_ctx − max_tokens`, la
   fenêtre brute est réduite et davantage d'historique est résumé.

La jauge « Contexte du modèle » de l'interface montre la taille réelle du dernier prompt.

### Garde-fous anti-dérive (`debatbot/guards.py`)

- **Prévention** : rappel du sujet (formulation exacte de l'utilisateur), de la thèse et de la consigne à
  chaque tour ; interdiction d'inventer chiffres, études, labels ou initiatives nommés.
- **Positions** : contrôle par code des consignes souvent ignorées par les modèles locaux (thèse définie
  contre une caricature, « pour/contre » dans les labels, personas homonymes), avec régénération corrective.
- **Heuristiques** (0 appel LLM) : intervention trop courte, confusion de rôle (l'agent écrit la réplique
  de l'adversaire), langue, répétition (trigrammes), **formule d'ouverture figée** reprise d'une intervention
  précédente, préfixes parasites nettoyés, fin coupée ramenée à la dernière phrase complète.
- **Analyste LLM** (JSON validé) : pertinence /10, réponse effective à l'adversaire, changement de camp,
  faits précis non sourcés (hallucinations probables), sophisme candidat classé « flagrant » ou « discutable ».
- **Réaction** : un problème bloquant déclenche une régénération avec note corrective (`max_retries`) ;
  au-delà, l'intervention reste affichée avec un badge .
- **Anti-hallucination de l'arbitre** : seuls les sophismes flagrants dont la citation existe réellement
  dans l'intervention sont retenus (vérification par code) ; l'arbitre reçoit ces candidats et la liste des
  faits non sourcés ; dans sa synthèse, toute citation introuvable mot pour mot est automatiquement marquée
  «  citation non retrouvée ».

---

## Interface web

- **Configuration** : sujet, nombre de tours, ton (global ou par camp), mode automatique ou pas-à-pas,
  fréquence des points d'étape, conclusions, validation des positions, verdict.
- **Pendant le débat** :
  -  Pause / ▶ Reprendre, qui prend effet après l'intervention en cours ;
  - Suivant  en mode pas-à-pas ; bascule Auto / Pas-à-pas à chaud ;
  - **question** à A, à B, aux deux ou à l'arbitre ; **remarque de modération** prise en compte au tour suivant ;
  -  point d'étape à la demande, ＋1 tour, Conclure (termine le tour puis conclusions), verdict on/off,  Arrêter ;
  - panneau **Mémoire** : jauge de contexte, résumé progressif, registre d'arguments, alertes des garde-fous.
- **Fin** : exports écrits automatiquement dans `exports/` ; ouverture de l'export HTML et téléchargement
  du Markdown depuis la page.
- Rechargement de page sans perte : l'état est resynchronisé depuis le serveur (`#d=<id>` dans l'URL).

---

## Configuration (`config.yaml`)

| Section | Clés principales |
|---|---|
| `llm` | `model`, `arbiter_model`, `num_ctx`, `think`, `arbiter_think`, `temperature.*`, `max_tokens.*` |
| `debate` | `rounds`, `first_speaker`, `closing_statements`, `turn_words`, `mode`, `review_positions`, `verdict` |
| `personas` / `tones` | ton par défaut, surcharge par camp, **définition des tons** (ajoute les tiens) |
| `arbiter` | `checkpoint_every` |
| `context` | `keep_last_turns`, `summary_words`, `ledger_max_claims`, `chars_per_token` |
| `guards` | `enabled`, `llm_check`, `min_on_topic`, `max_retries`, `min_words`, `repetition_threshold`, `fallacy_flagrant_only`, `opening_check` |
| `output` | `export_dir`, `auto_export` (`markdown`, `html`) |
| `web` | `host`, `port`, `open_browser` |

Pour un débat plus rapide : `guards.llm_check: false` (supprime un appel par intervention, garde les
heuristiques), `closing_statements: false`, `checkpoint_every: 0`.

---

## Exemple de débat et limites connues

`examples/debat-regulation-ia-generative.md` (et `.html`) : « Faut-il réguler l'IA générative ? », 4 tours,
ton académique, point d'étape au tour 2, une question du modérateur injectée en cours de débat.
7 min 10 s sur RTX 4080 Laptop, ~10 s par intervention, synthèse ~1 min.
L'annexe « résumé progressif » de cet exemple date d'avant la dernière correction du résumeur ; la version
actuelle, rejouée sur les mêmes interventions, couvre bien tout le débat.

Ce que le système fait bien avec `qwen3:14b` : vraie réfutation tour par tour, propositions concrètes qui se
répondent (certification volontaire → risque de *greenwashing* → incitation réputationnelle), reprise des
questions de l'arbitre et du modérateur, concessions dans les conclusions, synthèse sans verdict.

Limites d'un modèle de 14B, atténuées par les garde-fous mais pas supprimées :
- tournures récurrentes (« Cet argument repose sur… ») et quelques fautes d'accord ;
- l'arbitre crédite parfois un argument vague comme « s'appuyant sur des constats », ou attribue une
  paraphrase à un camp : les citations fautives sont marquées automatiquement ;
- les positions générées restent souvent sur l'axe « protection / innovation » : pour un angle précis,
  reformule le sujet (« Faut-il un régulateur public dédié à l'IA générative ? »).

---

## Structure

```
config.yaml          réglages
run_web.py           interface web (FastAPI + SSE)
run_cli.py           mode terminal automatique
debatbot/
  llm.py             client Ollama (streaming, JSON validé)
  prompts.py         tous les prompts des agents
  agents.py          PositionsAgent, DebaterAgent, ArbiterAgent, AnalystAgent, SummarizerAgent
  memory.py          transcript, fenêtre brute, résumé progressif, registre
  guards.py          garde-fous heuristiques + interprétation de l'analyste
  orchestrator.py    boucle de débat, commandes, événements
  export.py          Markdown + HTML autonome
  web.py             API REST + SSE
static/              interface (HTML, CSS, JS ; render.js partagé avec l'export HTML)
tests/               tests hors ligne (faux client LLM, routes web / PWA)
scripts/make_icons.py  génération des icônes PWA (sans dépendance)
logs/                journal du service (mode pythonw)
examples/            débat complet généré pour valider la qualité
exports/             débats générés
```
