"""Resolve dependencies and gated-step inference for cloud and local plans."""

from __future__ import annotations

import json
from pathlib import Path

from server.capabilities.load_catalog import load_catalog
from server.core.plan_rules import (
    cleared_form_planner_request,
    explicit_requested_steps,
    finish_displayed_plan,
    infer_gated_plan_steps,
    infer_goal_steps_from_request,
    mark_domain_name_confirmed,
    normalize_local_workflow_plan,
    resolve_plan_step_dependencies,
)


def _cloud_plan(**overrides):
    cfg = mark_domain_name_confirmed(
        {
            "domain_name": "Cloud_Test_Basin",
            "experiment_id": "exp_001",
            "pour_point_coords": "51.17/-115.57",
            "experiment_time_start": "2004-01-01 01:00",
            "experiment_time_end": "2007-12-31 23:00",
            "hydrological_model": "SUMMA",
            "domain_def": "delineate",
        }
    )
    cfg.update(overrides.get("config") or {})
    return {
        "config": cfg,
        "steps": overrides.get("steps", ["validate_config"]),
        "needs_user_input": overrides.get("needs_user_input", []),
        "notes": "",
    }


def test_infer_gated_plan_steps_for_cloud_summa_workflow(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    plan = _cloud_plan()
    user_request = "Create a basin semi-distributed SUMMA workflow for Bow River at Banff."
    out = infer_gated_plan_steps(plan, user_request, data_dir=tmp_path)
    steps = out.get("steps") or []
    assert steps != ["validate_config"]
    assert "run_model" in steps
    assert "define_domain" in steps


def test_normalize_local_workflow_plan_infers_before_cloud_early_return(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    plan = _cloud_plan()
    user_request = "Create a cloud SUMMA workflow from scratch for a new basin."
    out = normalize_local_workflow_plan(plan, user_request, data_dir=tmp_path)
    steps = out.get("steps") or []
    assert "run_model" in steps
    assert steps != ["validate_config", "dry_run"]


def test_resolve_plan_step_dependencies_expands_minimal_cloud_plan(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    catalog_path = (
        Path(__file__).resolve().parents[1]
        / "data"
        / "capabilities"
        / "symfluence_operation_catalog.json"
    )
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    plan = _cloud_plan()
    user_request = "Create a SUMMA workflow from scratch for a new basin."
    out = resolve_plan_step_dependencies(
        plan,
        user_request,
        catalog=catalog,
        data_dir=tmp_path,
    )
    steps = out.get("steps") or []
    assert "validate_config" in steps
    assert "setup_project" in steps
    assert "run_model" in steps
    assert "create_pour_point" in steps
    assert steps.index("create_pour_point") < steps.index("define_domain")
    assert len(steps) > 3


PROMPT_008 = (
    "Create a lumped SUMMA setup for domain Bow_lumped with experiment lumped_001 "
    "at pour point 51.35/-116.02. Do not use mizuRoute. "
    "Run from 2010-01-01 to 2010-12-31 with lumped routing and parameter regionalization."
)


def test_run_from_date_window_adds_run_model_when_plan_stops_at_discretize(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    catalog = load_catalog()
    plan = _cloud_plan(
        config={
            "domain_name": "Bow_lumped",
            "experiment_id": "lumped_001",
            "pour_point_coords": "51.35/-116.02",
            "hydrological_model": "SUMMA",
        },
        steps=[
            "validate_config",
            "setup_project",
            "create_pour_point",
            "acquire_attributes",
            "define_domain",
            "discretize_domain",
        ],
    )
    out = resolve_plan_step_dependencies(
        plan,
        PROMPT_008,
        catalog=catalog,
        data_dir=tmp_path,
    )
    steps = out.get("steps") or []
    assert "run_model" in steps
    assert "acquire_forcings" in steps
    assert "model_agnostic_preprocessing" in steps
    assert "model_specific_preprocessing" in steps
    assert "postprocess_results" not in steps
    assert steps.index("discretize_domain") < steps.index("run_model")
    assert (out.get("prohibited_config") or {}).get("routing_model") == ["mizuRoute", "mizuroute"]
    assert not (out.get("notes") or "").startswith("Prohibited: routing_model mizuRoute.")
    assert "mizuRoute" not in (out.get("prohibited_steps") or [])
    assert (out.get("config") or {}).get("routing_model") in (None, "")
    assert "run_model" in infer_goal_steps_from_request(PROMPT_008)


def test_run_from_date_window_does_not_override_do_not_run(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    catalog = load_catalog()
    plan = _cloud_plan(
        steps=[
            "validate_config",
            "setup_project",
            "discretize_domain",
        ],
    )
    user_request = (
        "Run from 2010-01-01 to 2010-12-31. Do not run the model."
    )
    out = resolve_plan_step_dependencies(
        plan,
        user_request,
        catalog=catalog,
        data_dir=tmp_path,
    )
    assert "run_model" not in (out.get("steps") or [])
    assert "run_model" not in infer_goal_steps_from_request(user_request)


PROMPT_001 = (
    "Create a SUMMA workflow for domain BowRiver3 with experiment exp001. "
    "Use pour point 51.3500000/-116.0200000, delineate the domain, and run from "
    "2020-01-01 to 2020-12-31. Include setup, preprocessing, model run, and postprocessing."
)


def test_prompt_001_restores_model_run_and_postprocessing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    catalog = load_catalog()
    plan = _cloud_plan(
        config={
            "domain_name": "BowRiver3",
            "experiment_id": "exp001",
            "pour_point_coords": "51.3500000/-116.0200000",
            "hydrological_model": "SUMMA",
        },
        steps=[
            "validate_config",
            "setup_project",
            "create_pour_point",
            "acquire_attributes",
            "define_domain",
            "discretize_domain",
            "acquire_forcings",
            "model_agnostic_preprocessing",
        ],
    )
    out = finish_displayed_plan(
        plan,
        PROMPT_001,
        catalog=catalog,
        data_dir=tmp_path,
    )
    steps = out.get("steps") or []
    assert "run_model" in steps
    assert "model_specific_preprocessing" in steps
    assert "postprocess_results" in steps
    assert steps.index("model_agnostic_preprocessing") < steps.index("run_model")
    assert steps.index("run_model") < steps.index("postprocess_results")


def test_summa_workflow_without_a_run_request_does_not_add_run_model(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    catalog = load_catalog()
    user_request = (
        "Set up an elevation-distributed SUMMA workflow for domain Bow_elevation "
        "with experiment elev_001. Pour point 51.35/-116.02."
    )
    plan = _cloud_plan(
        steps=["validate_config", "setup_project", "define_domain", "discretize_domain"],
    )
    out = resolve_plan_step_dependencies(
        plan,
        user_request,
        catalog=catalog,
        data_dir=tmp_path,
    )
    assert "run_model" not in (out.get("steps") or [])
    assert "run_model" not in explicit_requested_steps(user_request)


def test_forbidden_download_stays_out_when_model_run_is_restored(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    catalog = load_catalog()
    user_request = (
        "Do not download attributes or forcings. Run the model and postprocess results."
    )
    plan = _cloud_plan(steps=["validate_config", "setup_project"])
    out = resolve_plan_step_dependencies(
        plan,
        user_request,
        catalog=catalog,
        data_dir=tmp_path,
    )
    steps = out.get("steps") or []
    assert "run_model" in steps
    assert "postprocess_results" in steps
    assert "acquire_forcings" not in steps
    assert "acquire_attributes" not in steps


def test_model_prohibited_steps_stay_out_when_the_prompt_names_them(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "server.core.plan_rules.default_symfluence_data_dir",
        lambda: tmp_path,
    )
    catalog = load_catalog()
    user_request = (
        "Reuse existing local SYMFLUENCE data for domain Bow_at_Banff_lumped "
        "with experiment lumped_local_1. Do not include acquire_attributes or acquire_forcings. "
        "Run model-specific preprocessing and postprocess_results for 2004-01-05 to 2004-01-19. "
        "Do not run the model."
    )
    plan = _cloud_plan(
        config={
            "domain_name": "Bow_at_Banff_lumped",
            "experiment_id": "lumped_local_1",
            "experiment_time_start": "2004-01-05 01:00",
            "experiment_time_end": "2004-01-19 23:00",
        },
        steps=[
            "validate_config",
            "setup_project",
            "create_pour_point",
            "define_domain",
            "discretize_domain",
            "acquire_forcings",
            "model_agnostic_preprocessing",
            "model_specific_preprocessing",
            "postprocess_results",
        ],
    )
    plan["prohibited_steps"] = []
    out = resolve_plan_step_dependencies(
        plan,
        user_request,
        catalog=catalog,
        data_dir=tmp_path,
    )
    steps = out.get("steps") or []
    assert "acquire_forcings" not in steps
    assert "acquire_attributes" not in steps
    assert "run_model" not in steps
    assert "model_specific_preprocessing" in steps
    assert "postprocess_results" in steps
    assert out.get("prohibited_steps") == [
        "acquire_attributes",
        "acquire_forcings",
        "run_model",
    ]
    assert "acquire_forcings" in explicit_requested_steps(user_request)
    assert "acquire_forcings" not in explicit_requested_steps(
        user_request,
        prohibited=out["prohibited_steps"],
    )


def test_cleared_form_planner_request_matches_empty_input_tab():
    text = "Create a SUMMA workflow."
    request = cleared_form_planner_request(text)
    assert request == (
        "Create a SUMMA workflow.\n\nOptional UI inputs (use ONLY if non-empty):\n"
    )
