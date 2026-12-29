#!/usr/bin/env python3
"""Run the integrated scenario and check it step by step.

Four areas make calls, areas A1 and A2 change to live streams, the accuracy degradation
starts one hierarchical FL procedure, and its model replaces the initial one. Areas B1 and
B2 change later. The result directory grows during the run, so a viewer can follow it.

Ported from nwdaf-resources commit 8cb4a72e5b1f1104febb528e8bebce0377bc3833
(deployments/integrated_fl/scripts/run.py and environment.py).
"""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import signal
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from configlib import (
    ROOT,
    expected_ue_addresses,
    load_runtime_manifest,
    load_yaml,
    resolve_config_dir,
    resolve_config_scenario,
    resolve_path,
    subscriber_supis,
    traffic_scenario_contract,
)
from fl_experiment import validate_run_name
from integrated_collect import Collector
from integrated_config import (
    ACCURACY_POLICY,
    MONITOR_PERIOD_SECONDS,
    REPORT_PERIOD_SECONDS,
    plmn_id,
)
from integrated_scenario import Scenario, seconds, utc_time
from integrated_timeline import (
    TrafficSeries,
    append_lines,
    fl_phases,
    missing_reports,
    round_times,
    timestamp,
)


FAILURE_LOG_LINES = 20


def _load_experiment_runner():
    path = ROOT / "scripts" / "host" / "fl-experiment-run.py"
    spec = importlib.util.spec_from_file_location("testbed_fl_experiment_run", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


RUNNER = _load_experiment_runner()


class CallbackServer:
    """Receives the analytics notifications of the Leaves."""

    def __init__(self, address: str, handle) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    for notification in json.loads(self.rfile.read(length)):
                        handle(notification)
                except (ValueError, TypeError):
                    self.send_error(400)
                    return
                self.send_response(204)
                self.end_headers()

            def log_message(self, _format: str, *_args) -> None:
                return

        self.server = ThreadingHTTPServer((address, 0), Handler)
        self.origin = "http://{}:{}".format(address, self.server.server_port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def http(method: str, url: str, body: dict | None = None):
    """Direct request to a VM, whatever proxy the environment names."""
    request = urllib.request.Request(
        url, method=method, headers={"Content-Type": "application/json"},
        data=None if body is None else json.dumps(body).encode("utf-8"),
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(request, timeout=30)


class IntegratedRun:
    def __init__(self, args: argparse.Namespace) -> None:
        self.testbed_path = resolve_path(args.testbed).resolve()
        self.testbed = load_yaml(self.testbed_path)
        self.config_dir = resolve_config_dir(self.testbed, args.config_dir or None).resolve()
        self.manifest = load_runtime_manifest(self.config_dir)
        self.runtime = self.manifest["runtime"]
        if self.runtime.get("deploymentKind") != "integrated-hierarchical":
            raise RuntimeError("runner requires an integrated-hierarchical deployment")
        _path, self.settings = resolve_config_scenario(self.config_dir)
        traffic_scenario_contract(self.settings)
        self.keep_state = args.keep_state
        self.name = validate_run_name(args.run_name)
        self.directory = (
            ROOT / "runs" / "integrated-hierarchical" / self.settings["name"] / self.name
        )
        if self.directory.exists():
            raise RuntimeError("run directory already exists: {}".format(self.directory))
        self.environment = RUNNER.LiveEnvironment(
            self.testbed_path, self.config_dir, self.manifest
        )
        self.environment.transport = RUNNER.GuestTransport(
            self.testbed_path, self.runtime["guestMachines"]
        )
        self.collector: Collector | None = None
        self.callbacks: CallbackServer | None = None
        self.locations: dict[str, str] = {}
        self.versions: dict = {}
        self.runtime_started = False
        # What other threads received, until the main thread places it.
        self.received: deque = deque()
        self.record_count = 0

        self.directory.mkdir(parents=True)
        (self.directory / "live").mkdir()
        self.scenario = Scenario(
            self.testbed, self.settings, self.directory,
            check_health=self.advance, delete_analytics=self.delete_analytics,
        )
        areas = self.testbed["areas"]
        supis = iter(subscriber_supis(self.testbed))
        self.supi_areas = {next(supis): name for name, area in areas.items() for _ in area["ues"]}
        self.ues_per_area = max(len(area["ues"]) for area in areas.values())
        self.traffic = TrafficSeries(
            supi_areas=self.supi_areas,
            leaf_areas={leaf.name: leaf.areas[0] for leaf in self.scenario.leaves},
            period=REPORT_PERIOD_SECONDS,
            ues_per_area=self.ues_per_area,
            live=self.directory / "live" / "traffic.jsonl",
        )

    # The run's inputs of each poll besides the timeline.
    def advance(self) -> None:
        if self.collector is not None:
            self.collector.check()
        while self.received:
            kind, value = self.received.popleft()
            if kind == "record":
                self.record_count += 1
                if value["supi"] in self.supi_areas:
                    self.traffic.add_record(value)
            else:
                self.traffic.add_notification(value)
        self.traffic.update(self.scenario.area_anchors())

    def describe(self) -> None:
        """What a viewer needs to interpret the files of a run that is still going on."""
        scenario = self.scenario
        value = {
            "schemaVersion": 1,
            "run": self.name,
            "scenario": self.settings["name"],
            "startedAt": timestamp(scenario.started),
            "rounds": scenario.rounds,
            "triggerDelaySeconds": scenario.trigger_delay,
            "reportPeriodSeconds": REPORT_PERIOD_SECONDS,
            "monitorPeriodSeconds": MONITOR_PERIOD_SECONDS,
            "uesPerArea": self.ues_per_area,
            "accuracyPolicy": {
                "floor": ACCURACY_POLICY["fixed_floor"],
                "decisionWindow": ACCURACY_POLICY["decision_window_size"],
                "requiredHits": ACCURACY_POLICY["required_hits"],
            },
            "traffic": {
                name: self.settings["traffic"][name]
                for name in ("changeASeconds", "changeBSeconds", "endSeconds")
            },
            "areas": {
                leaf.areas[0]: {
                    "node": leaf.name, "upf": scenario.upf_of_area[leaf.areas[0]],
                }
                for leaf in scenario.leaves
            },
            "parents": {
                child.name: name
                for name, children in scenario.children.items() for child in children
            },
            "nfInstances": {
                **{node.nf_instance_id: node.name for node in scenario.nodes},
                **{
                    service["nfInstanceId"]: name
                    for name, service in self.testbed["coreServices"].items()
                    if "nfInstanceId" in service
                },
            },
        }
        path = self.directory / "live" / "run.json"
        partial = path.with_suffix(".partial")
        partial.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
        partial.rename(path)

    def shell(self, body: str, *arguments: str) -> str:
        return self.environment._provider_shell(
            'source "$1"; select_testbed_machines "$2"; ' + body,
            [str(ROOT / "scripts/host/lib.sh"), str(self.testbed_path), *arguments],
        )

    def start(self) -> None:
        scenario, environment = self.scenario, self.environment
        environment.validate_inputs()
        self.versions = RUNNER.repository_metadata(self.testbed, self.runtime)
        environment.transport.open()
        self.collector = Collector(
            self.directory, ssh_configs=Path(environment.transport.temporary.name)
        )
        units: dict[str, list[str]] = {name: [] for name in self.runtime["guestMachines"]}
        for service in self.runtime["guestServices"]:
            units[service["machine"]].append(service["unit"])
        for machine, names in units.items():
            cursor = self.shell(
                'vssh "$3" "sudo journalctl --lines=0 --show-cursor"', machine
            ).strip().rpartition("-- cursor: ")[2]
            self.collector.follow_journal(machine, names, cursor)
        self.describe()
        # A start that fails stops what it started, and nothing that ran before.
        environment.start()
        self.runtime_started = True
        self.follow_containers()
        scenario.say("core network, ADRF, NWDAFs and backends are ready")
        mongodb = self.testbed["coreServices"]["mongodb"]["endpoint"]
        self.adrf_uri = "mongodb://{}:{}/{}".format(
            mongodb["address"], mongodb["port"],
            self.testbed["coreServices"]["adrf"]["mongodb"]["database"],
        )
        self.core_machine = next(
            item["machine"] for item in self.runtime["guestServices"]
            if item["unit"] == "mongodb"
        )
        if self.stored_records():
            raise RuntimeError("the ADRF has data of an earlier run; use make reset first")
        self.collector.follow_adrf(
            self.core_machine, self.adrf_uri,
            lambda value: self.received.append(("record", value)),
        )
        scenario.poll()
        if scenario.timeline.of("round_aggregated"):
            raise RuntimeError("the backends have records of an earlier run; use make reset first")
        RUNNER.quiet_command(
            [str(ROOT / "scripts/host/radio-start.sh"), str(self.testbed_path),
             str(self.config_dir)],
            "radio-start", timeout=300,
        )
        for machine, names in units.items():
            self.collector.follow_health(machine, names)
        scenario.say("all UEs are registered")
        self.callbacks = CallbackServer(
            self.testbed["mlRuntime"]["advertisedAddress"],
            lambda value: self.received.append(("notification", value)),
        )
        for leaf in scenario.leaves:
            self.subscribe_analytics(leaf)
        scenario.wait(
            "ADRF data of all UEs", self.ue_addresses_match, utc_time() + seconds(180)
        )
        scenario.say("the UE addresses in the ADRF match their areas")
        scenario.wait(
            "both UPFs to start their live replay",
            lambda: len(scenario.timeline.anchors) == len(self.testbed["userPlane"]),
            utc_time() + seconds(120),
        )

    def follow_containers(self) -> None:
        project = self.testbed["mlRuntime"]["project"]
        listed = RUNNER.command_output([
            "docker", "ps", "--no-trunc", "--filter",
            "label=com.docker.compose.project=" + project,
            "--format", '{{.Label "com.docker.compose.service"}} {{.ID}}',
        ])
        containers = dict(line.split() for line in listed.splitlines())
        if set(containers) != set(self.runtime["hostContainers"]):
            raise RuntimeError("running containers differ from the selected deployment")
        for service, container in containers.items():
            started = RUNNER.command_output(
                ["docker", "inspect", "--format", "{{.State.StartedAt}}", container]
            )
            self.collector.follow_container_log(service, container, started)
        for node in (self.scenario.root, *self.scenario.branches):
            service = node.definition["backends"]["mtlf"]
            self.collector.follow_records(
                node.name, containers[service],
                self.testbed["mlRuntime"]["services"][service]["volume"]["target"],
            )
        self.collector.follow_container_health(containers)

    def subscribe_analytics(self, leaf) -> None:
        """One analytics subscription at a Leaf, for its area."""
        response = http(
            "POST", leaf.sbi + "/nnwdaf-eventssubscription/v1/subscriptions",
            {
                "notificationURI": "{}/analytics/{}".format(self.callbacks.origin, leaf.name),
                "notifCorrId": leaf.name,
                "supportedFeatures": "0",
                "eventSubscriptions": [{
                    "event": "UE_COMMUNICATION",
                    "tgtUe": {
                        "intGroupIds": [self.testbed["mobileNetwork"]["internalGroupId"]]
                    },
                    "networkArea": {"tais": [{
                        "plmnId": plmn_id(self.testbed),
                        "tac": self.testbed["areas"][leaf.areas[0]]["tac"],
                    }]},
                }],
                "evtReq": {"notifMethod": "PERIODIC", "repPeriod": REPORT_PERIOD_SECONDS},
            },
        )
        self.locations[leaf.name] = response.headers["Location"]

    def delete_analytics(self, leaf: str) -> None:
        response = http("DELETE", self.locations.pop(leaf))
        if response.status != 204:
            raise RuntimeError("deleting the analytics of {} returned {}".format(
                leaf, response.status
            ))

    def ue_addresses_match(self) -> bool:
        """Whether the ADRF has data of every UE; raises if a UE has an unexpected address."""
        if not all(self.traffic.addresses.values()):
            return False
        expected: dict[str, list[str]] = {}
        for supi, address in zip(
            self.supi_areas,
            (a for values in expected_ue_addresses(self.testbed).values() for a in values),
        ):
            expected[supi] = [address]
        by_area: dict[str, set] = {}
        for supi, area in self.supi_areas.items():
            by_area.setdefault(area, set()).update(expected[supi])
        wrong = {
            supi: sorted(addresses) for supi, addresses in self.traffic.addresses.items()
            if not addresses <= by_area[self.supi_areas[supi]]
        }
        if wrong:
            raise RuntimeError(
                "UE addresses do not match their areas, so the replay gives them other areas' "
                "traffic: {}; expected {}".format(wrong, by_area)
            )
        return True

    def stored_records(self) -> int:
        return int(self.shell(
            'vssh "$3" "mongosh --quiet $4 --eval \'db.data_store_records.countDocuments()\'"',
            self.core_machine, self.adrf_uri,
        ).split()[-1])

    def finish_traffic(self) -> None:
        """Wait until the followed ADRF data is all that the ADRF holds."""
        deadline = time.monotonic() + 30
        while True:
            stored = self.stored_records()
            self.advance()
            if self.record_count >= stored:
                return
            if time.monotonic() > deadline:
                raise RuntimeError("the run followed {} of the ADRF's {} records".format(
                    self.record_count, stored
                ))
            time.sleep(1)

    def memory(self) -> dict[str, dict[str, int]]:
        path = self.directory / "resources.jsonl"
        peak: dict[str, dict[str, int]] = {}
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                value = json.loads(line)
                known = peak.setdefault(
                    value["machine"], {"memoryMiB": value["memoryMiB"], "peakUsedMiB": 0}
                )
                known["peakUsedMiB"] = max(known["peakUsedMiB"], value["usedMiB"])
        return peak

    def write_results(
        self, failure: str | None, finished: datetime, interruptions: dict[str, dict]
    ) -> None:
        scenario = self.scenario
        rows = self.traffic.rows() if self.traffic.anchors else []
        path = self.directory / "traffic.jsonl"
        path.write_text("", encoding="utf-8")
        append_lines(path, rows)
        scenario.timeline.write(self.directory / "timeline.jsonl")
        events, process_id = scenario.timeline.events, scenario.process_id
        summary = {
            "profile": self.settings["name"],
            "status": "passed" if failure is None else "failed",
            "failure": failure,
            "startedAt": timestamp(scenario.started),
            "finishedAt": timestamp(finished),
            "steps": scenario.steps,
            "processId": process_id,
            "phases": fl_phases(events, process_id) if process_id else None,
            "rounds": round_times(events, process_id) if process_id else [],
            "laterProcedures": [
                item["processId"] for item in scenario.timeline.of("degradation_accepted")
                if item["processId"] != process_id
            ],
            "leafValidation": {
                item["node"]: {k: item[k] for k in ("baseWape", "candidateWape")}
                for item in scenario.timeline.of("leaf_validation", processId=process_id)
            },
            "wape": scenario.wape,
            "phaseWape": scenario.phase_wape,
            "missingUeReports": missing_reports(rows, self.ues_per_area),
            "guestMemory": self.memory(),
            "interruptions": interruptions,
            "configIdentity": self.manifest["scenario"],
            "versions": self.versions,
        }
        partial = self.directory / "summary.partial"
        partial.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        partial.rename(self.directory / "summary.json")

    def print_failure_logs(self) -> None:
        if self.collector is None:
            return
        stopped = [name for name, (running, _) in self.collector.states.items() if not running]
        for name in stopped or ["pymtlf-root"]:
            path = self.directory / "logs" / (name + ".log")
            if path.is_file():
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                print("\n--- {} (last lines) ---".format(name))
                print("\n".join(lines[-FAILURE_LOG_LINES:]))

    def execute(self) -> int:
        failure = "interrupted"
        try:
            self.start()
            self.scenario.run()
            self.finish_traffic()
            failure = None
        except Exception as error:
            self.print_failure_logs()
            print("\nFAILED: {}".format(error), flush=True)
            # The rest of the message holds log tails, which the logs themselves keep.
            failure = str(error).partition("\n")[0]
        finally:
            failure = self.finish(failure)
        return 0 if failure is None else 1

    def finish(self, failure: str | None) -> str | None:
        """Stop the runtime, clear the state of a passed run, and write the results last.

        Returns the failure of the run, which can also be one of the cleanup.
        """
        finished = utc_time()
        interruptions = self.collector.interruptions() if self.collector else {}
        try:
            # What was read since the last poll, also when a stopped process ended the run.
            self.scenario.timeline.poll()
        except Exception as error:
            print("The last events could not be read: {}".format(error))
        self.scenario.timeline.add({"time": finished, "type": "run_stopping"}, "root")
        try:
            if self.runtime_started:
                self.environment.stop_all()
                if failure is None and not self.keep_state:
                    self.environment.reset()
        except Exception as error:
            print("\nCLEANUP FAILED: {}".format(error), flush=True)
            failure = failure or "cleanup failed: " + str(error).partition("\n")[0]
        finally:
            if self.collector is not None:
                self.collector.close()
            if self.callbacks is not None:
                self.callbacks.close()
            self.environment.transport.close()
            self.write_results(failure, finished, interruptions)
        if failure is not None and self.runtime_started:
            print("The databases and volumes were kept; use make reset before the next run.")
        print("RESULT status={} directory={}".format(
            "passed" if failure is None else "failed", self.directory
        ), flush=True)
        return failure


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--testbed", required=True)
    parser.add_argument("--config-dir", default="")
    parser.add_argument("--run-name", required=True)
    parser.add_argument("--keep-state", action="store_true",
                        help="keep the databases and volumes of a passed run")
    args = parser.parse_args()

    def terminate(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    lock_path = ROOT / ".generated" / "run-locks" / "integrated-hierarchical.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return IntegratedRun(args).execute()
        except BlockingIOError:
            print("ERROR another integrated run is active", file=sys.stderr)
            return 1
        except (RuntimeError, ValueError, OSError) as error:
            print("ERROR {}".format(error), file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("ERROR runner interrupted", file=sys.stderr)
            return 130


if __name__ == "__main__":
    sys.exit(main())
