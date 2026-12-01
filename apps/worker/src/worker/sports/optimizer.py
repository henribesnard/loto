"""Construction déterministe des combinés (pur Python, aucun I/O).

Règles implémentées ici (testées unitairement hors LLM) :
- filtres sur les legs : coup d'envoi >= now + horizon_minutes, proba_estimee >= min_proba_leg,
  edge = proba_estimee - (1/odds)/(1 - marge_bookmaker) >= min_edge, evidence_level >= medium,
  pas de sélection `insufficient_data` ;
- dédoublonnage par (match, market, selection) en gardant le meilleur edge, puis tri déterministe
  (edge décroissant, puis proba estimée décroissante) — **aucun tirage aléatoire** pour le
  choix des legs ;
- combinés **mono-bookmaker par construction** (partition des legs par bookmaker), bande de côte
  [cote_min, cote_max] autour de la cote cible, 2..max_legs legs, **au maximum un leg par match**
  (anti-corrélation), proba_combinee = produit des proba_estimee >= min_proba_combinee ;
- sizing **Kelly fractionné** : mise = bankroll * kelly_fraction * (edge_net / (cote - 1)), bornée
  à bankroll * kelly_fraction (jamais all-in).

Honnêteté statistique : les probabilités sont des **estimations** (modèle + stats). Une côte
combinée de ~5 implique ~20 % de probabilité implicite ; aucune probabilité affichée n'est une
garantie de gain.
"""

import random
from datetime import datetime, timedelta, timezone

import mistralai.workflows as workflows


def _parse_iso(value: str) -> datetime:
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def horizon_atteint(kickoff_iso: str, now_iso: str, horizon_minutes: int) -> bool:
    """True si le coup d'envoi est à >= now + horizon_minutes."""
    return _parse_iso(kickoff_iso) >= _parse_iso(now_iso) + timedelta(minutes=horizon_minutes)


def proba_implicite(odds: float, marge: float) -> float:
    """Probabilité implicite d'une côte, hors marge estimée du bookmaker."""
    if odds <= 0:
        return 1.0
    # Bornée à [0, 1] : c'est une probabilité. Pour les très petites cotes
    # (ex. 1.01 avec marge 5 %), (1/odds)/(1-marge) dépasserait 1 (~1.042),
    # ce qui ferait échouer la validation Pydantic de Leg/Combine (le=1).
    return min(1.0, max(0.0, (1.0 / odds) / (1.0 - marge)))


def edge_leg(proba_estimee: float, odds: float, marge: float) -> float:
    """Edge = proba estimée - proba implicite (hors marge)."""
    return proba_estimee - proba_implicite(odds, marge)


def _leg_key(leg: dict) -> tuple:
    return (leg["match"], leg["market"], leg["selection"])


_EVIDENCE_RANK = {"low": 1, "medium": 2, "high": 3}


def filtrer_legs(
    candidats: list[dict],
    now_iso: str,
    horizon_minutes: int,
    min_proba_leg: float,
    min_edge: float,
    marge: float,
    min_evidence: str = "medium",
) -> list[dict]:
    """Filtres déterministes sur les legs candidats (horizon, proba, edge, evidence)."""
    min_rank = _EVIDENCE_RANK.get(min_evidence, 2)
    out: list[dict] = []
    for c in candidats:
        if c.get("insufficient_data"):
            continue
        if _EVIDENCE_RANK.get(str(c.get("evidence_level")), 0) < min_rank:
            continue
        if not horizon_atteint(c["kickoff"], now_iso, horizon_minutes):
            continue
        p = float(c["proba_estimee"])
        if p < min_proba_leg:
            continue
        e = edge_leg(p, float(c["odds"]), marge)
        if e < min_edge:
            continue
        leg = dict(c)
        leg["proba_implicite"] = proba_implicite(float(c["odds"]), marge)
        leg["edge"] = e
        out.append(leg)
    return out


def dedup_legs(legs: list[dict]) -> list[dict]:
    """Dédoublonne par (match, market, selection) : garde le meilleur edge (puis meilleure côte)."""
    best: dict[tuple, dict] = {}
    for leg in legs:
        k = _leg_key(leg)
        cur = best.get(k)
        if cur is None or (leg["edge"], leg["odds"]) > (cur["edge"], cur["odds"]):
            best[k] = leg
    return list(best.values())


def trier_legs(legs: list[dict]) -> list[dict]:
    """Tri déterministe : edge décroissant, puis proba estimée décroissante, puis clés stables."""
    return sorted(
        legs,
        key=lambda l: (-l["edge"], -l["proba_estimee"], l["match"], l["market"], l["selection"], l["bookmaker"]),
    )


def selectionner_legs(
    candidats: list[dict],
    now_iso: str,
    horizon_minutes: int,
    min_proba_leg: float,
    min_edge: float,
    marge: float,
    min_evidence: str = "medium",
) -> list[dict]:
    """Filtre + dédoublonne + trie les legs candidats (déterministe, sans aléatoire)."""
    return trier_legs(
        dedup_legs(filtrer_legs(candidats, now_iso, horizon_minutes, min_proba_leg, min_edge, marge, min_evidence))
    )


def mise_kelly(bankroll: float, kelly_fraction: float, proba_estimee: float, cote: float, marge: float) -> float:
    """Mise Kelly fractionnée : bankroll * kelly_fraction * (edge_net / (cote - 1)), bornée."""
    edge_net = proba_estimee - proba_implicite(cote, marge)
    if edge_net <= 0 or cote <= 1.0:
        return 0.0
    mise = bankroll * kelly_fraction * (edge_net / (cote - 1.0))
    return round(min(mise, bankroll * kelly_fraction), 2)


def _search_book(
    pool: list[dict],
    cote_min: float,
    cote_max: float,
    max_legs: int,
    min_proba_combinee: float,
    max_results: int = 400,
) -> list[list[dict]]:
    """Recherche (DFS avec élagage) des sous-ensembles de legs d'un même bookmaker.

    Contraintes : 2..max_legs legs, au plus un leg par match, produit des cotes dans
    [cote_min, cote_max], produit des proba_estimee >= min_proba_combinee.
    """
    results: list[list[dict]] = []

    def dfs(start: int, chosen: list[dict], prod_odds: float, prod_p: float, matches: set) -> None:
        if len(results) >= max_results:
            return
        if len(chosen) >= 2 and cote_min <= prod_odds <= cote_max and prod_p >= min_proba_combinee:
            results.append(list(chosen))
        if len(chosen) >= max_legs:
            return
        for i in range(start, len(pool)):
            leg = pool[i]
            if leg["match"] in matches:
                continue
            new_odds = prod_odds * float(leg["odds"])
            if new_odds > cote_max:
                continue  # les cotes > 1 ne font que croître le produit
            new_p = prod_p * float(leg["proba_estimee"])
            if len(chosen) >= 1 and new_p < min_proba_combinee:
                continue  # les proba < 1 ne font que décroître le produit
            dfs(i + 1, chosen + [leg], new_odds, new_p, matches | {leg["match"]})

    dfs(0, [], 1.0, 1.0, set())
    return results


def _rank_key(combo: dict, cote_cible: float) -> tuple:
    return (
        -combo["proba_estimee"],
        abs(combo["cote_combinee"] - cote_cible),
        -combo["edge"],
        tuple(sorted((l["match"], l["market"], l["selection"]) for l in combo["legs"])),
    )


def _make_combine(bookmaker: str, legs: list[dict], params: dict) -> dict:
    marge = params["marge_bookmaker"]
    cote = 1.0
    proba = 1.0
    for leg in legs:
        cote *= float(leg["odds"])
        proba *= float(leg["proba_estimee"])
    cote = round(cote, 2)
    p_imp = proba_implicite(cote, marge)
    edge = proba - p_imp
    return {
        "bookmaker": bookmaker,
        "legs": legs,
        "cote_combinee": cote,
        "proba_estimee": proba,
        "proba_implicite": p_imp,
        "edge": edge,
        "esperance": proba * cote - 1.0,  # espérance nette/unité selon les estimations (pas une garantie)
        "mise_suggeree": mise_kelly(params["bankroll"], params["kelly_fraction"], proba, cote, marge),
        "kelly_fraction": params["kelly_fraction"],
    }


def construire_combines(legs: list[dict], params: dict) -> list[dict]:
    """Construit jusqu'à nb_combines combinés mono-bookmaker, diversifiés par bookmaker.

    Déterministe : aucun aléatoire pour le choix des legs ; `seed` (optionnel) ne sert que
    pour ordonner des variantes de combinés strictement équivalentes.
    """
    cote_min = params["cote_min"]
    cote_max = params["cote_max"]
    cote_cible = params["cote_cible"]
    nb_combines = params["nb_combines"]
    max_legs = params["max_legs"]
    min_proba_combinee = params["min_proba_combinee"]
    seed = params.get("seed")

    by_book: dict[str, list[dict]] = {}
    for leg in legs:
        by_book.setdefault(leg["bookmaker"], []).append(leg)

    per_book: dict[str, list[dict]] = {}
    for book in sorted(by_book):
        pool = trier_legs(by_book[book])
        combos = [_make_combine(book, c, params) for c in _search_book(pool, cote_min, cote_max, max_legs, min_proba_combinee)]
        combos.sort(key=lambda c: _rank_key(c, cote_cible))
        if seed is not None and combos:
            rng = random.Random(seed)
            grouped: list[list[dict]] = []
            for combo in combos:
                k = _rank_key(combo, cote_cible)[:3]
                if grouped and _rank_key(grouped[-1][0], cote_cible)[:3] == k:
                    grouped[-1].append(combo)
                else:
                    grouped.append([combo])
            for g in grouped:
                if len(g) > 1:
                    rng.shuffle(g)
            combos = [c for g in grouped for c in g]
        # diversification : deux combinés retenus ne peuvent pas partager exactement les mêmes legs
        chosen: list[dict] = []
        for combo in combos:
            combo_keys = frozenset((l["match"], l["market"], l["selection"]) for l in combo["legs"])
            if any(frozenset((l["match"], l["market"], l["selection"]) for l in c["legs"]) == combo_keys for c in chosen):
                continue
            chosen.append(combo)
            if len(chosen) >= nb_combines:
                break
        per_book[book] = chosen

    # diversification par bookmaker : round-robin entre les bookmakers
    out: list[dict] = []
    books = [b for b in sorted(per_book) if per_book[b]]
    i = 0
    while len(out) < nb_combines and any(per_book[b] for b in books):
        b = books[i % len(books)]
        i += 1
        if per_book[b]:
            out.append(per_book[b].pop(0))
    return out[:nb_combines]


def valider_combine(combo: dict, params: dict, now_iso: str, horizon_minutes: int) -> list[str]:
    """Contrôles déterministes d'un combiné : renvoie la liste des violations (vide si OK)."""
    violations: list[str] = []
    legs = combo["legs"]
    if not (2 <= len(legs) <= params["max_legs"]):
        violations.append(f"nombre de legs {len(legs)} hors [2, {params['max_legs']}]")
    books = {l["bookmaker"] for l in legs}
    if len(books) != 1 or (legs and combo["bookmaker"] not in books):
        violations.append("combiné non mono-bookmaker")
    matches = [l["match"] for l in legs]
    if len(set(matches)) != len(matches):
        violations.append("plusieurs legs sur le même match (corrélation)")
    for l in legs:
        if not horizon_atteint(l["kickoff"], now_iso, horizon_minutes):
            violations.append(f"leg {l['match']} sous l'horizon ({l['kickoff']})")
        if float(l["proba_estimee"]) < params["min_proba_leg"]:
            violations.append(f"leg {l['selection']} proba_estimee < min_proba_leg")
        if float(l.get("edge", 0.0)) < params["min_edge"]:
            violations.append(f"leg {l['selection']} edge < min_edge")
        if not str(l.get("rationale", "")).strip():
            violations.append(f"leg {l['selection']} sans rationale")
        min_rank = _EVIDENCE_RANK.get(str(params.get("min_evidence", "medium")), 2)
        if _EVIDENCE_RANK.get(str(l.get("evidence_level")), 0) < min_rank:
            violations.append(f"leg {l['selection']} evidence_level insuffisant")
    cote = float(combo["cote_combinee"])
    if not (params["cote_min"] <= cote <= params["cote_max"]):
        violations.append(f"cote combinée {cote} hors [{params['cote_min']}, {params['cote_max']}]")
    if float(combo["proba_estimee"]) < params["min_proba_combinee"]:
        violations.append("proba_combinee < min_proba_combinee")
    mise = float(combo.get("mise_suggeree", 0.0))
    if mise < 0 or mise > params["bankroll"] * params["kelly_fraction"] + 1e-9:
        violations.append("mise_suggeree non bornée (Kelly fractionné dépassé)")
    return violations


@workflows.activity(start_to_close_timeout=timedelta(minutes=2), retry_policy_max_attempts=2)
async def optimiser_combines(payload: dict) -> list[dict]:
    """Activity déterministe (pur Python) : construit les combinés à partir des legs filtrés."""
    legs = payload["legs"]
    params = payload["params"]
    return construire_combines(legs, params)
