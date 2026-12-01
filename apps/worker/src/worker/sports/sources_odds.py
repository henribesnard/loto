"""Collecte des cotes winamax_fr / unibet_fr — activity, cache disque, dégradation gracieuse.

Faisabilité (documentée, voir README §« Workflow proposer-combines » et docs/methodes-sports.md) :
il n'existe pas d'API publique officielle et documentée de Winamax ni d'Unibet France pour les
cotes en temps réel.

(a) **Source prioritaire, gratuite et sans clé** : scraping des offres PUBLIQUES des sites des
    bookmakers eux-mêmes (`worker.sports.sources_public`) — pages Winamax avec état `PRELOADED_STATE`
    embarqué, API publique Kambi qui alimente unibet.fr (cotes en millièmes). Rate limiting strict,
    plafond de matchs, cache disque, arrêt gracieux si un site bloque.
(b) **Repli payant** : API de cotes licenciée (ex. The Odds API, région `eu`) si `ODDS_API_KEY` est
    présent, avec table de mapping des codes bookmaker (`BOOKMAKER_ODDS_API_KEY`) et des
    marchés vers les labels FR du catalogue (`worker.sports.markets`, alias "odds_api").
(c) **Dernier repli** : cache disque sous `data/sports/odds/`.

Jamais de credential en dur : une éventuelle clé API se lit dans la variable d'environnement
`ODDS_API_KEY` **à l'intérieur de l'activity** (ou via secrets runtime du workflow / connecteur
workspace). Toute récupération de cotes vit dans une activity (timeout, retries bornés via le
décorateur, rate limit) avec cache disque sous `data/sports/odds/` et heartbeat si longue.

Dégradation gracieuse : si un bookmaker est indisponible, l'autre suffit ; si les deux le sont,
la sortie indique « aucune donnée de cotes ». En test (`fixtures_dir` fourni), aucune I/O réseau :
les fixtures synthétiques embarquées (`apps/worker/tests/fixtures/`) sont utilisées.

Le collecteur lit les marchés **réellement offerts** par le flux pour chaque événement et les mappe
vers le catalogue normalisé ; un marché non mappable est ignoré, jamais deviné.
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import mistralai.workflows as workflows

from worker.sports.markets import normalize_market, parse_outcome
from worker.sports.optimizer import _parse_iso
from worker.sports.sources_public import fetch_public_bookmaker

logger = logging.getLogger(__name__)

ODDS_API_BASE = "https://api.the-odds-api.com/v4"

# Table de mapping des codes bookmaker vers l'API de cotes licenciée (région UE).
BOOKMAKER_ODDS_API_KEY = {
    "winamax_fr": "winamax",
    "unibet_fr": "unibet",
}

# Clés "sport" de l'API de cotes licenciée par sport couvert.
SPORT_ODDS_API_KEYS = {
    "football": ["soccer"],
    "tennis": ["tennis_atp", "tennis_wta"],
    "basketball": ["basketball_nba", "basketball_euroleague"],
    "handball": ["handball"],
    "volleyball": ["volleyball"],
    "rugby": ["rugby_union"],
}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _cache_path(data_dir: str, bookmaker: str, sport: str) -> Path:
    day = _now_utc().strftime("%Y%m%d")
    return Path(data_dir) / "odds" / f"{bookmaker}_{sport}_{day}.json"


def _read_cache_latest(data_dir: str, bookmaker: str, sport: str) -> Optional[list]:
    cache_dir = Path(data_dir) / "odds"
    if not cache_dir.is_dir():
        return None
    files = sorted(cache_dir.glob(f"{bookmaker}_{sport}_*.json"))
    for f in reversed(files):
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
    return None


def _write_cache(data_dir: str, bookmaker: str, sport: str, events: list) -> None:
    try:
        path = _cache_path(data_dir, bookmaker, sport)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(events, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass  # le cache est best-effort : jamais d'échec du run pour un cache illisible


def _event_kickoff_iso(event: dict, now_iso: Optional[str]) -> str:
    """Kickoff ISO : champ `kickoff` (flux réel) ou offset en minutes depuis `now_iso` (fixtures)."""
    if event.get("kickoff"):
        return str(event["kickoff"])
    offset = event.get("kickoff_offset_minutes", 0)
    base = _parse_iso(now_iso) if now_iso else _now_utc()
    return (base + timedelta(minutes=float(offset))).isoformat()


def _rows_from_event(event: dict, bookmaker: str, sport: str, now_iso: Optional[str]) -> tuple[list[dict], int]:
    """Normalise un événement du flux vers des lignes de cotes (catalogue `markets`)."""
    rows: list[dict] = []
    ignored = 0
    home = str(event.get("home") or event.get("home_team") or "")
    away = str(event.get("away") or event.get("away_team") or "")
    kickoff = _event_kickoff_iso(event, now_iso)
    match = str(event.get("match") or (f"{home} - {away}" if home and away else ""))
    match_id = str(event.get("id") or event.get("event_id") or f"{match}-{kickoff}")
    competition = str(event.get("competition") or event.get("league") or "")
    for market in event.get("markets", []):
        raw_key = str(market.get("key") or "")
        raw_label = str(market.get("label") or "")
        mdef = normalize_market(sport, bookmaker, raw_key, raw_label)
        if mdef is None:
            ignored += 1
            continue  # marché non mappable : ignoré, jamais deviné
        for outcome in market.get("outcomes", []):
            name = str(outcome.get("name") or "")
            price = outcome.get("price")
            line = market.get("line", outcome.get("point"))
            parsed = parse_outcome(mdef, name, line, home, away)
            if parsed is None or parsed[0] is None:
                ignored += 1
                continue  # sélection non mappable (ex. "Nul" sur un marché 2-way) : ignorée
            selection, sel_line = parsed
            try:
                odds = float(price)
            except (TypeError, ValueError):
                ignored += 1
                continue
            if odds <= 1.0:
                ignored += 1
                continue
            rows.append(
                {
                    "bookmaker": bookmaker,
                    "sport": sport,
                    "competition": competition,
                    "match": match,
                    "match_id": match_id,
                    "kickoff": kickoff,
                    "market": mdef.key,
                    "selection": selection,
                    "line": sel_line,
                    "odds": odds,
                    "label_bookmaker": raw_label or raw_key,
                }
            )
    return rows, ignored


def _dedup_rows(rows: list[dict]) -> list[dict]:
    best: dict[tuple, dict] = {}
    for r in rows:
        k = (r["match_id"], r["market"], r["selection"], r["line"], r["bookmaker"])
        cur = best.get(k)
        if cur is None or r["odds"] > cur["odds"]:
            best[k] = r
    return sorted(best.values(), key=lambda r: (r["kickoff"], r["match_id"], r["market"], str(r["line"]), r["selection"]))


async def _fetch_odds_api(sport: str, bookmaker: str, api_key: str) -> Optional[list]:
    """Appelle l'API de cotes licenciée (région UE) pour un sport et un bookmaker.

    Toute I/O réseau vit ici, dans l'activity : timeout strict, aucune credential en dur
    (clé lue via `ODDS_API_KEY` dans l'environnement du worker).
    """
    import httpx

    api_book = BOOKMAKER_ODDS_API_KEY.get(bookmaker)
    if not api_book:
        return None
    all_events: list = []
    for sport_key in SPORT_ODDS_API_KEYS.get(sport, []):
        url = f"{ODDS_API_BASE}/sports/{sport_key}/odds"
        params = {
            "apiKey": api_key,
            "regions": "eu",
            "bookmakers": api_book,
            "markets": "h2h,spreads,totals,btts,double_chance,odd_even",
            "oddsFormat": "decimal",
            "dateFormat": "iso",
        }
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                data = resp.json()
            if isinstance(data, list):
                for ev in data:
                    ev.setdefault("sport", sport)
                all_events.extend(data)
        except Exception:
            continue  # dégradation gracieuse : on tente les autres clés de sport
    return all_events or None


def _load_fixture(fixtures_dir: str, bookmaker: str) -> Optional[dict]:
    path = Path(fixtures_dir) / f"odds_{bookmaker}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=5),
    retry_policy_max_attempts=2,
    rate_limit=workflows.RateLimit(time_window_in_sec=60, max_execution=60, key="odds_api"),
)
async def collecter_cotes_bookmaker(payload: dict) -> dict:
    """Activity : récupère et normalise les cotes d'un bookmaker pour les sports demandés.

    Filtre les événements dont le coup d'envoi est >= horizon (passé par le workflow via
    `workflow.now()`). Retourne {"bookmaker", "source", "nb_events", "rows", "note"}.
    """
    bookmaker = payload["bookmaker"]
    sports = list(payload.get("sports") or [])
    now_iso = payload.get("now_iso")
    horizon_iso = payload.get("horizon_iso")
    data_dir = payload.get("data_dir") or "data/sports"
    fixtures_dir = payload.get("fixtures_dir")

    rows: list[dict] = []
    sources: list[str] = []
    note = ""

    if fixtures_dir:
        fixture = _load_fixture(fixtures_dir, bookmaker)
        if fixture is not None:
            for event in fixture.get("events", []):
                sport = str(event.get("sport") or "")
                if sports and sport not in sports:
                    continue
                event_rows, _ = _rows_from_event(event, bookmaker, sport, now_iso)
                rows.extend(event_rows)
            sources.append(f"fixture:odds_{bookmaker}.json")
        else:
            note = "fixture de cotes introuvable pour ce bookmaker"
    else:
        api_key = os.environ.get("ODDS_API_KEY", "")
        for sport in sports:
            events = None
            source = ""
            # (1) source publique gratuite (sites des bookmakers), prioritaire
            if bookmaker in ("winamax_fr", "unibet_fr"):
                try:
                    events = await fetch_public_bookmaker(bookmaker, sport)
                except Exception:
                    events = None  # dégradation gracieuse : on essaie la suite
                if events:
                    _write_cache(data_dir, bookmaker, sport, events)
                    source = f"public:{bookmaker}:{sport}"
            # (2) API de cotes licenciée si une clé est disponible
            if events is None and api_key:
                events = await _fetch_odds_api(sport, bookmaker, api_key)
                if events is not None:
                    _write_cache(data_dir, bookmaker, sport, events)
                    source = f"odds-api:{sport}"
            # (3) cache disque
            if events is None:
                events = _read_cache_latest(data_dir, bookmaker, sport)
                if events is not None:
                    source = f"cache:{bookmaker}_{sport}"
            if events is None:
                continue
            raw_keys = sorted({str(m.get("key") or m.get("label")) for ev in events for m in (ev.get("markets") or [])})
            for event in events:
                event_rows, _ = _rows_from_event(event, bookmaker, sport, now_iso)
                rows.extend(event_rows)
            if source:
                sources.append(source)
            logger.info(
                "cotes %s/%s: %d events, %d rows, marchés bruts vus=%s",
                bookmaker, sport, len(events), len(rows), raw_keys[:12],
            )
        if not sources:
            note = "bookmaker indisponible (ni site public ni API de cotes licenciée ni cache)"

    # filtre horizon : coup d'envoi >= now + horizon_minutes (horizon_iso calculé par le workflow)
    if horizon_iso:
        horizon_dt = _parse_iso(horizon_iso)
        avant = len(rows)
        rows = [r for r in rows if _parse_iso(r["kickoff"]) >= horizon_dt]
        logger.info("cotes %s: filtre horizon %s -> %d/%d rows restantes", bookmaker, horizon_iso, len(rows), avant)

    rows = _dedup_rows(rows)
    nb_events = len({r["match_id"] for r in rows})
    return {
        "bookmaker": bookmaker,
        "source": ";".join(sorted(set(sources))) or "indisponible",
        "nb_events": nb_events,
        "rows": rows,
        "note": note,
    }
