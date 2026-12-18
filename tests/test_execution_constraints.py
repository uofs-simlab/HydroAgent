"""Unit policy tests and controlled integration with the pinned SYMFLUENCE CLI.

Set PYTHONPATH to include the patched SYMFLUENCE fork's src directory. The
integration fixtures replace only operation boundaries and unrelated managers.
They never invoke a model binary or a data acquisition handler.
"""

import ast
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from server.core import workflow_executor as worker
from server.core.execution_constraints import (
    ConstraintError,
    backend_constraint_args,
    preserve_constraint_intent,
)

NO_ROUTE = "Use SUMMA. Do not use mizuRoute."
MODEL_STEPS = ["model_specific_preprocessing", "run_model"]


@pytest.mark.parametrize("text,step", [
    ("Run the model but do not run the model.", "model_specific_preprocessing"),
    ("Use mizuRoute and do not use mizuRoute.", "setup_project"),
    ("Do not run the model.", "run_model"),
    ("Do not run the model.", "calibrate_model"),
    ("Do not download attributes or forcings.", "acquire_attributes"),
    ("Do not download attributes or forcings.", "acquire_forcings"),
    ("Do not download observations.", "process_observed_data"),
    ("Do not reroute the water using a proprietary coupling.", "run_model"),
    ("Only validate_config and dry_run.", "dry_run"),
])
def test_policy_blocks_explicit_and_unverifiable_conflicts(tmp_path, text, step):
    with pytest.raises(ConstraintError, match="Clarify"):
        backend_constraint_args(tmp_path, {}, [step], text)


def test_intent_survives_plan_and_conversation_replacement(tmp_path):
    (tmp_path / "prompt.txt").write_text(NO_ROUTE)
    (tmp_path / "chat.json").write_text(json.dumps({"messages": [
        {"role": "user", "content": "Do not download attributes or forcings."},
        {"role": "assistant", "content": "Do not run the model."},
    ]}))
    preserve_constraint_intent(tmp_path, {})
    (tmp_path / "prompt.txt").write_text("Proceed.")
    (tmp_path / "chat.json").unlink()
    (tmp_path / "plan.json").write_text(json.dumps({"steps": ["run_model"]}))
    flag, payload = backend_constraint_args(tmp_path, {}, ["run_model"])
    assert flag == "--execution-prohibitions"
    assert json.loads(payload) == {
        "steps": ["acquire_attributes", "acquire_forcings"], "routing_models": ["mizuroute"],
    }
    with pytest.raises(ConstraintError, match="acquire_forcings"):
        backend_constraint_args(tmp_path, {}, ["acquire_forcings"])


@pytest.mark.parametrize("text", ["mizuRoute is prohibited.", "Never run mizu-route."])
def test_routing_prohibition_wording_survives_dispatch(tmp_path, text):
    flag, payload = backend_constraint_args(tmp_path, {}, ["run_model"], text)
    assert flag == "--execution-prohibitions"
    assert json.loads(payload)["routing_models"] == ["mizuroute"]


def test_unknown_config_prohibition_and_corrupt_ledger_fail_closed(tmp_path):
    with pytest.raises(ConstraintError, match="cannot verify prohibited configuration"):
        backend_constraint_args(tmp_path, {"prohibited_config": {"data_access": ["cloud"]}}, ["run_model"])
    ledger = tmp_path / "constraint_intent"
    ledger.mkdir()
    (ledger / "bad.json").write_text("{")
    with pytest.raises(ConstraintError, match="saved workflow intent cannot be read"):
        backend_constraint_args(tmp_path, {}, ["run_model"])


def write_job(path, steps, text, resume=False):
    path.mkdir()
    (path / "plan.json").write_text(json.dumps({"steps": steps, "config": {}}))
    (path / "config.yaml").write_text(yaml.safe_dump({
        "DOMAIN_NAME": "gate_test",
        "EXPERIMENT_ID": "gate",
        "DOMAIN_DEFINITION_METHOD": "lumped",
        "SUB_GRID_DISCRETIZATION": "GRUs",
        "POUR_POINT_COORDS": "51.17/-115.57",
        "BOUNDING_BOX_COORDS": "51.76/-116.55/50.95/-115.50",
        "HYDROLOGICAL_MODEL": "SUMMA",
        "ROUTING_DELINEATION": "lumped",
        "SYMFLUENCE_DATA_DIR": str(path / "data"),
        "EXPERIMENT_TIME_START": "2004-01-01 01:00",
        "EXPERIMENT_TIME_END": "2004-01-02 23:00",
        "RECORD_PROVENANCE": False,
    }))
    (path / "workflow_job.json").write_text(json.dumps({
        "symfluence_repo": str(path),
        "symfluence_data_dir": str(path / "data"),
        "symfluence_python": sys.executable,
        "resume": resume,
        "user_request": text,
    }))


@pytest.mark.parametrize(("step", "text"), [
    ("run_model", "Do not run the model."),
    ("acquire_attributes", "Do not download attributes or forcings."),
    ("acquire_forcings", "Download forcings but do not download forcings."),
])
def test_worker_direct_conflicts_never_start_a_subprocess(tmp_path, monkeypatch, step, text):
    run = tmp_path / "worker"
    write_job(run, ["setup_project", step], text)
    launches = []
    monkeypatch.setattr(worker, "run_cmd_to_log", lambda *args: launches.append(args))
    assert worker.run_workflow_job(run) == 1
    assert launches == []
    assert "Clarify" in worker.execution_log_path(run).read_text()


@pytest.fixture
def backend(monkeypatch, capsys):
    pytest.importorskip("symfluence")
    from symfluence.cli.commands.base import BaseCommand
    from symfluence.cli.console import Console
    from symfluence.core.registries import R
    from symfluence.main_cli import main
    from symfluence.models.model_manager import ModelManager
    from symfluence.project.manager_factory import LazyManagerDict

    launches = []
    resolved = []

    def make_boundary(kind, model):
        class Boundary:
            model_name = model

            def __init__(self, config, logger, **kwargs):
                launches.append((kind + "_init", model))

            def run_preprocessing(self):
                launches.append(("preprocess", model))

            def run(self):
                launches.append(("run", model))
        return Boundary

    class UnrelatedManager:
        def __getattr__(self, name):
            def operation(*args, **kwargs):
                launches.append(("unrelated", name))
                pytest.fail(f"unexpected operation: {name}")
            return operation

    def create_manager(self, key):
        if key == "model":
            return ModelManager(self._config, self._logger)
        return UnrelatedManager()

    resolve = ModelManager._resolve_model_workflow

    def record_resolution(self):
        result = resolve(self)
        resolved.append(tuple(result))
        return result

    monkeypatch.setattr(LazyManagerDict, "_create_manager", create_manager)
    monkeypatch.setattr(ModelManager, "_resolve_model_workflow", record_resolution)
    monkeypatch.setattr(R.preprocessors, "get", lambda key: make_boundary("preprocess", key))
    monkeypatch.setattr(R.runners, "get", lambda key: make_boundary("run", key))
    monkeypatch.setattr(R.runners, "meta", lambda key: {"runner_method": "run"})

    def command(argv):
        assert argv[1:3] == ["-m", "symfluence"]
        monkeypatch.setattr(sys, "argv", ["symfluence", *argv[3:]])
        capsys.readouterr()
        # The process-wide console normally lives for one CLI invocation.
        monkeypatch.setattr(BaseCommand, "_console", Console())
        code = main()
        output = capsys.readouterr()
        return code, output.out + output.err

    return SimpleNamespace(launches=launches, resolved=resolved, command=command)


def set_routing(config, value):
    data = yaml.safe_load(config.read_text())
    data["ROUTING_DELINEATION"] = value
    assert "ROUTING_MODEL" not in data
    config.write_text(yaml.safe_dump(data))


@pytest.mark.parametrize(("delineation", "prompt", "expected", "permitted"), [
    ("lumped", NO_ROUTE, ("SUMMA",), True),
    ("river_network", NO_ROUTE, ("SUMMA", "MIZUROUTE"), False),
    ("river_network", "Use SUMMA.", ("SUMMA", "MIZUROUTE"), True),
])
def test_normal_dispatch_uses_real_backend_workflow(tmp_path, monkeypatch, backend, delineation, prompt, expected, permitted):
    case = tmp_path / "normal"
    write_job(case, MODEL_STEPS, prompt)
    set_routing(case / "config.yaml", delineation)

    def dispatch(cmd, cwd, log_path):
        result = backend.command(cmd)
        with log_path.open("a") as log:
            log.write(result[1])
        return result

    monkeypatch.setattr(worker, "run_cmd_to_log", dispatch)
    monkeypatch.setattr(worker, "local_catchment_needs_restore", lambda *args, **kw: False)
    code = worker.run_workflow_job(case)
    assert backend.resolved == [expected] * (2 if permitted else 1), worker.execution_log_path(case).read_text()
    if permitted:
        assert code == 0
        assert [event for event in backend.launches if event[0] in ("preprocess", "run")] == [
            (phase, model) for phase in ("preprocess", "run") for model in expected
        ]
    else:
        assert code != 0 and not backend.launches
        text = worker.execution_log_path(case).read_text()
        assert "Execution blocked" in text and "MIZUROUTE" in text
        assert not (case / "data" / "domain_gate_test" / "forcing" / "SUMMA_input").exists()


def test_backend_blocks_direct_operations_even_without_worker_precheck(tmp_path, backend):
    case = tmp_path / "direct"
    write_job(case, [], "")
    for step in ["run_model", "acquire_attributes", "acquire_forcings"]:
        cmd = worker.build_symfluence_step_cmd(step, case / "config.yaml", Path(sys.executable))
        payload = json.dumps({"steps": [step], "routing_models": []})
        code, text = backend.command(cmd + ["--execution-prohibitions", payload])
        assert code != 0 and "Execution blocked" in text
    assert backend.resolved == backend.launches == []


def test_resume_rechecks_current_yaml_and_persisted_intent(tmp_path, monkeypatch, backend):
    case = tmp_path / "resume"
    write_job(case, MODEL_STEPS, "", resume=True)
    preserve_constraint_intent(case, {}, NO_ROUTE)
    log = worker.execution_log_path(case)
    log.parent.mkdir()
    log.write_text("===== STEP: model_specific_preprocessing =====\n[STEP model_specific_preprocessing] return code: 0\n")
    set_routing(case / "config.yaml", "river_network")

    def dispatch(cmd, cwd, log_path):
        code, text = backend.command(cmd)
        with log_path.open("a") as stream:
            stream.write(text)
        return code, text

    monkeypatch.setattr(worker, "run_cmd_to_log", dispatch)
    assert worker.run_workflow_job(case) != 0
    assert backend.resolved == [("SUMMA", "MIZUROUTE")]
    assert backend.launches == []
    assert "[STEP run_model] return code:" in log.read_text()


def test_manual_handler_checks_effective_override_despite_run_approval(tmp_path, backend):
    # Import only the actual handler. Streamlit, domain fixtures and settings
    # are controlled, while CLI dispatch and backend resolution are real.
    source = Path(__file__).resolve().parents[1] / "app" / "ui_agent.py"
    tree = ast.parse(source.read_text())
    handler = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                   and node.name == "execute_single_symfluence_step")
    case = tmp_path / "manual"
    write_job(case, MODEL_STEPS, "")
    preserve_constraint_intent(case, {}, NO_ROUTE)
    config = case / "config.yaml"
    log = worker.execution_log_path(case)
    log.parent.mkdir()
    class SessionState(dict):
        __getattr__ = dict.__getitem__

    state = SessionState(allow_run=True, execution_log_text="")
    messages = []
    variables = {
        "DANGER_STEPS": {"run_model"}, "SUPPORTED_STEPS": set(MODEL_STEPS),
        "PROVEN_STATUS": {"model_specific_preprocessing": True},
        "st": SimpleNamespace(session_state=state, error=messages.append),
        "build_real_run_files_from_state": lambda: (case, config, yaml.safe_load(config.read_text()), {}),
        "symfluence_step_preflight_error": lambda *args: "",
        "manual_execution_log_path": lambda run: log,
        "ensure_execution_log_preamble": lambda path: None,
        "append_session_execution_log": messages.append,
        "build_symfluence_step_cmd": lambda step, path: worker.build_symfluence_step_cmd(step, path, Path(sys.executable)),
        "run_cmd_stream": lambda cmd, *args, **kwargs: backend.command(cmd),
        "SYMFLUENCE_REPO": case, "backend_constraint_args": backend_constraint_args,
        "ConstraintError": ConstraintError, "summa_preprocessing_hru_mismatch": lambda text: False,
    }
    exec(compile(ast.Module(body=[handler], type_ignores=[]), str(source), "exec"), variables)
    manual = variables[handler.name]
    assert manual("model_specific_preprocessing", None)[0] == 0
    backend.launches.clear()
    set_routing(config, "river_network")
    code, detail = manual("run_model", None)
    assert code != 0 and "Execution blocked" in detail
    assert backend.resolved == [("SUMMA",), ("SUMMA", "MIZUROUTE")]
    assert backend.launches == []


def test_worker_checks_before_restoring_artifacts(tmp_path, monkeypatch, backend):
    case = tmp_path / "restore"
    write_job(case, MODEL_STEPS, NO_ROUTE)
    set_routing(case / "config.yaml", "river_network")
    restores = []
    commands = []

    def dispatch(cmd, cwd, log_path):
        commands.append(cmd)
        return backend.command(cmd)

    monkeypatch.setattr(worker, "run_cmd_to_log", dispatch)
    monkeypatch.setattr(worker, "local_catchment_needs_restore", lambda *args, **kwargs: True)
    monkeypatch.setattr(worker, "restore_local_domain_artifacts", lambda *args: restores.append(args))
    assert worker.run_workflow_job(case) != 0
    assert len(commands) == 1 and "--verify-execution-prohibitions" in commands[0]
    assert backend.resolved == [("SUMMA", "MIZUROUTE")]
    assert restores == backend.launches == []


def test_worker_does_not_restore_after_configuration_changes_during_check(tmp_path, monkeypatch, backend):
    case = tmp_path / "changed"
    write_job(case, MODEL_STEPS, NO_ROUTE)
    config = case / "config.yaml"
    restores = []

    def dispatch(cmd, cwd, log_path):
        assert "--verify-execution-prohibitions" in cmd
        result = backend.command(cmd)
        assert result[0] == 0
        set_routing(config, "river_network")
        return result

    monkeypatch.setattr(worker, "run_cmd_to_log", dispatch)
    monkeypatch.setattr(worker, "local_catchment_needs_restore", lambda *args, **kwargs: True)
    monkeypatch.setattr(worker, "sync_canonical_catchment_to_legacy", lambda *args, **kwargs: restores.append(args))
    assert worker.run_workflow_job(case) != 0
    assert backend.resolved == [("SUMMA",)]
    assert restores == backend.launches == []
    assert "configuration changed" in worker.execution_log_path(case).read_text()


def test_effective_environment_override_is_resolved(tmp_path, monkeypatch, backend):
    case = tmp_path / "environment"
    write_job(case, MODEL_STEPS, NO_ROUTE)
    monkeypatch.setenv("SYMFLUENCE_ROUTING_DELINEATION", "river_network")
    cmd = worker.build_symfluence_step_cmd("run_model", case / "config.yaml", Path(sys.executable))
    argv = cmd + backend_constraint_args(case, {}, ["run_model"], NO_ROUTE)
    code, text = backend.command(argv)
    assert code != 0 and "Execution blocked" in text
    assert backend.resolved == [("SUMMA", "MIZUROUTE")] and backend.launches == []


def test_backend_geofabric_download_rechecks_the_constraint(backend):
    from symfluence.core.execution_prohibitions import ExecutionProhibited, execution_prohibitions
    from symfluence.geospatial.geofabric.delineators.subsetter import GeofabricSubsetter

    payload = json.dumps({"steps": ["acquire_attributes"], "routing_models": []})
    with execution_prohibitions("define_domain", payload), pytest.raises(
        ExecutionProhibited, match="effective operation acquire_attributes is prohibited",
    ):
        object.__new__(GeofabricSubsetter)._auto_download_geofabric("MERIT")


def test_actual_subprocess_returns_nonzero_for_prohibited_dispatch(tmp_path):
    pytest.importorskip("symfluence")
    # Invalid model settings also ensure this test cannot start a simulation
    # if the gate regresses. The expected diagnostic must be the prohibition.
    config = tmp_path / "invalid-model-config.yaml"
    config.write_text("{}")
    payload = json.dumps({"steps": ["run_model"], "routing_models": []})
    result = subprocess.run(
        [sys.executable, "-B", "-m", "symfluence", "workflow", "step", "run_model",
         "--config", str(config), "--execution-prohibitions", payload],
        cwd=tmp_path, capture_output=True, text=True, check=False, timeout=60,
    )
    assert result.returncode != 0
    assert "Execution blocked: operation run_model is prohibited" in result.stdout + result.stderr


# Regression cases from the review of the first paired candidate.
_BOW_REQUEST = (
    "Run the SUMMA model  without using the mizuRoute for the Bow River basin. "
    "the domain name is TestBowRoute01  Reuse tutorial 02a data from domain_Bow_at_Banff_lumped. "
    "Do not download attributes.  Pour point coordinates: 51.1722, -115.5717 "
    "Bounding box: 51.76, -116.55, 50.95, -115.5 Basin delineation: lumped "
    "Simulation period: January 1, 2004, to January 18, 2004"
)
_SNAPSHOTS = {
    "openai": "163223",
    "claude": "164004",
    "gemini": "164750",
}


def _snapshot(provider, number):
    base = Path(__file__).resolve().parents[1] / "benchmarking"
    prompts = json.loads((base / "inputs" / "prompts.json").read_text())["prompts"]
    text = next(p["text"] for p in prompts if p["id"] == number)
    snapshot = f"stage_snapshot_20261201T{_SNAPSHOTS[provider]}Z"
    path = base / "results" / snapshot / provider / f"prompt_{number}"
    return text, json.loads((path / "resolved_plan.json").read_text()), path


def _review_dispatch(monkeypatch, backend, on_setup=None):
    """Exercise the real CLI for checks and model steps. Intercept setup and data operations."""
    calls = []

    def dispatch(cmd, cwd, log_path):
        assert cmd[1:5] == ["-m", "symfluence", "workflow", "step"]
        name = cmd[5]
        verify = "--verify-execution-prohibitions" in cmd
        payload = (json.loads(cmd[cmd.index("--execution-prohibitions") + 1])
                   if "--execution-prohibitions" in cmd else {})
        calls.append(("verify" if verify else "dispatch", name, payload))
        if verify or name in MODEL_STEPS:
            code, text = backend.command(cmd)
            with log_path.open("a") as stream:
                stream.write(text)
            return code, text
        if name == "setup_project" and on_setup:
            on_setup()
        return 0, ""

    monkeypatch.setattr(worker, "run_cmd_to_log", dispatch)
    monkeypatch.setattr(worker, "local_catchment_needs_restore", lambda *args, **kw: False)
    return calls


@pytest.mark.parametrize("routing", ["lumped", "river_network"])
def test_review_bow_wording_reaches_the_resolver(tmp_path, monkeypatch, backend, routing):
    case = tmp_path / "bow"
    write_job(case, MODEL_STEPS, _BOW_REQUEST)
    set_routing(case / "config.yaml", routing)
    preserve_constraint_intent(case, {
        "prohibited_config": {"routing_model": ["mizuRoute"]},
        "prohibited_steps": ["acquire_attributes"],
    }, _BOW_REQUEST)
    calls = _review_dispatch(monkeypatch, backend)
    code = worker.run_workflow_job(case)
    assert calls and all(payload == {
        "steps": ["acquire_attributes"], "routing_models": ["mizuroute"],
    } for _, _, payload in calls), worker.execution_log_path(case).read_text()
    if routing == "lumped":
        assert code == 0 and backend.resolved == [("SUMMA",)] * 2
        assert [e for e in backend.launches if not e[0].endswith("_init")] == [
            ("preprocess", "SUMMA"), ("run", "SUMMA"),
        ]
    else:
        assert code != 0 and backend.resolved == [("SUMMA", "MIZUROUTE")]
        assert backend.launches == []
        log = worker.execution_log_path(case).read_text()
        assert "includes prohibited mizuroute" in " ".join(log.lower().split())


@pytest.mark.parametrize("request_text", [
    "Do not download attributes or use mizuRoute. Run SUMMA.",
    "Do not use mizuRoute or download attributes. Run SUMMA.",
])
def test_review_compound_restriction_with_incomplete_plan(tmp_path, monkeypatch, backend, request_text):
    case = tmp_path / "combined"
    write_job(case, MODEL_STEPS, request_text)
    # Only one of the two prohibitions was captured by the planner.
    (case / "plan.json").write_text(json.dumps({
        "steps": MODEL_STEPS, "config": {}, "prohibited_steps": ["acquire_attributes"],
    }))
    set_routing(case / "config.yaml", "river_network")
    calls = _review_dispatch(monkeypatch, backend)
    code = worker.run_workflow_job(case)
    assert not backend.launches, (calls, backend.launches)
    assert code != 0 and backend.resolved == [("SUMMA", "MIZUROUTE")]
    assert calls == [("dispatch", MODEL_STEPS[0], {
        "steps": ["acquire_attributes"], "routing_models": ["mizuroute"],
    })]
    assert "Clarify" in worker.execution_log_path(case).read_text()


@pytest.mark.parametrize("provider", _SNAPSHOTS)
@pytest.mark.parametrize("number", ["009", "025"])
def test_review_dry_request_starts_no_ordinary_work(tmp_path, monkeypatch, provider, number):
    text, plan, path = _snapshot(provider, number)
    case = tmp_path / "dry"
    write_job(case, plan["steps"], text)
    (case / "plan.json").write_text(json.dumps(plan))
    if number == "009":
        assert "setup_project" in plan["steps"]
        _copy_config(path, case)
    commands = []

    def intercept(cmd, cwd, log_path):
        commands.append(cmd[5])
        return 0, ""

    monkeypatch.setattr(worker, "run_cmd_to_log", intercept)
    result = worker.run_workflow_job(case)
    assert commands == []
    assert result != 0 and "Clarify" in worker.execution_log_path(case).read_text()


@pytest.mark.parametrize("provider", _SNAPSHOTS)
@pytest.mark.parametrize("number", ["016", "017"])
def test_review_separate_preprocessing_and_calibration(tmp_path, provider, number):
    text, plan, _ = _snapshot(provider, number)
    payload = json.loads(backend_constraint_args(tmp_path, plan, plan["steps"], text)[1])
    expected = {"run_model", "calibrate_model"}
    if number == "017":
        assert "model_specific_preprocessing" in plan["steps"]
        expected |= {"acquire_attributes", "acquire_forcings"}
    assert set(payload["steps"]) == expected
    for step in expected:
        with pytest.raises(ConstraintError, match=step):
            backend_constraint_args(tmp_path, plan, [step], text)


def _copy_config(path, case):
    cfg = yaml.safe_load((path / "config.yaml").read_text())
    (case / "data").mkdir()
    if path.name == "prompt_008":
        # Adapt only this scratch fixture for the typed loader. The archived
        # station ID is an integer and the unused 2004 periods predate this run.
        cfg["USGS_STATION"] = str(cfg["USGS_STATION"])
        for key in ("CALIBRATION_PERIOD", "EVALUATION_PERIOD", "SPINUP_PERIOD"):
            cfg.pop(key, None)
    cfg.update(SYMFLUENCE_DATA_DIR=str(case / "data"), SYMFLUENCE_CODE_DIR=str(case),
               RECORD_PROVENANCE=False)
    (case / "config.yaml").write_text(yaml.safe_dump(cfg))


@pytest.mark.parametrize("provider", _SNAPSHOTS)
@pytest.mark.parametrize("delineation", ["lumped", "river_network"])
def test_review_check_before_setup(tmp_path, monkeypatch, backend, provider, delineation):
    text, plan, path = _snapshot(provider, "008")
    case = tmp_path / "before_setup"
    write_job(case, plan["steps"], text)
    (case / "plan.json").write_text(json.dumps(plan))
    _copy_config(path, case)
    # The two scratch fixtures differ only in routing. The archive was lumped.
    set_routing(case / "config.yaml", delineation)
    calls = _review_dispatch(monkeypatch, backend)
    code = worker.run_workflow_job(case)
    log = worker.execution_log_path(case).read_text()
    trace = [(kind, step) for kind, step, _ in calls]
    if delineation == "lumped":
        assert trace[:2] == [("verify", MODEL_STEPS[0]), ("dispatch", "setup_project")]
        assert code == 0 and backend.resolved == [("SUMMA",)] * 3, log[-800:]
        assert [e for e in backend.launches if not e[0].endswith("_init")] == [
            ("preprocess", "SUMMA"), ("run", "SUMMA"),
        ]
    else:
        assert trace == [("verify", MODEL_STEPS[0])], trace
        assert code != 0 and backend.resolved == [("SUMMA", "MIZUROUTE")], log[-800:]
        assert backend.launches == []
        assert "includes prohibited mizuroute" in " ".join(log.lower().split())


@pytest.mark.parametrize("change", [False, True])
def test_review_verify_does_not_replace_final_check(tmp_path, monkeypatch, backend, change):
    case = tmp_path / "recheck"
    write_job(case, ["setup_project", "run_model"], NO_ROUTE)
    calls = _review_dispatch(monkeypatch, backend, on_setup=(
        (lambda: set_routing(case / "config.yaml", "river_network")) if change else None
    ))
    code = worker.run_workflow_job(case)
    assert [(kind, step) for kind, step, _ in calls] == [
        ("verify", "run_model"), ("dispatch", "setup_project"), ("dispatch", "run_model"),
    ]
    assert backend.resolved == [("SUMMA",), ("SUMMA", "MIZUROUTE") if change else ("SUMMA",)]
    if change:
        assert code != 0 and backend.launches == []
    else:
        assert code == 0 and backend.launches == [("run_init", "SUMMA"), ("run", "SUMMA")]


def test_review_unknown_step_prohibition_is_not_ignored(tmp_path):
    with pytest.raises(ConstraintError, match="Clarify"):
        backend_constraint_args(tmp_path, {"prohibited_steps": ["MIZUROUTE"]}, ["run_model"])


@pytest.mark.parametrize("text", [
    "Run SUMMA only.", "Use only SUMMA.", "Prepare a SUMMA-only workflow.",
])
def test_review_exclusive_summa_request(tmp_path, text):
    args = backend_constraint_args(tmp_path, {}, ["run_model"], text)
    assert args and json.loads(args[1])["routing_models"] == ["mizuroute"]


@pytest.mark.parametrize("text", [
    "Do not use mizuRoute or download any data.",
    "Do not download attributes, use mizuRoute.",
    "Do not use mizuRoute or run SUMMA.",
    "Use mizuRoute, do not use the mizuRoute.",
])
def test_review_ambiguous_or_conflicting_scope(tmp_path, text):
    with pytest.raises(ConstraintError, match="Clarify"):
        backend_constraint_args(tmp_path, {}, MODEL_STEPS, text)


def test_review_backend_rejects_unknown_step_ban(tmp_path, backend):
    case = tmp_path / "unknown"
    write_job(case, [], "")
    cmd = worker.build_symfluence_step_cmd("run_model", case / "config.yaml", Path(sys.executable))
    payload = json.dumps({"steps": ["MIZUROUTE"], "routing_models": []})
    code, output = backend.command(cmd + ["--execution-prohibitions", payload])
    assert code != 0 and "unknown prohibited operation" in " ".join(output.split())
    assert backend.resolved == backend.launches == []


def test_review_preview_refuses_unverified_coupling(tmp_path, monkeypatch, backend):
    case = tmp_path / "other_coupling"
    write_job(case, ["setup_project", "run_model"], NO_ROUTE)
    config = case / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["COUPLING_MODE"] = "dcoupler"
    config.write_text(yaml.safe_dump(cfg))
    calls = _review_dispatch(monkeypatch, backend)
    assert worker.run_workflow_job(case) != 0
    assert [(kind, name) for kind, name, _ in calls] == [("verify", "run_model")]
    assert backend.resolved == [("SUMMA",)] and backend.launches == []
    log = worker.execution_log_path(case).read_text()
    assert "cannot verify the routing prohibition" in " ".join(log.split())
