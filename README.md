# lotagent — agent d'analyse statistique des tirages FDJ

Agent Python qui télécharge les **historiques officiels des tirages** publiés par la FDJ
pour **LOTO**, **EuroMillions - My Million** et **EuroDreams**, applique plusieurs
**méthodes statistiques et probabilistes** (sélectionnables et combinables), et propose
des grilles pour un tirage donné. Un module de **backtest walk-forward** évalue chaque
méthode sur les tirages passés, comparée à une baseline aléatoire.

> **Avertissement important.** LOTO, EuroMillions et EuroDreams sont des jeux de hasard
> pur : chaque tirage est **indépendant** des précédents et **toutes les grilles valides
> ont exactement la même probabilité de sortir** (1 sur 19 068 840 au LOTO, 1 sur
> 139 838 160 à l'EuroMillions, 1 sur 19 191 900 à l'EuroDreams). Aucune méthode
> statistique — y compris les plus sophistiquées — n'augmente cette probabilité.
> Les « scores » produits ici sont des **heuristiques descriptives** sur l'historique,
> sans valeur prédictive. Voir [docs/methodes.md](docs/methodes.md).
> Jouez de manière responsable : [joueurs-info-service.fr](https://www.joueurs-info-service.fr) — 09 74 75 13 13.

## Installation

```bash
pip install -r requirements.txt   # requests + beautifulsoup4
# optionnel, si une archive FDJ contient un .xlsx : pip install openpyxl
```

Python ≥ 3.10. Aucune autre dépendance : les statistiques (chi², gamma incomplet, etc.)
sont calculées en stdlib.

## Utilisation

```bash
# Lister les jeux supportés, leurs règles et les cotes du rang 1
python -m lotagent jeux

# Télécharger + normaliser l'historique complet d'un jeu (mis en cache dans data/)
python -m lotagent fetch --jeu loto
python -m lotagent fetch --jeu euromillions
python -m lotagent fetch --jeu eurodreams

# Statistiques de l'historique (fréquences, retards, test du chi² d'uniformité)
python -m lotagent stats --jeu loto --derniers 500

# Proposer des grilles pour le prochain tirage
python -m lotagent proposer --jeu loto --grilles 5
python -m lotagent proposer --jeu euromillions --grilles 3 --methodes frequence,markov,paires --poids markov=2
python -m lotagent proposer --jeu eurodreams --grilles 10 --seed 42

# Backtest walk-forward : quelles méthodes s'en sortent le mieux sur le passé ?
python -m lotagent backtest --jeu loto --depuis 500
```

Options communes : `--data-dir` (cache, défaut `data/`), `--csv <fichier>` pour
travailler **hors-ligne** à partir d'un CSV local, `--force` pour retélécharger.

### Méthodes disponibles (`--methodes`)

| méthode | principe |
|---|---|
| `frequence` | numéros « chauds » (fréquences observées) |
| `tendance` | fréquences pondérées par récence (décroissance exponentielle) |
| `chi2` | numéros en sur-représentation par rapport à l'uniformité (test du chi²) |
| `retard` | numéros « en retard » (gambler's fallacy — contre-exemple documenté) |
| `paires` | co-occurrences fréquentes de paires de numéros |
| `markov` | chaîne de Markov du 1er ordre conditionnée par le dernier tirage |
| `aleatoire` | témoin à score constant (baseline) |

Plusieurs méthodes peuvent être combinées : chaque méthode note un pool de grilles
candidates (normalisation min-max), puis un **score combiné pondéré** (`--poids`)
classe les grilles ; les grilles retenues sont les plus distinctes possible.

## Sources de données

Pages « historique » officielles de la FDJ (archives ZIP par période contenant des CSV) :

- LOTO : <https://www.fdj.fr/jeux-de-tirage/loto/historique> (depuis 1976 ; format 5 boules + Chance depuis le 21/10/2019)
- EuroMillions : <https://www.fdj.fr/jeux-de-tirage/euromillions-my-million/historique> (depuis février 2004)
- EuroDreams : <https://www.fdj.fr/jeux-de-tirage/eurodreams/historique> (depuis novembre 2023)

Le fetcher scrape la page, télécharge chaque ZIP une seule fois (cache `data/raw/`),
normalise tous les tirages valides et écrit `data/<jeu>.csv` au format canonique
`date;main_1;...;extra_1;...`.

**Chaîne de sources de secours** (utile quand l'egress vers `sto.api.fdj.fr` est bloqué,
par ex. depuis un worker cloud) : 1) archives ZIP officielles FDJ, 2) miroirs CSV qui
republient ces archives (`juhuj.com/donnees/*-tirages.csv`, `mes-resultats-fdj.fr`),
3) snapshots embarqués dans `snapshots/` (voir `snapshots/README.md`). La source
réellement utilisée est écrite dans `data/<jeu>.source.txt` et rapportée dans la sortie
du workflow.

## Architecture

```
lotagent/
  games.py      règles des 3 jeux (nombres, plages, cotes, URL d'archive)
  models.py     Draw (tirage) et Grid (grille proposée + scores)
  parsers.py    lecture CSV FDJ (;, virgule, accents, .xlsx optionnel) + format canonique
  fetcher.py    scraping des pages historique FDJ, téléchargement ZIP, cache
  stats.py      fréquences, retards, paires, Markov, chi² (p-valeur via gamma incomplet)
  methods/      registre de méthodes de scoring (base + implémentations)
  engine.py     pool de candidats, scoring multi-méthodes pondéré, sélection diversifiée
  backtest.py   évaluation walk-forward vs baseline aléatoire
  report.py     affichage + avertissement de jeu responsable
  cli.py        commandes jeux / fetch / stats / proposer / backtest
tests/          tests unittest (données synthétiques, aucun accès réseau)
```

## Agent Mistral : workflow déployé (« se lance directement »)

Le dépôt embarque aussi un **worker Mistral Workflows** (`apps/worker/`) déployé en *managed
deployment* depuis ce dépôt GitHub. Une fois déployé, les workflows **`proposer-grilles`** et
**`recap-pr-depot`** se lancent directement dans AI Studio (ou via API/MCP) — plus besoin de terminal :

- **Entrée** (JSON) : `{"jeu": "eurodreams", "grilles": 2, "seed": 42, "methodes": null,
  "avec_commentaire_llm": true, "modele": "mistral-large-latest", "csv_path": null}`
  - `jeu` : `loto` | `euromillions` | `eurodreams` ; `grilles` : nombre de grilles (1–100)
  - `methodes` / `poids` : méthodes lotagent à appliquer (`null` = toutes)
  - `csv_path` : CSV local pour tourner hors-ligne (sinon l'historique FDJ est téléchargé)
  - `avec_commentaire_llm` : ajoute un commentaire d'analyse rédigé par un modèle Mistral
- **Sortie** : statistiques de l'historique, grilles proposées avec scores par méthode,
  commentaire LLM, et l'avertissement (hasard pur, aucune grille plus probable qu'une autre).

Pipeline du workflow (toutes les I/O dans des activités, code déterministe) :
`telecharger_historique` (archives FDJ) → `charger_proposer` (stats + moteur lotagent) →
`rediger_commentaire` (appel modèle Mistral via `get_mistral_client()`).

### Workflow `recap-pr-depot` (récap des PR GitHub → Slack self-DM)

Le même worker sert un second workflow, **`recap-pr-depot`**, lançable à la demande
(AI Studio, API `client.workflows.*`, MCP — et dans Vibe Work via `+` → Workflows, car sa
sortie est un `ChatAssistantWorkflowOutput` publiable comme assistant conversationnel) :

- **Entrée** (JSON) : `{"depot": "henribesnard/loto", "depuis": "2026-11-01", "max_pr": 30,
  "publier_slack": true, "dry_run": true, "slack_user_id": null, "avec_resumes_llm": true,
  "modele": "mistral-large-latest"}`
  - `depot` : `owner/repo` ; `depuis` : date `YYYY-MM-DD` facultative (fusions prises en compte
    à partir de cette date, inclus) — **omise** : fenêtre glissante, « hier » (calculée via
    `workflow.now()`, utile pour une planification quotidienne)
  - `dry_run` (défaut `true`) : le récap est produit mais **aucun message Slack n'est posté** ;
    passer `dry_run: false` pour publier
  - `publier_slack` : publie le récapitulatif dans la conversation Slack de l'utilisateur
    avec lui-même (self-DM retrouvé via `auth.test` avec un token utilisateur `xoxp-…` ;
    avec un bot token `xoxb-…`, renseigner `slack_user_id`)
- **Sortie** : `ChatAssistantWorkflowOutput` — le récap en texte (rendu dans le chat Vibe Work,
  ou posté sur Slack) + `structuredContent` avec le détail structuré : PR fusionnées depuis la
  date et PR ouvertes (en attente de revue), chacune avec un résumé en une ligne et son lien,
  la publication Slack (`publication`, `null` en dry-run) et `publication_erreur` si le post
  Slack échoue (ex. secret `SLACK_TOKEN` non lié : le récap reste produit).

Pipeline (toutes les I/O dans des activités, code déterministe) :
`rechercher_pr_fusionnes` (API REST GitHub, search `is:pr is:merged merged:>=…`) →
`lister_pr_ouvertes` (API REST GitHub, PR `state=open`) → `resumer_prs` (résumés en une
ligne par modèle Mistral) → formatage mrkdwn → `publier_sur_slack` (Web API Slack :
`auth.test` → `conversations.open` self-DM → `chat.postMessage`).

**Secrets du déploiement** (secrets du workspace Studio, exposés en variables
d'environnement du worker, jamais dans le code) :
- `GITHUB_TOKEN` : PAT GitHub en lecture — nécessaire pour les dépôts privés ; sans token,
  repli sur l'API non authentifiée (dépôts publics uniquement, rate-limitée)
- `SLACK_TOKEN` : token Slack, scopes `chat:write`, `im:write`, `users:read`

**Planification** : une planification `0 8 * * *` (Europe/Paris) exécute `recap-pr-depot`
tous les matins à 8 h sur `henribesnard/loto` (fenêtre glissante « hier », `dry_run=false`,
`publier_slack=true`) : le récap part dans le self-DM Slack dès que le secret `SLACK_TOKEN`
est lié au déploiement ; sinon il reste lisible dans le résultat de l'exécution (Studio).

```
apps/worker/            worker Mistral Workflows (workflows proposer-grilles, recap-pr-depot + tests)
deploy/docker/Dockerfile.worker   image du worker (contexte de build : racine du dépôt)
.agents/skills/capability-workflows/   skill d authoring Mistral Workflows (référence)
```

Déploiement (depuis ce dépôt, révision poussée) : build context `.`,
Dockerfile `deploy/docker/Dockerfile.worker`. Tests locaux du workflow (hors-ligne, via
`create_test_worker`) :

```bash
python -m pytest apps/worker/tests -v     # worker + workflow, sans réseau ni clé API
python -m unittest discover -s tests -t . # package lotagent
```

## Tests

```bash
python -m unittest discover -s tests -v
```

Les tests n'accèdent jamais au réseau : parsing de fixtures au format FDJ, zips
construits en mémoire, historiques synthétiques, CLI lancée en subprocess avec `--csv`.

## Limites connues

- Le téléchargement FDJ nécessite un accès Internet ; en sandbox hors-ligne, utiliser
  `--csv` avec un export manuel des archives FDJ.
- Les archives les plus anciennes du LOTO (avant octobre 2019) utilisent l'ancien
  format 6 boules + complémentaire : elles sont ignorées pour le jeu LOTO actuel.
- Le site fdj.fr pouvant changer de structure, le fetcher lève une erreur explicite
  si plus aucun lien `.zip` n'est trouvé sur la page historique.
