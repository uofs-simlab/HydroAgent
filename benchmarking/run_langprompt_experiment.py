"""LangPrompt enabled, compared with the existing retrieval-disabled baseline.

From the HydroAgent directory:

    python -m benchmarking.run_langprompt_experiment
    python -m benchmarking.run_langprompt_experiment --self-check
    python -m benchmarking.run_langprompt_experiment --run

The first command writes the protocol and the cleaned library. It does not call
a model. --run is the paid step: 25 prompts, 3 repeats, OpenAI only.

Condition A is the 75 completed calls in
repbenchmarking/results/repeat_20261202T181339Z. This runner does not generate
those calls again. Condition B uses at most two of the five closest library
examples, the same limits as Generate plan. Similarity must be at least 0.75.
Only requested steps and prohibitions shared with the benchmark sentence are
sent. A prohibition that opposes the sentence is left out.

The frozen library is a copy of prompts/library/prompts.txt with benchmark
prompts and entries that contain a benchmark prompt removed. The live library
is not edited. Exact copies are also dropped again at selection time.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from server.capabilities.load_catalog import load_catalog
from server.core.plan_rules import (
    cleared_form_planner_request,
    default_symfluence_data_dir,
    prepare_displayed_plan,
    resolve_plan_step_dependencies,
)
from server.llm import prompt_finder
from server.llm import prompt_library
from server.llm.prompt_finder import DEFAULT_EMBEDDING_MODEL
from server.llm.prompt_library import (
    DEFAULT_TOP_K,
    SIMILARITY_ENRICH_THRESHOLD,
    PromptMatch,
    align_library_example,
    enrich_planner_request,
    find_similar_prompts,
)
from server.llm.stage_capture import capture_stages

from benchmarking.config_stage import write_executable_config
from benchmarking.run_evaluation import (
    PAPER_MODELS,
    RESULTS_ROOT,
    _make_provider,
    _provider_ready,
    _write_text,
)
from benchmarking.score import load_prompts, load_references, prompt_dirname, score_prompt, write_json

LIBRARY_FILE = prompt_finder.PROMPTS_FILE
PROVIDER = "openai"
RETRIEVAL_TOP = DEFAULT_TOP_K
MAX_EXAMPLES = 2
REPEATS = 3
BASELINE_DIR = prompt_finder.HYDRO_ROOT / "repbenchmarking" / "results" / "repeat_20261202T181339Z"
PILOT_DIR = RESULTS_ROOT / "langprompt_openai"
PROTOCOL_DIR = RESULTS_ROOT / "langprompt_protocol"
INPUTS = {
    "prompts": prompt_finder.HYDRO_ROOT / "benchmarking" / "inputs" / "prompts.json",
    "references": prompt_finder.HYDRO_ROOT / "benchmarking" / "inputs" / "references.json",
    "planner_prompt": prompt_finder.HYDRO_ROOT / "prompts" / "planner_prompt.txt",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _same_text(left: str, right: str) -> bool:
    return prompt_finder._normalize_text(left) == prompt_finder._normalize_text(right)


def _git_revision() -> str:
    git_dir = prompt_finder.HYDRO_ROOT / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"
    if not head.startswith("ref: "):
        return head
    ref = git_dir / head.removeprefix("ref: ")
    try:
        return ref.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def library_entries(path: Path) -> list[dict[str, str]]:
    raw = path.read_text(encoding="utf-8")
    docs = prompt_finder._parse_numbered_prompts(raw, path.name)
    entries = []
    for doc in docs:
        number = str(doc.metadata.get("number") or "")
        entries.append(
            {
                "number": number,
                "title": str(doc.metadata.get("title") or ""),
                "body": str(doc.metadata.get("body") or ""),
            }
        )
    return entries


def leak_rows(prompts: list[dict], entries: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Benchmark copies, including an entry that contains a benchmark sentence."""
    rows = []
    for entry in entries:
        body = prompt_finder._normalize_text(entry["body"])
        exact: list[str] = []
        contained: list[str] = []
        if not body:
            continue
        for prompt in prompts:
            text = prompt_finder._normalize_text(prompt["text"])
            if not text:
                continue
            if body == text:
                exact.append(prompt["id"])
            elif text in body or body in text:
                contained.append(prompt["id"])
        if exact or contained:
            rows.append(
                {
                    "number": entry["number"],
                    "reason": "exact_benchmark_copy" if exact else "contained_benchmark_text",
                    "prompt_ids": exact or contained,
                    "body": entry["body"],
                }
            )
    return rows


def audit_library(prompts: list[dict], library_path: Path) -> dict[str, Any]:
    """Record benchmark prompts that still appear in a library file."""
    entries = library_entries(library_path)
    rows = []
    for prompt in prompts:
        exact = []
        contained = []
        text = prompt_finder._normalize_text(prompt["text"])
        for entry in entries:
            body = prompt_finder._normalize_text(entry["body"])
            if not body:
                continue
            if body == text:
                exact.append(entry["number"])
            elif text in body or body in text:
                contained.append(entry["number"])
        rows.append(
            {
                "prompt_id": prompt["id"],
                "exact_library_entries": exact,
                "contained_library_entries": contained,
            }
        )
    return {
        "library_file": str(library_path),
        "library_sha256": _sha256(library_path),
        "library_entries": len(entries),
        "prompts_with_exact_copy": [row["prompt_id"] for row in rows if row["exact_library_entries"]],
        "prompts_with_contained_copy": [row["prompt_id"] for row in rows if row["contained_library_entries"]],
        "prompts": rows,
    }


def render_library(entries: list[dict[str, str]]) -> str:
    blocks = [f"{entry['number']}:\n{entry['body'].strip()}\n" for entry in entries]
    return "\n".join(blocks).rstrip() + "\n"


def write_cleaned_library(prompts: list[dict], dest: Path) -> tuple[Path, list[dict[str, Any]]]:
    """Freeze the live library after removing benchmark prompts and copies of them."""
    dest.mkdir(parents=True, exist_ok=True)
    entries = library_entries(LIBRARY_FILE)
    removed = leak_rows(prompts, entries)
    removed_numbers = {row["number"] for row in removed}
    kept = [entry for entry in entries if entry["number"] not in removed_numbers]
    target = dest / "prompts.txt"
    target.write_text(render_library(kept), encoding="utf-8")
    return target, removed


def select_examples(
    matches: list[PromptMatch],
    benchmark_text: str,
    *,
    max_examples: int = MAX_EXAMPLES,
    min_score: float = SIMILARITY_ENRICH_THRESHOLD,
) -> tuple[list[PromptMatch], list[dict[str, Any]]]:
    """Keep examples whose requested steps or prohibitions agree with the prompt."""
    kept: list[PromptMatch] = []
    recorded: list[dict[str, Any]] = []
    for match in matches:
        excluded = _same_text(match.body, benchmark_text)
        below = match.score < min_score
        alignment = align_library_example(benchmark_text, match.body)
        take = not excluded and not below and alignment["usable"] and len(kept) < max_examples
        if take:
            kept.append(match)
        recorded.append(
            {
                "title": match.title,
                "source": match.source,
                "score": match.score,
                "body": match.body,
                "sent_to_model": take,
                "excluded_as_self_match": excluded,
                "below_threshold": below,
                "matched_steps": alignment["matched_steps"],
                "matched_prohibitions": alignment["matched_prohibitions"],
                "conflicts": alignment["conflicts"],
                "usable_portion": alignment["text"],
            }
        )
    return kept, recorded


def retrieval_request(base_request: str, benchmark_text: str, *, api_key: str) -> tuple[str, list[dict[str, Any]]]:
    matches = find_similar_prompts(benchmark_text, api_key=api_key, top=RETRIEVAL_TOP)
    kept, recorded = select_examples(matches, benchmark_text)
    enriched = enrich_planner_request(
        base_request,
        kept,
        max_examples=MAX_EXAMPLES,
        min_score=SIMILARITY_ENRICH_THRESHOLD,
    )
    return enriched, recorded


def input_hashes() -> dict[str, str]:
    return {name: _sha256(path) for name, path in INPUTS.items()}


def baseline_record() -> dict[str, Any]:
    """Describe the retrieval-disabled calls this experiment reuses."""
    protocol_path = BASELINE_DIR / "protocol.json"
    summary_path = BASELINE_DIR / "summary.json"
    record: dict[str, Any] = {
        "path": str(BASELINE_DIR),
        "role": "condition_A_retrieval_disabled",
        "regenerated": False,
    }
    if not protocol_path.is_file() or not summary_path.is_file():
        record["files_present"] = False
        record["matches_current_inputs"] = False
        return record
    protocol = json.loads(protocol_path.read_text(encoding="utf-8"))
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    openai = summary.get("providers", {}).get(PROVIDER, {})
    saved_inputs = protocol.get("inputs", {})
    current = input_hashes()
    hash_match = all(saved_inputs.get(f"{name}_sha256") == digest for name, digest in current.items())
    record.update(
        {
            "files_present": True,
            "provider": PROVIDER,
            "model": protocol.get("providers", {}).get(PROVIDER, {}).get("requested_model"),
            "n_prompts": openai.get("n_prompts"),
            "n_repeats": openai.get("n_repeats"),
            "n_completed_calls": openai.get("n_completed_calls"),
            "matches_current_inputs": hash_match,
            "artifacts": [
                "raw_response.txt",
                "parsed_plan.json",
                "normalized_plan.json",
                "resolved_plan.json",
                "config.yaml",
                "stage_counts.json",
            ],
        }
    )
    return record


def protocol_record(removed: list[dict[str, Any]], cleaned_audit: dict[str, Any]) -> dict[str, Any]:
    baseline = baseline_record()
    return {
        "experiment": "langprompt_retrieval_enabled",
        "status": "prepared_not_launched",
        "provider": PROVIDER,
        "model": PAPER_MODELS[PROVIDER],
        "git_revision": _git_revision(),
        "condition_A": baseline,
        "condition_B": {
            "retrieval": "enabled",
            "calls": 25 * REPEATS,
            "repeats_per_prompt": REPEATS,
            "request": "at most two library examples prepended to the benchmark sentence and the empty Optional UI inputs block",
        },
        "pilot": {
            "path": str(PILOT_DIR),
            "paper_result": False,
            "reason": (
                "The pilot froze the live library, so benchmark copies could be retrieved. "
                "It also generated a new retrieval-disabled call and did not save resolved_plan.json."
            ),
        },
        "library": {
            "source": str(LIBRARY_FILE),
            "source_sha256": _sha256(LIBRARY_FILE),
            "cleaned_sha256": cleaned_audit.get("library_sha256"),
            "entries_after_cleaning": cleaned_audit.get("library_entries"),
            "removed_entries": [row["number"] for row in removed],
            "removal_rule": "Remove an entry whose text equals a benchmark prompt or contains that prompt.",
            "live_library_modified": False,
        },
        "retrieval": {
            "embedding_model": DEFAULT_EMBEDDING_MODEL,
            "candidates": RETRIEVAL_TOP,
            "max_examples_sent": MAX_EXAMPLES,
            "minimum_similarity": SIMILARITY_ENRICH_THRESHOLD,
            "record": "retrieved_examples.json stores title, source, score, body, sent_to_model, excluded_as_self_match, and below_threshold.",
        },
        "inputs": {f"{name}_sha256": digest for name, digest in input_hashes().items()},
        "saved_files": [
            "planner_request.txt",
            "retrieved_examples.json",
            "raw_response.txt",
            "parsed_plan.json",
            "normalized_plan.json",
            "resolved_plan.json",
            "config.yaml",
            "stage_counts.json",
        ],
    }


def assert_ready_to_run(protocol: dict[str, Any], cleaned_audit: dict[str, Any]) -> None:
    baseline = protocol["condition_A"]
    if not baseline.get("files_present"):
        raise SystemExit(f"Missing retrieval-disabled baseline: {BASELINE_DIR}")
    if baseline.get("n_completed_calls") != 75 or baseline.get("n_repeats") != REPEATS:
        raise SystemExit("The OpenAI baseline is not 25 prompts repeated 3 times.")
    if baseline.get("model") != PAPER_MODELS[PROVIDER] or not baseline.get("matches_current_inputs"):
        raise SystemExit("The OpenAI baseline does not match the current model and input files.")
    if cleaned_audit.get("prompts_with_exact_copy") or cleaned_audit.get("prompts_with_contained_copy"):
        raise SystemExit("Cleaned library still contains a benchmark prompt.")


@contextmanager
def _read_frozen_library(snapshot_dir: Path) -> Iterator[None]:
    """Point retrieval at the snapshot. Restores the live library paths afterward."""
    saved = {
        "PROMPTS_DIR": prompt_finder.PROMPTS_DIR,
        "PROMPTS_FILE": prompt_finder.PROMPTS_FILE,
        "CACHE_DIR": prompt_finder.CACHE_DIR,
        "CACHE_STORE": prompt_finder.CACHE_STORE,
        "CACHE_META": prompt_finder.CACHE_META,
    }
    prompt_finder.PROMPTS_DIR = snapshot_dir
    prompt_finder.PROMPTS_FILE = snapshot_dir / "prompts.txt"
    prompt_finder.CACHE_DIR = snapshot_dir / ".cache"
    prompt_finder.CACHE_STORE = prompt_finder.CACHE_DIR / "vectorstore.json"
    prompt_finder.CACHE_META = prompt_finder.CACHE_DIR / "meta.json"
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(prompt_finder, name, value)
        prompt_library._store_cache.clear()


def evaluate_enabled(
    *,
    provider,
    model: str,
    prompt: dict,
    reference: dict | None,
    out_dir: Path,
    data_dir: Path,
    catalog: dict,
    planner_request: str,
    retrieved: list[dict[str, Any]],
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=False)
    _write_text(out_dir / "planner_request.txt", planner_request)
    write_json(out_dir / "retrieved_examples.json", retrieved)
    parsed = None
    normalized = None
    resolved = None
    held = None
    try:
        with capture_stages() as capture:
            held = capture
            finalized = provider.generate_run_plan(model=model, user_request=planner_request)
            parsed = capture.parsed_plan
        if held is not None:
            _write_text(out_dir / "raw_response.txt", held.raw_text())
        if not isinstance(parsed, dict):
            raise RuntimeError("Provider returned a plan without a captured parsed dictionary.")
        normalized = prepare_displayed_plan(finalized, prompt["text"], data_dir=data_dir)
        resolved = resolve_plan_step_dependencies(
            normalized,
            prompt["text"],
            catalog=catalog,
            data_dir=data_dir,
        )
        write_json(out_dir / "parsed_plan.json", parsed)
        write_json(out_dir / "normalized_plan.json", normalized)
        write_json(out_dir / "resolved_plan.json", resolved)
        write_executable_config(resolved, out_dir / "config.yaml")
    except Exception:
        _write_text(out_dir / "error.txt", traceback.format_exc())
        if held is not None and not (out_dir / "raw_response.txt").is_file():
            _write_text(out_dir / "raw_response.txt", held.raw_text())
        if isinstance(parsed, dict) and not (out_dir / "parsed_plan.json").is_file():
            write_json(out_dir / "parsed_plan.json", parsed)
        if isinstance(normalized, dict) and not (out_dir / "normalized_plan.json").is_file():
            write_json(out_dir / "normalized_plan.json", normalized)
        if isinstance(resolved, dict) and not (out_dir / "resolved_plan.json").is_file():
            write_json(out_dir / "resolved_plan.json", resolved)
        raise
    row = score_prompt(
        prompt_id=prompt["id"],
        provider=PROVIDER,
        model=model,
        parsed=parsed,
        normalized=normalized,
        resolved=resolved,
        reference=reference,
    )
    write_json(out_dir / "stage_counts.json", row)
    return row


def write_protocol(out_dir: Path) -> dict[str, Any]:
    prompts = load_prompts(INPUTS["prompts"])
    out_dir.mkdir(parents=True, exist_ok=True)
    snapshot = out_dir / "library_snapshot"
    _cleaned, removed = write_cleaned_library(prompts, snapshot)
    audit = audit_library(prompts, snapshot / "prompts.txt")
    write_json(out_dir / "removed_entries.json", removed)
    write_json(out_dir / "library_audit.json", audit)
    protocol = protocol_record(removed, audit)
    write_json(out_dir / "protocol.json", protocol)
    return protocol


def run_experiment(out_dir: Path | None, repeats: int) -> Path:
    if not _provider_ready(PROVIDER):
        raise SystemExit("Missing OPENAI_API_KEY.")
    prompts = load_prompts(INPUTS["prompts"])
    references = load_references(INPUTS["references"])
    if out_dir is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_dir = RESULTS_ROOT / f"langprompt_{stamp}"
    if out_dir.exists():
        raise SystemExit(f"Refusing to overwrite {out_dir}")
    out_dir.mkdir(parents=True)
    protocol = write_protocol(out_dir)
    audit = load_json_file(out_dir / "library_audit.json")
    assert_ready_to_run(protocol, audit)
    protocol["status"] = "retrieval_enabled"
    write_json(out_dir / "protocol.json", protocol)
    openai_key = __import__("os").environ["OPENAI_API_KEY"]
    data_dir = default_symfluence_data_dir()
    catalog = load_catalog()
    client = _make_provider(PROVIDER)
    model = PAPER_MODELS[PROVIDER]
    with _read_frozen_library(out_dir / "library_snapshot"):
        for prompt in prompts:
            base = cleared_form_planner_request(prompt["text"])
            enriched, recorded = retrieval_request(base, prompt["text"], api_key=openai_key)
            reference = references.get(prompt["id"])
            for repeat in range(1, repeats + 1):
                dest = out_dir / PROVIDER / prompt_dirname(prompt["id"]) / f"run_{repeat:02d}"
                evaluate_enabled(
                    provider=client,
                    model=model,
                    prompt=prompt,
                    reference=reference,
                    out_dir=dest,
                    data_dir=data_dir,
                    catalog=catalog,
                    planner_request=enriched,
                    retrieved=recorded,
                )
                print(f"saved {PROVIDER} {prompt['id']} repeat {repeat}")
    print(f"experiment: {out_dir}")
    return out_dir


def load_json_file(path: Path) -> dict[str, Any]:
    import json

    return json.loads(path.read_text(encoding="utf-8"))


def mark_pilot(path: Path) -> None:
    if not path.is_dir():
        return
    note = (
        "This folder is a pilot. It is not the LangPrompt paper result.\n"
        "The frozen library still contained benchmark prompts, a new retrieval-disabled\n"
        "call was generated, and resolved_plan.json was not saved.\n"
        "Condition A remains repbenchmarking/results/repeat_20261202T181339Z.\n"
    )
    _write_text(path / "PILOT.txt", note)


def self_check() -> None:
    benchmark = "Run SUMMA for the Bow River basin from 2025 to 2026."
    matches = [
        PromptMatch("Prompt 24", benchmark, 1.0, "text", "prompts.txt#24"),
        PromptMatch("Prompt 2", "Run the model for a different basin.", 0.8, "text", "prompts.txt#2"),
        PromptMatch("Prompt 3", "Too distant.", 0.5, "text", "prompts.txt#3"),
    ]
    kept, recorded = select_examples(matches, benchmark)
    if [match.title for match in kept] != ["Prompt 2"]:
        raise SystemExit(f"unexpected kept examples: {kept}")
    if not recorded[0]["excluded_as_self_match"] or recorded[0]["sent_to_model"]:
        raise SystemExit("self match was sent to the model")
    if recorded[2]["sent_to_model"] or not recorded[2]["below_threshold"]:
        raise SystemExit("below-threshold example was sent")
    enriched = enrich_planner_request(
        benchmark,
        kept,
        max_examples=MAX_EXAMPLES,
        min_score=SIMILARITY_ENRICH_THRESHOLD,
    )
    if "Run the model for a different basin." in enriched or "Agreed requested steps: run_model." not in enriched:
        raise SystemExit("enriched request copied the library prompt instead of the agreed step")
    opposing = "Only perform setup and preprocessing. Do NOT run the model."
    conflicted = enrich_planner_request(
        "Include setup, preprocessing, model run, and postprocessing.",
        [PromptMatch("Prompt 6", opposing, 0.9, "text", "prompts.txt#6")],
    )
    if "Do NOT run the model" in conflicted or "Agreed prohibited steps: run_model." in conflicted:
        raise SystemExit("a conflicting prohibition was sent to the planner")
    many = [PromptMatch(f"P{i}", "Run the model.", 0.9, "text", f"prompts.txt#{i}") for i in range(8)]
    kept_many, _recorded_many = select_examples(many, benchmark)
    if len(kept_many) != MAX_EXAMPLES:
        raise SystemExit(f"expected {MAX_EXAMPLES} examples, kept {len(kept_many)}")
    prompts = [{"id": "008", "text": "Create a lumped SUMMA setup."}]
    entries = [
        {"number": "26", "body": "Create a lumped SUMMA setup."},
        {"number": "32", "body": 'Create a lumped SUMMA setup."\n    },'},
        {"number": "4", "body": "Run SUMMA preprocessing for Bow River."},
    ]
    removed = {row["number"] for row in leak_rows(prompts, entries)}
    if removed != {"26", "32"}:
        raise SystemExit(f"unexpected removed entries: {removed}")
    print("self-check ok")


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare or run the OpenAI LangPrompt experiment.")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--run", action="store_true", help="Call OpenAI for the 75 retrieval-enabled evaluations.")
    parser.add_argument("--repeats", type=int, default=REPEATS)
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return
    if args.repeats < 1:
        raise SystemExit("--repeats must be at least 1.")
    mark_pilot(PILOT_DIR)
    if not args.run:
        dest = args.out or PROTOCOL_DIR
        protocol = write_protocol(dest)
        print(f"protocol: {dest / 'protocol.json'}")
        print(f"removed library entries: {', '.join(protocol['library']['removed_entries'])}")
        return
    run_experiment(args.out, args.repeats)


if __name__ == "__main__":
    main()
