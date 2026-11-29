# Méthodologie d'estimation des probabilités — workflow `proposer-combines`

Ce document décrit comment le workflow `proposer-combines` estime des probabilités sur des
événements sportifs, ses **limites fondamentales**, et la politique de rétention des marchés
après backtest walk-forward (sur le modèle de [docs/methodes.md](methodes.md)).

## 1. Vérité statistique fondamentale : aucune garantie de gain

- Une **cote combinée de 5,0 implique une probabilité implicite d'environ 20 %** (avant marge du
  bookmaker ; avec une marge estimée de 5 %, la probabilité implicite « hors marge » est
  `(1/5,0)/(1−0,05) ≈ 21 %`). Une « vraie » probabilité > 50 % à cette côte serait une **erreur de
  pricing** du bookmaker, qui ne persiste pas : les cotes s'ajustent.
- **Aucun système ne garantit une probabilité réelle > 50 % sur un combiné à côte ~5.** Le
  workflow **estime** des probabilités (modèle LLM + statistiques) et ne **filtre** que sur ces
  estimations ; il ne présente jamais une probabilité comme garantie et ne promet aucun gain.
- Le critère « probabilité > 50 % » s'applique uniquement comme **seuil de filtrage sur la
  probabilité estimée du combiné** (`min_proba_combinee`, défaut 0,50) et par leg
  (`min_proba_leg`, défaut 0,60). Si aucun combiné ne satisfait les critères (seuil de value
  inclus), la sortie est `aucun_combine: true` avec la raison — **jamais de combiné forcé**.
- Détection de **value** par leg : on ne retient un leg que si
  `edge = proba_estimée − proba_implicite(côte) ≥ min_edge` (défaut 0,05), avec
  `proba_implicite = (1/odds)/(1 − marge_bookmaker)` (marge estimée défaut 0,05).

## 2. Pipeline d'estimation (déterministe, toute I/O en activités)

1. **Cotes** (`worker/sports/sources_odds.py`) : une activité par bookmaker
   (`winamax_fr`, `unibet_fr`), exécutées en parallèle. Filtre des événements dont le coup
   d'envoi est ≥ `workflow.now() + horizon_minutes` (min 60). Les marchés réellement offerts par
   le flux sont mappés vers le catalogue normalisé (`worker/sports/markets.py`) ; un marché non
   mappable est **ignoré, jamais deviné**. Cache disque (`data/sports/odds/`), rate limit
   (`@activity(rate_limit=...)`), retries bornés, dégradation gracieuse (un bookmaker suffit ;
   aucun des deux → « aucune donnée de cotes »).
2. **Statistiques** (`worker/sports/sources_stats.py`) : une activité par sport, en parallèle,
   avec chaîne de secours par source (football-data.co.uk, Understat/xG, API-Football avec clé
   `API_FOOTBALL_KEY` lue dans l'activité ; tennis ATP/WTA/ITF ; basketball Basketball-Reference ;
   handball/volleyball/rugby fédérations et ligues). **Toute statistique manquante est `null`
   avec un `evidence_level` (high/medium/low) — jamais de valeur inventée.** En test, fixtures
   synthétiques (`apps/worker/tests/fixtures/`).
3. **Analyse par match** (`worker/sports/agents.py::analyser_match_agent`) : agent LLM
   **spécialisé par sport** (6 personas), température ≤ 0,3, sortie JSON validée en Pydantic.
   Ne score que les sélections avec assez de données (`evidence_level ≥ medium`), sinon
   `insufficient_data`. Chaque sélection scorée a un `rationale` explicite citant les
   statistiques utilisées — **jamais de probabilité sans justification**.
4. **Sélection des legs** (`selectionner_legs_agent`) : filtres déterministes (horizon,
   `min_proba_leg`, `min_edge`, evidence ≥ medium), dédoublonnage par `(match, market, selection)`
   (meilleur edge gardé), tri déterministe (edge décroissant puis proba décroissante).
   **Aucun tirage aléatoire** pour le choix des legs.
5. **Optimisation** (`worker/sports/optimizer.py`, pur Python) : combinés **mono-bookmaker par
   construction** (partition par bookmaker), bande de côte `[cote_min, cote_max]` autour de la
   cible, 2..`max_legs` legs, **au plus un leg par match** (anti-corrélation), produit des cotes
   dans la bande et `proba_combinee = produit des proba_estimées ≥ min_proba_combinee`. Recherche
   DFS avec élagage, déterministe (le seed éventuel, via `workflow.random()`, ne sert que pour
   ordonner des variantes strictement équivalentes, jamais pour choisir les legs).
6. **Validation et rédaction** (`valider_et_rediger`) : contrôles déterministes de toutes les
   contraintes (mono-bookmaker, horizon, bande, seuils, un leg par match, rationale non vide,
   Kelly borné) — testés unitairement hors LLM — puis commentaire en français (4–8 phrases) qui
   rappelle que les probabilités sont des **estimations**, qu'aucun gain n'est garanti, et
   conclut par l'avertissement jeu responsable.

## 3. Sizing : Kelly fractionné, jamais all-in

`mise_suggeree = bankroll * kelly_fraction * (edge_net / (cote − 1))`, avec
`edge_net = proba_estimée − proba_implicite`, **bornée à `bankroll * kelly_fraction`**
(défaut 0,25). Le workflow ne place aucun pari : la mise n'est qu'une suggestion de sizing.

## 4. Sources de cotes : faisabilité

Il n'existe pas d'API publique officielle et documentée de **Winamax** ni d'**Unibet France**
pour les cotes en temps réel.

- **(a) Source canonique** : API de cotes **licenciée** (ex. The Odds API, région `eu`)
  couvrant les bookmakers FR, avec table de mapping des codes bookmaker
  (`winamax_fr → winamax`, `unibet_fr → unibet`) et des marchés vers les labels FR du catalogue.
  La clé API se lit dans la variable d'environnement `ODDS_API_KEY` **à l'intérieur de
  l'activité** (jamais de credential en dur ; alternative : secrets runtime du workflow /
  connecteur workspace).
- **(b) Alternative** : scraping des pages publiques des deux sites, **uniquement si conforme à
  leurs CGU/robots.txt**, avec rate limiting strict, cache et arrêt gracieux.
- Toute récupération de cotes vit dans une activité (timeout, `retry_policy_max_attempts`
  faible, rate limit, cache disque). En l'absence de réseau/clé (tests hors-ligne), des
  **fixtures synthétiques** embarquées sont utilisées et aucun appel LLM n'est fait.

## 5. Politique de rétention des marchés (backtest walk-forward)

Comme pour `lotagent` (voir [docs/methodes.md](methodes.md)) : un marché n'est conservé dans le
catalogue actif que s'il se comporte, en **backtest walk-forward** (entraînement strictement sur
les matchs passés, évaluation sur les suivants), au moins aussi bien que la baseline « cote
implicite seule » en termes d'edge réalisé — sinon il est retiré ou rétrogradé. Les marchés
spéculatifs (joueur buteur, score exact, marges) demandent un volume de données plus élevé avant
d'être éligibles : en dessous, leurs sélections passent en `insufficient_data`.

## 6. Jeu responsable (obligatoire dans chaque sortie)

Champ `avertissement` toujours non vide : les paris sportifs comportent un **risque de perte
totale de la mise** ; les performances passées et les estimations ne préjugent pas des résultats
futurs ; **18+** ; ne miser que ce que l'on peut perdre ; aide :
[joueurs-info-service.fr](https://www.joueurs-info-service.fr) — **09 74 75 13 13**.
Aucune donnée personnelle de compte bookmaker n'est utilisée et aucun pari réel n'est placé
automatiquement : le workflow produit une **proposition lisible par un humain**.
