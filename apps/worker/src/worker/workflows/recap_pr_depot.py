"""Workflow Mistral « recap-pr-depot » : récap des PR d'un dépôt GitHub, publié dans Vibe Work / Slack.

Entrée : l'identifiant du dépôt ("owner/repo") et une date de départ facultative
("YYYY-MM-DD" ; si omise, fenêtre glissante : hier, calculée via workflow.now()).
Le workflow liste les pull requests **fusionnées depuis cette date** et celles **encore
ouvertes (en attente de revue)**, chacune avec un résumé en une ligne et son lien, puis
publie le récapitulatif sur Slack dans la conversation de l'utilisateur avec lui-même
(self-DM, retrouvé via auth.test quand le token est un token utilisateur).

La sortie est un `ChatAssistantWorkflowOutput` (contenu texte = récap mrkdwn,
`structuredContent` = données structurées) : le workflow est ainsi publiable comme
assistant conversationnel dans Vibe Work (menu `+` → Workflows) et appelable
directement dans une conversation.

Pipeline : recherche GitHub (API REST) → résumés en une ligne (modèle Mistral) →
formatage du récap (mrkdwn Slack) → publication Slack (Web API).

Toutes les I/O (HTTP GitHub, HTTP Slack, appels LLM) vivent dans des activités ;
le code du workflow lui-même reste déterministe (workflow.now(), aucun import temporalio).

Credentials : jamais en dur dans le code — secrets du déploiement, exposés en variables
d'environnement :
- GITHUB_TOKEN : PAT GitHub (lecture). Sans token, repli sur l'API non authentifiée
  (dépôts publics uniquement, rate-limitée) ;
- SLACK_TOKEN : token Slack. Token utilisateur (xoxp-…) recommandé : le self-DM est
  retrouvé automatiquement via auth.test (scopes chat:write, im:write, users:read).
  Avec un bot token (xoxb-…), fournir `slack_user_id` en entrée.
"""

import json
import os
import re
from datetime import datetime, timedelta
from typing import Optional

from pydantic import BaseModel, Field, field_validator

import mistralai.workflows as workflows
import mistralai.workflows.plugins.mistralai as workflows_mistralai

GITHUB_API = "https://api.github.com"
SLACK_API = "https://slack.com/api"

DEPOT_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

RESUME_SYSTEM_PROMPT = (
    "Tu rédiges des résumés d'activité de dépôt GitHub pour un récapitulatif Slack. "
    "On te fournit une liste de pull requests (numéro, titre, éventuellement un extrait "
    "de la description). Pour chaque PR, rédige UN résumé en UNE SEULE ligne, en français, "
    "factuel (ce que la PR fait / change), 140 caractères maximum. "
    "Réponds UNIQUEMENT par un JSON valide, sans texte autour : "
    '[{"numero": 12, "resume": "..."}, ...]'
)


class RecapPRInput(BaseModel):
    depot: str
    depuis: Optional[str] = None
    max_pr: int = Field(default=30, ge=1, le=100)
    publier_slack: bool = True
    dry_run: bool = True
    slack_user_id: Optional[str] = None
    avec_resumes_llm: bool = True
    modele: str = "mistral-large-latest"

    @field_validator("depot")
    @classmethod
    def _depot_valide(cls, v: str) -> str:
        if not DEPOT_RE.match(v):
            raise ValueError("depot attendu au format 'owner/repo'")
        return v

    @field_validator("depuis")
    @classmethod
    def _date_valide(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if not DATE_RE.match(v):
            raise ValueError("depuis attendu au format YYYY-MM-DD")
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"date invalide : {v}")
        return v


class ItemPR(BaseModel):
    numero: int
    titre: str
    resume: str
    url: str
    auteur: str
    date: str
    etat: str
    brouillon: bool = False
    reviewers: list[str] = Field(default_factory=list)


class PublicationSlack(BaseModel):
    channel: str
    ts: str
    url: Optional[str] = None


class RecapPROutput(BaseModel):
    depot: str
    depuis: str
    execute_le: str
    nb_fusionnes: int
    nb_en_attente: int
    fusionnes: list[ItemPR]
    en_attente: list[ItemPR]
    recap: str
    publication: Optional[PublicationSlack] = None
    publication_erreur: Optional[str] = None
    dry_run: bool


def _tronquer(texte: str, n: int) -> str:
    texte = (texte or "").strip()
    return texte if len(texte) <= n else texte[: n - 1] + "…"


def _echapper_mrkdwn(texte: str) -> str:
    return texte.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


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


def _extraire_resumes_json(texte: str) -> dict[int, str]:
    """Parse défensif de la réponse LLM : liste JSON [{numero, resume}, ...]."""
    debut = texte.find("[")
    fin = texte.rfind("]")
    if debut == -1 or fin == -1 or fin < debut:
        return {}
    try:
        data = json.loads(texte[debut : fin + 1])
    except json.JSONDecodeError:
        return {}
    resumes: dict[int, str] = {}
    if isinstance(data, list):
        for el in data:
            if (
                isinstance(el, dict)
                and isinstance(el.get("numero"), int)
                and isinstance(el.get("resume"), str)
                and el["resume"].strip()
            ):
                resumes[el["numero"]] = _tronquer(el["resume"].strip(), 300)
    return resumes


def _github_token() -> Optional[str]:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def _github_headers(token: Optional[str]) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "rattrapage-depot-workflow",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _github_verifier_reponse(resp) -> None:
    if resp.status_code == 403 and "rate limit" in resp.text.lower():
        raise RuntimeError(
            "GitHub : rate limit atteint en non authentifié — "
            "binder le secret GITHUB_TOKEN sur le déploiement"
        )
    resp.raise_for_status()


async def _github_search(q: str, max_pr: int, token: Optional[str]) -> list[dict]:
    """Appelle GET /search/issues avec pagination (I/O : appelé uniquement depuis une activité)."""
    import httpx

    items: list[dict] = []
    page = 1
    async with httpx.AsyncClient(
        base_url=GITHUB_API, timeout=30.0, headers=_github_headers(token)
    ) as client:
        while len(items) < max_pr:
            resp = await client.get(
                "/search/issues", params={"q": q, "per_page": 100, "page": page}
            )
            _github_verifier_reponse(resp)
            data = resp.json()
            batch = data.get("items") or []
            items.extend(batch)
            total = int(data.get("total_count") or 0)
            if not batch or len(items) >= total or len(items) >= max_pr:
                break
            page += 1
    return items[:max_pr]


async def _github_list_pulls(depot: str, max_pr: int, token: Optional[str]) -> list[dict]:
    """Appelle GET /repos/{depot}/pulls?state=open avec pagination (I/O : activité seule)."""
    import httpx

    pulls: list[dict] = []
    page = 1
    async with httpx.AsyncClient(
        base_url=GITHUB_API, timeout=30.0, headers=_github_headers(token)
    ) as client:
        while len(pulls) < max_pr:
            resp = await client.get(
                f"/repos/{depot}/pulls",
                params={
                    "state": "open",
                    "sort": "created",
                    "direction": "desc",
                    "per_page": 100,
                    "page": page,
                },
            )
            _github_verifier_reponse(resp)
            batch = resp.json()
            if not isinstance(batch, list):
                break
            pulls.extend(batch)
            if len(batch) < 100 or len(pulls) >= max_pr:
                break
            page += 1
    return pulls[:max_pr]


def _item_fusionne(it: dict) -> dict:
    pr = it.get("pull_request") or {}
    return {
        "numero": int(it.get("number") or 0),
        "titre": it.get("title") or "",
        "url": it.get("html_url") or "",
        "auteur": (it.get("user") or {}).get("login") or "",
        "date": pr.get("merged_at") or it.get("closed_at") or "",
        "extrait": _tronquer(it.get("body") or "", 800),
        "etat": "fusionnee",
    }


def _item_ouverte(pr: dict) -> dict:
    return {
        "numero": int(pr.get("number") or 0),
        "titre": pr.get("title") or "",
        "url": pr.get("html_url") or "",
        "auteur": (pr.get("user") or {}).get("login") or "",
        "date": pr.get("created_at") or "",
        "brouillon": bool(pr.get("draft")),
        "reviewers": [
            r.get("login")
            for r in pr.get("requested_reviewers") or []
            if isinstance(r, dict) and r.get("login")
        ],
        "extrait": "",
        "etat": "ouverte",
    }


async def _slack_publier(message: str, slack_user_id: Optional[str], token: str) -> dict:
    """Ouvre le self-DM (conversations.open avec son propre user_id) et poste le message."""
    import httpx

    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=SLACK_API, timeout=20.0, headers=headers) as client:
        uid = slack_user_id
        if uid is None:
            resp = await client.post("/auth.test")
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Slack auth.test a échoué : {data.get('error')}")
            uid = data.get("user_id")
            if not uid:
                raise RuntimeError(
                    "Le token Slack ne donne pas de user_id (bot ?) : "
                    "fournir slack_user_id en entrée du workflow"
                )
        resp = await client.post("/conversations.open", json={"users": uid, "return_im": True})
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Slack conversations.open a échoué : {data.get('error')}")
        channel = (data.get("channel") or {}).get("id")
        if not channel:
            raise RuntimeError("Slack conversations.open : aucun channel retourné")
        resp = await client.post(
            "/chat.postMessage",
            json={"channel": channel, "text": message, "unfurl_links": False},
        )
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Slack chat.postMessage a échoué : {data.get('error')}")
        ts = data.get("ts") or ""
        url: Optional[str] = None
        try:
            resp = await client.post("/chat.getPermalink", json={"channel": channel, "message_ts": ts})
            permalien = resp.json()
            if permalien.get("ok"):
                url = permalien.get("permalink")
        except Exception:
            url = None
        return {"channel": channel, "ts": ts, "url": url}


@workflows.activity(start_to_close_timeout=timedelta(seconds=90), retry_policy_max_attempts=3)
async def rechercher_pr_fusionnes(depot: str, depuis: str, max_pr: int) -> list[dict]:
    q = f"repo:{depot} is:pr is:merged merged:>={depuis}"
    items = await _github_search(q, max_pr, _github_token())
    return [_item_fusionne(it) for it in items]


@workflows.activity(start_to_close_timeout=timedelta(seconds=90), retry_policy_max_attempts=3)
async def lister_pr_ouvertes(depot: str, max_pr: int) -> list[dict]:
    pulls = await _github_list_pulls(depot, max_pr, _github_token())
    return [_item_ouverte(pr) for pr in pulls]


@workflows.activity(start_to_close_timeout=timedelta(minutes=3), retry_policy_max_attempts=2)
async def resumer_prs(items: list[dict], modele: str) -> dict[int, str]:
    from mistralai.workflows.client import get_mistral_client

    client = get_mistral_client()
    resumes: dict[int, str] = {}
    taille_lot = 20
    for i in range(0, len(items), taille_lot):
        lot = items[i : i + taille_lot]
        lignes = []
        for it in lot:
            ligne = f"- #{it['numero']} {it['titre']}"
            if it.get("extrait"):
                ligne += f"\n  extrait : {it['extrait']}"
            lignes.append(ligne)
        prompt = (
            "Pull requests du dépôt :\n" + "\n".join(lignes) + "\n\n"
            "Résume chaque PR en une seule ligne (voir instructions système)."
        )
        resp = await client.chat.complete_async(
            model=modele,
            messages=[
                {"role": "system", "content": RESUME_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
        )
        texte = _content_to_text(resp.choices[0].message.content)
        resumes.update(_extraire_resumes_json(texte))
    return resumes


@workflows.activity(start_to_close_timeout=timedelta(seconds=60), retry_policy_max_attempts=2)
async def publier_sur_slack(message: str, slack_user_id: Optional[str]) -> dict:
    token = os.environ.get("SLACK_TOKEN")
    if not token:
        raise RuntimeError(
            "SLACK_TOKEN manquant : binder le secret slack_token sur le déploiement "
            "(token utilisateur xoxp recommandé pour le self-DM)"
        )
    return await _slack_publier(message, slack_user_id, token)


def _vers_item(d: dict, resumes: dict[int, str]) -> ItemPR:
    return ItemPR(
        numero=d["numero"],
        titre=d["titre"],
        resume=resumes.get(d["numero"]) or d["titre"],
        url=d["url"],
        auteur=d["auteur"],
        date=d["date"],
        etat=d["etat"],
        brouillon=d.get("brouillon", False),
        reviewers=d.get("reviewers", []),
    )


def _formater_recap(
    depot: str,
    depuis: str,
    execute_le: str,
    fusionnes: list[ItemPR],
    en_attente: list[ItemPR],
) -> str:
    lignes = [
        f"*Rattrapage du dépôt `{depot}`* — fusions depuis le {depuis} (exécuté le {execute_le})",
        "",
        f"*Fusionnées ({len(fusionnes)})*",
    ]
    if fusionnes:
        for pr in fusionnes:
            lignes.append(f"• #{pr.numero} — {_echapper_mrkdwn(pr.resume)} — {pr.url}")
    else:
        lignes.append("Aucune pull request fusionnée sur la période.")
    lignes.append("")
    lignes.append(f"*En attente de revue ({len(en_attente)})*")
    if en_attente:
        for pr in en_attente:
            suffixe = " (brouillon)" if pr.brouillon else ""
            revues = f", relecteurs : {', '.join(pr.reviewers)}" if pr.reviewers else ""
            lignes.append(
                f"• #{pr.numero} — {_echapper_mrkdwn(pr.resume)}{suffixe}{revues} — {pr.url}"
            )
    else:
        lignes.append("Aucune pull request ouverte.")
    return "\n".join(lignes)


@workflows.workflow.define(
    name="recap-pr-depot",
    workflow_display_name="Récap des PR d'un dépôt GitHub (fusionnées + en attente de revue)",
    workflow_description=(
        "Étant donné un dépôt GitHub (owner/repo) et éventuellement une date (sinon : hier), "
        "liste les pull requests fusionnées depuis cette date et celles encore ouvertes (en "
        "attente de revue), chacune avec un résumé en une ligne et son lien, puis publie le "
        "récapitulatif sur Slack dans la conversation de l'utilisateur avec lui-même. "
        "Sortie conversationnelle (ChatAssistantWorkflowOutput) : publiable et appelable dans "
        "Vibe Work. dry_run=true : le récap est produit mais aucun message n'est posté."
    ),
)
class RecapPRDepotWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: RecapPRInput) -> workflows_mistralai.ChatAssistantWorkflowOutput:
        execute_le = workflows.workflow.now()
        depuis = input.depuis or (execute_le - timedelta(days=1)).strftime("%Y-%m-%d")
        fusionnes_bruts = await rechercher_pr_fusionnes(input.depot, depuis, input.max_pr)
        ouverts_bruts = await lister_pr_ouvertes(input.depot, input.max_pr)

        resumes: dict[int, str] = {}
        tous = fusionnes_bruts + ouverts_bruts
        if input.avec_resumes_llm and tous:
            resumes = await resumer_prs(tous, input.modele)

        fusionnes = sorted(
            (_vers_item(d, resumes) for d in fusionnes_bruts),
            key=lambda p: p.date,
            reverse=True,
        )
        en_attente = sorted(
            (_vers_item(d, resumes) for d in ouverts_bruts),
            key=lambda p: p.date,
            reverse=True,
        )
        recap = _formater_recap(
            input.depot, depuis, execute_le.isoformat(), fusionnes, en_attente
        )

        publication: Optional[PublicationSlack] = None
        publication_erreur: Optional[str] = None
        if input.publier_slack and not input.dry_run:
            try:
                pub = await publier_sur_slack(recap, input.slack_user_id)
                publication = PublicationSlack(**pub)
            except Exception as exc:
                publication_erreur = f"{type(exc).__name__}: {exc}"

        output = RecapPROutput(
            depot=input.depot,
            depuis=depuis,
            execute_le=execute_le.isoformat(),
            nb_fusionnes=len(fusionnes),
            nb_en_attente=len(en_attente),
            fusionnes=fusionnes,
            en_attente=en_attente,
            recap=recap,
            publication=publication,
            publication_erreur=publication_erreur,
            dry_run=input.dry_run,
        )
        return workflows_mistralai.ChatAssistantWorkflowOutput(
            content=[workflows_mistralai.TextOutput(text=recap)],
            structuredContent=output.model_dump(mode="json"),
        )
