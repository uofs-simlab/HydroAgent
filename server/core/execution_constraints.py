"""Persist explicit user prohibitions and pass them to the executing backend."""

from __future__ import annotations

import json
import os
import re
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NoReturn

from server.core.plan_rules import (
    WORKFLOW_STEP_NAMES,
    extract_steps_from_request,
    plan_user_required_steps,
    request_requests_validation_dry_run_only,
    steps_forbidden_in_request,
)
from server.core.ui_config_fields import normalize_routing_model_value, user_forbids_mizuroute


class ConstraintError(RuntimeError):
    """A user prohibition or unavailable check prevents dispatch."""


_NEGATION = r"(?:do\s+not|don['’]t|without|never|skip|avoid|omit|exclude|no|prohibit(?:ed)?|forbid(?:den)?|disallow(?:ed)?)"
_CLAUSE = re.compile(
    r"(?<!\d)\.|\.(?!\d)|[;!?\n]|\bbut\b|(?:,|\b(?:and|or))\s+(?=" + _NEGATION + r"\b)", re.I,
)
_MIZU = r"mizu[_ -]?route"
_PREPROCESS = re.compile(r"\bmodel[-\s]+(specific|agnostic)[-\s]+preprocessing\b", re.I)
_DRY_SETUP = re.compile(r"\bdry[-_\s]+run\s+(?:set[-_\s]?up|setup_project)\b", re.I)
_ROUTING_TARGET = re.compile(
    r"(?:^|\b(?:and|or)\s+)(?:(?:use|using|run|running|enable|include)\s+)?(?:the\s+)?"
    + _MIZU + r"\b", re.I,
)
_SUMMA_ONLY = re.compile(
    r"\b(?:only\s+(?:run\s+|use\s+)?summa\b|summa[- ]only\s+(?:workflow|run|simulation)\b"
    r"|(?:run|use)\s+summa\s+only\s*$)", re.I,
)
_CALIBRATION_TARGET = re.compile(
    r"(?:^|\b(?:and|or)\s+)(?:calibrate|calibrating|(?:run\s+)?calibration)\b", re.I,
)
_DOWNLOAD = {
    "acquire_attributes": r"attributes?",
    "acquire_forcings": r"forcings?",
    "process_observed_data": r"observations?|streamflow",
}
_POSITIVE = {
    "run_model": r"\brun\s+(?:the\s+)?model\b",
    "calibrate_model": r"\bcalibrat(?:e|ion)\b",
    "acquire_attributes": r"\bdownload\b.*\battributes?\b",
    "acquire_forcings": r"\bdownload\b.*\bforcings?\b",
    "process_observed_data": r"\bdownload\b.*\b(?:observations?|streamflow)\b",
}


def _block(reason: str) -> NoReturn:
    raise ConstraintError(f"Execution blocked: {reason}. Clarify the requested workflow before trying again")


def _tokens(value: object, label: str) -> set[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        _block(f"invalid {label}")
    return {item.strip().casefold() for item in value}


def _from_request(request: str) -> tuple[set[str], set[str]]:
    banned = set()
    asked = set()
    no_mizu = False
    asks_mizu = False
    # An upstream plan can have changed a requested dry setup into ordinary setup.
    dry_only = request_requests_validation_dry_run_only(request) or bool(_DRY_SETUP.search(request))
    for clause in _CLAUSE.split(request):
        if not clause.strip():
            continue
        # "Run model-specific preprocessing" requests preprocessing, not run_model.
        clause = _PREPROCESS.sub(lambda m: f"model_{m[1].lower()}_preprocessing", clause)
        found = set(steps_forbidden_in_request(clause))
        negative = re.search(r"\b" + _NEGATION + r"\b", clause, re.I)
        # A single negation may govern several operations in either order.
        tail = clause[negative.end():].lstrip() if negative else ""
        route_ban = (
            user_forbids_mizuroute(clause)
            or _ROUTING_TARGET.search(tail)
            or re.search(r"\b" + _MIZU + r"\s+(?:is\s+)?(?:prohibited|forbidden|disallowed)\b", clause, re.I)
        )
        if not negative and _SUMMA_ONLY.search(clause):
            route_ban = True
        if not route_ban and re.search(r"\b" + _MIZU + r"\b", tail, re.I):
            _block("the scope of the mizuRoute restriction is ambiguous")
        if re.search(r"\b(?:and|or)\s+(?:run(?:ning)?|use|using)\s+(?:the\s+)?summa\b", tail, re.I):
            _block("the scope of the SUMMA restriction is ambiguous")
        if re.search(r"\bdownload(?:ing)?\s+(?:any\s+|all\s+)?data\b", tail, re.I):
            _block("a general data download prohibition cannot be verified")
        if _CALIBRATION_TARGET.search(tail):
            found.add("calibrate_model")
        if re.search(r"\bacquire\s+data\b", tail, re.I):
            found.update(_DOWNLOAD)
        if re.search(r"\bdelineate\b", tail, re.I):
            found.add("define_domain")
        if re.search(r"\bdownload(?:ing)?\b", tail, re.I):
            for step, noun in _DOWNLOAD.items():
                if re.search(r"\b(?:" + noun + r")\b", tail, re.I):
                    found.add(step)
        if (negative or re.search(r"\bonly\s+(?:run|validate|setup|set\s+up|discretize)\b", clause, re.I)) and not (
            found or route_ban or dry_only
        ):
            _block("an explicit restriction could not be interpreted")
        banned.update(found)
        no_mizu = no_mizu or bool(route_ban)
        if not negative and not dry_only:
            asked.update(extract_steps_from_request(clause, WORKFLOW_STEP_NAMES))
            asked.update(step for step, pattern in _POSITIVE.items() if re.search(pattern, clause, re.I))
            asks_mizu = asks_mizu or bool(re.search(r"\b(?:use|run|enable|route\s+with)\s+(?:the\s+)?" + _MIZU, clause, re.I))
    if dry_only:
        banned.update(set(WORKFLOW_STEP_NAMES) - {"validate_config", "dry_run"})
    conflicts = asked & banned
    if "run_model" in banned and "calibrate_model" in asked:
        conflicts.add("calibrate_model")
    if conflicts:
        _block(f"the request both requires and prohibits {', '.join(sorted(conflicts))}")
    if asks_mizu and no_mizu:
        _block("the request both requires and prohibits mizuRoute")
    return banned, {"mizuroute"} if no_mizu else set()


def _collect(plans: list[dict], requests: list[str]) -> dict:
    steps = set()
    routing = set()
    for plan in plans:
        if not isinstance(plan, dict):
            _block("cannot read saved workflow intent")
        if "unresolved_constraint" in plan:
            raise ConstraintError(str(plan["unresolved_constraint"]))
        steps.update(_tokens(plan.get("prohibited_steps", []), "prohibited_steps"))
        values = plan.get("prohibited_config", {})
        if not isinstance(values, dict):
            _block("invalid prohibited_config")
        for key, value in values.items():
            tokens = _tokens(value, f"prohibited_config.{key}")
            if tokens and str(key).casefold() != "routing_model":
                _block(f"cannot verify prohibited configuration field {key}")
            routing.update(normalize_routing_model_value(x).casefold().replace("_", "") for x in tokens)

    for text in requests:
        forbidden, models = _from_request(text)
        steps.update(forbidden)
        routing.update(models)
    if "run_model" in steps:
        steps.add("calibrate_model")
    unknown = steps.difference(WORKFLOW_STEP_NAMES)
    if unknown:
        _block(f"cannot verify prohibited operation {', '.join(sorted(unknown))}")
    if routing - {"mizuroute"}:
        _block("cannot verify the requested routing prohibition")
    return {
        "prohibited_steps": sorted(steps),
        "prohibited_config": {"routing_model": sorted(routing)} if routing else {},
    }


def read_constraint_intent(run_dir: Path, plan: dict, *requests: str) -> dict:
    """Merge the intent ledger, selected plan and user-only conversation."""
    try:
        sources = [plan]
        sources.extend(json.loads(path.read_text(encoding="utf-8"))
                       for path in sorted((run_dir / "constraint_intent").glob("*.json")))
        old_plan = run_dir / "plan.json"
        if old_plan.is_file():
            sources.append(json.loads(old_plan.read_text(encoding="utf-8")))
        prompts = [text for text in requests if text]
        initial = run_dir / "prompt.txt"
        if initial.is_file():
            prompts.append(initial.read_text(encoding="utf-8"))
        chat = run_dir / "chat.json"
        if chat.is_file():
            prompts.extend(msg["content"] for msg in json.loads(chat.read_text(encoding="utf-8"))["messages"]
                           if msg["role"] == "user")
        return _collect(sources, prompts)
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        raise ConstraintError("Execution blocked: saved workflow intent cannot be read. Check the run records") from error


def preserve_constraint_intent(run_dir: Path, plan: dict, *requests: str) -> None:
    """Save restrictions before changing an editable plan or transcript."""
    try:
        record = read_constraint_intent(run_dir, plan, *requests)
    except ConstraintError as error:
        record = {"unresolved_constraint": str(error)}
    if not any(record.values()):
        return

    content = json.dumps(record, sort_keys=True).encode()
    folder = run_dir / "constraint_intent"
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / (sha256(content).hexdigest() + ".json")
    if not destination.exists():
        with NamedTemporaryFile(dir=folder, delete=False) as temp:
            temp.write(content)
        path = Path(temp.name)
        try:
            os.replace(path, destination)
        finally:
            path.unlink(missing_ok=True)


def backend_constraint_args(
    run_dir: Path, plan: dict, steps: list[str], *requests: str, routing_only: bool = False,
) -> list[str]:
    """Reject direct conflicts and carry restrictions into the actual backend call."""
    intent = read_constraint_intent(run_dir, plan, *requests)
    banned = set(intent["prohibited_steps"])
    routing = intent["prohibited_config"].get("routing_model", [])
    conflicts = banned.intersection(set(steps) | plan_user_required_steps(plan))
    if conflicts:
        _block(f"selected operations conflict with prohibitions: {', '.join(sorted(conflicts))}")
    if not banned and not routing:
        return []
    if "dry_run" in steps:
        _block("the backend dry-run boundary has not been verified")
    if routing_only and not routing:
        return []
    # An unpatched CLI rejects the unknown argument and never executes the step.
    return ["--execution-prohibitions", json.dumps({"steps": sorted(banned), "routing_models": routing})]
