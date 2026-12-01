"""Scraping PUBLIC des cotes winamax.fr / unibet.fr — aucune clé API, aucun compte, aucun abonnement.

Deux sources publiques, telles qu'interrogées par les sites des bookmakers eux-mêmes :

- **Winamax** (`winamax_fr`) : les pages `https://www.winamax.fr/paris-sportifs/sports/{sport_id}`
  et `https://www.winamax.fr/paris-sportifs/match/{match_id}` sont rendues côté serveur avec un
  état embarqué `var PRELOADED_STATE = {...};</script>` contenant `matches`, `bets`, `odds`
  (cotes décimales) et `tournaments`. On lit cet état JSON (pas de navigateur).
- **Unibet FR** (`unibet_fr`) : l'API publique Kambi qui alimente unibet.fr :
  `https://eu-offering-api.kambicdn.{com,net}/offering/v2018/ubfr/listView/{sport}/all/all/matches.json`
  (liste des matchs + mise principale) puis `.../betoffer/event/{event_id}.json` (toutes les mises).
  GET JSON sans jeton ni cookie ; les cotes y sont en millièmes (1470 = 1,47).

Règles : rate limiting (l'activité appelante est déjà rate-limitée), plafond de matchs par sport,
User-Agent navigateur, timeout strict, et **dégradation gracieuse** (None si un site bloque) :
le collecteur retombe alors sur l'API licenciée (`ODDS_API_KEY`) puis sur le cache disque.
Les fonctions de parsing sont pures (dict -> dict) et testées hors-ligne avec des fixtures.
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from worker.sports.markets import normalize_market

logger = logging.getLogger(__name__)

_UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9",
}

WINAMAX_BASE = "https://www.winamax.fr/paris-sportifs"
# IDs de sports Winamax connus ; le hub /sports permet de compléter dynamiquement.
WINAMAX_SPORT_IDS = {"football": 1, "basketball": 2, "tennis": 3}
WINAMAX_SPORT_KEYWORDS = {
    "football": ["football", "soccer"],
    "basketball": ["basket"],
    "tennis": ["tennis"],
    "handball": ["handball", "hand"],
    "volleyball": ["volley"],
    "rugby": ["rugby"],
}

# Combo vérifié (projets publics 2026) : domaine .com (CloudFront, sans détection de bot),
# marque ubbe (ubfr renvoie 400), params lang/market BE ou FR, chemins listView simples.
KAMBI_DOMAINS = ["https://eu-offering-api.kambicdn.com"]
KAMBI_BRANDS = ["ubbe", "ubfr"]
KAMBI_PARAM_SETS = [
    {"lang": "fr_BE", "market": "BE"},
    {"lang": "fr_FR", "market": "FR"},
    {"lang": "fr_FR", "market": "FR", "client_id": "2", "channel_id": "1", "useCombined": "true"},
    {"lang": "en_US", "market": "FR", "client_id": "2", "channel_id": "1"},
]
KAMBI_SPORT_PATHS = {
    "football": ["football"],
    "tennis": ["tennis"],
    "basketball": ["basketball"],
    "handball": ["handball"],
    "volleyball": ["volleyball"],
    "rugby": ["rugby_union", "rugby"],
}
KAMBI_LISTVIEW_PATHS = ["listView/{sport}/all/all/all.json", "listView/{sport}/all/all/matches.json", "listView/{sport}.json"]

MAX_MATCHES_PER_SPORT = 25  # plafond de pages de matchs par sport (rate limiting)

_LINE_RE = re.compile(r"([0-9]+(?:[.,][0-9]+)?)")


# --------------------------------------------------------------------------- Winamax


def parse_preloaded_state(html: str) -> Optional[dict]:
    """Extrait le JSON embarqué `var PRELOADED_STATE = {...};</script>` d'une page winamax.fr."""
    marker = "PRELOADED_STATE = "
    idx = html.find(marker)
    if idx < 0:
        return None
    rest = html[idx + len(marker):]
    end = rest.find(";</script>")
    if end < 0:
        end = rest.find(";</")
    if end < 0:
        return None
    try:
        state = json.loads(rest[:end])
    except Exception:
        return None
    return state if isinstance(state, dict) else None


def _wx_outcome_label(state: dict, outcome) -> tuple[str, Optional[float], str]:
    """(label, cote, outcome_id) pour une entrée `outcomes` de PRELOADED_STATE (id ou dict)."""
    odds_map = state.get("odds") or {}
    outcomes_map = state.get("outcomes") or {}
    if isinstance(outcome, dict):
        oid = str(outcome.get("outcomeId") or outcome.get("id") or "")
        label = str(outcome.get("label") or outcome.get("name") or "")
        price = outcome.get("odds", outcome.get("price"))
    else:
        oid = str(outcome)
        label = ""
        price = None
    if not label:
        entry = outcomes_map.get(oid) or {}
        if isinstance(entry, dict):
            label = str(entry.get("label") or entry.get("name") or "")
    if price is None:
        price = odds_map.get(oid)
    try:
        price = float(price) if price is not None else None
    except (TypeError, ValueError):
        price = None
    return label, price, oid


def winamax_events_from_sport_page(state: dict, sport: str, max_matches: int = MAX_MATCHES_PER_SPORT) -> list[dict]:
    """Événements (mise principale 1X2 / vainqueur) depuis le PRELOADED_STATE d'une page sport."""
    events: list[dict] = []
    matches = state.get("matches") or {}
    bets = state.get("bets") or {}
    tournaments = state.get("tournaments") or {}
    items = list(matches.values()) if isinstance(matches, dict) else list(matches)
    for m in items[:max_matches]:
        if not isinstance(m, dict):
            continue
        if str(m.get("status") or "PREMATCH").upper() not in ("PREMATCH", "NOT_STARTED"):
            continue
        mid = str(m.get("matchId") or m.get("id") or "")
        if not mid:
            continue
        home = str(m.get("competitor1Name") or m.get("homeName") or "")
        away = str(m.get("competitor2Name") or m.get("awayName") or "")
        start = m.get("matchStart")
        try:
            kickoff = datetime.fromtimestamp(float(start), tz=timezone.utc).isoformat() if start else ""
        except (TypeError, ValueError):
            kickoff = ""
        comp = ""
        tid = m.get("tournamentId")
        if tid is not None:
            t = tournaments.get(str(tid)) or tournaments.get(tid) or {}
            comp = str(t.get("name") or t.get("title") or "") if isinstance(t, dict) else ""
        markets = []
        bet_id = m.get("mainBetId")
        if bet_id is not None:
            bet = bets.get(str(bet_id)) or {}
            if isinstance(bet, dict):
                title = str(bet.get("title") or bet.get("name") or "")
                outcomes = [_wx_outcome_label(state, o) for o in (bet.get("outcomes") or [])]
                # libellé positionnel 1X2 / 1-2 si aucun label
                if title and not any(lbl for lbl, _, _ in outcomes):
                    if len(outcomes) == 3:
                        outcomes = [("1", p, i), ("X", p, i), ("2", p, i)] if False else [
                            ("1", outcomes[0][1], outcomes[0][2]),
                            ("X", outcomes[1][1], outcomes[1][2]),
                            ("2", outcomes[2][1], outcomes[2][2]),
                        ]
                    elif len(outcomes) == 2:
                        outcomes = [("1", outcomes[0][1], outcomes[0][2]), ("2", outcomes[1][1], outcomes[1][2])]
                markets.append({
                    "key": title,
                    "label": title,
                    "outcomes": [{"name": lbl, "price": p} for lbl, p, _ in outcomes if p is not None],
                })
        events.append({
            "id": f"winamax-{mid}",
            "home": home,
            "away": away,
            "match": str(m.get("title") or (f"{home} - {away}" if home and away else "")),
            "kickoff": kickoff,
            "competition": comp,
            "markets": markets,
        })
    return events


def winamax_event_from_match_page(state: dict, sport: str) -> Optional[dict]:
    """Événement complet (toutes les mises) depuis le PRELOADED_STATE d'une page match."""
    matches = state.get("matches") or {}
    if isinstance(matches, dict):
        m = next(iter(matches.values()), None)
    else:
        m = matches[0] if matches else None
    if not isinstance(m, dict):
        m = state.get("match") or {}
    if not isinstance(m, dict) or not m:
        return None
    bets = state.get("bets") or {}
    tournaments = state.get("tournaments") or {}
    mid = str(m.get("matchId") or m.get("id") or "")
    home = str(m.get("competitor1Name") or m.get("homeName") or "")
    away = str(m.get("competitor2Name") or m.get("awayName") or "")
    start = m.get("matchStart")
    try:
        kickoff = datetime.fromtimestamp(float(start), tz=timezone.utc).isoformat() if start else ""
    except (TypeError, ValueError):
        kickoff = ""
    comp = ""
    tid = m.get("tournamentId")
    if tid is not None:
        t = tournaments.get(str(tid)) or tournaments.get(tid) or {}
        comp = str(t.get("name") or t.get("title") or "") if isinstance(t, dict) else ""
    markets = []
    bet_items = list(bets.values()) if isinstance(bets, dict) else list(bets)
    for bet in bet_items:
        if not isinstance(bet, dict):
            continue
        title = str(bet.get("title") or bet.get("name") or "")
        if not title:
            continue
        outcomes = []
        for o in (bet.get("outcomes") or []):
            lbl, price, _oid = _wx_outcome_label(state, o)
            if price is None:
                continue
            line = None
            mm = _LINE_RE.search(lbl or "")
            if mm and any(k in title.lower() for k in ("total", "over", "under", "handicap", "écart", "ecart")):
                line = float(mm.group(1).replace(",", "."))
            outcomes.append({"name": lbl, "price": price, "point": line})
        # ligne embarquée dans le titre ("Total de buts 2.5")
        line = None
        mm = _LINE_RE.search(title)
        if mm:
            line = float(mm.group(1).replace(",", "."))
        # clé de mapping : titre nettoyé de sa ligne si le titre complet ne matche pas
        mkey = title
        mdef = normalize_market(sport, "winamax_fr", title, title)
        if mdef is None:
            cleaned = re.sub(r"[\s\-–—:]*[0-9]+(?:[.,][0-9]+)?[\s]*$", "", title).strip()
            if cleaned and normalize_market(sport, "winamax_fr", cleaned, cleaned):
                mkey = cleaned
                mdef = normalize_market(sport, "winamax_fr", cleaned, cleaned)
        if outcomes and not any(o["name"] for o in outcomes):
            # libellés positionnels si la page ne fournit que des ids d'outcomes
            fam = mdef.family if mdef else ""
            if fam == "moneyline3" and len(outcomes) == 3:
                labels = ["1", "X", "2"]
            elif fam == "moneyline2" and len(outcomes) == 2:
                labels = ["1", "2"]
            elif fam in ("btts", "oui_non") and len(outcomes) == 2:
                labels = ["Oui", "Non"]
            elif fam == "totals" and len(outcomes) == 2 and line is not None:
                labels = [f"Plus de {line}", f"Moins de {line}"]
            else:
                labels = [str(i + 1) for i in range(len(outcomes))]
            for o, lbl in zip(outcomes, labels):
                o["name"] = lbl
        if outcomes:
            markets.append({"key": mkey, "label": title, "line": line, "outcomes": outcomes})
    return {
        "id": f"winamax-{mid}",
        "home": home,
        "away": away,
        "match": str(m.get("title") or (f"{home} - {away}" if home and away else "")),
        "kickoff": kickoff,
        "competition": comp,
        "markets": markets,
    }


def winamax_sport_ids_from_hub(state: dict) -> dict[str, int]:
    """Mappe nos sports -> id winamax depuis le PRELOADED_STATE de la page hub /sports."""
    out: dict[str, int] = {}
    sports = state.get("sports") or []
    for s in sports:
        if not isinstance(s, dict):
            continue
        try:
            sid = int(s.get("id"))
        except (TypeError, ValueError):
            continue
        name = str(s.get("name") or s.get("title") or "").lower()
        for sport, kws in WINAMAX_SPORT_KEYWORDS.items():
            if sport in out:
                continue
            if any(k in name for k in kws):
                out[sport] = sid
    return out


# --------------------------------------------------------------------------- Kambi / Unibet


def _kambi_odds_to_float(raw) -> Optional[float]:
    """Kambi exprime les cotes en millièmes (1470 -> 1.47)."""
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    if val > 100:  # millièmes
        val = val / 1000.0
    return val


def _kambi_event_meta(item: dict) -> dict:
    ev = item.get("event") or {}
    name = str(ev.get("name") or "")
    home = str(ev.get("homeName") or "")
    away = str(ev.get("awayName") or "")
    parts = ev.get("participants") or []
    for p in parts:
        if not isinstance(p, dict):
            continue
        role = str(p.get("role") or "").upper()
        if role == "HOME" and not home:
            home = str(p.get("name") or "")
        elif role == "AWAY" and not away:
            away = str(p.get("name") or "")
    if not home and not away:
        delim = str(ev.get("nameDelimiter") or " - ")
        if delim in name:
            home, away = name.split(delim, 1)
    start = str(ev.get("start") or "")
    path = ev.get("path") or item.get("path") or []
    competition = ""
    if isinstance(path, list) and path:
        last = path[-1]
        competition = str(last.get("name") or "") if isinstance(last, dict) else ""
    return {
        "id": f"unibet-{ev.get('id')}",
        "home": home,
        "away": away,
        "match": name or f"{home}{str(ev.get('nameDelimiter') or ' - ')}{away}",
        "kickoff": start,
        "competition": competition,
    }


def kambi_events_from_listview(payload: dict, sport: str, max_matches: int = MAX_MATCHES_PER_SPORT) -> list[dict]:
    """Événements (mise principale) depuis un listView Kambi ; sans betOffers détaillés."""
    events: list[dict] = []
    for item in (payload.get("events") or [])[:max_matches]:
        meta = _kambi_event_meta(item)
        if not meta["id"] or meta["id"] == "unibet-None":
            continue
        markets = []
        offer = item.get("mainBetOffer") or {}
        outcomes = [
            {"name": str(o.get("label") or ""), "price": _kambi_odds_to_float(o.get("odds"))}
            for o in (offer.get("outcomes") or [])
        ]
        outcomes = [o for o in outcomes if o["price"] is not None]
        if outcomes:
            markets.append({
                "key": str((offer.get("betOfferType") or {}).get("name") or "Match"),
                "label": str(offer.get("name") or ""),
                "outcomes": outcomes,
            })
        meta["markets"] = markets
        events.append(meta)
    return events


def kambi_event_from_betoffers(payload: dict, sport: str, meta: dict) -> dict:
    """Événement complet depuis betoffer/event/{id}.json : toutes les mises Kambi."""
    markets = []
    for offer in payload.get("betOffers") or []:
        if not isinstance(offer, dict):
            continue
        if str(offer.get("status") or "OPEN").upper() not in ("OPEN", "SUSPENDED"):
            continue
        btype = str((offer.get("betOfferType") or {}).get("name") or "")
        name = str(offer.get("name") or "")
        criterion = (offer.get("criterion") or {}).get("label") or ""
        label = name or criterion
        raw_key = btype or label
        line = None
        for src in (criterion, name, btype):
            mm = _LINE_RE.search(str(src or ""))
            if mm:
                line = float(mm.group(1).replace(",", "."))
                break
        outcomes = []
        for o in offer.get("outcomes") or []:
            price = _kambi_odds_to_float(o.get("odds"))
            if price is None:
                continue
            outcomes.append({"name": str(o.get("label") or ""), "price": price, "point": line})
        if outcomes:
            markets.append({"key": raw_key, "label": label, "line": line, "outcomes": outcomes})
    meta = dict(meta)
    meta["markets"] = markets
    return meta


# --------------------------------------------------------------------------- HTTP (activities)


async def _get_json(client, url: str, params: Optional[dict] = None) -> Optional[dict]:
    try:
        resp = await client.get(url, params=params, headers=_UA)
        if resp.status_code != 200:
            logger.warning("public GET %s -> HTTP %s", url, resp.status_code)
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning("public GET %s -> erreur %r", url, exc)
        return None


async def _get_text(client, url: str) -> Optional[str]:
    try:
        resp = await client.get(url, headers=_UA)
        if resp.status_code != 200:
            logger.warning("public GET %s -> HTTP %s", url, resp.status_code)
            return None
        text = resp.text
        if "PRELOADED_STATE" not in text:
            logger.warning("public GET %s -> 200 mais sans PRELOADED_STATE (%d octets)", url, len(text))
            return None
        return text
    except Exception as exc:
        logger.warning("public GET %s -> erreur %r", url, exc)
        return None


async def fetch_winamax_public(sport: str, max_matches: int = MAX_MATCHES_PER_SPORT) -> Optional[list]:
    """Cotes publiques winamax.fr pour un sport (pages SSR avec PRELOADED_STATE embarqué).

    Note : winamax.fr géo-bloque les IP non françaises et filtre l'empreinte TLS Python
    (Cloudflare) ; depuis un egress cloud non FR, les requêtes échouent -> None (dégradation
    gracieuse, l'autre bookmaker suffit).
    """
    import asyncio

    import httpx

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        hub_html = await _get_text(client, f"{WINAMAX_BASE}/sports")
        sport_ids = dict(WINAMAX_SPORT_IDS)
        if hub_html:
            hub_state = parse_preloaded_state(hub_html)
            if hub_state:
                sport_ids.update(winamax_sport_ids_from_hub(hub_state))
        sport_id = sport_ids.get(sport)
        if sport_id is None:
            logger.warning("winamax: pas d'id de sport pour %s", sport)
            return None
        sport_html = await _get_text(client, f"{WINAMAX_BASE}/sports/{sport_id}")
        if not sport_html:
            return None
        state = parse_preloaded_state(sport_html)
        if not state:
            logger.warning("winamax: PRELOADED_STATE illisible sur /sports/%s", sport_id)
            return None
        events = winamax_events_from_sport_page(state, sport, max_matches=max_matches)
        logger.info("winamax: %d match(s) prematch sur /sports/%s", len(events), sport_id)
        out: list[dict] = []
        for ev in events:
            mid = str(ev.get("id") or "").replace("winamax-", "")
            if mid:
                await asyncio.sleep(0.3)
                match_html = await _get_text(client, f"{WINAMAX_BASE}/match/{mid}")
                if match_html:
                    mstate = parse_preloaded_state(match_html)
                    if mstate:
                        full = winamax_event_from_match_page(mstate, sport)
                        if full:
                            full["id"] = ev["id"]
                            ev = full
            out.append(ev)
        return out or None


async def fetch_unibet_public(sport: str, max_matches: int = MAX_MATCHES_PER_SPORT) -> Optional[list]:
    """Cotes publiques unibet.fr via l'API publique Kambi (GET JSON sans jeton ni cookie).

    Essaie une matrice (domaine x marque x params x chemins listView) et s'arrête au premier
    flux valide, puis détaille les mises de chaque événement via betoffer/event/{id}.json.
    """
    import asyncio

    import httpx

    paths = KAMBI_SPORT_PATHS.get(sport) or [sport]
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for domain in KAMBI_DOMAINS:
            for brand in KAMBI_BRANDS:
                for params in KAMBI_PARAM_SETS:
                    for sport_path in paths:
                        for lv in KAMBI_LISTVIEW_PATHS:
                            url = f"{domain}/offering/v2018/{brand}/{lv.format(sport=sport_path)}"
                            payload = await _get_json(client, url, params)
                            if payload is None:
                                continue
                            items = payload.get("events") or []
                            if items and isinstance(items[0], dict):
                                first = items[0]
                                logger.info(
                                    "kambi debug: payload keys=%s | item keys=%s | event keys=%s | mainBetOffer=%s",
                                    sorted(payload.keys())[:8],
                                    sorted(first.keys())[:12],
                                    sorted((first.get("event") or {}).keys())[:12] if isinstance(first.get("event"), dict) else type(first.get("event")).__name__,
                                    str(first.get("mainBetOffer"))[:200],
                                )
                            events = kambi_events_from_listview(payload, sport, max_matches=max_matches)
                            if not events:
                                continue
                            logger.info(
                                "unibet/kambi: %d événement(s) via %s params=%s", len(events), url, params
                            )
                            out: list[dict] = []
                            for meta in events:
                                eid = str(meta.get("id") or "").replace("unibet-", "")
                                if eid and eid != "None":
                                    await asyncio.sleep(0.3)
                                    bo_url = f"{domain}/offering/v2018/{brand}/betoffer/event/{eid}.json"
                                    bo = await _get_json(client, bo_url, params)
                                    if bo:
                                        types = sorted({str((o.get("betOfferType") or {}).get("name")) for o in (bo.get("betOffers") or [])[:40]})
                                        logger.info("kambi debug: betoffer %s -> %d offers, types=%s", eid, len(bo.get("betOffers") or []), types[:10])
                                        meta = kambi_event_from_betoffers(bo, sport, meta)
                                out.append(meta)
                            return out or None
    return None


async def fetch_public_bookmaker(bookmaker: str, sport: str) -> Optional[list]:
    """Point d'entrée : cotes publiques gratuites pour un bookmaker/sport, ou None."""
    if bookmaker == "winamax_fr":
        return await fetch_winamax_public(sport)
    if bookmaker == "unibet_fr":
        return await fetch_unibet_public(sport)
    return None
