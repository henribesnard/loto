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
deployment* depuis ce dépôt GitHub. Une fois déployé, le workflow **`proposer-grilles`** se
lance directement dans AI Studio (ou via API/MCP) — plus besoin de terminal :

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

```
apps/worker/            worker Mistral Workflows (workflows proposer-grilles + proposer-combines + tests)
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

## Agent Mistral : workflow `proposer-combines` (combinés sportifs)

Le worker découvre aussi le workflow **`proposer-combines`**, lançable **à la demande** (AI
Studio, `client.workflows.*`, MCP) — aucun schedule requis. Il produit des **propositions de
combinés sportifs** lisibles par un humain ; **aucun pari réel n'est jamais placé**.

> **Mise en garde statistique (intégrée au code, aux tests et aux sorties).** Aucun système ne
> garantit une probabilité réelle > 50 % sur un combiné à côte ~5,0 : une côte combinée de 5,0
> implique une probabilité implicite d'environ **20 %** (avant marge du bookmaker). Le workflow
> **estime** des probabilités (modèle + statistiques) et ne filtre que sur ces estimations ; il ne
> présente jamais une probabilité comme garantie et ne promet aucun gain. Si aucun combiné ne
> satisfait les critères, la sortie est `aucun_combine: true` avec la raison — jamais de combiné
> forcé. Voir [docs/methodes-sports.md](docs/methodes-sports.md).

- **Entrée** (JSON, un seul paramètre modèle) :
  `{"sports": ["football","tennis","basketball","handball","volleyball","rugby"],
    "bookmakers": ["winamax_fr","unibet_fr"], "horizon_minutes": 60, "cote_cible": 5.0,
    "cote_min": 4.5, "cote_max": 5.5, "nb_combines": 3, "max_legs": 4, "min_proba_leg": 0.60,
    "min_proba_combinee": 0.50, "min_edge": 0.05, "marge_bookmaker": 0.05, "bankroll": 100.0,
    "kelly_fraction": 0.25, "nb_matchs_max": 40, "modele": "mistral-large-latest",
    "dry_run": true, "avec_commentaire_llm": true, "fixtures_dir": null}`
  - `horizon_minutes` ≥ 60 : seuls les matchs dont le coup d'envoi est à ≥ horizon sont retenus ;
  - chaque combiné est **mono-bookmaker** (`winamax_fr` ou `unibet_fr`), côte combinée dans
    `[cote_min, cote_max]` autour de `cote_cible`, 2..`max_legs` legs, **un seul leg par match** ;
  - filtres par leg : `proba_estimee ≥ min_proba_leg` **et** `edge = proba_estimee −
    (1/odds)/(1−marge_bookmaker) ≥ min_edge` (détection de value, proba implicite hors marge) ;
  - `proba_combinee = produit des proba_estimee ≥ min_proba_combinee` ; mise proposée = **Kelly
    fractionné** `bankroll * kelly_fraction * (edge_net / (cote−1))`, bornée (jamais all-in).
- **Sortie** : métadonnées (`execute_le`, `horizon_applique`, `nb_matchs_analyses`, `sources` avec
  `evidence_level` par leg), `combines[]` (`bookmaker`, `legs[]` avec `market`, `selection`, `odds`,
  `proba_estimee`, `proba_implicite`, `edge`, `confiance`, `rationale`, `evidence_level`, `source`,
  `cote_combinee`, `esperance`, `mise_suggeree`, `kelly_fraction`), `aucun_combine` + `raison`,
  `commentaire_llm`, et **`avertissement`** (jeu responsable, toujours présent :
  risque de perte totale, estimations ≠ garanties, 18+, joueurs-info-service.fr — 09 74 75 13 13).

> **Visibilité dans Studio / Vibe.** Le workflow n'apparaît dans Studio (Workflows → Liste) et
> n'est appelable (Studio, API `client.workflows.*`, MCP) que lorsque le **déploiement managé du
> worker est reconstruit sur une révision contenant ce code** (branche de la PR, ou merge sur la
> branche par défaut). Le déploiement existant continue de servir l'ancienne image : il
> n'enregistre que `proposer-grilles`. Redéployer depuis ce dépôt, révision = commit de la PR,
> build context `.`, Dockerfile `deploy/docker/Dockerfile.worker` (SDK workflows épinglé `<4.0.0`
> : la 4.0.0 retire des arguments de `workflow.define()` et le worker n'enregistrerait plus
> aucun workflow). Aucun enregistrement manuel : `discover_all_workflows_in_package("worker.workflows")`
> découvre `proposer-combines` automatiquement.

Pipeline (toutes les I/O — HTTP, fichiers, LLM — dans des activités ; code déterministe,
`workflow.now()` pour l'horloge) :
`collecter_cotes_bookmaker` (une exécution par bookmaker, en parallèle) → `collecter_stats_sport`
(par sport, en parallèle) → `analyser_match_agent` (LLM spécialisé par sport, par match, en
parallèle, température ≤ 0,3, sortie structurée) → `selectionner_legs_agent` (filtres
déterministes + dédoublonnage + tri, aucun aléatoire) → `optimiser_combines` (pur Python) →
`valider_et_rediger` (contrôles déterministes + commentaire LLM en français).

```
apps/worker/src/worker/workflows/proposer_combines.py   workflow proposer-combines (découverte auto)
apps/worker/src/worker/workflows/proposer_combines_vibe.py  wrapper conversationnel proposer-combines-vibe
                                                        (sortie ChatAssistantWorkflowOutput : appelable dans
                                                        Vibe Work comme assistant, appelle proposer-combines)
apps/worker/src/worker/sports/                          models, markets, optimizer, sources_odds,
                                                        sources_stats, agents
apps/worker/tests/test_proposer_combines.py             tests hors-ligne (fixtures synthétiques)
apps/worker/tests/fixtures/                             cotes/stats/analyses synthétiques JSON
```

**Appel depuis Vibe Work** : le workflow **`proposer-combines-vibe`** renvoie un
`ChatAssistantWorkflowOutput` (résumé en français + `structuredContent` complet + avertissement) :
il est ainsi publiable/appelable comme assistant dans Vibe Work et exécute `proposer-combines` en
workflow enfant sur le même déploiement. Une fois le déploiement managé à jour (voir note
« Visibilité » ci-dessus), les deux workflows apparaissent dans Studio → Workflows → Liste et le
wrapper est disponible dans Vibe Work.

**Sources de données** (voir `worker/sports/sources_odds.py`, `worker/sports/sources_public.py` et `docs/methodes-sports.md`) :
**Source prioritaire, gratuite et sans clé ni abonnement** : scraping des offres **publiques** des
sites des bookmakers eux-mêmes (`worker/sports/sources_public.py`) — pages Winamax rendues côté
serveur avec état `PRELOADED_STATE` embarqué (`/paris-sportifs/sports/{id}`, `/paris-sportifs/match/{id}`),
et API publique **Kambi** qui alimente unibet.fr (`eu-offering-api.kambicdn.{com,net}/offering/v2018/ubfr/...`,
GET JSON sans jeton, cotes en millièmes). Rate limiting strict (plafond de matchs/sport, délai entre
requêtes, rate limit d'activity), User-Agent navigateur, timeouts, cache disque et **arrêt gracieux**
si un site bloque. **Repli payant** : API de cotes licenciée (ex. The Odds API, région UE) si
`ODDS_API_KEY` est présent (lu **dans l'activity**, jamais en dur), puis **cache disque**.
Le collecteur lit les marchés réellement offerts par le flux et les mappe vers le catalogue
(`worker/sports/markets.py`, alias winamax_fr / unibet_fr incl. libellés Kambi) ; un marché non
mappable est ignoré, jamais deviné. Statistiques par sport avec chaîne de secours et cache ; en
dernier recours (tests), fixtures synthétiques embarquées. Si un bookmaker est indisponible,
l'autre suffit ; si les deux le sont, la sortie indique « aucune donnée de cotes ».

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


## Workflow `combinis-sportifs` (combinés de paris sportifs, cotes Winamax)

Deuxième workflow du même worker : collecte les **cotes réelles de winamax.fr**
(flux public Socket.IO du site, transport HTTP polling, sans navigateur ni
granularité payante) pour cinq sports : **football, tennis, basket, hockey sur
glace, rugby à XV** : sur les **3 prochains jours**, puis construit de façon
déterministe des **combinés dont la cote totale atteint au minimum la cible
(500 par défaut)**, avec commentaire d'analyse rédigé par un modèle Mistral.

- **Entrée** (JSON) : `{"sports": [...], "jours": 3, "cote_minimale": 500,
  "nb_combines": 3, "filtres_equipes": null, "avec_commentaire_llm": true,
  "modele": "mistral-large-latest"}`
  - `sports` : sous-ensemble de `["football", "basket", "hockey", "tennis", "rugby"]`
  - `filtres_equipes` : restreint aux matchs dont le titre contient une de ces
    chaînes (insensible à la casse et aux accents) : passer les **noms des
    équipes** d'une compétition pour cibler celle-ci (ex. les affiches de la
    Ligue Europa du soir)
- **Sortie** : liste de combinés (cote totale, sélections avec sport, match,
  pari, cote, date, forme récente), commentaire LLM, avertissement de jeu
  responsable
- **Stratégies** : « Cote cible » (favoris à plus haute cote, moins de jambes),
  « Équilibré multi-sports », « Confiance / forme récente » ; les combinés sont
  deux à deux sans match en commun
- **Avertissement** : une cote de 500 correspond à une probabilité implicite
  d'environ 0,2 %. Aucune sélection n'est garantie ; les cotes Winamax changent
  en continu. Jouez de manière responsable.

```
apps/worker/src/worker/winamax.py                      client Socket.IO polling Winamax (stdlib)
apps/worker/src/worker/combinis.py                     logique pure : filtrage, marchés, combinés
apps/worker/src/worker/workflows/combinis_sportifs.py  workflow (entrées/sorties + activités)
apps/worker/tests/test_combinis_sportifs.py             tests hors-ligne (aucun réseau)
```

Tests : `python -m pytest apps/worker/tests/test_combinis_sportifs.py -v`
