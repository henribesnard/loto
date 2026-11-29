"""Module sports du worker : workflow `proposer-combines` (propositions de combinés sportifs).

Sous-modules :
- `models`   : schémas Pydantic (entrée/sortie/leg/combiné) ;
- `markets`  : catalogue normalisé des marchés + mapping winamax_fr / unibet_fr ;
- `optimizer`: construction déterministe des combinés (mono-bookmaker, bande de côte, Kelly) ;
- `sources_odds` / `sources_stats` : activities de collecte (cotes, statistiques) avec cache et fixtures ;
- `agents`   : activities LLM (analyse par sport, sélection des legs, validation/rédaction).
"""
