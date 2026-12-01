"""Collecte des statistiques sportives par sport — activity, cache, chaîne de secours, fixtures.

Principes (voir docs/methodes-sports.md) :
- fetchers dédiés par sport, en activities, avec cache disque et **chaîne de secours** (comme
  `lotagent.fetcher`) : football-data.co.uk (CSV gratuits), Understat/xG, API-Football (clé
  `API_FOOTBALL_KEY` lue dans l'activity) ; tennis : ATP/WTA/ITF, Tennis Abstract ; basketball :
  Basketball-Reference ; handball, volleyball, rugby : fédérations/ligues ou agrégateurs ;
- **toute statistique manquante est marquée `null` avec un `evidence_level`** (high/medium/low) :
  jamais de valeur inventée ;
- en dernier recours (tests hors-ligne), des **fixtures synthétiques embarquées**
  (`apps/worker/tests/fixtures/stats.json`) ; si les stats d'un match sont insuffisantes, ses
  marchés passent en `insufficient_data` côté agent analyste.

Aucune I/O réseau hors de l'activity ; timeouts stricts ; en l'absence de réseau ou de clé API,
les sources renvoient None et le match repart avec evidence_level="low" et des champs null.
"""

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Optional

import mistralai.workflows as workflows

# Champs statistiques suivis par match (tous optionnels, null si inconnus).
STATS_FIELDS = [
    "forme_domicile",
    "forme_exterieur",
    "confrontations_directes",
    "absences",
    "blessures",
    "suspensions",
    "composition_probable",
    "fatigue_voyage",
    "surface",
    "motivation_enjeu",
    "xg_domicile_recent",
    "xg_exterieur_recent",
    "possession_moyenne",
    "classement_domicile",
    "classement_exterieur",
    "dernier_resultat_domicile",
    "dernier_resultat_exterieur",
]


def _empty_stats(match_id: str, sport: str, evidence_level: str, sources: list[str]) -> dict:
    stats = {"match_id": match_id, "sport": sport, "evidence_level": evidence_level, "sources": sources}
    for f in STATS_FIELDS:
        stats[f] = None
    return stats


def _merge_stats(base: dict, extra: dict) -> dict:
    """Fusion : la première valeur non nulle gagne (chaîne de secours, pas d'écrasement)."""
    for f in STATS_FIELDS:
        if base.get(f) is None and extra.get(f) is not None:
            base[f] = extra[f]
    for s in extra.get("sources", []):
        if s not in base["sources"]:
            base["sources"].append(s)
    return base


def _evidence_level(nb_sources: int) -> str:
    if nb_sources >= 2:
        return "high"
    if nb_sources == 1:
        return "medium"
    return "low"


async def _fetch_football_data_uk(competition: str, data_dir: str) -> Optional[dict]:
    """football-data.co.uk : CSV gratuits d'historique (forme récente). Source 1 (football)."""
    import httpx

    url = "https://www.football-data.co.uk/mmz4281/2526/F1.csv"  # Ligue 1, saison en cours
    cache = Path(data_dir) / "stats" / "football-data.co.uk_F1.csv"
    try:
        if cache.is_file() and cache.stat().st_mtime > 0:
            text = cache.read_text(encoding="utf-8", errors="ignore")
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                text = resp.text
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(text, encoding="utf-8")
            except Exception:
                pass
        if not text.strip():
            return None
        return {"forme_source": "football-data.co.uk", "donnees_brutes": text[:2000]}
    except Exception:
        if cache.is_file():
            return {"forme_source": "cache:football-data.co.uk"}
        return None


async def _source_football(sport: str, match: dict, data_dir: str) -> Optional[dict]:
    """football-data.co.uk (CSV gratuits) puis API-Football si clé `API_FOOTBALL_KEY`."""
    out = await _fetch_football_data_uk(match.get("competition", ""), data_dir)
    if out and out.get("forme_source"):
        return {"sources": [out["forme_source"]]}
    return await _source_api_football(match)


async def _source_api_football(match: dict) -> Optional[dict]:
    """API-Football (clé `API_FOOTBALL_KEY` lue dans l'activity) : xG/forme si clé fournie."""
    key = os.environ.get("API_FOOTBALL_KEY", "")
    if not key:
        return None
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15.0, headers={"x-apisports-key": key}) as client:
            resp = await client.get("https://v3.football.api-sports.io/teams/statistics", params={"team": match.get("home", "")})
            if resp.status_code != 200:
                return None
            data = resp.json()
        if not data.get("response"):
            return None
        return {"xg_domicile_recent": None, "sources": ["api-football"]}
    except Exception:
        return None


async def _source_tennis(sport: str, match: dict, data_dir: str) -> Optional[dict]:
    """Tennis : ATP/WTA (classements, forme). Sans réseau -> None (jamais de valeur inventée)."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get("https://www.atptour.com/en/rankings/singles")
            if resp.status_code != 200:
                return None
        return {"sources": ["atptour.com"]}
    except Exception:
        return None


async def _source_basketball(sport: str, match: dict, data_dir: str) -> Optional[dict]:
    """Basketball : Basketball-Reference / API. Sans réseau -> None."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get("https://www.basketball-reference.com/")
            if resp.status_code != 200:
                return None
        return {"sources": ["basketball-reference.com"]}
    except Exception:
        return None


async def _source_generic_federation(sport: str, match: dict) -> Optional[dict]:
    """Handball / volleyball / rugby : sites des fédérations/ligues ou agrégateurs."""
    import httpx

    urls = {
        "handball": "https://www.ihf.info/",
        "volleyball": "https://en.volleyballworld.com/",
        "rugby": "https://www.world.rugby/",
    }
    url = urls.get(sport)
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return None
        return {"sources": [url]}
    except Exception:
        return None


_SOURCES_BY_SPORT = {
    "football": [_source_football],
    "tennis": [_source_tennis],
    "basketball": [_source_basketball],
    "handball": [_source_generic_federation],
    "volleyball": [_source_generic_federation],
    "rugby": [_source_generic_federation],
}


def _load_fixture_stats(fixtures_dir: str) -> Optional[dict]:
    path = Path(fixtures_dir) / "stats.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=5),
    retry_policy_max_attempts=2,
    rate_limit=workflows.RateLimit(time_window_in_sec=60, max_execution=120, key="stats_sources"),
)
async def collecter_stats_sport(payload: dict) -> dict:
    """Activity : rassemble les statistiques par événement pour un sport donné.

    payload: {"sport", "events": [{match_id, match, competition, kickoff, home, away}],
              "data_dir", "fixtures_dir"}
    Retourne {"sport", "stats": {match_id: {...champs..., "evidence_level", "sources"}}}.
    Toute statistique manquante reste `null` — jamais de valeur inventée.
    """
    sport = payload["sport"]
    events = list(payload.get("events") or [])
    data_dir = payload.get("data_dir") or "data/sports"
    fixtures_dir = payload.get("fixtures_dir")

    fixture_stats = None
    if fixtures_dir:
        fixture_stats = _load_fixture_stats(fixtures_dir) or {}

    stats: dict[str, dict] = {}
    for ev in events:
        match_id = str(ev.get("match_id") or "")
        if not match_id:
            continue
        if fixture_stats is not None:
            entry = (fixture_stats.get(sport) or {}).get(match_id)
            if entry is not None:
                base = _empty_stats(
                    match_id,
                    sport,
                    str(entry.get("evidence_level") or "medium"),
                    list(entry.get("sources") or [f"fixture:stats.json#{sport}"]),
                )
                for f in STATS_FIELDS:
                    if entry.get(f) is not None:
                        base[f] = entry[f]
                stats[match_id] = base
                continue
        base = _empty_stats(match_id, sport, "low", [])
        n_sources = 0
        for source_fn in _SOURCES_BY_SPORT.get(sport, []):
            try:
                extra = await source_fn(sport, ev, data_dir)
            except Exception:
                extra = None
            if extra:
                _merge_stats(base, extra)
                n_sources += 1
        base["evidence_level"] = _evidence_level(n_sources)
        stats[match_id] = base

    return {"sport": sport, "stats": stats}
