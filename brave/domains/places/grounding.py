"""The cascade grounding gates live in ``brave.shared.grounding`` (shared with the destination
copywriter of the editorial lane); re-exported here so the atrativo lane and its probes keep
their imports."""

from brave.shared.grounding import (
    GENERICAS,
    MIN_GROUNDEDNESS,
    _fold,
    afirmacoes_concretas,
    groundedness,
    groundedness_ratio,
    menciona,
    menciona_municipio,
    termos_identificadores,
)

__all__ = [
    "GENERICAS",
    "MIN_GROUNDEDNESS",
    "_fold",
    "afirmacoes_concretas",
    "groundedness",
    "groundedness_ratio",
    "menciona",
    "menciona_municipio",
    "termos_identificadores",
]
