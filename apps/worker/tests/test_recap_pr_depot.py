"""Tests du workflow recap-pr-depot, hors-ligne et sans serveur Temporal.

Le bac à sable ne peut pas télécharger le serveur de test Temporal, donc on teste :
- l'enregistrement/découverte du workflow et son schéma d'entrée ;
- les activités directement (elles sont appelables hors worker), avec le HTTP mocké
  (helpers `_github_search`, `_github_list_pulls`, `_slack_publier` remplacés) ;
- les helpers purs (mapping, parsing JSON LLM, formatage du récap Slack).
"""

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

import mistralai.workflows as workflows
from worker.workflows import recap_pr_depot as rd

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_workflow_decouvert_et_nomme():
    classes = workflows.discover_all_workflows_in_package("worker.workflows")
    assert rd.RecapPRDepotWorkflow in classes
    definition = workflows.get_workflow_definition(rd.RecapPRDepotWorkflow)
    assert definition.name == "recap-pr-depot"


def test_input_validation():
    rd.RecapPRInput(depot="henribesnard/loto", depuis="2026-11-01")
    assert rd.RecapPRInput(depot="henribesnard/loto").depuis is None
    with pytest.raises(ValidationError):
        rd.RecapPRInput(depot="pas-de-slash", depuis="2026-11-01")
    with pytest.raises(ValidationError):
        rd.RecapPRInput(depot="a/b", depuis="01/11/2026")
    with pytest.raises(ValidationError):
        rd.RecapPRInput(depot="a/b", depuis="2026-13-40")
    with pytest.raises(ValidationError):
        rd.RecapPRInput(depot="a/b", depuis="2026-11-01", max_pr=0)
    with pytest.raises(ValidationError):
        rd.RecapPRInput(depot="a/b", depuis="2026-11-01", max_pr=101)


def test_mapping_items_fusionnes():
    items = [rd._item_fusionne(it) for it in _load("github_search_merged.json")["items"]]
    assert len(items) == 2
    premier = items[0]
    assert premier["numero"] == 101
    assert premier["etat"] == "fusionnee"
    assert premier["url"] == "https://github.com/henribesnard/loto/pull/101"
    assert premier["auteur"] == "henribesnard"
    assert premier["date"] == "2026-11-20T10:15:00Z"
    assert "blocs" in premier["extrait"]


def test_mapping_items_ouvertes():
    items = [rd._item_ouverte(pr) for pr in _load("github_pulls_open.json")]
    assert len(items) == 2
    assert items[0]["etat"] == "ouverte"
    assert items[0]["numero"] == 103
    assert items[0]["brouillon"] is False
    assert items[0]["reviewers"] == ["relecteur1"]
    assert items[1]["brouillon"] is True
    assert items[1]["reviewers"] == []


def test_activites_github_avec_http_mocke(monkeypatch):
    async def faux_search(q, max_pr, token):
        assert "repo:henribesnard/loto" in q
        assert "is:pr" in q and "is:merged" in q
        assert "merged:>=2026-11-01" in q
        return _load("github_search_merged.json")["items"][:max_pr]

    async def faux_pulls(depot, max_pr, token):
        assert depot == "henribesnard/loto"
        return _load("github_pulls_open.json")[:max_pr]

    monkeypatch.setattr(rd, "_github_search", faux_search)
    monkeypatch.setattr(rd, "_github_list_pulls", faux_pulls)

    fusionnes = asyncio.run(rd.rechercher_pr_fusionnes("henribesnard/loto", "2026-11-01", 30))
    ouverts = asyncio.run(rd.lister_pr_ouvertes("henribesnard/loto", 30))
    assert len(fusionnes) == 2
    assert all(f["etat"] == "fusionnee" for f in fusionnes)
    assert len(ouverts) == 2
    assert all(o["etat"] == "ouverte" for o in ouverts)


def test_parse_resumes_llm():
    reponse = "Voici les résumés :\n" + json.dumps(
        _load("llm_resumes.json"), ensure_ascii=False
    ) + "\nBonne journée."
    resumes = rd._extraire_resumes_json(reponse)
    assert resumes[101].startswith("Corrige l'extraction")
    assert resumes[102] == "Documente la méthode de backtest walk-forward."
    assert len(resumes) == 4
    assert rd._extraire_resumes_json("pas de JSON ici") == {}
    assert rd._extraire_resumes_json('[{"numero": "x", "resume": 1}]') == {}


def test_formater_recap():
    fusionnes = [
        rd.ItemPR(
            numero=101,
            titre="t1",
            resume="Résumé <un> & test",
            url="https://github.com/henribesnard/loto/pull/101",
            auteur="henribesnard",
            date="2026-11-20T10:15:00Z",
            etat="fusionnee",
        )
    ]
    en_attente = [
        rd.ItemPR(
            numero=103,
            titre="t3",
            resume="Ajoute le workflow de récap",
            url="https://github.com/henribesnard/loto/pull/103",
            auteur="henribesnard",
            date="2026-11-26T08:30:00Z",
            etat="ouverte",
            brouillon=True,
            reviewers=["relecteur1"],
        )
    ]
    recap = rd._formater_recap(
        "henribesnard/loto", "2026-11-01", "2026-11-26T12:00:00+00:00", fusionnes, en_attente
    )
    assert "henribesnard/loto" in recap
    assert "Fusionnées (1)" in recap
    assert "En attente de revue (1)" in recap
    assert "https://github.com/henribesnard/loto/pull/101" in recap
    assert "&lt;un&gt; &amp; test" in recap
    assert "(brouillon)" in recap and "relecteur1" in recap
    lignes_pr = [l for l in recap.splitlines() if l.startswith("• #")]
    assert len(lignes_pr) == 2

    recap_vide = rd._formater_recap("o/r", "2026-11-01", "2026-11-26T12:00:00Z", [], [])
    assert "Aucune pull request fusionnée" in recap_vide
    assert "Aucune pull request ouverte" in recap_vide


def test_publication_slack_avec_http_mocke(monkeypatch):
    async def faux_slack(message, slack_user_id, token):
        assert token == "xoxp-test"
        assert "Rattrapage" in message
        return {"channel": "D0123ABCD", "ts": "1234567890.123456", "url": "https://workspace.slack.com/archives/D0123ABCD/p1234567890123456"}

    monkeypatch.setattr(rd, "_slack_publier", faux_slack)
    monkeypatch.setenv("SLACK_TOKEN", "xoxp-test")
    pub = asyncio.run(rd.publier_sur_slack("Rattrapage test", None))
    assert pub["channel"] == "D0123ABCD"
    assert pub["ts"] == "1234567890.123456"
    assert pub["url"].startswith("https://")

    monkeypatch.delenv("SLACK_TOKEN")
    with pytest.raises(RuntimeError, match="SLACK_TOKEN"):
        asyncio.run(rd.publier_sur_slack("m", None))


def test_vers_item_repli_titre_sans_resume_llm():
    resumes: dict[int, str] = {}
    item = rd._vers_item(
        {
            "numero": 5,
            "titre": "Titre de la PR",
            "url": "https://github.com/o/r/pull/5",
            "auteur": "a",
            "date": "2026-11-01T00:00:00Z",
            "etat": "ouverte",
        },
        resumes,
    )
    assert item.resume == "Titre de la PR"
    item2 = rd._vers_item(
        {"numero": 5, "titre": "Titre", "url": "u", "auteur": "a", "date": "d", "etat": "fusionnee"},
        {5: "Résumé LLM"},
    )
    assert item2.resume == "Résumé LLM"
