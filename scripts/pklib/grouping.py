"""Work-episode grouping: deterministic pass plus optional LLM pass.

Design doc 11, 5.2. The deterministic pass uses only filename evidence and
never calls the model; ambiguous remainders (>= 2 sources) go to a cheap
instruct-model grouping task, and whatever the model cannot place becomes
a single-source group. A failed LLM grouping task degrades to singletons
with a warning — grouping failures never block case analysis.
"""
from __future__ import annotations

import re
from pathlib import Path

#: ``conversation_<token>[_partN]`` / ``conv_<token><digits>`` series.
_SERIES_RE = re.compile(r"(?i)^(?:conv|conversation)[_-]([a-z]+)(?:[_-]part\d+|[_-]?\d+)*$")
#: Trailing part numbers / digits for the repeated-base-name rule.
_TRAILING_NUM_RE = re.compile(r"(?i)(?:[_-]part\d+|[_-]?\d+)*$")


def _slug(value: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:limit] or "group"


def deterministic_groups(sources: list[dict]) -> tuple[list[dict], list[dict]]:
    """Cluster sources using filename evidence only.

    ``sources``: dicts with ``id``, ``original_name``. Returns
    ``(groups, unassigned)`` where each group has the shape of the
    ``grouping.json`` schema items (group_id, title, source_ids, episode,
    confidence, rationale).
    """
    series: dict[str, list[dict]] = {}
    singles: list[dict] = []
    for s in sources:
        stem = Path(s["original_name"]).name
        stem = stem.rsplit(".", 1)[0] if "." in stem else stem
        m = _SERIES_RE.match(stem)
        if m:
            series.setdefault(m.group(1).lower(), []).append(s)
        else:
            singles.append(s)

    groups: list[dict] = []
    for key in sorted(series):
        members = sorted(series[key], key=lambda s: s["original_name"])
        groups.append(
            {
                "group_id": f"GRP-{_slug(key)}",
                "title": (
                    f"Conversation series {key}"
                    if len(members) > 1
                    else f"Conversation {key} (single file)"
                ),
                "source_ids": [s["id"] for s in members],
                "episode": "conversation",
                "confidence": "high" if len(members) >= 2 else "medium",
                "rationale": (
                    f"{len(members)} files share filename series token '{key}'"
                    if len(members) >= 2
                    else "single file with an explicit series token"
                ),
            }
        )

    base_map: dict[str, list[dict]] = {}
    for s in singles:
        stem = Path(s["original_name"]).name
        stem = stem.rsplit(".", 1)[0] if "." in stem else stem
        base = _TRAILING_NUM_RE.sub("", stem).strip(" _-")
        if base and base != stem:
            base_map.setdefault(base, []).append(s)
    grouped_ids: set[str] = set()
    for base in sorted(base_map):
        members = sorted(base_map[base], key=lambda s: s["original_name"])
        if len(members) >= 2:
            groups.append(
                {
                    "group_id": f"GRP-{_slug(base)}",
                    "title": f"Series {base}",
                    "source_ids": [s["id"] for s in members],
                    "episode": "other",
                    "confidence": "medium",
                    "rationale": f"{len(members)} files share base name '{base}'",
                }
            )
            grouped_ids.update(s["id"] for s in members)

    unassigned = [s for s in singles if s["id"] not in grouped_ids]
    return groups, unassigned


def singleton_group(source: dict) -> dict:
    return {
        "group_id": f"GRP-{_slug(source['id'])}",
        "title": source["original_name"],
        "source_ids": [source["id"]],
        "episode": "other",
        "confidence": "low",
        "rationale": "single source without series evidence",
    }


def filter_llm_groups(result: dict, allowed_source_ids: set[str]) -> list[dict]:
    """Sanitize a validated LLM grouping result.

    Drops groups containing unknown IDs, duplicate sources or empty groups;
    each source may appear in at most one group.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for group in result.get("groups", []):
        ids = [s for s in group.get("source_ids", []) if s in allowed_source_ids and s not in seen]
        if not ids:
            continue
        seen.update(ids)
        out.append({**group, "source_ids": ids})
    return out
