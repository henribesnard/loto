"""Agents LLM du workflow `proposer-combines` (tous les appels LLM vivent dans des activities).

- `analyser_match_agent` : agent analyste **spécialisé par sport** (6 personas), appelé par match,
  température <= 0.3, sortie JSON validée en Pydantic. Ne score que les sélections avec assez de
  données (evidence_level >= medium) ; sinon `insufficient_data`. Jamais de probabilité sans
  justification (rationale explicite obligatoire).
- `selectionner_legs_agent` : agrégation — filtres déterministes (horizon, proba_leg, edge,
  evidence) + dédoublonnage + tri déterministe (voir `worker.sports.optimizer`), plus, si demandé,
  un passage LLM conservateur qui ne peut que **retirer** des legs, jamais en ajouter ;
- `valider_et_rediger` : contrôles déterministes de toutes les contraintes + rédaction d'un
  commentaire en français qui rappelle que les probabilités sont des estimations et conclut par
  l'avertissement jeu responsable.

Le client Mistral n'est utilisé que via `get_mistral_client()` **à l'intérieur des activities**
(plugin Mistral), jamais de client brut en module. En test (`fixtures_dir`), les appels LLM sont
remplacés par les fixtures synthétiques (`analyses.json`) : aucun réseau, aucune clé API.
"""

import json
from datetime import timedelta
from pathlib import Path
from typing import Optional

import mistralai.workflows as workflows
from pydantic import ValidationError

from worker.sports import markets as markets_mod
from worker.sports.models import AVERTISSEMENT, AnalyseMatch, SelectionScoree
from worker.sports.optimizer import selectionner_legs, valider_combine

TEMPERATURE_MAX = 0.3

PERSONAS = {
    "football": (
        "Tu es un analyste statisticien spécialisé en football, d'une honnêteté rigoureuse. Tu connais "
        "les biais cognitifs (forme récente surpondérée, xG mal interprété) et tu ne présente jamais une "
        "estimation comme une certitude."
    ),
    "tennis": (
        "Tu es un analyste statisticien spécialisé en tennis (ATP/WTA/ITF), d'une honnêteté rigoureuse. "
        "Tu prends en compte la surface, la fatigue, les confrontations et le classement, sans jamais "
        "présenter une estimation comme une certitude."
    ),
    "basketball": (
        "Tu es un analyste statisticien spécialisé en basketball (NBA/EuroLeague), d'une honnêteté "
        "rigoureuse. Tu ne présente jamais une estimation comme une certitude."
    ),
    "handball": (
        "Tu es un analyste statisticien spécialisé en handball, d'une honnêteté rigoureuse. Tu ne "
        "présente jamais une estimation comme une certitude."
    ),
    "volleyball": (
        "Tu es un analyste statisticien spécialisé en volleyball, d'une honnêteté rigoureuse. Tu ne "
        "présente jamais une estimation comme une certitude."
    ),
    "rugby": (
        "Tu es un analyste statisticien spécialisé en rugby, d'une honnêteté rigoureuse. Tu ne présente "
        "jamais une estimation comme une certitude."
    ),
}

ANALYSTE_RULES = (
    "Règles absolues :\n"
    "1. Ne score que les sélections pour lesquelles tu as ASSEZ de données (evidence_level des stats "
    ">= medium). Sinon marque la sélection {\"insufficient_data\": true} avec proba_estimee 0.\n"
    "2. proba_estimee est une ESTIMATION (0..1) fondée sur les statistiques fournies ; ce n'est PAS une "
    "garantie. Une cote de 5.0 implique ~20% de probabilité implicite : ne prétends jamais qu'un "
    "événement à cote élevée a une probabilité réelle supérieure à 50%.\n"
    "3. Chaque sélection scorée DOIT avoir un `rationale` explicite en français, citant les statistiques "
    "utilisées (champs non null uniquement). Jamais de probabilité sans justification.\n"
    "4. `confiance` (0..1) reflète la qualité des données (evidence_level).\n"
    "5. Réponds UNIQUEMENT en JSON valide : {\"selections\": [{\"market\", \"selection\", \"line\", "
    "\"proba_estimee\", \"confiance\", \"rationale\", \"evidence_level\", \"insufficient_data\"}]}.\n"
    "6. Ne score que des marchés/sélections réellement offerts dans les cotes fournies (ne les invente pas)."
)

REDACTION_RULES = (
    "Rédige en français un commentaire d'analyse de 4 à 8 phrases. Tu dois TOUJOURS :\n"
    "1. présenter les combinés proposés et la justification statistique de leurs legs (rationale) ;\n"
    "2. rappeler que les probabilités affichées sont des ESTIMATIONS (modèle + statistiques), qu'aucun "
    "gain n'est garanti et qu'une côte combinée d'environ 5,0 implique une probabilité implicite "
    "d'environ 20% (avant marge) — aucun système ne garantit une probabilité réelle > 50% sur un tel "
    "combiné ;\n"
    "3. conclure par cet avertissement jeu responsable, tel quel :\n" + AVERTISSEMENT
)


def _content_to_text(content) -> str:
    """Extrait le texte d'un contenu de réponse Mistral (str ou liste de blocs)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict):
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        else:
            if getattr(block, "type", "text") == "text" and isinstance(getattr(block, "text", None), str):
                parts.append(block.text)
    return "".join(parts)


def _load_analyses_fixture(fixtures_dir: Optional[str], match_id: str) -> Optional[AnalyseMatch]:
    if not fixtures_dir:
        return None
    path = Path(fixtures_dir) / "analyses.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    entry = data.get(match_id)
    if entry is None:
        return None
    try:
        return AnalyseMatch(**entry)
    except ValidationError:
        return None


def _cotes_payload(match: dict, cotes: list[dict]) -> list[dict]:
    out = []
    for row in cotes:
        mdef = markets_mod.get_market(row["market"])
        out.append(
            {
                "bookmaker": row["bookmaker"],
                "market": row["market"],
                "marche": mdef.label_fr if mdef else row["market"],
                "selection": row["selection"],
                "libelle_selection": markets_mod.selection_label(mdef, row["selection"], row.get("line")) if mdef else row["selection"],
                "line": row.get("line"),
                "cote": row["odds"],
            }
        )
    return out


def _leg_key(leg: dict) -> str:
    return f"{leg['match']}|{leg['market']}|{leg['selection']}|{leg['bookmaker']}"


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=3),
    retry_policy_max_attempts=2,
    rate_limit=workflows.RateLimit(time_window_in_sec=60, max_execution=100, key="mistral_api"),
)
async def analyser_match_agent(payload: dict) -> dict:
    """Activity LLM par match : analyse spécialisée par sport, sortie structurée.

    payload: {"match": {...}, "cotes": [rows du match], "stats": {...}, "modele", "fixtures_dir"}.
    Retourne {"match_id", "sport", "candidats": [legs avec cotes attachées], "note"}.
    En mode fixture, aucun appel LLM : les sélections viennent de `analyses.json`.
    """
    match = payload["match"]
    cotes = list(payload.get("cotes") or [])
    stats = payload.get("stats") or {}
    modele = payload.get("modele") or "mistral-large-latest"
    fixtures_dir = payload.get("fixtures_dir")
    match_id = str(match.get("match_id") or "")
    sport = str(match.get("sport") or "")

    analyse: Optional[AnalyseMatch] = _load_analyses_fixture(fixtures_dir, match_id)
    note = "fixture:analyses.json" if analyse is not None else ""
    if analyse is None:
        from mistralai.workflows.client import get_mistral_client

        persona = PERSONAS.get(sport, PERSONAS["football"])
        user = (
            f"Match : {json.dumps(match, ensure_ascii=False)}\n"
            f"Cotes offertes (par bookmaker) : {json.dumps(_cotes_payload(match, cotes), ensure_ascii=False)}\n"
            f"Statistiques (null = inconnu, ne rien inventer) : {json.dumps(stats, ensure_ascii=False, default=str)}\n"
            f"Marchés du catalogue pour ce sport : "
            + json.dumps(
                [
                    {"key": m.key, "label": m.label_fr, "selections": m.selection_labels, "line_type": m.line_type}
                    for m in markets_mod.markets_for_sport(sport)
                ],
                ensure_ascii=False,
            )
            + "\n\n" + ANALYSTE_RULES
        )
        try:
            client = get_mistral_client()
            resp = await client.chat.complete_async(
                model=modele,
                messages=[
                    {"role": "system", "content": persona + "\n" + ANALYSTE_RULES},
                    {"role": "user", "content": user},
                ],
                temperature=min(float(payload.get("temperature", 0.2)), TEMPERATURE_MAX),
                response_format={"type": "json_object"},
            )
            text = _content_to_text(resp.choices[0].message.content)
            data = json.loads(text)
            analyse = AnalyseMatch(match_id=match_id, sport=sport, selections=[SelectionScoree(**s) for s in data.get("selections", [])])
            note = f"llm:{modele}"
        except Exception as exc:
            return {"match_id": match_id, "sport": sport, "candidats": [], "note": f"analyse_indisponible:{exc}"}

    stats_sources = stats.get("sources") or []
    source = ";".join([note] + [str(s) for s in stats_sources]) or note or "inconnu"
    candidats: list[dict] = []
    for sel in analyse.selections:
        if sel.insufficient_data:
            continue
        if not str(sel.rationale).strip():
            continue  # jamais de probabilité sans justification
        for row in cotes:
            if row["market"] != sel.market or row["selection"] != sel.selection:
                continue
            row_line = row.get("line")
            sel_line = sel.line
            if (row_line is None) != (sel_line is None):
                continue
            if row_line is not None and sel_line is not None and abs(float(row_line) - float(sel_line)) > 1e-9:
                continue
            candidats.append(
                {
                    "sport": sport,
                    "competition": row["competition"],
                    "match": row["match"],
                    "match_id": row["match_id"],
                    "kickoff": row["kickoff"],
                    "bookmaker": row["bookmaker"],
                    "market": sel.market,
                    "selection": sel.selection,
                    "line": sel_line if sel_line is not None else row_line,
                    "odds": row["odds"],
                    "proba_estimee": sel.proba_estimee,
                    "confiance": sel.confiance,
                    "rationale": sel.rationale,
                    "evidence_level": sel.evidence_level,
                    "insufficient_data": False,
                    "source": source,
                }
            )
    return {"match_id": match_id, "sport": sport, "candidats": candidats, "note": note}


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=3),
    retry_policy_max_attempts=2,
    rate_limit=workflows.RateLimit(time_window_in_sec=60, max_execution=100, key="mistral_api"),
)
async def selectionner_legs_agent(payload: dict) -> dict:
    """Activity d'agrégation : filtres déterministes + dédoublonnage + tri (aucun aléatoire).

    payload: {"candidats": [...], "params": {now_iso, horizon_minutes, min_proba_leg, min_edge,
              "marge_bookmaker"}, "avec_llm", "modele", "fixtures_dir"}.
    Retourne {"legs": [...], "nb_candidats", "note"}.
    Le passage LLM optionnel (avec_llm, hors fixtures) est conservateur : il ne peut que retirer
    des legs, jamais en ajouter, et le tri final reste déterministe.
    """
    candidats = list(payload.get("candidats") or [])
    params = payload["params"]
    avec_llm = bool(payload.get("avec_llm")) and not payload.get("fixtures_dir")
    modele = payload.get("modele") or "mistral-large-latest"

    legs = selectionner_legs(
        candidats,
        now_iso=params["now_iso"],
        horizon_minutes=int(params["horizon_minutes"]),
        min_proba_leg=float(params["min_proba_leg"]),
        min_edge=float(params["min_edge"]),
        marge=float(params["marge_bookmaker"]),
        min_evidence=str(params.get("min_evidence", "medium")),
    )
    note = f"filtres déterministes: {len(candidats)} candidats -> {len(legs)} legs"

    if avec_llm and legs:
        from mistralai.workflows.client import get_mistral_client

        resume = [
            {
                "cle": _leg_key(l),
                "match": l["match"],
                "market": l["market"],
                "selection": l["selection"],
                "bookmaker": l["bookmaker"],
                "cote": l["odds"],
                "proba_estimee": round(l["proba_estimee"], 4),
                "edge": round(l["edge"], 4),
                "evidence_level": l["evidence_level"],
                "rationale": l["rationale"],
            }
            for l in legs
        ]
        user = (
            "Legs filtrés (déjà conforme aux règles horizon/proba/edge/evidence) : "
            + json.dumps(resume, ensure_ascii=False)
            + "\n\nVérifie chaque rationale : est-il justifié par des statistiques ? Réponds UNIQUEMENT en "
            "JSON : {\"endorses\": [clés des legs que tu confirmes], \"commentaire\": \"...\"}. Tu ne peux "
            "que retirer des legs (rationale incohérent ou non justifié), jamais en ajouter."
        )
        try:
            client = get_mistral_client()
            resp = await client.chat.complete_async(
                model=modele,
                messages=[
                    {"role": "system", "content": "Tu es un validateur statistique conservateur et honnête. Les probabilités sont des estimations, jamais des garanties."},
                    {"role": "user", "content": user},
                ],
                temperature=0.1,
                response_format={"type": "json_object"},
            )
            data = json.loads(_content_to_text(resp.choices[0].message.content))
            endorses = {str(k) for k in data.get("endorses", [])}
            if endorses:
                legs = [l for l in legs if _leg_key(l) in endorses]
                note += f"; validation LLM: {len(legs)} legs retenus"
        except Exception:
            pass  # en cas d'indisponibilité LLM, on garde les legs filtrés déterministiquement

    return {"legs": legs, "nb_candidats": len(candidats), "note": note}


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=3),
    retry_policy_max_attempts=2,
    rate_limit=workflows.RateLimit(time_window_in_sec=60, max_execution=100, key="mistral_api"),
)
async def valider_et_rediger(payload: dict) -> dict:
    """Activity : contrôles déterministes de toutes les contraintes + rédaction du commentaire.

    payload: {"combines": [...], "params": {...}, "avec_commentaire_llm", "modele",
              "fixtures_dir", "raison_si_vide"}.
    Retourne {"combines": [combinés valides], "commentaire_llm", "aucun_combine", "raison",
              "violations", "avertissement"}.
    """
    combines = list(payload.get("combines") or [])
    params = payload["params"]
    avec_llm = bool(payload.get("avec_commentaire_llm")) and not payload.get("fixtures_dir")
    modele = payload.get("modele") or "mistral-large-latest"
    now_iso = params["now_iso"]
    horizon_minutes = int(params["horizon_minutes"])

    valides: list[dict] = []
    violations: list[str] = []
    for combo in combines:
        v = valider_combine(combo, params, now_iso, horizon_minutes)
        if v:
            violations.append(f"combiné {combo['bookmaker']} rejeté: {'; '.join(v)}")
        else:
            valides.append(combo)

    aucun_combine = not valides
    raison = payload.get("raison_si_vide") if aucun_combine else None
    if aucun_combine and not raison:
        raison = "aucun combiné ne satisfait les critères (horizon, proba_leg, edge, bande de côte, proba_combinee)"

    commentaire = None
    if avec_llm and valides:
        from mistralai.workflows.client import get_mistral_client

        resume = [
            {
                "bookmaker": c["bookmaker"],
                "cote_combinee": c["cote_combinee"],
                "proba_estimee": round(c["proba_estimee"], 4),
                "proba_implicite": round(c["proba_implicite"], 4),
                "edge": round(c["edge"], 4),
                "mise_suggeree": c["mise_suggeree"],
                "legs": [
                    {
                        "match": l["match"],
                        "market": l["market"],
                        "selection": l["selection"],
                        "cote": l["odds"],
                        "proba_estimee": round(l["proba_estimee"], 4),
                        "evidence_level": l["evidence_level"],
                        "rationale": l["rationale"],
                    }
                    for l in c["legs"]
                ],
            }
            for c in valides
        ]
        user = (
            "Combinés proposés (proba = estimations, jamais des garanties) : "
            + json.dumps(resume, ensure_ascii=False)
            + "\n\n" + REDACTION_RULES
        )
        try:
            client = get_mistral_client()
            resp = await client.chat.complete_async(
                model=modele,
                messages=[
                    {"role": "system", "content": "Tu es un rédacteur d'analyses sportives honnête et prudent, en français."},
                    {"role": "user", "content": user},
                ],
                temperature=0.3,
            )
            commentaire = _content_to_text(resp.choices[0].message.content) or None
        except Exception:
            commentaire = None

    return {
        "combines": valides,
        "commentaire_llm": commentaire,
        "aucun_combine": aucun_combine,
        "raison": raison,
        "violations": violations,
        "avertissement": AVERTISSEMENT,
    }
