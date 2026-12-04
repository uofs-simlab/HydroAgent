"""LangPrompt integration for HydroAgent semantic prompt library."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from importlib import import_module
from typing import Any

DEFAULT_TOP_K = 5
SIMILARITY_ENRICH_THRESHOLD = 0.75

_store_cache: dict[tuple[str, str], Any] = {}
_PROMPT_FINDER: Any | None = None
_PROMPT_FINDER_ERROR: str | None = None


@dataclass(frozen=True)
class PromptMatch:
    title: str
    body: str
    score: float
    query_type: str
    source: str

    @classmethod
    def from_document(cls, doc: Any, score: float) -> PromptMatch:
        return cls(
            title=str(doc.metadata.get("title", "Prompt")),
            body=str(doc.metadata.get("body", doc.page_content)),
            score=float(score),
            query_type=str(doc.metadata.get("query_type", "text")),
            source=str(doc.metadata.get("source", "")),
        )


def _prompt_finder() -> Any:
    global _PROMPT_FINDER, _PROMPT_FINDER_ERROR
    if _PROMPT_FINDER is not None:
        return _PROMPT_FINDER
    if _PROMPT_FINDER_ERROR is not None:
        raise ImportError(_PROMPT_FINDER_ERROR)
    try:
        _PROMPT_FINDER = import_module("server.llm.prompt_finder")
        return _PROMPT_FINDER
    except ImportError as exc:
        _PROMPT_FINDER_ERROR = str(exc)
        raise


def langprompt_available() -> bool:
    try:
        _prompt_finder()
        return True
    except ImportError:
        return False


def langprompt_import_error() -> str | None:
    try:
        _prompt_finder()
        return None
    except ImportError as exc:
        return str(exc)


def _store_cache_key(api_key: str) -> tuple[str, str]:
    pf = _prompt_finder()
    docs = pf.load_prompts()
    fingerprint = pf._fingerprint(docs) if docs else "empty"
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    return key_hash, fingerprint


def get_vector_store(*, api_key: str, rebuild: bool = False) -> Any:
    """Return a cached LangPrompt vector store for the current library fingerprint."""
    pf = _prompt_finder()
    pf.load_api_key(api_key)
    cache_key = _store_cache_key(api_key)
    if not rebuild and cache_key in _store_cache:
        return _store_cache[cache_key]
    store = pf.build_store(rebuild=rebuild)
    _store_cache[cache_key] = store
    return store


def find_similar_prompts(
    query: str,
    *,
    api_key: str,
    top: int = DEFAULT_TOP_K,
    rebuild: bool = False,
) -> list[PromptMatch]:
    pf = _prompt_finder()
    store = get_vector_store(api_key=api_key, rebuild=rebuild)
    user_query = pf.prepare_query(query)
    results = pf.find_relevant(store, user_query.search_text, k=max(1, top))
    return [PromptMatch.from_document(doc, score) for doc, score in results]


def save_prompt_to_library(
    query: str,
    *,
    api_key: str,
    rebuild: bool = False,
) -> bool:
    """Append a user prompt to the library unless it already exists."""
    pf = _prompt_finder()
    store = get_vector_store(api_key=api_key, rebuild=rebuild)
    user_query = pf.prepare_query(query)
    saved = pf.save_user_query(store, user_query)
    if saved is not None:
        _store_cache.pop(_store_cache_key(api_key), None)
    return saved is not None


def display_body(match: PromptMatch, *, show_raw: bool = False) -> str:
    pf = _prompt_finder()
    if show_raw or match.query_type != "config_yaml":
        return match.body
    return pf._extract_search_text(match.body)


def align_library_example(user_request: str, example_body: str) -> dict[str, Any]:
    """Keep the part of a library prompt that agrees with the user.

    A library prompt often names extra steps, including a prohibition the user
    did not ask for. Only requested steps and prohibitions present in both texts
    are usable. A step the library prohibits while the user requests it, or the
    reverse, is recorded as a conflict and is left out of the planner text.
    """
    from server.core.plan_rules import explicit_requested_steps, steps_forbidden_in_request

    user_banned = steps_forbidden_in_request(user_request)
    example_banned = steps_forbidden_in_request(example_body)
    user_requested = explicit_requested_steps(user_request, prohibited=user_banned)
    example_requested = explicit_requested_steps(example_body, prohibited=example_banned)
    conflicts: list[str] = []
    for step in user_requested:
        if step in example_banned and step not in conflicts:
            conflicts.append(step)
    for step in example_requested:
        if step in user_banned and step not in conflicts:
            conflicts.append(step)
    matched_steps = [step for step in user_requested if step in example_requested and step not in conflicts]
    matched_prohibitions = [step for step in user_banned if step in example_banned]
    lines: list[str] = []
    if matched_steps:
        lines.append("Agreed requested steps: " + ", ".join(matched_steps) + ".")
    if matched_prohibitions:
        lines.append("Agreed prohibited steps: " + ", ".join(matched_prohibitions) + ".")
    return {
        "matched_steps": matched_steps,
        "matched_prohibitions": matched_prohibitions,
        "conflicts": conflicts,
        "usable": bool(matched_steps or matched_prohibitions),
        "text": " ".join(lines),
    }


def enrich_planner_request(
    base_request: str,
    matches: list[PromptMatch],
    *,
    max_examples: int = 2,
    min_score: float = SIMILARITY_ENRICH_THRESHOLD,
) -> str:
    """Prepend the agreeing part of similar prompts, not the whole library text."""
    chosen: list[tuple[PromptMatch, dict[str, Any]]] = []
    for match in matches:
        if match.score < min_score or len(chosen) >= max_examples:
            continue
        alignment = align_library_example(base_request, display_body(match))
        if alignment["usable"]:
            chosen.append((match, alignment))
    if not chosen:
        return base_request

    lines = [
        "Similar past workflow requests from the prompt library.",
        "Each example lists only the requested steps and prohibitions that agree with the user request below.",
        "Ignore every other step in the past request.",
        "",
    ]
    for index, (match, alignment) in enumerate(chosen, start=1):
        lines.extend(
            [
                f"Example {index} (similarity {match.score:.2f}):",
                str(alignment["text"]),
                "",
            ]
        )
    lines.extend(["---", "User request:", base_request.strip()])
    return "\n".join(lines).strip() + "\n"
