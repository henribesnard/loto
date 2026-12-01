"""Catalogue normalisé des marchés sportifs et mapping bookmakers (winamax_fr / unibet_fr).

Chaque marché définit : clé normalisée, sport, libellé FR, **labels Winamax FR** et
**labels Unibet FR** (plus alias "odds_api" pour une API de cotes licenciée type The Odds API),
type de ligne (fixe / paramétrée), paramètre de ligne éventuel, et **sens des sélections**
(`selection_labels` : clé normalisée -> libellé FR).

Le collecteur de cotes lit les marchés **réellement offerts** par le flux pour chaque événement
et les mappe vers ce catalogue via `normalize_market` / `parse_outcome`. Un marché (ou une
sélection) non mappable est **ignoré, jamais deviné**.
"""

import re
import unicodedata
from typing import Optional

from pydantic import BaseModel, Field

from worker.sports.models import SPORTS

ODDS_API = "odds_api"


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


class MarketDef(BaseModel):
    key: str  # ex. "football.result_1x2"
    sport: str
    label_fr: str
    family: str  # moneyline3 | moneyline2 | double_chance | totals | spreads | spreads3 | btts | oui_non | odd_even | exact | margin | clean_sheet | player_prop | combo
    line_type: str = "fixe"  # "fixe" | "parametree"
    parametre: Optional[str] = None  # "line" | "periode" | "joueur" | "set" | "manche" | "quart" | "equipe"
    selection_labels: dict[str, str] = Field(default_factory=dict)  # clé -> libellé FR (sens des sélections)
    dynamic_selections: bool = False  # sélections dynamiques (score exact, joueur, marge...)
    aliases: dict[str, list[str]] = Field(default_factory=dict)  # bookmaker -> libellés/keys reconnus


def _m(
    key: str,
    sport: str,
    label_fr: str,
    family: str,
    selection_labels: dict[str, str],
    winamax: list[str],
    unibet: list[str],
    odds_api: Optional[list[str]] = None,
    line_type: str = "fixe",
    parametre: Optional[str] = None,
    dynamic: bool = False,
) -> MarketDef:
    aliases = {"winamax_fr": winamax, "unibet_fr": unibet}
    if odds_api:
        aliases[ODDS_API] = odds_api
    return MarketDef(
        key=key,
        sport=sport,
        label_fr=label_fr,
        family=family,
        selection_labels=selection_labels,
        line_type=line_type,
        parametre=parametre,
        dynamic_selections=dynamic,
        aliases=aliases,
    )


_SEL_1X2 = {"1": "Victoire domicile", "X": "Match nul", "2": "Victoire extérieur"}
_SEL_12 = {"1": "Victoire domicile", "2": "Victoire extérieur"}
_SEL_DC = {"1X": "1 ou X", "X2": "X ou 2", "12": "1 ou 2"}
_SEL_OUINON = {"oui": "Oui", "non": "Non"}
_SEL_OVERUNDER = {"over": "Plus de {line}", "under": "Moins de {line}"}
_SEL_OUINON_BOOL = {"oui": "Oui", "non": "Non"}
_SEL_PAIRIMPAIR = {"pair": "Pair", "impair": "Impair"}
_SEL_1_2 = {"1": "Domicile", "2": "Extérieur"}
_SEL_1N2 = {"1": "Domicile", "N": "Nul", "2": "Extérieur"}

_CATALOG: list[MarketDef] = [
    # ---------------- Football ----------------
    _m("football.result_1x2", "football", "Résultat du match (1X2)", "moneyline3", _SEL_1X2,
       ["1N2", "Match - 1N2", "Résultat du match (1N2)", "Match - Résultat final", "Résultat final (1N2)", "Résultat du match"],
       ["Match - 1N2", "Résultat final", "1N2", "Match", "Résultat du match", "1X2", "Full time result", "Match result", "Résultat"], ["h2h", "h2h_3_way"]),
    _m("football.double_chance", "football", "Double chance (1X / X2 / 12)", "double_chance", _SEL_DC,
       ["Double chance", "1X/12/X2"], ["Double chance", "Double Chance"], ["double_chance"]),
    _m("football.btts", "football", "Les deux équipes marquent (oui/non)", "btts", _SEL_OUINON,
       ["Les deux équipes marquent", "BTTS", "Both teams to score"], ["Les deux équipes marquent (BTTS)", "BTTS", "Both teams to score", "Les deux équipes marquent"], ["btts"]),
    _m("football.total_buts", "football", "Total de buts over/under", "totals", _SEL_OVERUNDER,
       ["Total de buts", "Over/Under buts", "Nombre total de buts", "Total buts"],
       ["Total de buts - Plus/Moins", "Plus/Moins de buts", "Total", "Totals", "Over/Under", "Goals total", "Plus de/Moins de"], ["totals"], "parametree", "line"),
    _m("football.handicap_europeen", "football", "Handicap européen (1N2)", "spreads3", _SEL_1N2,
       ["Handicap européen", "Handicap 1N2", "Handicap européen (1N2)"], ["Handicap européen", "European handicap", "Handicap 1X2", "Handicap européen (1N2)"]),
    _m("football.handicap_asiatique", "football", "Handicap asiatique", "spreads", _SEL_1_2,
       ["Handicap asiatique", "Handicap", "Asian handicap"], ["Handicap asiatique", "Handicap", "Asian handicap"], ["spreads", "alternate_spreads"], "parametree", "line"),
    _m("football.score_exact", "football", "Score exact", "exact", {},
       ["Score exact", "Correct score", "Exact score"], ["Score exact", "Correct score", "Exact score"], ["correct_score"], dynamic=True),
    _m("football.buts_mi_temps", "football", "Buts par mi-temps over/under (1MT / 2MT)", "totals", _SEL_OVERUNDER,
       ["Buts par mi-temps", "Total buts 1MT/2MT", "Mi-temps - buts"], ["Buts par mi-temps - Plus/Moins", "Half time total", "Buts 1MT/2MT"], None, "parametree", "periode"),
    _m("football.tirs_cadres_total", "football", "Total de tirs cadrés over/under", "totals", _SEL_OVERUNDER,
       ["Total de tirs cadrés", "Tirs cadrés over/under"], ["Tirs cadrés - Plus/Moins", "Shots on target", "Tirs cadrés"], None, "parametree", "line"),
    _m("football.corners_total", "football", "Total de corners over/under", "totals", _SEL_OVERUNDER,
       ["Total de corners", "Corners over/under"], ["Corners - Plus/Moins", "Corners", "Total corners"], None, "parametree", "line"),
    _m("football.cartons_total", "football", "Total de cartons over/under", "totals", _SEL_OVERUNDER,
       ["Total de cartons", "Cartons over/under"], ["Cartons - Plus/Moins", "Cards", "Cartons"], None, "parametree", "line"),
    _m("football.clean_sheet", "football", "Clean sheet (oui/non par équipe)", "clean_sheet",
       {"equipe_1": "Clean sheet domicile", "equipe_2": "Clean sheet extérieur"},
       ["Clean sheet", "Clean Sheet"], ["Clean sheet", "Clean Sheet"]),
    _m("football.joueur_buteur", "football", "Joueur buteur (oui/non)", "player_prop", _SEL_OUINON_BOOL,
       ["Joueur marque (oui/non)", "Buteur - oui/non", "Anytime scorer"], ["Buteur (oui/non)", "Anytime goalscorer", "Anytime scorer", "Buteur"],
       ["player_to_score_anytime"], "parametree", "joueur", dynamic=True),
    _m("football.buts_encaisses_equipe", "football", "Buts encaissés par une équipe over/under", "totals", _SEL_OVERUNDER,
       ["Buts encaissés par une équipe", "Buts encaissés over/under"], ["Buts encaissés - Plus/Moins", "Team goals conceded", "Buts encaissés"], None, "parametree", "equipe"),
    _m("football.vainqueur_et_total", "football", "Vainqueur + total de buts (combo)", "combo", {},
       ["Vainqueur et total de buts", "Vainqueur + over/under"], ["Vainqueur et total de buts"], None, dynamic=True),
    _m("football.pair_impair", "football", "Nombre total de buts pair/impair", "odd_even", _SEL_PAIRIMPAIR,
       ["Pair/Impair", "Pair-impair buts"], ["Pair/Impair", "Odd/Even", "Even/Odd", "Impair/Pair", "Impair/Pair buts", "Impair/Pair points"], ["odd_even"]),
    # ---------------- Tennis ----------------
    _m("tennis.match_winner", "tennis", "Vainqueur du match (1/2)", "moneyline2", _SEL_12,
       ["Vainqueur du match", "Match - 1/2", "Résultat du match"], ["Vainqueur", "Match - 1/2", "Match", "Winner", "Moneyline", "Result", "Match winner", "Vainqueur du match"], ["h2h"]),
    _m("tennis.handicap_jeux", "tennis", "Handicap de jeux", "spreads", _SEL_12,
       ["Handicap de jeux", "Asian handicap", "Handicap"], ["Handicap de jeux", "Asian handicap", "Handicap"], ["spreads", "alternate_spreads"], "parametree", "line"),
    _m("tennis.handicap_sets", "tennis", "Handicap de sets", "spreads", _SEL_12,
       ["Handicap de sets", "Handicap"], ["Handicap de sets", "Handicap"], None, "parametree", "line"),
    _m("tennis.total_jeux", "tennis", "Total de jeux over/under", "totals", _SEL_OVERUNDER,
       ["Total de jeux", "Over/Under jeux"], ["Total de jeux - Plus/Moins", "Total", "Totals", "Over/Under jeux", "Plus de/Moins de"], ["totals", "alternate_totals"], "parametree", "line"),
    _m("tennis.set_exact", "tennis", "Score exact d'un set", "exact", {},
       ["Score exact d'un set", "Set exact"], ["Set exact"], None, "parametree", "set", dynamic=True),
    _m("tennis.vainqueur_set", "tennis", "Vainqueur d'un set donné (1/2)", "moneyline2", _SEL_12,
       ["Vainqueur d'un set", "Vainqueur set"], ["Vainqueur d'un set", "Set winner", "Vainqueur set"], None, "parametree", "set"),
    _m("tennis.tie_break", "tennis", "Tie-break dans le match (oui/non)", "oui_non", _SEL_OUINON,
       ["Tie-break dans le match", "Tie-break oui/non", "Tie-break", "Tie break"], ["Tie-break dans le match", "Tie-break oui/non", "Tie-break", "Tie break"]),
    _m("tennis.aces_joueur", "tennis", "Total d'aces d'un joueur over/under", "totals", _SEL_OVERUNDER,
       ["Total d'aces d'un joueur", "Aces joueur over/under"], ["Aces joueur - Plus/Moins", "Aces", "Aces joueur"], None, "parametree", "joueur"),
    _m("tennis.double_fautes_joueur", "tennis", "Double fautes d'un joueur over/under", "totals", _SEL_OVERUNDER,
       ["Double fautes d'un joueur", "Double fautes over/under"], ["Double fautes - Plus/Moins"], None, "parametree", "joueur"),
    # ---------------- Basketball ----------------
    _m("basketball.match_winner", "basketball", "Vainqueur du match (1/2, prolongations incluses)", "moneyline2", _SEL_12,
       ["Vainqueur (prolongations incluses)", "Match - 1/2", "Résultat du match"], ["Vainqueur", "Match - 1/2", "Match", "Winner", "Moneyline", "Result", "Match winner", "Vainqueur du match"], ["h2h"]),
    _m("basketball.handicap", "basketball", "Handicap (ligne)", "spreads", _SEL_12,
       ["Handicap", "Handicap ligne"], ["Handicap", "Asian handicap", "Spread"], ["spreads", "alternate_spreads"], "parametree", "line"),
    _m("basketball.total_points", "basketball", "Total de points over/under (match, quart-temps)", "totals", _SEL_OVERUNDER,
       ["Total de points", "Points totaux over/under", "Total points match/QT"], ["Total de points - Plus/Moins", "Total", "Totals", "Plus de/Moins de"], ["totals", "alternate_totals"], "parametree", "periode"),
    _m("basketball.vainqueur_quart", "basketball", "Vainqueur d'un quart-temps (1/2)", "moneyline2", _SEL_12,
       ["Vainqueur d'un quart-temps", "Vainqueur QT"], ["Vainqueur d'un quart-temps", "Quarter winner"]),
    _m("basketball.points_joueur", "basketball", "Points d'un joueur over/under", "totals", _SEL_OVERUNDER,
       ["Points d'un joueur", "Total points joueur"], ["Points joueur - Plus/Moins", "Player points", "Points joueur"], None, "parametree", "joueur"),
    _m("basketball.rebonds_joueur", "basketball", "Rebonds d'un joueur over/under", "totals", _SEL_OVERUNDER,
       ["Rebonds d'un joueur", "Total rebonds joueur"], ["Rebonds joueur - Plus/Moins", "Player rebounds", "Rebonds joueur"], None, "parametree", "joueur"),
    _m("basketball.passes_joueur", "basketball", "Passes décisives d'un joueur over/under", "totals", _SEL_OVERUNDER,
       ["Passes décisives d'un joueur", "Total passes joueur"], ["Passes joueur - Plus/Moins", "Player assists", "Passes joueur"], None, "parametree", "joueur"),
    _m("basketball.pair_impair", "basketball", "Total de points pair/impair", "odd_even", _SEL_PAIRIMPAIR,
       ["Pair/Impair", "Pair-impair points"], ["Pair/Impair", "Odd/Even", "Even/Odd", "Impair/Pair", "Impair/Pair buts", "Impair/Pair points"], ["odd_even"]),
    # ---------------- Handball ----------------
    _m("handball.result_1x2", "handball", "Vainqueur du match (1X2, match nul possible)", "moneyline3", _SEL_1X2,
       ["Match - 1N2", "Résultat du match (1N2)", "Résultat du match", "1N2"], ["Résultat final", "Match - 1N2", "Match", "Résultat du match", "1X2", "Résultat"], ["h2h", "h2h_3_way"]),
    _m("handball.double_chance", "handball", "Double chance (1X / X2 / 12)", "double_chance", _SEL_DC,
       ["Double chance", "Double Chance"], ["Double chance", "Double Chance"], ["double_chance"]),
    _m("handball.total_buts", "handball", "Total de buts over/under", "totals", _SEL_OVERUNDER,
       ["Total de buts", "Over/Under buts"], ["Total de buts - Plus/Moins", "Total", "Totals", "Plus de/Moins de"], ["totals"]),
    _m("handball.handicap", "handball", "Handicap", "spreads", _SEL_1_2,
       ["Handicap", "Asian handicap", "Spread"], ["Handicap", "Asian handicap", "Spread"], ["spreads", "alternate_spreads"], "parametree", "line"),
    _m("handball.buts_mi_temps", "handball", "Total de buts par mi-temps over/under", "totals", _SEL_OVERUNDER,
       ["Buts par mi-temps"], ["Buts par mi-temps - Plus/Moins", "Half time total", "Buts 1MT/2MT"], None, "parametree", "periode"),
    _m("handball.btts", "handball", "Les deux équipes marquent (oui/non)", "btts", _SEL_OUINON,
       ["Les deux équipes marquent", "BTTS"], ["Les deux équipes marquent (BTTS)"], ["btts"]),
    # ---------------- Volleyball ----------------
    _m("volleyball.match_winner", "volleyball", "Vainqueur du match (1/2)", "moneyline2", _SEL_12,
       ["Vainqueur du match", "Match - 1/2"], ["Vainqueur", "Match - 1/2", "Match", "Winner", "Moneyline", "Result", "Match winner", "Vainqueur du match"], ["h2h"]),
    _m("volleyball.handicap_sets", "volleyball", "Handicap de sets", "spreads", _SEL_12,
       ["Handicap de sets", "Handicap"], ["Handicap de sets", "Handicap"], None, "parametree", "line"),
    _m("volleyball.total_sets", "volleyball", "Total de sets over/under (2.5 / 3.5 / 4.5)", "totals", _SEL_OVERUNDER,
       ["Total de sets", "Nombre de sets over/under"], ["Total de sets - Plus/Moins", "Total", "Totals", "Sets total", "Plus de/Moins de"], ["totals", "alternate_totals"], "parametree", "line"),
    _m("volleyball.handicap_points", "volleyball", "Handicap de points (manche)", "spreads", _SEL_1_2,
       ["Handicap de points"], ["Handicap de points"], ["spreads", "alternate_spreads"], "parametree", "line"),
    _m("volleyball.vainqueur_manche", "volleyball", "Vainqueur d'une manche (1/2)", "moneyline2", _SEL_12,
       ["Vainqueur d'une manche", "Vainqueur set"], ["Vainqueur d'une manche", "Set winner", "Vainqueur set"], None, "parametree", "manche"),
    # ---------------- Rugby ----------------
    _m("rugby.result_1x2", "rugby", "Vainqueur du match (1X2)", "moneyline3", _SEL_1X2,
       ["Match - 1N2", "Résultat du match (1N2)", "Résultat du match", "1N2"], ["Résultat final", "Match - 1N2", "Match", "Résultat du match", "1X2", "Résultat"], ["h2h", "h2h_3_way"]),
    _m("rugby.double_chance", "rugby", "Double chance (1X / X2 / 12)", "double_chance", _SEL_DC,
       ["Double chance", "Double Chance"], ["Double chance", "Double Chance"], ["double_chance"]),
    _m("rugby.total_points", "rugby", "Total de points over/under", "totals", _SEL_OVERUNDER,
       ["Total de points", "Points totaux over/under"], ["Total de points - Plus/Moins", "Total", "Totals", "Plus de/Moins de"], ["totals", "alternate_totals"], "parametree", "line"),
    _m("rugby.handicap", "rugby", "Handicap", "spreads", _SEL_1_2,
       ["Handicap", "Asian handicap", "Spread"], ["Handicap", "Asian handicap", "Spread"], ["spreads", "alternate_spreads"], "parametree", "line"),
    _m("rugby.vainqueur_marge", "rugby", "Vainqueur avec marge de points", "margin", {},
       ["Vainqueur avec marge", "Marge de victoire", "Winning margin", "Marge"], ["Vainqueur avec marge", "Marge de victoire", "Winning margin", "Marge"], None, "parametree", "marge", dynamic=True),
    _m("rugby.essais_total", "rugby", "Total d'essais over/under", "totals", _SEL_OVERUNDER,
       ["Total d'essais", "Essais over/under"], ["Essais - Plus/Moins", "Total tries", "Essais"], None, "parametree", "line"),
    _m("rugby.pair_impair", "rugby", "Total de points pair/impair", "odd_even", _SEL_PAIRIMPAIR,
       ["Pair/Impair", "Odd/Even", "Even/Odd", "Impair/Pair", "Impair/Pair buts", "Impair/Pair points"], ["Pair/Impair", "Odd/Even", "Even/Odd", "Impair/Pair", "Impair/Pair buts", "Impair/Pair points"], ["odd_even"]),
]

MARKETS: dict[str, MarketDef] = {m.key: m for m in _CATALOG}
MARKETS_BY_SPORT: dict[str, list[MarketDef]] = {s: [m for m in _CATALOG if m.sport == s] for s in SPORTS}

_DRAW_SYNONYMS = {"draw", "match nul", "nul", "x", "tie", "n"}
_OVER_RE = re.compile(r"(over|plus de|plus|>|sur)\s*([0-9]+(?:[.,][0-9]+)?)", re.I)
_UNDER_RE = re.compile(r"(under|moins de|moins|<|sous)\s*([0-9]+(?:[.,][0-9]+)?)", re.I)
_SCORE_RE = re.compile(r"^\s*([0-9]+)\s*[-–:]\s*([0-9]+)\s*$")
_HANDICAP_RE = re.compile(r"([+-])\s*([0-9]+(?:[.,][0-9]+)?)")


def markets_for_sport(sport: str) -> list[MarketDef]:
    return MARKETS_BY_SPORT.get(sport, [])


def get_market(key: str) -> Optional[MarketDef]:
    return MARKETS.get(key)


def normalize_market(sport: str, bookmaker: str, raw_key: str, raw_label: str = "") -> Optional[MarketDef]:
    """Mappe un marché brut (lu dans le flux de cotes) vers le catalogue normalisé.

    Retourne None si le marché n'est pas mappable : il est alors ignoré, jamais deviné.
    """
    candidates = [raw_key or "", raw_label or ""]
    for mdef in MARKETS_BY_SPORT.get(sport, []):
        for source in (bookmaker, ODDS_API):
            for alias in mdef.aliases.get(source, []):
                norm_alias = _strip_accents(alias).strip()
                for cand in candidates:
                    norm_cand = _strip_accents(cand).strip()
                    if norm_cand and norm_cand == norm_alias:
                        return mdef
    return None


def parse_outcome(
    mdef: MarketDef, outcome_name: str, line: Optional[float], home: str = "", away: str = ""
) -> Optional[tuple[str, Optional[float]]]:
    """Mappe une sélection brute (outcome du flux) vers (clé normalisée, ligne).

    Retourne None si la sélection n'est pas mappable (ignorée, jamais devinée).
    """
    name = (outcome_name or "").strip()
    norm = _strip_accents(name)
    fam = mdef.family

    if fam in ("moneyline3", "moneyline2"):
        if home and _strip_accents(home) and _strip_accents(home) in norm:
            return ("1", line)
        if away and _strip_accents(away) and _strip_accents(away) in norm:
            return ("2", line)
        if norm in _DRAW_SYNONYMS or "nul" in norm:
            return ("X" if fam == "moneyline3" else None, line)
        for sel in mdef.selection_labels:
            if norm == _strip_accents(sel):
                return (sel, line)
        return None
    if fam == "double_chance":
        compact = norm.replace(" ", "").replace("/", "").replace("ou", "")
        mapping = {"1x": "1X", "x2": "X2", "12": "12", "1x2": None}
        if compact in mapping and mapping[compact]:
            return (mapping[compact], line)
        for sel in mdef.selection_labels:
            if norm == _strip_accents(sel):
                return (sel, line)
        return None
    if fam == "totals":
        m_over = _OVER_RE.search(norm)
        m_under = _UNDER_RE.search(norm)
        if m_over:
            val = float(m_over.group(2).replace(",", "."))
            return ("over", val if line is None else line)
        if m_under:
            val = float(m_under.group(2).replace(",", "."))
            return ("under", val if line is None else line)
        if line is not None:
            if "over" in norm or "plus" in norm:
                return ("over", line)
            if "under" in norm or "moins" in norm:
                return ("under", line)
        return None
    if fam in ("spreads", "spreads3"):
        h = _HANDICAP_RE.search(name)
        team_sel = None
        if home and _strip_accents(home) in norm:
            team_sel = "1"
        elif away and _strip_accents(away) in norm:
            team_sel = "2"
        if team_sel is None:
            return None
        if fam == "spreads3" and (norm in _DRAW_SYNONYMS or "nul" in norm):
            return ("N", line)
        if h:
            signed = float(f"{h.group(1)}{h.group(2).replace(',', '.')}")
            return (team_sel, signed)
        return (team_sel, line)
    if fam in ("btts", "oui_non"):
        if norm in ("yes", "oui", "1", "over"):
            return ("oui", line)
        if norm in ("no", "non", "0", "under"):
            return ("non", line)
        return None
    if fam == "odd_even":
        if "impair" in norm or "odd" in norm:
            return ("impair", line)
        if "pair" in norm or "even" in norm:
            return ("pair", line)
        return None
    if fam == "exact":
        m = _SCORE_RE.match(name)
        if m:
            return (f"{m.group(1)}-{m.group(2)}", line)
        return None
    if fam == "margin":
        m = re.match(r"^\s*([0-9]+)\s*[-–]\s*([0-9]+)\s*$", name)
        if m:
            return (f"{m.group(1)}-{m.group(2)}", line)
        return None
    if fam == "clean_sheet":
        if home and _strip_accents(home) in norm:
            return ("equipe_1", line)
        if away and _strip_accents(away) in norm:
            return ("equipe_2", line)
        return None
    if fam in ("player_prop", "combo"):
        if mdef.dynamic_selections:
            if fam == "player_prop":
                if norm in ("yes", "oui"):
                    return ("oui", line)
                if norm in ("no", "non"):
                    return ("non", line)
                if name and len(name) > 1:
                    return (name, line)
                return None
            return (name, line) if name else None
        for sel in mdef.selection_labels:
            if norm == _strip_accents(sel):
                return (sel, line)
        return None
    for sel, label in mdef.selection_labels.items():
        if norm == _strip_accents(sel) or norm == _strip_accents(label):
            return (sel, line)
    if mdef.dynamic_selections and name:
        return (name, line)
    return None


def selection_label(mdef: MarketDef, selection: str, line: Optional[float] = None) -> str:
    """Libellé FR d'une sélection (avec la ligne si paramétrée)."""
    label = mdef.selection_labels.get(selection, selection)
    if line is not None and "{line}" in label:
        label = label.format(line=line)
    if line is not None and mdef.line_type == "parametree" and "{line}" not in mdef.selection_labels.get(selection, ""):
        label = f"{label} ({line:g})"
    return label
