"""config.yaml must not keep a template routing model the plan prohibits."""

from pathlib import Path

import yaml

from benchmarking.config_stage import write_executable_config


def test_prohibited_routing_model_is_removed_from_config_yaml(tmp_path: Path):
    plan = {
        "config": {
            "domain_name": "Bow_lumped",
            "experiment_id": "lumped_001",
            "hydrological_model": "SUMMA",
            "domain_def": "lumped",
            "extra_config": {
                "ROUTING_DELINEATION": "lumped",
                "PARAMETER_REGIONALIZATION": "lumped",
            },
        },
        "prohibited_config": {"routing_model": ["mizuRoute"]},
    }
    out = tmp_path / "config.yaml"
    write_executable_config(plan, out)
    cfg = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert "ROUTING_MODEL" not in cfg
    assert cfg["ROUTING_DELINEATION"] == "lumped"


def test_template_routing_model_stays_when_the_plan_allows_it(tmp_path: Path):
    plan = {
        "config": {
            "domain_name": "Bow_lumped",
            "experiment_id": "lumped_001",
        },
        "prohibited_config": {"routing_model": []},
    }
    out = tmp_path / "config.yaml"
    write_executable_config(plan, out)
    cfg = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert cfg["ROUTING_MODEL"] == "mizuRoute"
