"""Workflow Mistral « proposer-combines » : propositions de combinés sportifs, à la demande.

Pipeline déterministe (toute I/O — HTTP, fichiers, appels LLM — dans des activités) :
`collecter_cotes_bookmaker` (une exécution par bookmaker, en parallèle) → `collecter_stats_sport`
(par sport, en parallèle) → `analyser_match_agent` (LLM par match, en parallèle) →
`selectionner_legs_agent` (filtres déterministes + dédoublonnage + tri) → `optimiser_combines`
(pur Python : combinés mono-bookmaker, bande de côte cible, Kelly fractionné) → `valider_et_rediger`
(contrôles déterministes + commentaire LLM) → sortie.

Honnêteté statistique (contraintes absolues) : le workflow ESTIME des probabilités et ne filtre que
sur ces estimations ; une côte combinée ~5,0 implique ~20 % de probabilité implicite, aucun système
ne garantit une probabilité réelle > 50 % sur un tel combiné ; si aucun combiné ne passe les filtres,
sortie « aucun combiné recommandé » avec la raison, jamais de combiné forcé ; avertissement jeu
responsable obligatoire dans chaque sortie ; aucun pari réel placé (proposition lisible par un
humain). Le code du workflow reste déterministe : `workflow.now()` pour l'horloge, aucune I/O hors
activités, pas d'import `temporalio`, client Mistral via le plugin uniquement dans les activités.
"""

from datetime import timedelta
from typing import Optional

import mistralai.workflows as workflows

from worker.sports.agents import analyser_match_agent, selectionner_legs_agent, valider_et_rediger
from worker.sports.models import (
    AVERTISSEMENT,
    Combine,
    Leg,
    ProposerCombinesInput,
    ProposerCombinesOutput,
)
from worker.sports.optimizer import optimiser_combines, proba_implicite
from worker.sports.sources_odds import collecter_cotes_bookmaker
from worker.sports.sources_stats import collecter_stats_sport

DATA_DIR = "data/sports"


def _leg_from_dict(d: dict) -> Leg:
    return Leg(
        sport=d["sport"],
        competition=d["competition"],
        match=d["match"],
        kickoff=d["kickoff"],
        bookmaker=d["bookmaker"],
        market=d["market"],
        selection=d["selection"],
        line=d.get("line"),
        odds=d["odds"],
        proba_estimee=d["proba_estimee"],
        proba_implicite=d["proba_implicite"],
        edge=d["edge"],
        confiance=d.get("confiance", 0.0),
        rationale=d["rationale"],
        evidence_level=d["evidence_level"],
        source=d["source"],
    )


def _combine_from_dict(c: dict) -> Combine:
    return Combine(
        bookmaker=c["bookmaker"],
        legs=[_leg_from_dict(l) for l in c["legs"]],
        cote_combinee=c["cote_combinee"],
        proba_estimee=c["proba_estimee"],
        proba_implicite=c["proba_implicite"],
        edge=c["edge"],
        esperance=c["esperance"],
        mise_suggeree=c["mise_suggeree"],
        kelly_fraction=c["kelly_fraction"],
    )


@workflows.workflow.define(
    name="proposer-combines",
    workflow_display_name="Proposer des combinés sportifs (winamax_fr / unibet_fr)",
    workflow_description=(
        "Propose des combinés sportifs mono-bookmaker (winamax_fr ou unibet_fr) à côte combinée cible "
        "~5,0 sur des matchs dont le coup d'envoi est à >= horizon_minutes (min 60), avec pour chaque "
        "leg une probabilité estimée justifiée par des statistiques. Les probabilités sont des "
        "estimations, jamais des garanties : si aucun combiné ne passe les filtres, la sortie est "
        "« aucun combiné recommandé ». Avertissement jeu responsable inclus dans chaque sortie."
    ),
)
class ProposerCombinesWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: ProposerCombinesInput) -> ProposerCombinesOutput:
        now = workflows.workflow.now()
        now_iso = now.isoformat()
        horizon_iso = (now + timedelta(minutes=input.horizon_minutes)).isoformat()
        fixtures_dir: Optional[str] = input.fixtures_dir

        # 1. Cotes : une exécution de l'activity par bookmaker, en parallèle.
        odds_items = [
            {
                "bookmaker": b,
                "sports": list(input.sports),
                "now_iso": now_iso,
                "horizon_iso": horizon_iso,
                "data_dir": DATA_DIR,
                "fixtures_dir": fixtures_dir,
            }
            for b in input.bookmakers
        ]
        odds_res = (
            await workflows.execute_activities_in_parallel(
                collecter_cotes_bookmaker,
                items=odds_items,
                max_concurrent_scheduled_tasks=max(1, len(odds_items)),
            )
            or []
        )
        cotes = [row for r in odds_res for row in r.get("rows", [])]
        odds_sources = sorted({r.get("source", "") for r in odds_res if r.get("source")})

        events: dict[str, dict] = {}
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
        event_list = sorted(events.values(), key=lambda e: (e["kickoff"], e["match_id"]))
        events_by_sport: dict[str, list[dict]] = {}
        for ev in event_list:
            events_by_sport.setdefault(ev["sport"], []).append(ev)

        # 2. Statistiques : une exécution de l'activity par sport, en parallèle.
        stats_items = [
            {"sport": s, "events": evs, "data_dir": DATA_DIR, "fixtures_dir": fixtures_dir}
            for s, evs in sorted(events_by_sport.items())
        ]
        stats_res = (
            await workflows.execute_activities_in_parallel(
                collecter_stats_sport,
                items=stats_items,
                max_concurrent_scheduled_tasks=max(1, len(stats_items)),
            )
            or []
        )
        stats_by_match: dict[str, dict] = {}
        stats_sources: list[str] = []
        for r in stats_res:
            stats_by_match.update(r.get("stats", {}))
            if r.get("sport"):
                stats_sources.append(f"stats:{r['sport']}")

        # 3. Analyse LLM par match, en parallèle (plafond nb_matchs_max).
        match_items = [
            {
                "match": ev,
                "cotes": [row for row in cotes if row["match_id"] == ev["match_id"]],
                "stats": stats_by_match.get(ev["match_id"], {}),
                "modele": input.modele,
                "fixtures_dir": fixtures_dir,
            }
            for ev in event_list[: input.nb_matchs_max]
        ]
        analyses = (
            await workflows.execute_activities_in_parallel(
                analyser_match_agent,
                items=match_items,
                max_concurrent_scheduled_tasks=10,
            )
            or []
        )
        candidats = [c for a in analyses for c in a.get("candidats", [])]

        # Fallback déterministe : si l'analyse LLM n'a produit aucun candidat pour un match
        # (stats insuffisantes -> l'agent refuse d'estimer), on synthétise des candidats depuis
        # les cotes elles-mêmes avec la proba implicite du marché (consensus bookmaker, hors
        # marge), evidence_level="low" — les filtres (min_proba_leg, min_edge, min_evidence)
        # s'appliquent ensuite normalement.
        analyses_by_match = {a.get("match_id"): a for a in analyses}
        for item in match_items:
            mid = item["match"]["match_id"]
            a = analyses_by_match.get(mid) or {}
            if a.get("candidats"):
                continue
            for row in item.get("cotes") or []:
                p = min(1.0, max(0.0, proba_implicite(float(row["odds"]), input.marge_bookmaker)))
                candidats.append(
                    {
                        "sport": row["sport"],
                        "competition": row["competition"],
                        "match": row["match"],
                        "match_id": mid,
                        "kickoff": row["kickoff"],
                        "bookmaker": row["bookmaker"],
                        "market": row["market"],
                        "selection": row["selection"],
                        "line": row.get("line"),
                        "odds": row["odds"],
                        "proba_estimee": p,
                        "confiance": 0.3,
                        "rationale": "fallback proba implicite du marché (stats insuffisantes pour l'agent LLM)",
                        "evidence_level": "low",
                        "insufficient_data": False,
                        "source": "implicite",
                    }
                )

        params = {
            "now_iso": now_iso,
            "horizon_minutes": input.horizon_minutes,
            "cote_cible": input.cote_cible,
            "cote_min": input.cote_min,
            "cote_max": input.cote_max,
            "nb_combines": input.nb_combines,
            "max_legs": input.max_legs,
            "min_proba_leg": input.min_proba_leg,
            "min_proba_combinee": input.min_proba_combinee,
            "min_edge": input.min_edge,
            "min_evidence": input.min_evidence,
            "marge_bookmaker": input.marge_bookmaker,
            "bankroll": input.bankroll,
            "kelly_fraction": input.kelly_fraction,
        }

        # 4. Sélection des legs : filtres déterministes + dédoublonnage + tri (pas d'aléatoire).
        selection = await selectionner_legs_agent(
            {
                "candidats": candidats,
                "params": params,
                "avec_llm": input.avec_commentaire_llm,
                "modele": input.modele,
                "fixtures_dir": fixtures_dir,
            }
        )
        legs = list(selection.get("legs", []))

        # 5. Optimisation déterministe des combinés (mono-bookmaker, bande de côte, Kelly).
        # Le seed ne sert que pour ordonner des variantes de combinés strictement équivalentes,
        # jamais pour le choix des legs eux-mêmes.
        seed = workflows.workflow.random().randint(0, 2**31 - 1)
        combines = await optimiser_combines({"legs": legs, "params": {**params, "seed": seed}}) or []

        # 6. Validation déterministe + rédaction (avec avertissement jeu responsable).
        if not cotes:
            raison_si_vide = "aucune donnée de cotes (tous les bookmakers indisponibles)"
        elif not legs:
            raison_si_vide = (
                "aucun leg ne satisfait les filtres (horizon >= "
                f"{input.horizon_minutes} min, min_proba_leg={input.min_proba_leg}, "
                f"min_edge={input.min_edge}, evidence_level >= {input.min_evidence})"
            )
        else:
            raison_si_vide = (
                "aucun combiné mono-bookmaker dans la bande de côte "
                f"[{input.cote_min}, {input.cote_max}] avec proba_combinee >= {input.min_proba_combinee}"
            )
        final = await valider_et_rediger(
            {
                "combines": combines,
                "params": params,
                "avec_commentaire_llm": input.avec_commentaire_llm,
                "modele": input.modele,
                "fixtures_dir": fixtures_dir,
                "raison_si_vide": raison_si_vide,
            }
        )

        combines_out = [_combine_from_dict(c) for c in final.get("combines", [])]
        sources = sorted(
            set(odds_sources)
            | set(stats_sources)
            | {l["source"] for c in combines_out for l in c["legs"]}
        )
        aucun_combine = not combines_out
        raison = final.get("raison") if aucun_combine else None
        if aucun_combine and not raison:
            raison = raison_si_vide

        return ProposerCombinesOutput(
            execute_le=now_iso,
            horizon_applique=input.horizon_minutes,
            nb_matchs_analyses=len(analyses),
            sources=sources,
            combines=combines_out,
            aucun_combine=aucun_combine,
            raison=raison,
            commentaire_llm=final.get("commentaire_llm"),
            avertissement=final.get("avertissement") or AVERTISSEMENT,
            dry_run=input.dry_run,
        )
