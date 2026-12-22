"""What a turn's suggestion is predicted from."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from harness.config.agent import AgentConfig

FEATURE = "prompt_suggestions"

#: ``digest``, the newest messages on the Background model; ``thread``, the
#: whole conversation on the model and account the turn ran on, only from its
#: warm prompt cache; ``auto_thread``, the same where nobody chose it, so a
#: route that says nothing of its cache falls to the digest instead of never
#: suggesting anything.
Context = Literal["digest", "thread", "auto_thread"]

#: Who pays (``Payer``) where the whole thread is read unless the user says
#: otherwise: an account of their own.
_OWN_ACCOUNTS = frozenset({"own_key", "subscription"})


def context_for(config: AgentConfig) -> Context | None:
    """What the turn ``config`` ran suggests from, None with the feature off."""
    if not config.feature_enabled(FEATURE):
        return None
    chosen = config.prompt_suggestions.context
    if chosen is not None:
        return chosen
    # DALTON-HOOK(personal-credentials): the team's shared key or plan is not an account of the user's own
    from src.dalton.credentials import runs_on_shared_team_credential

    if runs_on_shared_team_credential(config):
        return "digest"
    payer = config.credential_payer
    return "auto_thread" if payer is not None and payer.payer in _OWN_ACCOUNTS else "digest"
