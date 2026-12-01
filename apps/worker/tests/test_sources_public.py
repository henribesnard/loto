"""Tests hors-ligne des scrapers publics (winamax.fr PRELOADED_STATE, Kambi/Unibet).

Aucune I/O réseau : on injecte des payloads synthétiques au format réel des sites.
"""

import json

from worker.sports import sources_public as sp
from worker.sports.sources_odds import _rows_from_event


WINAMAX_SPORT_PAGE_HTML = """
<html><head><script>var PRELOADED_STATE = %s;</script></head><body></body></html>
""" % json.dumps({
    "matches": {
        "72036146": {
            "matchId": "72036146", "title": "Angers - Rennes", "status": "PREMATCH",
            "competitor1Name": "Angers", "competitor2Name": "Rennes",
            "matchStart": 1767228000, "tournamentId": 4, "mainBetId": "1|type=prematch",
        },
        "72036147": {
            "matchId": "72036147", "title": "Live - Exclu", "status": "LIVE",
            "competitor1Name": "A", "competitor2Name": "B", "matchStart": 1767228000,
            "tournamentId": 4, "mainBetId": "2|type=prematch",
        },
    },
    "bets": {
        "1|type=prematch": {
            "title": "Résultat du match", "outcomes": ["o1", "o2", "o3"],
        },
    },
    "odds": {"o1": 1.78, "o2": 3.2, "o3": 3.9},
    "tournaments": {"4": {"name": "Ligue 1"}},
})

WINAMAX_MATCH_PAGE_HTML = """
<html><head><script>var PRELOADED_STATE = %s;</script></head></html>
""" % json.dumps({
    "matches": {"72036146": {
        "matchId": "72036146", "title": "Angers - Rennes", "status": "PREMATCH",
        "competitor1Name": "Angers", "competitor2Name": "Rennes",
        "matchStart": 1767228000, "tournamentId": 4,
    }},
    "bets": {
        "b1": {"title": "Résultat du match", "outcomes": ["o1", "o2", "o3"]},
        "b2": {"title": "Les deux équipes marquent", "outcomes": ["o4", "o5"]},
        "b3": {"title": "Total de buts 2.5", "outcomes": ["o6", "o7"]},
        "b4": {"title": "Marché obscur non mappé", "outcomes": ["o8"]},
    },
    "odds": {"o1": 1.78, "o2": 3.2, "o3": 3.9, "o4": 1.85, "o5": 1.95, "o6": 1.9, "o7": 1.9, "o8": 5.0},
    "outcomes": {
        "o1": {"label": "Angers"}, "o2": {"label": "Match nul"}, "o3": {"label": "Rennes"},
        "o4": {"label": "Oui"}, "o5": {"label": "Non"},
        "o6": {"label": "Plus de 2.5"}, "o7": {"label": "Moins de 2.5"}, "o8": {"label": "?"},
    },
    "tournaments": {"4": {"name": "Ligue 1"}},
})

KAMBI_LISTVIEW = {
    "events": [
        {
            "event": {
                "id": 555000111, "name": "PSG - OM", "start": "2026-12-01T20:00:00Z",
                "participants": [
                    {"name": "PSG", "role": "HOME"}, {"name": "OM", "role": "AWAY"},
                ],
            },
            "mainBetOffer": {
                "name": "Match", "betOfferType": {"name": "Match"},
                "outcomes": [
                    {"label": "1", "odds": 1500},
                    {"label": "N", "odds": 3400},
                    {"label": "2", "odds": 4200},
                ],
            },
            "path": [{"name": "France"}, {"name": "Ligue 1"}],
        },
    ]
}

KAMBI_BETOFFERS = {
    "event": {"id": 555000111, "name": "PSG - OM", "start": "2026-12-01T20:00:00Z"},
    "betOffers": [
        {
            "id": 1, "name": "Match", "betOfferType": {"name": "Match"}, "status": "OPEN",
            "outcomes": [
                {"label": "PSG", "odds": 1500}, {"label": "Nul", "odds": 3400}, {"label": "OM", "odds": 4200},
            ],
        },
        {
            "id": 2, "name": "Les deux équipes marquent", "betOfferType": {"name": "Both teams to score"},
            "status": "OPEN",
            "outcomes": [{"label": "Oui", "odds": 1800}, {"label": "Non", "odds": 2000}],
        },
        {
            "id": 3, "name": "Total", "betOfferType": {"name": "Total"}, "criterion": {"label": "2.5"},
            "status": "OPEN",
            "outcomes": [{"label": "Plus de 2.5", "odds": 1900}, {"label": "Moins de 2.5", "odds": 1900}],
        },
        {
            "id": 4, "name": "Pari fermé", "betOfferType": {"name": "Match"}, "status": "CLOSED",
            "outcomes": [{"label": "1", "odds": 1000}],
        },
    ],
}


def test_parse_preloaded_state():
    state = sp.parse_preloaded_state(WINAMAX_SPORT_PAGE_HTML)
    assert state is not None and "matches" in state
    assert sp.parse_preloaded_state("<html>rien</html>") is None


def test_winamax_sport_page_events():
    state = sp.parse_preloaded_state(WINAMAX_SPORT_PAGE_HTML)
    events = sp.winamax_events_from_sport_page(state, "football")
    assert len(events) == 1  # le match LIVE est exclu
    ev = events[0]
    assert ev["home"] == "Angers" and ev["away"] == "Rennes"
    assert ev["competition"] == "Ligue 1"
    assert ev["kickoff"].startswith("2026-")
    rows, ignored = _rows_from_event(ev, "winamax_fr", "football", None)
    assert len(rows) == 3 and ignored == 0
    sels = {r["selection"]: r["odds"] for r in rows}
    assert sels == {"1": 1.78, "X": 3.2, "2": 3.9}
    assert all(r["market"] == "football.result_1x2" for r in rows)


def test_winamax_match_page_full_markets():
    state = sp.parse_preloaded_state(WINAMAX_MATCH_PAGE_HTML)
    ev = sp.winamax_event_from_match_page(state, "football")
    assert ev is not None
    rows, ignored = _rows_from_event(ev, "winamax_fr", "football", None)
    markets = {r["market"] for r in rows}
    assert "football.result_1x2" in markets
    assert "football.btts" in markets
    assert "football.total_buts" in markets
    assert ignored == 1  # le marché non mappé est ignoré, jamais deviné
    totals = [r for r in rows if r["market"] == "football.total_buts"]
    assert {r["selection"] for r in totals} == {"over", "under"}
    assert all(r["line"] == 2.5 for r in totals)


def test_winamax_hub_sport_ids():
    state = {"sports": [
        {"id": 1, "name": "Football"}, {"id": 2, "name": "Basketball"},
        {"id": 3, "name": "Tennis"}, {"id": 9, "name": "Handball"},
        {"id": 11, "name": "Volley-ball"}, {"id": 7, "name": "Rugby"},
    ]}
    ids = sp.winamax_sport_ids_from_hub(state)
    assert ids["football"] == 1 and ids["tennis"] == 3 and ids["handball"] == 9
    assert ids["volleyball"] == 11 and ids["rugby"] == 7


def test_kambi_listview_events():
    events = sp.kambi_events_from_listview(KAMBI_LISTVIEW, "football")
    assert len(events) == 1
    ev = events[0]
    assert ev["home"] == "PSG" and ev["away"] == "OM"
    assert ev["kickoff"] == "2026-12-01T20:00:00Z"
    assert ev["competition"] == "Ligue 1"
    rows, _ = _rows_from_event(ev, "unibet_fr", "football", None)
    assert len(rows) == 3  # cotes en millièmes converties (1500 -> 1.5)
    assert {r["selection"]: r["odds"] for r in rows} == {"1": 1.5, "X": 3.4, "2": 4.2}


def test_kambi_betoffers_full_markets():
    meta = sp.kambi_events_from_listview(KAMBI_LISTVIEW, "football")[0]
    ev = sp.kambi_event_from_betoffers(KAMBI_BETOFFERS, "football", meta)
    rows, ignored = _rows_from_event(ev, "unibet_fr", "football", None)
    markets = {r["market"] for r in rows}
    assert "football.result_1x2" in markets
    assert "football.btts" in markets
    assert "football.total_buts" in markets
    # l'offre CLOSED est ignorée ; les labels PSG/OM/Nul sont mappés via home/away/nul
    assert all(r["bookmaker"] == "unibet_fr" for r in rows)
    totals = [r for r in rows if r["market"] == "football.total_buts"]
    assert {r["selection"] for r in totals} == {"over", "under"}
    assert all(abs(r["odds"] - 1.9) < 1e-9 for r in totals)


def test_kambi_odds_conversion():
    assert sp._kambi_odds_to_float(1470) == 1.47
    assert sp._kambi_odds_to_float("2000") == 2.0
    assert sp._kambi_odds_to_float(1.85) == 1.85  # déjà décimal
    assert sp._kambi_odds_to_float(-5) is None
    assert sp._kambi_odds_to_float(None) is None


def test_outcome_nul_sur_marche_2way_ignore_sans_crash():
    """Régression : un outcome « Nul » sur un marché 2-way (moneyline2) ne doit pas faire planter le tri."""
    ev = {
        "id": "unibet-1", "home": "A", "away": "B", "kickoff": "2026-12-01T20:00:00Z",
        "competition": "Test", "match": "A - B",
        "markets": [{
            "key": "Match", "label": "Match",
            "outcomes": [
                {"name": "A", "price": 1.5}, {"name": "Nul", "price": 3.0}, {"name": "B", "price": 4.0},
            ],
        }],
    }
    rows, ignored = _rows_from_event(ev, "unibet_fr", "basketball", None)
    assert {r["selection"] for r in rows} == {"1", "2"}
    assert ignored == 1
    from worker.sports.sources_odds import _dedup_rows
    assert len(_dedup_rows(rows)) == 2  # le tri ne plante pas
