"""Workflow conversationnel « proposer-combines-vibe » : l'assistant Vibe Work qui appelle `proposer-combines`.

Ce wrapper rend le workflow `proposer-combines` **publiable et appelable dans Vibe Work** :
il exécute le workflow enfant `proposer-combines` (même déploiement, même entrée) et renvoie
une sortie conversationnelle `ChatAssistantWorkflowOutput` — résumé en français en `content`,
sortie structurée complète en `structuredContent`, et l'avertissement jeu responsable toujours
présent dans le texte. Les probabilités affichées sont des estimations, jamais des garanties.
"""

import mistralai.workflows as workflows
import mistralai.workflows.plugins.mistralai as workflows_mistralai

from worker.sports.models import ProposerCombinesInput, ProposerCombinesOutput
from worker.workflows.proposer_combines import ProposerCombinesWorkflow


def _resume_en_francais(out: ProposerCombinesOutput) -> str:
    """Résumé textuel en français de la sortie (fonction pure, déterministe)."""
    lignes = [
        f"Exécution du {out.execute_le} — horizon appliqué : {out.horizon_applique} min, "
        f"{out.nb_matchs_analyses} match(s) analysé(s), {len(out.sources)} source(s)."
    ]
    if out.aucun_combine:
        lignes.append(f"Aucun combiné recommandé : {out.raison}.")
    else:
        lignes.append(
            f"{len(out.combines)} combiné(s) proposé(s) — probabilités = estimations, jamais des garanties :"
        )
        for i, c in enumerate(out.combines, 1):
            legs = " ; ".join(
                f"{l.match} — {l.market} {l.selection} @ {l.odds:g} (proba estimée {l.proba_estimee:.0%}, "
                f"evidence {l.evidence_level})"
                for l in c.legs
            )
            lignes.append(
                f"{i}. [{c.bookmaker}] cote combinée {c.cote_combinee:.2f}, proba estimée {c.proba_estimee:.1%}, "
                f"edge {c.edge:.1%}, mise suggérée (Kelly x{c.kelly_fraction:.0%}) {c.mise_suggeree:.2f} — legs : {legs}"
            )
    if out.commentaire_llm:
        lignes.append(out.commentaire_llm)
    lignes.append(out.avertissement)
    return "\n".join(lignes)


@workflows.workflow.define(
    name="proposer-combines-vibe",
    workflow_display_name="Proposer des combinés sportifs (assistant Vibe Work)",
    workflow_description=(
        "Assistant Vibe Work : appelle le workflow `proposer-combines` (combinés sportifs mono-bookmaker "
        "winamax_fr/unibet_fr, côte cible ~5,0, coup d'envoi >= horizon_minutes) et répond en français "
        "avec les combinés proposés, leurs justifications et l'avertissement jeu responsable. "
        "Probabilités = estimations, aucun gain garanti."
    ),
)
class ProposerCombinesVibeWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: ProposerCombinesInput) -> workflows_mistralai.ChatAssistantWorkflowOutput:
        result: ProposerCombinesOutput = await workflows.execute_workflow(
            ProposerCombinesWorkflow,
            input,
            execution_id=f"proposer-combines-{workflows.workflow.uuid4()}",
        )
        return workflows_mistralai.ChatAssistantWorkflowOutput(
            content=[workflows_mistralai.TextOutput(text=_resume_en_francais(result))],
            structuredContent=result.model_dump(mode="json"),
        )
