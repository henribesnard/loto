# Prompt à donner à Vibe — Workflow Mistral « proposer-combines » (combinés sportifs multi-sports)

> Colle ce document tel quel dans **Mistral AI Studio → Workflows → Créer un workflow → Avec Vibe → « Construire avec Vibe »**, dans le dépôt `henribesnard/loto`. Vibe doit lire d'abord `.agents/skills/capability-workflows/SKILL.md` et la documentation vendored sous `.agents/skills/capability-workflows/references/`, puis s'inspirer du workflow existant `apps/worker/src/worker/workflows/proposer_grilles.py` (mêmes conventions : découverte auto, activités pour toute I/O, client Mistral via plugin).

---

## 1. Objectif

Construire un **workflow Mistral Workflows** nommé **`proposer-combines`**, déployable en *managed deployment* depuis ce dépôt (comme `proposer-grilles`), et **déclenchable à la demande** (run via AI Studio, API `client.workflows.*`, ou MCP) avec en entrée un JSON, pour produire des **propositions de combinés sportifs** :

- sur des matchs/événements dont le coup d'envoi est à **≥ 60 minutes** de l'instant d'exécution (paramètre `horizon_minutes`, minimum 60) ;
- chaque combiné proposé doit être placé chez **un seul bookmaker**, au choix entre **Winamax France** (`winamax_fr`) et **Unibet France** (`unibet_fr`) ;
- **côte combinée cible ≈ 5,0** (bande paramétrable, défaut `[4.5 ; 5.5]`) ;
- les sélections doivent avoir la **probabilité estimée la plus élevée possible** (filtre par probabilité estimée par leg, défaut ≥ 0,60) — **aucune sélection au hasard** : chaque leg doit être justifiée par des statistiques et une rationale explicite ;
- sports couverts : **football, tennis, basketball, handball, volleyball, rugby** ;
- marchés : **tous les marchés disponibles** chez les deux bookmakers, pas seulement le 1X2 (voir §3).

## 2. Honnêteté statistique et jeu responsable (contraintes absolues, non négociables)

Le workflow doit être conçu et documenté avec les vérités suivantes, intégrées dans le code, les tests et la sortie :

1. **Aucun système ne garantit une probabilité réelle > 50 % sur un combiné à côte ~5.** Une côte combinée de 5,0 implique une probabilité implicite d'environ 20 % (avant marge du bookmaker). Une « vraie » probabilité > 50 % à cette côte serait une erreur de pricing qui ne persiste pas. Le workflow **estime** des probabilités (modèle + stats) et ne **filtre** que sur ces estimations ; il ne doit **jamais** présenter une probabilité comme garantie, ni promettre de gain.
2. Le critère « probabilité > 50 % » s'applique comme **seuil de filtrage sur la probabilité estimée du combiné** (produit des probabilités estimées des legs, défaut `min_proba_combinee = 0,50`) et par leg (`min_proba_leg`). Si aucun combiné ne satisfait les critères (seuil de value inclus), la sortie doit être **`"aucun combiné recommandé"`** avec la raison — jamais de combiné forcé.
3. Détection de **value** : ne retenir un leg que si `proba_estimée − proba_implicite(côte) ≥ min_edge` (défaut 0,05). La proba implicite se calcule hors marge estimée du bookmaker (paramètre `marge_bookmaker`, défaut ~0,05).
4. **Avertissement jeu responsable obligatoire dans chaque sortie** (champ `avertissement`, non vide) : les paris sportifs comportent un risque de perte totale de la mise ; les performances passées et les estimations ne préjugent pas des résultats futurs ; 18+ ; ne miser que ce que l'on peut perdre ; aide : joueurs-info-service.fr — 09 74 75 13 13. Le sizing de mise doit être **Kelly fractionné** (`kelly_fraction`, défaut 0,25) sur une bankroll fournie en entrée, jamais « all-in ».
5. Aucune donnée personnelle de compte bookmaker, aucun pari réel placé automatiquement : le workflow produit une **proposition** lisible par un humain.

## 3. Catalogue des marchés (mapping bookmakers)

Construire un **catalogue de marchés normalisé** (`worker/sports/markets.py`) couvrant au minimum, par sport, avec pour chaque marché : clé normalisée, labels Winamax FR, labels Unibet FR, type de ligne (fixe/paramétrée), et sens des sélections :

- **Football** : résultat du match (1X2), double chance (1X/X2/12), les deux équipes marquent (BTTS oui/non), total de buts over/under (2.5, 3.5, lignes alternatives), handicap européen, handicap asiatique, score exact, buts par mi-temps (1MT/2MT over-under), **total de tirs cadrés over/under**, total de corners, total de cartons, clean sheet, joueur buteur (oui/non), buts encaissés par une équipe, vainqueur + total buts, pair/impair.
- **Tennis** : vainqueur du match (1/2), handicap de jeux, handicap de sets, total de jeux over/under, set exact, vainqueur d'un set donné, tie-break dans le match, total d'aces d'un joueur, double faute d'un joueur.
- **Basketball** : vainqueur (1/2, prolongations incluses), handicap (ligne), total de points over/under (match, quart-temps), vainqueur d'un quart-temps, total de rebonds / passes décisives / points d'un joueur, pair/impair.
- **Handball** : vainqueur (1X2 avec match nul), double chance, total de buts over/under, handicap, total buts par mi-temps, BTTS.
- **Volleyball** : vainqueur du match (1/2), handicap de sets, total de sets over/under (2.5, 3.5, 4.5), handicap de points, vainqueur d'une manche.
- **Rugby** : vainqueur (1X2), double chance, total de points over/under, handicap, vainqueur avec marge de points, total d'essais over/under, pair/impair.

Le collecteur de cotes doit **lire les marchés réellement offerts** par le flux de cotes pour chaque événement (pas une liste figée) et les mapper vers ce catalogue ; un marché non mappable est ignoré (jamais deviné).

## 4. Architecture multi-agents

Pipeline déterministe orchestré par le workflow, **toute I/O (HTTP, fichiers, appels LLM) dans des `@workflows.activity`** :

1. **`collecter_cotes_bookmakers`** (activity, une exécution par bookmaker en parallèle via `workflows.execute_activities_in_parallel`) : récupère le catalogue d'événements + cotes des deux bookmakers pour les 6 sports, filtre les événements dont le coup d'envoi ≥ `workflow.now() + horizon_minutes`, normalise via le catalogue de marchés, retourne pour chaque événement/marché/sélection : `{bookmaker, sport, competition, match, kickoff, market, selection, odds}`. Caching disque (`data/sports/...`), rate limiting (`@activity(rate_limit=...)`), retries bornés, **dégradation gracieuse** : si un bookmaker est indisponible, l'autre suffit ; si les deux le sont, sortie « aucune donnée de cotes ».
2. **`collecter_stats_sport`** (activity par sport, en parallèle) : rassemble les statistiques par événement (forme récente, xG/possession, confrontations directes, absences/blessures/suspensions, compositions probables, fatigue/voyage, surface (tennis), motivation/enjeu, historique H2H, etc.) depuis les sources du §5. Toute statistique manquante est marquée `null` avec `evidence_level` (high/medium/low) — **jamais de valeur inventée**.
3. **`analyser_match_agent`** (activity LLM par match, parallélisable) : agent analyste **spécialisé par sport** (6 personas : football, tennis, basketball, handball, volleyball, rugby), appelé via `mistralai.workflows.plugins.mistralai` (`mistralai_chat_complete` ou `chat_parse_to_model` pour une sortie Pydantic structurée). Entrée : cotes normalisées du match + stats + catalogue des marchés. Sortie structurée : pour chaque marché pertinent, liste des sélections scorées `{market, selection, proba_estimee, confiance, rationale, evidence_level}`. Règles : ne scorer que les sélections avec **assez de données** (`evidence_level ≥ medium`) ; sinon marquer `insufficient_data` ; jamais de probabilité sans justification ; temperature basse (≤ 0,3).
4. **`selectionner_legs_agent`** (activity LLM d'agrégation) : à partir des legs scorés de tous les matchs, applique les filtres : `kickoff ≥ now + horizon`, `proba_estimee ≥ min_proba_leg`, `edge = proba_estimee − (1/odds)/(1−marge) ≥ min_edge`, dédoublonne par (match, market, selection). Trie par edge décroissant puis proba estimée. **Aucun tirage aléatoire** : le tri est déterministe (seed optionnel via `workflow.random()` uniquement pour la sélection de variantes de combinés, jamais pour le choix des legs eux-mêmes).
5. **`optimiser_combines`** (activity déterministe, pur Python) : construit les combinés — **mono-bookmaker par construction** (on partitionne les legs par bookmaker, on optimise par bookmaker) — en ciblant la bande de côte combinée `[cote_min, cote_max]` autour de la cible (défaut 5,0 ± 0,5) : recherche gloutonne / programmation dynamique sur le produit des cotes avec contraintes `max_legs` (défaut 4), **au maximum un leg par match** (anti-corrélation), `proba_combinee = produit des proba_estimee ≥ min_proba_combinee`. Produit `nb_combines` (défaut 3) combinés diversifiés par bookmaker. Calcule pour chaque combiné : `cote_combinee`, `proba_estimee`, `proba_implicite`, `edge`, `esperance`, `mise_kelly = bankroll * kelly_fraction * (edge_net / (cote−1))` bornée.
6. **`valider_et_rediger`** (activity LLM + contrôles déterministes) : agent validateur qui revérifie toutes les contraintes (§6), puis rédige un commentaire d'analyse en français (4–8 phrases) qui **rappelle systématiquement** que les probabilités sont des estimations, qu'aucun gain n'est garanti, et conclut par l'avertissement jeu responsable. Les contrôles déterministes (mono-bookmaker, horizon, bande de côte, seuils, un leg max par match) sont aussi testés unitairement hors LLM.

Workflow : `collecter_cotes_bookmakers` → `collecter_stats_sport` → `analyser_match_agent` (par match, parallèle) → `selectionner_legs_agent` → `optimiser_combines` → `valider_et_rediger` → sortie. Le code du workflow reste **déterministe** : `workflow.now()` pour l'horloge, aucune I/O hors activités, pas d'import `temporalio` direct, pas de client `Mistral` brut en module (utiliser `get_mistral_client()` dans l'activity, ou les activités plugin).

## 5. Sources de données et faisabilité (à documenter dans le code et le README)

- **Cotes Winamax / Unibet France** : il n'existe pas d'API publique officielle et documentée de ces deux bookmakers pour les cotes en temps réel. Stratégie exigée : (a) source canonique = **API de cotes licenciée** (ex. The Odds API ou équivalent) couvrant les bookmakers FR, avec table de mapping des codes bookmaker (`winamax`, `unibet`) et des marchés vers les labels FR du §3 ; (b) alternative : scraping des pages publiques des deux sites **uniquement** si conforme à leurs CGU/robots.txt, avec rate limiting strict, cache, et arrêt gracieux. Jamais de credential en dur : secrets via variables d'environnement / secrets runtime du workflow / connecteur workspace. Toute récupération de cotes vit dans une activity avec timeout, retries (`retry_policy_max_attempts` faible), et heartbeat si longue.
- **Statistiques sportives** (par sport, fetchers dédiés en activities avec cache + chaîne de secours, comme `lotagent.fetcher`) : football : football-data.co.uk (CSV gratuits), Understat/xG, API-Football (clé) ; tennis : ATP/WTA/ITF, Tennis Abstract ; basketball : Basketball-Reference / API ; handball, volleyball, rugby : sites des fédérations/ligues ou agrégateurs. Chaque source a un **fallback** et, en dernier recours pour les tests, des **fixtures synthétiques** embarquées (`apps/worker/tests/fixtures/`). Si les stats d'un match sont insuffisantes, ses marchés passent en `insufficient_data`.
- Le workflow doit fonctionner **hors-ligne en test** (aucun accès réseau dans les tests, comme la suite existante).

## 6. Schémas d'entrée / sortie (Pydantic, entrypoint à un seul paramètre modèle)

Entrée `ProposerCombinesInput` :

```python
sports: list[Literal["football","tennis","basketball","handball","volleyball","rugby"]] = tous
bookmakers: list[Literal["winamax_fr","unibet_fr"]] = ["winamax_fr","unibet_fr"]
horizon_minutes: int = 60            # ge=60 : coup d'envoi à ≥ 1 h
cote_cible: float = 5.0 ; cote_min: float = 4.5 ; cote_max: float = 5.5
nb_combines: int = 3  (1..10)
max_legs: int = 4  (2..8)
min_proba_leg: float = 0.60  (0.5..0.95)
min_proba_combinee: float = 0.50
min_edge: float = 0.05
marge_bookmaker: float = 0.05
bankroll: float = 100.0 ; kelly_fraction: float = 0.25
nb_matchs_max: int = 40            # plafond de matchs analysés par run
modele: str = "mistral-large-latest"
dry_run: bool = True               # convention dry-run : pas de sortie "actionnable" sans validation
avec_commentaire_llm: bool = True
```

Sortie `ProposerCombinesOutput` : métadonnées d'exécution (`execute_le`, `horizon_applique`, `nb_matchs_analyses`, `sources` utilisées par leg avec `evidence_level`), `combines: list[Combine]` où `Combine = {bookmaker, legs: list[Leg], cote_combinee, proba_estimee, proba_implicite, edge, esperance, mise_suggeree, kelly_fraction}` et `Leg = {sport, competition, match, kickoff, bookmaker, market, selection, odds, proba_estimee, proba_implicite, edge, confiance, rationale, evidence_level, source}`, `aucun_combine: bool` + `raison` si aucun, `commentaire_llm`, `avertissement` (obligatoire, §2.4).

## 7. Fichiers à créer (dans ce dépôt)

```
apps/worker/src/worker/workflows/proposer_combines.py     # workflow proposer-combines (découverte auto)
apps/worker/src/worker/sports/__init__.py
apps/worker/src/worker/sports/models.py                    # schémas Pydantic (input/output/leg/combine)
apps/worker/src/worker/sports/markets.py                   # catalogue marchés + mapping winamax_fr/unibet_fr
apps/worker/src/worker/sports/sources_odds.py             # fetchers de cotes (activity) + cache + fallback
apps/worker/src/worker/sports/sources_stats.py             # fetchers stats par sport + fixtures
apps/worker/src/worker/sports/agents.py                    # activités LLM (analyse par sport, sélection, validation/rédaction)
apps/worker/src/worker/sports/optimizer.py               # construction déterministe des combinés (mono-book, bande de côte, Kelly)
apps/worker/tests/test_proposer_combines.py               # tests hors-ligne, fixtures synthétiques, create_test_worker
apps/worker/tests/fixtures/                                # cotes/stats synthétiques JSON
```

Mise à jour du `README.md` (nouvelle section « Workflow proposer-combines » : entrée JSON exemple, sortie, pipeline, avertissement) et éventuellement `docs/methodes-sports.md` (méthodologie d'estimation des probabilités, limites, politique de rétention des marchés après backtest walk-forward, comme `docs/methodes.md`).

## 8. Déclenchement à la demande

Le workflow doit être lançable **dès qu'on l'appelle** (pas de schedule obligatoire) : run à la demande via AI Studio, `client.workflows.*` (Python SDK) ou MCP, exactement comme `proposer-grilles` (voir README §« Agent Mistral »). Optionnel : webhook trigger idempotent (voir `references/triggers.md`) qui ne fait que dispatcher une exécution à la demande. Aucun schedule ne doit bloquer ou retarder un run manuel. Le déploiement se fait en *managed deployment* depuis ce dépôt (contexte `.`, `deploy/docker/Dockerfile.worker`, worker découvert via `discover_all_workflows_in_package("worker.workflows")` — aucune liste d'enregistrement à modifier).

## 9. Tests, lint et qualité (obligatoires avant de déclarer terminé)

- Tests hors-ligne sans réseau ni clé API (`apps/worker/tests/test_proposer_combines.py`) : découverte du workflow et nom `proposer-combines` ; validation Pydantic de l'entrée (`horizon_minutes < 60` rejeté, etc.) ; **contrainte mono-bookmaker** ; **filtre horizon** (kickoff < now+60 exclu) ; **bande de côte** (cote combinée dans [4.5, 5.5]) ; **un leg max par match** ; **déterminisme** (mêmes fixtures → mêmes combinés) ; aucun leg sans `rationale` non vide ; `avertissement` toujours présent ; appels LLM mockés/désactivés (`avec_commentaire_llm=False`, agents LLM remplacés par fixtures en test).
- Lancer : `python -m pytest apps/worker/tests -v`, `python -m unittest discover -s tests -t .`, le quick-test `python ../../.agents/skills/capability-workflows/scripts/test_workflow.py <fichier> --input '{...}' --timeout 15` depuis `apps/worker`, et les règles de lint `.agents/skills/capability-workflows/scripts/linting/rules/` (déterminisme, imports, I/O, structure). Voir SKILL.md §« Test & lint before done ».
- Le code du workflow doit passer le sandbox de déterminisme (toute I/O en activity ; `workflow.now()` ; pas d'import `temporalio` ; client Mistral via plugin uniquement dans les activities).

## 10. Critères d'acceptation

1. `proposer-combines` découvert par le worker, runnable à la demande avec l'entrée JSON du §6.
2. Sortie conforme au schéma §6, avec pour chaque combiné : un seul bookmaker, cote combinée dans la bande cible autour de 5, proba estimée combinée ≥ seuil, chaque leg justifié (rationale + evidence + source), mise Kelly fractionnée, avertissement jeu responsable présent.
3. Aucun match à moins de `horizon_minutes` (≥ 60) ; si aucun combiné ne passe les filtres → `aucun_combine=true` avec raison, jamais de sélection au hasard.
4. Toute I/O en activities ; déterminisme respecté ; tests hors-ligne + lint + quick-test passent.
5. README et docs à jour, avec la mise en garde statistique du §2 (aucune garantie de gain, probabilités = estimations).
