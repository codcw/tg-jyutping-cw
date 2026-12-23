"""Cantonese Jyutping transliteration with highlighted CJK clusters."""

from __future__ import annotations

import re
from dataclasses import dataclass
import pycantonese

# Matches CJK Unified Ideographs + Extension A + Compatibility Ideographs.
# Keeping consecutive characters together forms a single "cluster".
_CJK_CLUSTER_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")


@dataclass(frozen=True)
class ClusterHighlight:
    """Delimiters used to visually separate each transliterated cluster."""

    prefix: str = "【"
    suffix: str = "】"


def _cluster_to_jyutping(cluster: str) -> str:
    """Convert a contiguous Chinese character cluster into a Jyutping string."""
    segments = pycantonese.characters_to_jyutping(cluster)
    parts: list[str] = []

    for chars, jyutping in segments:
        if jyutping:
            parts.append(jyutping)
        else:
            # Fallback if a rare character has no Jyutping entry in the lexicon.
            parts.append(chars)

    return " ".join(parts)


def transliterate_text(
    text: str,
    highlight: ClusterHighlight | None = None,
) -> str:
    """Return `text` with CJK clusters replaced by highlighted Jyutping.

    Non-CJK characters, whitespace, and punctuation are preserved verbatim.
    """
    if not text:
        return ""

    style = highlight or ClusterHighlight()

    def _replace(match: re.Match[str]) -> str:
        cluster = match.group(0)
        jyutping = _cluster_to_jyutping(cluster)
        return f"{style.prefix}{jyutping}{style.suffix}"

    return _CJK_CLUSTER_RE.sub(_replace, text)
