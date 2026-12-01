"""Schémas Pydantic du workflow `proposer-combines`.

Honnêteté statistique (contraintes absolues, voir README et docs/methodes-sports.md) :
- le workflow **estime** des probabilités (modèle + statistiques) et ne filtre que sur ces
  estimations ; il ne présente jamais une probabilité comme garantie et ne promet aucun gain ;
- une côte combinée de ~5,0 implique une probabilité implicite d'environ 20 % (avant marge du
  bookmaker) : aucun système ne garantit une probabilité réelle > 50 % sur un tel combiné ;
- si aucun combiné ne satisfait les critères, la sortie est `aucun_combine=true` avec la raison,
  jamais un combiné forcé ;
- aucun pari réel n'est placé : la sortie est une proposition lisible par un humain, avec un
  avertissement jeu responsable obligatoire (champ `avertissement`, toujours non vide).
"""

from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

SPORTS: tuple[str, ...] = ("football", "tennis", "basketball", "handball", "volleyball", "rugby")
BOOKMAKERS: tuple[str, ...] = ("winamax_fr", "unibet_fr")

Sport = Literal["football", "tennis", "basketball", "handball", "volleyball", "rugby"]
Bookmaker = Literal["winamax_fr", "unibet_fr"]
EvidenceLevel = Literal["high", "medium", "low"]

AVERTISSEMENT = (
    "Avertissement jeu responsable : les paris sportifs comportent un risque de perte totale de "
    "la mise. Les performances passées et les probabilités affichées sont des estimations, elles "
    "ne préjugent pas des résultats futurs : aucune probabilité n'est garantie et aucun gain n'est "
    "promis. 18+ : ne misez que ce que vous pouvez perdre. Aide et écoute : "
    "joueurs-info-service.fr — 09 74 75 13 13."
)


class ProposerCombinesInput(BaseModel):
    """Entrée du workflow `proposer-combines` (entrypoint à un seul paramètre modèle)."""

    sports: list[Sport] = Field(default_factory=lambda: list(SPORTS))
    bookmakers: list[Bookmaker] = Field(default_factory=lambda: list(BOOKMAKERS))
    horizon_minutes: int = Field(default=60, ge=60, description="coup d'envoi à >= horizon_minutes de l'exécution")
    cote_cible: float = Field(default=5.0, gt=1.0)
    cote_min: float = Field(default=4.5, gt=1.0)
    cote_max: float = Field(default=5.5, gt=1.0)
    nb_combines: int = Field(default=3, ge=1, le=10)
    max_legs: int = Field(default=4, ge=2, le=8)
    min_proba_leg: float = Field(default=0.60, ge=0.5, le=0.95)
    min_proba_combinee: float = Field(default=0.50, ge=0.0, le=1.0)
    min_edge: float = Field(default=0.05, ge=-1.0, le=1.0)
    min_evidence: str = Field(default="medium", description="niveau de preuve mini des legs : low | medium | high")
    marge_bookmaker: float = Field(default=0.05, ge=0.0, lt=0.5)
    bankroll: float = Field(default=100.0, gt=0)
    kelly_fraction: float = Field(default=0.25, gt=0.0, le=1.0)
    nb_matchs_max: int = Field(default=40, ge=1, le=200)
    modele: str = "mistral-large-latest"
    dry_run: bool = True
    avec_commentaire_llm: bool = True
    fixtures_dir: Optional[str] = Field(
        default=None,
        description="répertoire de fixtures synthétiques (tests hors-ligne ; aucun appel réseau ni LLM)",
    )

    @model_validator(mode="after")
    def _bande_coherente(self) -> "ProposerCombinesInput":
        if self.cote_min >= self.cote_max:
            raise ValueError("cote_min doit être strictement inférieur à cote_max")
        if not (self.cote_min <= self.cote_cible <= self.cote_max):
            raise ValueError("cote_cible doit être dans [cote_min, cote_max]")
        if not self.sports:
            raise ValueError("sports ne peut pas être vide")
        if not self.bookmakers:
            raise ValueError("bookmakers ne peut pas être vide")
        if self.min_evidence not in ("low", "medium", "high"):
            raise ValueError("min_evidence doit être low, medium ou high")
        return self


class Leg(BaseModel):
    """Un leg de combiné : une sélection sur un marché d'un match, chez un bookmaker."""

    sport: str
    competition: str
    match: str
    kickoff: str  # ISO 8601 UTC
    bookmaker: str
    market: str  # clé normalisée du catalogue (worker.sports.markets)
    selection: str  # clé normalisée de la sélection
    line: Optional[float] = None  # ligne paramétrée (total, handicap...) si applicable
    odds: float = Field(gt=1.0)
    proba_estimee: float = Field(ge=0.0, le=1.0)
    proba_implicite: float = Field(ge=0.0, le=1.0)
    edge: float
    confiance: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str = Field(min_length=1)
    evidence_level: EvidenceLevel
    source: str = Field(min_length=1)


class Combine(BaseModel):
    """Un combiné proposé : mono-bookmaker par construction, 2..max_legs legs, un leg max par match."""

    bookmaker: str
    legs: list[Leg] = Field(min_length=2)
    cote_combinee: float = Field(gt=1.0)
    proba_estimee: float = Field(ge=0.0, le=1.0)
    proba_implicite: float = Field(ge=0.0, le=1.0)
    edge: float
    esperance: float  # espérance nette par unité miseée, selon les estimations (pas une garantie)
    mise_suggeree: float = Field(ge=0.0)  # Kelly fractionné, bornée, jamais all-in
    kelly_fraction: float = Field(gt=0.0, le=1.0)


class ProposerCombinesOutput(BaseModel):
    """Sortie du workflow `proposer-combines`."""

    execute_le: str  # ISO 8601 UTC (workflow.now())
    horizon_applique: int  # minutes
    nb_matchs_analyses: int
    sources: list[str]
    combines: list[Combine]
    aucun_combine: bool
    raison: Optional[str] = None
    commentaire_llm: Optional[str] = None
    avertissement: str = Field(min_length=1)
    dry_run: bool = True


class CoteRow(BaseModel):
    """Ligne de cotes normalisée : un événement / marché / sélection / bookmaker."""

    bookmaker: str
    sport: str
    competition: str
    match: str
    match_id: str
    kickoff: str
    market: str
    selection: str
    line: Optional[float] = None
    odds: float
    label_bookmaker: str = ""


class SelectionScoree(BaseModel):
    """Sélection scorée par l'agent analyste (sortie LLM structurée, revalidée en Pydantic)."""

    market: str
    selection: str
    line: Optional[float] = None
    proba_estimee: float = Field(ge=0.0, le=1.0)
    confiance: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str = Field(min_length=1)
    evidence_level: EvidenceLevel = "low"
    insufficient_data: bool = False


class AnalyseMatch(BaseModel):
    """Résultat de l'analyse d'un match par l'agent spécialisé (par sport)."""

    match_id: str
    sport: str
    selections: list[SelectionScoree] = Field(default_factory=list)
