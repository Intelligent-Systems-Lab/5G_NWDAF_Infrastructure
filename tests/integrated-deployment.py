#!/usr/bin/env python3
"""Exercise the integrated 5G core, RAN, and hierarchical FL deployment definition."""

import copy
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "host"))

from configlib import (  # noqa: E402
    DEFAULT_ML_PROJECT,
    expected_runtime_inventory,
    expected_ue_addresses,
    load_yaml,
    traffic_scenario_contract,
)
from integrated_config import allowed_origins  # noqa: E402


TESTBED = ROOT / "testbed.integrated-hierarchical.yaml"
SCENARIOS = ROOT / "experiments" / "integrated-hierarchical"


def script(name, *arguments):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "host" / name)] + list(arguments),
        cwd=str(ROOT), universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        check=False,
    )


def check_shared_machines(testbed):
    """Both definitions describe the same VMs, and neither finds the other's state."""
    protocol = load_yaml(ROOT / "testbed.protocol-hierarchical.yaml")
    for name, machine in testbed["machines"].items():
        assert protocol["machines"][name] == machine, name
    assert set(protocol["machines"]) - set(testbed["machines"]) == set(testbed["unusedMachines"])
    assert protocol["guest"] == testbed["guest"]
    assert protocol["networks"] == testbed["networks"]
    ours, theirs = testbed["coreServices"], protocol["coreServices"]
    assert ours["mongodb"]["database"] != theirs["mongodb"]["database"]
    assert ours["adrf"]["mongodb"] != theirs["adrf"]["mongodb"]
    assert ours["adrf"]["modelStorage"] != theirs["adrf"]["modelStorage"]
    assert testbed["mlRuntime"]["project"] != protocol["mlRuntime"].get(
        "project", DEFAULT_ML_PROJECT
    )


def check_inventory(testbed):
    runtime = expected_runtime_inventory(testbed)
    units = [service["unit"] for service in runtime["guestServices"]]
    assert units.index("upf-b") < units.index("smf") < units.index("nwdaf-root")
    assert units.index("nwdaf-leaf-b2") < units.index("gnb-a1") < units.index("ue1")
    assert runtime["resetScope"]["nrf"]["collections"] == ["*"]
    assert expected_ue_addresses(testbed) == {
        "A1": ["10.60.0.1", "10.60.0.2", "10.60.0.3"],
        "A2": ["10.60.0.4", "10.60.0.5", "10.60.0.6"],
        "B1": ["10.61.0.1", "10.61.0.2", "10.61.0.3"],
        "B2": ["10.61.0.4", "10.61.0.5", "10.61.0.6"],
    }
    origins = allowed_origins(testbed)
    host = "http://192.168.57.1:"
    adrf = "http://192.168.57.19:9888"
    assert origins["nwdaf-root"] == [host + "9392", host + "9393", host + "9395", adrf]
    assert origins["nwdaf-branch-b"] == [
        host + "9392", host + "9194", host + "9195", adrf
    ]
    assert origins["nwdaf-leaf-b1"] == [host + "9392", host + "9395", adrf]

    without_analytics = copy.deepcopy(testbed)
    del without_analytics["analytics"]["nwdaf-leaf-a1"]["backends"]["anlf"]
    try:
        expected_runtime_inventory(without_analytics)
    except ValueError as error:
        assert "nwdaf-leaf-a1" in str(error)
    else:
        raise AssertionError("a Leaf without an AnLF backend was accepted")


def check_scenarios():
    for path in sorted(SCENARIOS.glob("*.yaml")):
        scenario = load_yaml(path)
        traffic_scenario_contract(scenario)
        for section, field, value in (
            ("traffic", "changeASeconds", scenario["traffic"]["endSeconds"]),
            ("training", "acceptedRounds", 0),
            ("workload", "seedArtifactKey", "unset"),
        ):
            invalid = copy.deepcopy(scenario)
            invalid[section][field] = value
            try:
                traffic_scenario_contract(invalid)
            except ValueError:
                continue
            raise AssertionError("{} accepted {}.{}={}".format(path.name, section, field, value))


def check_render():
    with tempfile.TemporaryDirectory(prefix="5g-integrated-deployment-") as temporary:
        directory = Path(temporary) / "smoke"
        selection = ("--testbed", str(TESTBED), "--config-dir", str(directory))
        render = (
            "config-render.py", "--testbed", str(TESTBED), "--name", "smoke",
            "--output-root", temporary, "--scenario",
        )
        result = script(*(render + (str(SCENARIOS / "smoke.yaml"),)))
        assert result.returncode == 0, result.stdout
        for checker in ("config-check.py", "ml-compose-check.py"):
            result = script(checker, *selection)
            assert result.returncode == 0, result.stdout
        smf = directory / "smfcfg.yaml"
        smf.write_text(smf.read_text(encoding="utf-8").replace("urrPeriod: 5", "urrPeriod: 6"))
        result = script("config-check.py", *selection)
        assert result.returncode == 1 and "smfcfg.yaml differs" in result.stdout, result.stdout
        image = ROOT / "experiments" / "protocol-hierarchical" / "mnist" / "smoke.yaml"
        result = script(*(render + (str(image), "--force")))
        assert result.returncode != 0 and "traffic-forecast" in result.stdout, result.stdout


def main():
    testbed = load_yaml(TESTBED)
    check_shared_machines(testbed)
    check_inventory(testbed)
    check_scenarios()
    check_render()
    print("INTEGRATED_DEPLOYMENT_TEST scenarios=3 render=smoke status=passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
