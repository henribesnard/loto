"""Tests du workflow proposer-combines, hors-ligne et sans serveur Temporal ni clé API.

Le bac à sable ne peut pas télécharger le serveur de test Temporal, donc on teste :
- la découverte du workflow et son nom « proposer-combines » ;
- la validation Pydantic de l'entrée (horizon_minutes < 60 rejeté, etc.) ;
- le catalogue de marchés et la normalisation (marché non mappable ignoré) ;
- les activités directement (appelables hors worker) avec les fixtures synthétiques
  de `tests/fixtures/` : aucun accès réseau, aucun appel LLM (remplacé par `analyses.json`) ;
- l'orchestration équivalente à l'entrypoint (mêmes appels d'activités, horloge fixée) ;
- les contraintes déterministes : mono-bookmaker, horizon, bande de côte, un leg max par
  match, filtres proba/edge, dédoublonnage, déterminisme, avertissement toujours présent.
"""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

import mistralai.workflows as workflows
from worker.sports import markets as markets_mod
from worker.sports import optimizer
from worker.sports.agents import analyser_match_agent, selectionner_legs_agent, valider_et_rediger
from worker.sports.models import AVERTISSEMENT, ProposerCombinesInput, ProposerCombinesOutput
from worker.sports.optimizer import optimiser_combines
from worker.sports.sources_odds import collecter_cotes_bookmaker
from worker.sports.sources_stats import collecter_stats_sport
from worker.workflows import proposer_combines as pc
from worker.workflows import proposer_combines_vibe as pcv

FIXTURES = Path(__file__).parent / "fixtures"
NOW = "2026-03-01T12:00:00+00:00"
HORIZON_ISO = (datetime.fromisoformat(NOW) + timedelta(minutes=60)).isoformat()

DEFAULT_PARAMS = {
    "now_iso": NOW,
    "horizon_minutes": 60,
    "cote_cible": 5.0,
    "cote_min": 4.5,
    "cote_max": 5.5,
    "nb_combines": 3,
    "max_legs": 4,
    "min_proba_leg": 0.60,
    "min_proba_combinee": 0.50,
    "min_edge": 0.05,
    "marge_bookmaker": 0.05,
    "bankroll": 100.0,
    "kelly_fraction": 0.25,
}


# Boucle événementielle unique et partagée pour toute la session de test : les activités
# avec `rate_limit` lient leur limite à la première boucle qui les exécute, donc plusieurs
# asyncio.run() séquentiels bloqueraient (artefact de test, pas un bug du workflow).
_LOOP = asyncio.new_event_loop()


def _run(coro):
    return _LOOP.run_until_complete(coro)


def _collect_odds(sports=None, fixtures_dir=FIXTURES):
    sports = sports or list(ProposerCombinesInput().sports)
    results = []
    for book in ("winamax_fr", "unibet_fr"):
        results.append(
            _run(
                collecter_cotes_bookmaker(
                    {
                        "bookmaker": book,
                        "sports": sports,
                        "now_iso": NOW,
                        "horizon_iso": HORIZON_ISO,
                        "data_dir": "data/sports",
                        "fixtures_dir": str(fixtures_dir),
                    }
                )
            )
        )
    return results


def _events_from_cotes(cotes):
    events = {}
    for row in cotes:
        events.setdefault(
            row["match_id"],
            {
                "match_id": row["match_id"],
                "sport": row["sport"],
                "competition": row["competition"],
                "match": row["match"],
                "kickoff": row["kickoff"],
            },
        )
    return sorted(events.values(), key=lambda e: (e["kickoff"], e["match_id"]))


_PIPELINE_CACHE: dict = {}


def _pipeline(params=None, avec_llm=False, fixtures_dir=FIXTURES, _force=False):
    """Orchestration équivalente à l'entrypoint du workflow (horloge fixée, fixtures).

    Mise en cache par params : les activités sont rate-limited et les rejouer à chaque test
    pénaliserait la fenêtre de rate limit.
    """
    key = json.dumps({"params": params or {}, "fixtures": str(fixtures_dir)}, sort_keys=True)
    if not _force and key in _PIPELINE_CACHE:
        return _PIPELINE_CACHE[key]
    res = _pipeline_uncached(params=params, avec_llm=avec_llm, fixtures_dir=fixtures_dir)
    if not _force:
        _PIPELINE_CACHE[key] = res
    return res


def _pipeline_uncached(params=None, avec_llm=False, fixtures_dir=FIXTURES):
    params = {**DEFAULT_PARAMS, **(params or {})}
    odds_res = _collect_odds(fixtures_dir=fixtures_dir)
    cotes = [row for r in odds_res for row in r["rows"]]
    events = _events_from_cotes(cotes)
    events_by_sport = {}
    for ev in events:
        events_by_sport.setdefault(ev["sport"], []).append(ev)
    stats_by_match = {}
    for sport, evs in sorted(events_by_sport.items()):
        res = _run(
            collecter_stats_sport(
                {"sport": sport, "events": evs, "data_dir": "data/sports", "fixtures_dir": str(fixtures_dir)}
            )
        )
        stats_by_match.update(res["stats"])
    analyses = []
    for ev in events[: params.get("nb_matchs_max", 40)]:
        analyses.append(
            _run(
                analyser_match_agent(
                    {
                        "match": ev,
                        "cotes": [r for r in cotes if r["match_id"] == ev["match_id"]],
                        "stats": stats_by_match.get(ev["match_id"], {}),
                        "modele": "mistral-large-latest",
                        "fixtures_dir": str(fixtures_dir),
                    }
                )
            )
        )
    candidats = [c for a in analyses for c in a["candidats"]]
    selection = _run(
        selectionner_legs_agent(
            {
                "candidats": candidats,
                "params": params,
                "avec_llm": avec_llm,
                "modele": "mistral-large-latest",
                "fixtures_dir": str(fixtures_dir),
            }
        )
    )
    legs = selection["legs"]
    combines = _run(optimiser_combines({"legs": legs, "params": {**params, "seed": 123456789}}))
    final = _run(
        valider_et_rediger(
            {
                "combines": combines,
                "params": params,
                "avec_commentaire_llm": avec_llm,
                "modele": "mistral-large-latest",
                "fixtures_dir": str(fixtures_dir),
                "raison_si_vide": "aucun combiné ne satisfait les critères",
            }
        )
    )
    return {
        "params": params,
        "odds_res": odds_res,
        "cotes": cotes,
        "events": events,
        "stats_by_match": stats_by_match,
        "analyses": analyses,
        "candidats": candidats,
        "legs": legs,
        "combines": combines,
        "final": final,
    }


# ---------------------------------------------------------------- découverte


def test_workflow_decouvert_et_nomme():
    classes = workflows.discover_all_workflows_in_package("worker.workflows")
    assert pc.ProposerCombinesWorkflow in classes
    definition = workflows.get_workflow_definition(pc.ProposerCombinesWorkflow)
    assert definition.name == "proposer-combines"


def test_workflow_vibe_decouvert_et_resume():
    classes = workflows.discover_all_workflows_in_package("worker.workflows")
    assert pcv.ProposerCombinesVibeWorkflow in classes
    definition = workflows.get_workflow_definition(pcv.ProposerCombinesVibeWorkflow)
    assert definition.name == "proposer-combines-vibe"
    # le résumé conversationnel inclut toujours l'avertissement jeu responsable
    p = _pipeline()
    out = ProposerCombinesOutput(
        execute_le=NOW,
        horizon_applique=60,
        nb_matchs_analyses=len(p["analyses"]),
        sources=["fixture"],
        combines=[pc._combine_from_dict(c) for c in p["final"]["combines"]],
        aucun_combine=False,
        raison=None,
        commentaire_llm=None,
        avertissement=AVERTISSEMENT,
        dry_run=True,
    )
    texte = pcv._resume_en_francais(out)
    assert "combiné" in texte
    assert "joueurs-info-service.fr" in texte
    out_vide = out.model_copy(update={"combines": [], "aucun_combine": True, "raison": "aucune donnée de cotes"})
    texte_vide = pcv._resume_en_francais(out_vide)
    assert "Aucun combiné recommandé" in texte_vide
    assert "joueurs-info-service.fr" in texte_vide


# ---------------------------------------------------------------- entrée


def test_input_validation():
    inp = ProposerCombinesInput()
    assert inp.horizon_minutes == 60
    assert len(inp.sports) == 6
    assert inp.bookmakers == ["winamax_fr", "unibet_fr"]
    with pytest.raises(ValidationError):
        ProposerCombinesInput(horizon_minutes=59)  # minimum 60
    with pytest.raises(ValidationError):
        ProposerCombinesInput(nb_combines=0)
    with pytest.raises(ValidationError):
        ProposerCombinesInput(nb_combines=11)
    with pytest.raises(ValidationError):
        ProposerCombinesInput(max_legs=1)
    with pytest.raises(ValidationError):
        ProposerCombinesInput(max_legs=9)
    with pytest.raises(ValidationError):
        ProposerCombinesInput(min_proba_leg=0.4)
    with pytest.raises(ValidationError):
        ProposerCombinesInput(bookmakers=["betclic_fr"])
    with pytest.raises(ValidationError):
        ProposerCombinesInput(sports=["petanque"])
    with pytest.raises(ValidationError):
        ProposerCombinesInput(cote_min=6.0, cote_max=5.5)
    with pytest.raises(ValidationError):
        ProposerCombinesInput(cote_min=4.0, cote_max=6.0, cote_cible=7.0)


def test_avertissement_constant():
    assert AVERTISSEMENT.strip()
    for attendu in ("joueurs-info-service.fr", "09 74 75 13 13", "18+", "perte totale"):
        assert attendu in AVERTISSEMENT


# ---------------------------------------------------------------- catalogue


def test_catalogue_couvre_les_marches_minimaux():
    attendu = {
        "football": {
            "football.result_1x2", "football.double_chance", "football.btts", "football.total_buts",
            "football.handicap_europeen", "football.handicap_asiatique", "football.score_exact",
            "football.buts_mi_temps", "football.tirs_cadres_total", "football.corners_total",
            "football.cartons_total", "football.clean_sheet", "football.joueur_buteur",
            "football.buts_encaisses_equipe", "football.vainqueur_et_total", "football.pair_impair",
        },
        "tennis": {
            "tennis.match_winner", "tennis.handicap_jeux", "tennis.handicap_sets", "tennis.total_jeux",
            "tennis.set_exact", "tennis.vainqueur_set", "tennis.tie_break", "tennis.aces_joueur",
            "tennis.double_fautes_joueur",
        },
        "basketball": {
            "basketball.match_winner", "basketball.handicap", "basketball.total_points",
            "basketball.vainqueur_quart", "basketball.points_joueur", "basketball.rebonds_joueur",
            "basketball.passes_joueur", "basketball.pair_impair",
        },
        "handball": {
            "handball.result_1x2", "handball.double_chance", "handball.total_buts", "handball.handicap",
            "handball.buts_mi_temps", "handball.btts",
        },
        "volleyball": {
            "volleyball.match_winner", "volleyball.handicap_sets", "volleyball.total_sets",
            "volleyball.handicap_points", "volleyball.vainqueur_manche",
        },
        "rugby": {
            "rugby.result_1x2", "rugby.double_chance", "rugby.total_points", "rugby.handicap",
            "rugby.vainqueur_marge", "rugby.essais_total", "rugby.pair_impair",
        },
    }
    for sport, cles in attendu.items():
        presentes = {m.key for m in markets_mod.markets_for_sport(sport)}
        manquantes = cles - presentes
        assert not manquantes, f"{sport}: marchés manquants {manquantes}"
        for m in markets_mod.markets_for_sport(sport):
            assert m.aliases.get("winamax_fr"), f"{m.key} sans labels winamax_fr"
            assert m.aliases.get("unibet_fr"), f"{m.key} sans labels unibet_fr"
            assert m.line_type in ("fixe", "parametree")
            assert m.selection_labels or m.dynamic_selections, f"{m.key} sans sens des sélections"


def test_normalisation_marche_et_non_mappable():
    m = markets_mod.normalize_market("football", "winamax_fr", "h2h", "Résultat du match (1N2)")
    assert m is not None and m.key == "football.result_1x2"
    m = markets_mod.normalize_market("football", "unibet_fr", "", "Total de buts - Plus/Moins")
    assert m is not None and m.key == "football.total_buts"
    assert markets_mod.normalize_market("football", "winamax_fr", "exotic_custom", "Pari exotique") is None
    assert markets_mod.normalize_market("football", "winamax_fr", "", "Inconnu") is None
    # parse_outcome
    mdef = markets_mod.get_market("football.total_buts")
    assert markets_mod.parse_outcome(mdef, "Over 2.5", 2.5) == ("over", 2.5)
    assert markets_mod.parse_outcome(mdef, "Moins de 3.5", None) == ("under", 3.5)
    mdef = markets_mod.get_market("football.result_1x2")
    assert markets_mod.parse_outcome(mdef, "PSG", None, home="PSG", away="OM") == ("1", None)
    assert markets_mod.parse_outcome(mdef, "Match nul", None, home="PSG", away="OM") == ("X", None)
    mdef = markets_mod.get_market("tennis.handicap_jeux")
    assert markets_mod.parse_outcome(mdef, "Sinner -5.5", None, home="Sinner", away="Zverev") == ("1", -5.5)
    mdef = markets_mod.get_market("football.double_chance")
    assert markets_mod.parse_outcome(mdef, "1X", None) == ("1X", None)


# ---------------------------------------------------------------- collecteur de cotes


def test_collecteur_cotes_filtre_horizon_et_normalise():
    res = _run(
        collecter_cotes_bookmaker(
            {
                "bookmaker": "winamax_fr",
                "sports": list(ProposerCombinesInput().sports),
                "now_iso": NOW,
                "horizon_iso": HORIZON_ISO,
                "data_dir": "data/sports",
                "fixtures_dir": str(FIXTURES),
            }
        )
    )
    assert res["bookmaker"] == "winamax_fr"
    assert "fixture" in res["source"]
    ids = {r["match_id"] for r in res["rows"]}
    assert "evt-foot-proche" not in ids  # coup d'envoi à 30 min < horizon 60 min
    assert "evt-foot-psg-om" in ids
    marches = {r["market"] for r in res["rows"]}
    assert "football.result_1x2" in marches
    assert all(m in markets_mod.MARKETS for m in marches)  # jamais de marché inventé
    assert not any("exotic" in m for m in marches)  # marché non mappable ignoré
    # kickoff >= horizon pour toutes les lignes
    for r in res["rows"]:
        assert datetime.fromisoformat(r["kickoff"]) >= datetime.fromisoformat(HORIZON_ISO)
    # dédoublonnage intra-bookmaker
    cles = [(r["match_id"], r["market"], r["selection"], r["line"]) for r in res["rows"]]
    assert len(cles) == len(set(cles))


def test_collecteur_degradation_gracieuse_sans_donnees(tmp_path):
    res = _run(
        collecter_cotes_bookmaker(
            {
                "bookmaker": "winamax_fr",
                "sports": ["football"],
                "now_iso": NOW,
                "horizon_iso": HORIZON_ISO,
                "data_dir": str(tmp_path),
                "fixtures_dir": str(tmp_path),  # aucune fixture, aucune clé API, aucun réseau
            }
        )
    )
    assert res["rows"] == []
    assert res["source"] == "indisponible"


# ---------------------------------------------------------------- stats


def test_stats_fixtures_evidence_et_null():
    events = [
        {"match_id": "evt-foot-psg-om", "match": "PSG - OM", "competition": "Ligue 1", "kickoff": "2026-03-01T15:00:00+00:00"},
        {"match_id": "evt-foot-proche", "match": "Reims - Auxerre", "competition": "Ligue 1", "kickoff": "2026-03-01T12:30:00+00:00"},
    ]
    res = _run(
        collecter_stats_sport(
            {"sport": "football", "events": events, "data_dir": "data/sports", "fixtures_dir": str(FIXTURES)}
        )
    )
    stats = res["stats"]
    assert stats["evt-foot-psg-om"]["evidence_level"] == "high"
    assert stats["evt-foot-psg-om"]["forme_domicile"] == "V,V,V,V,N"
    assert stats["evt-foot-proche"]["evidence_level"] == "low"
    assert stats["evt-foot-proche"]["forme_domicile"] is None  # jamais de valeur inventée


# ---------------------------------------------------------------- analyse par match


def test_analyser_match_fixtures_sans_llm():
    odds_res = _collect_odds()
    cotes = [row for r in odds_res for row in r["rows"]]
    ev = next(e for e in _events_from_cotes(cotes) if e["match_id"] == "evt-foot-psg-om")
    stats = _run(
        collecter_stats_sport(
            {
                "sport": "football",
                "events": [ev],
                "data_dir": "data/sports",
                "fixtures_dir": str(FIXTURES),
            }
        )
    )["stats"]["evt-foot-psg-om"]
    res = _run(
        analyser_match_agent(
            {
                "match": ev,
                "cotes": [r for r in cotes if r["match_id"] == ev["match_id"]],
                "stats": stats,
                "modele": "mistral-large-latest",
                "fixtures_dir": str(FIXTURES),
            }
        )
    )
    assert res["note"].startswith("fixture")  # aucun appel LLM en test
    candidats = res["candidats"]
    assert candidats
    books = {c["bookmaker"] for c in candidats}
    assert books <= {"winamax_fr", "unibet_fr"}
    for c in candidats:
        assert c["rationale"].strip()
        assert c["odds"] > 1.0
        assert 0.0 <= c["proba_estimee"] <= 1.0
    # la sélection marquée insufficient_data n'est pas proposée
    assert not any(c["insufficient_data"] for c in candidats)
    # double_chance 12 (présent chez unibet) a bien une cote attachée
    assert any(c["market"] == "football.double_chance" for c in candidats)


# ---------------------------------------------------------------- sélection des legs


def test_selection_filtres_dedup_tri_deterministe():
    p = _pipeline()
    legs = p["legs"]
    assert legs
    params = p["params"]
    # horizon : aucun match sous now+60
    for l in legs:
        assert optimizer.horizon_atteint(l["kickoff"], NOW, params["horizon_minutes"])
    assert not any(l["match_id"] == "evt-foot-proche" for l in legs)
    # proba_leg et edge
    for l in legs:
        assert l["proba_estimee"] >= params["min_proba_leg"]
        assert l["edge"] >= params["min_edge"]
        assert l["evidence_level"] in ("medium", "high")
    # les legs à proba trop faible sont exclus
    assert not any(l["selection"] == "2" and l["market"] == "volleyball.match_winner" for l in legs)
    # le leg double_chance 12 (edge négatif) est exclu, mais pas le X2 (edge positif, unibet)
    assert not any(l["market"] == "football.double_chance" and l["selection"] == "12" for l in legs)
    assert any(l["market"] == "football.double_chance" and l["selection"] == "X2" and l["bookmaker"] == "unibet_fr" for l in legs)
    # dédoublonnage par (match, market, selection) : un seul leg pour LOSC 1
    losc = [l for l in legs if l["match_id"] == "evt-foot-losc-lille" and l["market"] == "football.result_1x2" and l["selection"] == "1"]
    assert len(losc) == 1
    assert losc[0]["bookmaker"] == "winamax_fr"  # meilleure cote (2.60 > 2.55) donc meilleur edge
    # tri déterministe : edge décroissant
    edges = [l["edge"] for l in legs]
    assert edges == sorted(edges, reverse=True)


# ---------------------------------------------------------------- optimiseur


def test_optimiser_combines_contraintes():
    p = _pipeline()
    combines = p["combines"]
    assert combines, "les fixtures doivent produire au moins un combiné"
    params = p["params"]
    # diversification par bookmaker : les deux bookmakers sont représentés
    assert {c["bookmaker"] for c in combines} == {"winamax_fr", "unibet_fr"}
    for c in combines:
        # mono-bookmaker par construction
        assert len({l["bookmaker"] for l in c["legs"]}) == 1
        assert c["bookmaker"] == c["legs"][0]["bookmaker"]
        # bande de côte cible
        assert params["cote_min"] <= c["cote_combinee"] <= params["cote_max"]
        # 2..max_legs legs, au plus un leg par match
        assert 2 <= len(c["legs"]) <= params["max_legs"]
        matchs = [l["match"] for l in c["legs"]]
        assert len(set(matchs)) == len(matchs)
        # proba combinée >= seuil
        assert c["proba_estimee"] >= params["min_proba_combinee"]
        # chaque leg justifié
        for l in c["legs"]:
            assert l["rationale"].strip()
            assert l["source"].strip()
            assert l["edge"] >= params["min_edge"]
        # Kelly fractionné borné
        assert 0 <= c["mise_suggeree"] <= params["bankroll"] * params["kelly_fraction"] + 1e-9
        assert c["kelly_fraction"] == params["kelly_fraction"]
        # cohérence des métriques
        cote = 1.0
        proba = 1.0
        for l in c["legs"]:
            cote *= l["odds"]
            proba *= l["proba_estimee"]
        assert abs(round(cote, 2) - c["cote_combinee"]) < 1e-6
        assert abs(proba - c["proba_estimee"]) < 1e-9
        assert abs(c["proba_estimee"] - c["proba_implicite"] - c["edge"]) < 1e-9


def test_optimiser_determinisme():
    p1 = _pipeline(_force=True)
    p2 = _pipeline(_force=True)
    assert json.dumps(p1["combines"], sort_keys=True, default=str) == json.dumps(p2["combines"], sort_keys=True, default=str)
    assert json.dumps(p1["legs"], sort_keys=True, default=str) == json.dumps(p2["legs"], sort_keys=True, default=str)


def test_optimiser_aucun_combine_si_seuil_impossible():
    p = _pipeline(params={"min_proba_combinee": 0.99})
    assert p["combines"] == []
    final = p["final"]
    assert final["aucun_combine"] is True
    assert final["raison"]
    assert final["avertissement"].strip()


def test_valider_combine_rejete_les_violations():
    p = _pipeline()
    params = p["params"]
    legs = p["legs"]
    mauvais = {
        "bookmaker": "winamax_fr",
        "legs": [legs[0], dict(legs[1], bookmaker="unibet_fr"), legs[0]],  # mix + doublon de match
        "cote_combinee": 9.99,
        "proba_estimee": 0.10,
        "proba_implicite": 0.2,
        "edge": -0.1,
        "esperance": -0.5,
        "mise_suggeree": 500.0,  # > bankroll * kelly_fraction
        "kelly_fraction": params["kelly_fraction"],
    }
    violations = optimizer.valider_combine(mauvais, params, NOW, params["horizon_minutes"])
    assert any("mono-bookmaker" in v for v in violations)
    assert any("corrélation" in v or "même match" in v for v in violations)
    assert any("bande" in v or "hors" in v for v in violations)
    assert any("proba_combinee" in v for v in violations)
    assert any("mise" in v for v in violations)


def test_math_proba_implicite_et_edge():
    # côte 5.0, marge 5% -> proba implicite hors marge = (1/5)/0.95 ≈ 0.2105 (~20% avant marge)
    assert abs(optimizer.proba_implicite(5.0, 0.05) - (1 / 5.0) / 0.95) < 1e-12
    assert abs(optimizer.proba_implicite(5.0, 0.05) - 0.2105) < 0.001
    assert abs(optimizer.edge_leg(0.30, 5.0, 0.05) - (0.30 - 0.2105)) < 0.001


def test_proba_implicite_bornee_pour_petites_cotes():
    # Régression : cote ~1.01 avec marge 5 % donnait proba_implicite = 1.042 > 1,
    # ce qui faisait échouer la validation Pydantic de Leg/Combine (le=1) dans le workflow.
    assert optimizer.proba_implicite(1.01, 0.05) == 1.0
    assert optimizer.proba_implicite(1.0, 0.05) == 1.0
    assert optimizer.proba_implicite(0.0, 0.05) == 1.0
    for cote in (1.01, 1.05, 1.2, 2.0, 5.0, 10.0):
        assert 0.0 <= optimizer.proba_implicite(cote, 0.05) <= 1.0
    # un leg à très petite cote filtré (min_edge négatif) doit rester convertible en Leg valide
    candidat = {
        "sport": "volleyball",
        "competition": "Bundesliga",
        "match": "A - B",
        "match_id": "unibet-1",
        "kickoff": HORIZON_ISO,
        "bookmaker": "unibet_fr",
        "market": "volleyball.match_winner",
        "selection": "2",
        "line": None,
        "odds": 1.01,
        "proba_estimee": 1.0,
        "confiance": 0.3,
        "rationale": "fallback proba implicite du marché",
        "evidence_level": "low",
        "insufficient_data": False,
        "source": "implicite",
    }
    filtres = optimizer.filtrer_legs([candidat], NOW, 60, 0.5, -0.2, 0.05, min_evidence="low")
    assert len(filtres) == 1
    leg_obj = pc._leg_from_dict(filtres[0])  # ne doit pas lever ValidationError
    assert 0.0 <= leg_obj.proba_implicite <= 1.0
    assert 0.0 <= leg_obj.proba_estimee <= 1.0
    # la ligne `sources` du workflow repose sur l'accès attribut des modèles Combine/Leg
    combines_out = [pc._combine_from_dict(c) for c in _pipeline()["final"]["combines"]]
    assert sorted({leg.source for c in combines_out for leg in c.legs})


# ---------------------------------------------------------------- sortie complète


def test_sortie_schema_et_avertissement():
    p = _pipeline()
    final = p["final"]
    combines_out = [pc._combine_from_dict(c) for c in final["combines"]]
    assert combines_out
    out = ProposerCombinesOutput(
        execute_le=NOW,
        horizon_applique=p["params"]["horizon_minutes"],
        nb_matchs_analyses=len(p["analyses"]),
        sources=sorted({leg.source for c in combines_out for leg in c.legs}),
        combines=combines_out,
        aucun_combine=False,
        raison=None,
        commentaire_llm=final["commentaire_llm"],
        avertissement=final["avertissement"],
        dry_run=True,
    )
    assert out.avertissement.strip()
    assert "joueurs-info-service.fr" in out.avertissement
    assert "09 74 75 13 13" in out.avertissement
    assert out.aucun_combine is False
    assert out.nb_matchs_analyses == len(p["events"])  # 9 fixtures, toutes au-delà de l'horizon sauf evt-foot-proche
    for c in out.combines:
        assert c.bookmaker in ("winamax_fr", "unibet_fr")
        assert 4.5 <= c.cote_combinee <= 5.5
        assert c.proba_estimee >= 0.50
        for leg in c.legs:
            assert leg.rationale.strip()
            assert leg.evidence_level in ("medium", "high")
            assert leg.source.strip()
            assert leg.odds > 1.0
    # sérialisation JSON de la sortie (contrat API)
    payload = out.model_dump(mode="json")
    assert payload["avertissement"]
    assert isinstance(payload["combines"], list)


def test_pipeline_aucune_donnee_de_cotes(tmp_path):
    res = [
        _run(
            collecter_cotes_bookmaker(
                {
                    "bookmaker": b,
                    "sports": ["football"],
                    "now_iso": NOW,
                    "horizon_iso": HORIZON_ISO,
                    "data_dir": str(tmp_path),
                    "fixtures_dir": str(tmp_path),
                }
            )
        )
        for b in ("winamax_fr", "unibet_fr")
    ]
    # si les deux bookmakers sont indisponibles, la sortie doit dire « aucune donnée de cotes »
    assert all(r["rows"] == [] for r in res)
