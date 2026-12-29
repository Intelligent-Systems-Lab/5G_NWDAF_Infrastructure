#!/usr/bin/env python3
"""Exercise how an integrated run is read from its result directory, without a runtime.

The timeline and traffic cases are ported from nwdaf-resources commit
8cb4a72e5b1f1104febb528e8bebce0377bc3833 (deployments/integrated_fl/checks/test_integrated.py).
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "host"))

import integrated_collect  # noqa: E402
import integrated_scenario  # noqa: E402
from configlib import load_yaml  # noqa: E402
from integrated_scenario import Scenario  # noqa: E402
from integrated_timeline import (  # noqa: E402
    TrafficSeries,
    fl_phases,
    missing_reports,
    parse_time,
    round_times,
    timestamp,
)


PROCESS = "0b0f3c1e-1111-4222-8333-444455556666"
START = datetime(2026, 1, 2, 3, 0, 0, tzinfo=timezone.utc)
TESTBED = load_yaml(ROOT / "testbed.integrated-hierarchical.yaml")
INSTANCE = {
    name: item["nfInstanceId"] for name, item in TESTBED["analytics"].items()
    if name.startswith("nwdaf-")
}


def at(seconds):
    return START + timedelta(seconds=seconds)


def pymtlf_line(seconds, message):
    return "{},000 INFO py_mtlf.core.fl.coordinator {}\n".format(
        at(seconds).strftime("%Y-%m-%d %H:%M:%S"), message
    )


def upf_line(message, **fields):
    return "2026-01-02T03:00:00.000Z\tINFO\tees/pseudodriver.go:1\tpseudo driver: {}\t{}\n".format(
        message, json.dumps(fields)
    )


def record(seconds, record_type, **fields):
    return json.dumps(dict(
        recordedAt=at(seconds).isoformat().replace("+00:00", "Z"), recordType=record_type,
        mlCorreId=PROCESS, nfInstanceId=INSTANCE["nwdaf-root"], **fields
    )) + "\n"


def run_files():
    """The result files of a run, in the order in which they grow."""
    branch = INSTANCE["nwdaf-branch-a"]
    root_log = [
        pymtlf_line(100, "Accepted FL request request_id=r plan_id={} family=f "
                    "trigger=degradation".format(PROCESS)),
        pymtlf_line(130, "Federated process started process_id={} scopes=['a']".format(PROCESS)),
        pymtlf_line(140, "Federated preparation complete process_id={} participants=[]".format(
            PROCESS)),
        "Traceback (most recent call last):\n",
        pymtlf_line(170, "Federated final validation evaluated process_id={} base_wape=0.5 "
                    "candidate_wape=0.125 gate_would_accept=True enforced=False".format(PROCESS)),
        pymtlf_line(175, "Federated model published publication_id=p model_id=7 state=X"),
        pymtlf_line(181, "Federated model cutover complete model_id=7 family=f"),
    ]
    yield "logs/upf-a.log", (
        upf_line("grid alignment established", anchorTime="2026-01-02T03:00:10.000Z")
        + upf_line("pushing Phase 2 data", windowIndex=377,
                   wallClockNow="2026-01-02T03:01:35.000Z")
        + upf_line("pushing Phase 2 data", windowIndex=378,
                   wallClockNow="2026-01-02T03:01:40.000Z")
    )
    yield "logs/pymtlf-root.log", "".join(root_log)
    yield "logs/pyanlf-leaf-a1.log", (
        "INFO:py_anlf.core.monitor_subscription:Accuracy measurement ready "
        "measurement_id=m1 model_id=1 deviation=0.25 matched=3 inferences=3 resources=['s']\n"
        "INFO:py_anlf.core.model_demand:Provisioned model activated "
        "provider_nf_instance_id=n model_id=7 subscriptions=['s']\n"
    )
    yield "records/root/{}/observations.jsonl".format(PROCESS), (
        record(135, "MODEL_TRAINING_OPERATION", operation="CREATE", direction="SENT",
               outcome="SUCCESS", targetNfInstanceId=branch, subscriptionId="s1")
        + record(150, "ROUND_AGGREGATION", roundInd=1, accepted=True,
                 successfulNfInstanceIds=[branch])
        + record(162, "ROUND_AGGREGATION", roundInd=2, accepted=True,
                 successfulNfInstanceIds=[branch])
    )
    yield "records/validations.jsonl", json.dumps({
        "validation": "v", "modifiedAt": at(171).timestamp(),
        "metadata": {"ml_corre_id": PROCESS, "subordinate_validation_summaries": [{
            "participant_nf_instance_id": INSTANCE["nwdaf-leaf-a1"],
            "evaluation_sample_count": 24,
            "base": {"absolute_error_sum": 5, "absolute_actual_sum": 10},
            "candidate": {"absolute_error_sum": 1, "absolute_actual_sum": 10},
        }]},
    }) + "\n"


def check_timeline():
    settings = load_yaml(ROOT / "experiments/integrated-hierarchical/smoke.yaml")
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        (directory / "live").mkdir()
        scenario = Scenario(TESTBED, settings, directory,
                            check_health=lambda: None, delete_analytics=lambda leaf: None)
        # Cut every write in the middle of a line, as a poll can find it.
        for name, text in run_files():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            for part in (text[: len(text) // 2], text[len(text) // 2:]):
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(part)
                scenario.poll()
        timeline = scenario.timeline
        timeline.write(directory / "timeline.jsonl")
        events, live = (
            [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            for path in (directory / "timeline.jsonl", directory / "live" / "timeline.jsonl")
        )
    assert [event["time"] for event in events] == sorted(event["time"] for event in events)
    assert sorted(map(json.dumps, live)) == sorted(map(json.dumps, events))
    # Window 378 is 90 seconds of live replay after 1800 seconds of history: A1 and A2 change.
    assert [(e["area"], e["time"]) for e in events if e["type"] == "traffic_switch"] == [
        ("A1", "2026-01-02T03:01:40.000Z"), ("A2", "2026-01-02T03:01:40.000Z"),
    ]
    assert len(events) == 15
    by_type = {event["type"]: event for event in events}
    assert (by_type["wape"]["area"], by_type["wape"]["wape"]) == ("A1", 0.25)
    assert by_type["model_activated"]["modelId"] == 7
    assert by_type["training_subscription"]["target"] == "branch-a"
    assert by_type["leaf_validation"]["node"] == "leaf-a1"
    assert by_type["leaf_validation"]["baseWape"] == 0.5
    assert by_type["leaf_validation"]["candidateWape"] == 0.1
    assert by_type["validation_evaluated"]["gateWouldAccept"] is True
    assert timeline.anchors == {"upf-a": at(10)}
    assert scenario.area_anchors() == {"A1": at(10), "A2": at(10)}
    assert fl_phases(timeline.events, PROCESS) == {
        "triggeredAt": "2026-01-02T03:01:40.000Z", "waitSeconds": 30.0,
        "preparationSeconds": 10.0, "trainingSeconds": 22.0, "validationSeconds": 8.0,
        "publishSeconds": 5.0, "swapSeconds": 6.0,
    }
    rounds = round_times(timeline.events, PROCESS)
    assert [item["durationSeconds"] for item in rounds] == [10.0, 12.0]


def check_traffic():
    anchor = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def report(supi, start, sent, uplink):
        return {"supi": supi, "dataNotif": {"upfEventNotifs": [{"notificationItems": [{
            "ueIpv4Addr": "10.60.0.1",
            "startTime": timestamp(anchor + timedelta(seconds=start)),
            "timeStamp": timestamp(anchor + timedelta(seconds=sent)),
            "userDataUsageMeasurements": [
                {"volumeMeasurement": {"ulVolume": uplink, "dlVolume": 2 * uplink}}
            ],
        }]}]}}

    def prediction(start, uplink, confidence):
        return {"notifCorrId": "leaf-a1", "eventNotifications": [{"ueComms": [{
            "ts": timestamp(anchor + timedelta(seconds=start)),
            "trafChar": {"ulVol": uplink, "dlVol": 2 * uplink}, "confidence": confidence,
        }]}]}

    records = [
        report("imsi-1", -5, 1, 100), report("imsi-2", -5, 1, 100),
        # The empty reports of the first live period are replaced by the replayed ones.
        report("imsi-1", 0, 1, 0), report("imsi-2", 0, 1, 0),
        report("imsi-1", 0, 5, 10), report("imsi-2", 0, 5, 10),
        report("imsi-1", 5, 10, 20), report("imsi-2", 5, 10, 30),
        report("imsi-1", 10, 15, 40),
        report("imsi-1", 15, 20, 1), report("imsi-2", 15, 20, 1),
        report("imsi-1", 20, 25, 40),
    ]
    with tempfile.TemporaryDirectory() as temporary:
        live = Path(temporary) / "traffic.jsonl"
        series = TrafficSeries(
            supi_areas={"imsi-1": "A1", "imsi-2": "A1"}, leaf_areas={"leaf-a1": "A1"},
            period=5, ues_per_area=2, live=live,
        )
        series.add_record(records[0])
        series.update({})
        for value in records[1:]:
            series.add_record(value)
            series.update({"A1": anchor})
        for value in (prediction(0, 7, 0), prediction(5, 45, 80), prediction(25, 60, 80)):
            series.add_notification(value)
            series.update({"A1": anchor})
        rows = series.rows()
        written = [json.loads(line) for line in live.read_text(encoding="utf-8").splitlines()]
    columns = ("live", "ues", "actualUl", "actualDl", "predictedUl", "predictedDl")
    assert [tuple(row[name] for name in columns) for row in rows] == [
        (False, 2, 200, 400, None, None),
        (True, 2, 20, 40, None, None),
        (True, 2, 50, 100, 45, 90),
        (True, 1, 40, 80, None, None),
        (True, 2, 2, 4, None, None),
        (True, 1, 40, 80, None, None),
        (True, 0, None, None, 60, 120),
    ]
    # The third live period lost a report; the run ended within the last ones.
    assert missing_reports(rows, 2) == 1
    # The live file has the complete periods and the predictions, each once and as at the end.
    by_time = {row["time"]: row for row in rows}
    assert [value.get("actualUl", value.get("predictedUl")) for value in written] == [
        20, 50, 2, 45, 60,
    ]
    for value in written:
        assert all(by_time[value["time"]][name] == value[name] for name in value)


def check_times():
    assert parse_time("2026-01-02T03:00:01.5Z") == START + timedelta(seconds=1.5)
    assert parse_time("2026-01-02T03:00:01.123456789Z").microsecond == 123456
    assert parse_time("2026-01-02T11:00:00+08:00") == START
    # journald gives a message with colors as its bytes.
    assert integrated_collect.journal_text([27, 91, 51, 54, 109, 79, 75]) == "\x1b[36mOK"


def check_stream():
    """A source goes on after an interruption, from where it stopped."""
    integrated_collect.RETRY_SECONDS = 0.01
    lines = []

    def command():
        first = len(lines)
        return ["sh", "-c", "echo {}; echo {}; printf partial; exit 1".format(first, first + 1)]

    stream = integrated_collect.Stream("test", command, lines.append)
    stream.start()
    deadline = time.monotonic() + 10
    while len(lines) < 6 and time.monotonic() < deadline:
        time.sleep(0.01)
    stream.stop()
    assert lines[:6] == ["0", "1", "2", "3", "4", "5"], lines[:6]
    assert stream.interruptions >= 2 and stream.error is None

    failing = integrated_collect.Stream("bad", lambda: ["echo", "x"], json.loads)
    failing.start()
    failing.join(10)
    assert isinstance(failing.error, ValueError)
    with tempfile.TemporaryDirectory() as temporary:
        collector = integrated_collect.Collector(Path(temporary), ssh_configs=Path(temporary))
        collector.states = {"smf": (True, 0), "upf-a": (True, 0)}
        collector.check()
        for change in ({"smf": (False, 0)}, {"smf": (True, 1)}):
            collector.states.update(change)
            try:
                collector.check()
            except RuntimeError as error:
                assert "smf" in str(error)
            else:
                raise AssertionError("a stopped or restarted process went unnoticed")
        collector.states = {}
        collector.streams.append(failing)
        try:
            collector.check()
        except RuntimeError as error:
            assert "bad" in str(error)
        else:
            raise AssertionError("an unreadable source went unnoticed")


def check_container_log():
    """A container log goes on after its reader ended, without a gap or a repeated line."""
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        docker = directory / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            "n=$(cat {0}/count 2>/dev/null || echo 0); echo $((n + 1)) > {0}/count\n"
            "echo \"$5\" >> {0}/since\n"
            "echo 2026-01-02T03:00:00.000000001Z first\n"
            "echo 2026-01-02T03:00:00.000000002Z second >&2\n"
            "[ $n = 0 ] && {{ echo 'the daemon has gone' >&2; exit 1; }}\n"
            "echo 2026-01-02T03:00:00.000000002Z third\n"
            "echo '2026-01-02T03:00:00.000000003Z '\n"
            "exec sleep 60\n".format(directory), encoding="utf-8",
        )
        docker.chmod(0o755)
        path = os.environ["PATH"]
        os.environ["PATH"] = "{}:{}".format(directory, path)
        try:
            collector = integrated_collect.Collector(directory, ssh_configs=directory)
            collector.follow_container_log("pymtlf-root", "id", "2026-01-02T03:00:00Z")
            log = directory / "logs" / "pymtlf-root.log"
            deadline = time.monotonic() + 10
            while log.read_text().count("\n") < 4 and time.monotonic() < deadline:
                time.sleep(0.01)
            interruptions = collector.interruptions()
            collector.close()
        finally:
            os.environ["PATH"] = path
        assert log.read_text() == "first\nsecond\nthird\n\n", log.read_text()
        assert interruptions == {"log-pymtlf-root": {"count": 1, "last": "the daemon has gone"}}
        assert (directory / "since").read_text().splitlines()[:2] == [
            "2026-01-02T03:00:00Z", "2026-01-02T03:00:00.000000002Z",
        ]


def check_late_records():
    """The records of the last round may be read after the log of the validation."""
    settings = load_yaml(ROOT / "experiments/integrated-hierarchical/smoke.yaml")
    for late in (True, False):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "live").mkdir()
            scenario = Scenario(TESTBED, settings, directory,
                                check_health=lambda: None, delete_analytics=lambda leaf: None)
            scenario.process_id = PROCESS
            add = scenario.timeline.add
            now = datetime.now(timezone.utc)
            add({"time": now, "type": "preparation_complete", "processId": PROCESS}, "root")
            add({"time": now, "type": "validation_evaluated", "processId": PROCESS}, "root")

            def aggregated(node, number):
                add({"time": now, "type": "round_aggregated", "processId": PROCESS,
                     "round": number, "accepted": True}, node)

            for number in range(scenario.rounds):
                for node in ("root", "branch-a", "branch-b"):
                    if (node, number) != ("root", scenario.rounds - 1):
                        aggregated(node, number)
            polls = []

            def poll():
                polls.append(1)
                if late and len(polls) == 3:
                    aggregated("root", scenario.rounds - 1)

            scenario.poll = poll
            integrated_scenario.RECORD_DELAY_SECONDS = 5 if late else 0.1
            try:
                scenario.rounds_completed()
            except RuntimeError as error:
                assert not late and "root aggregated 2 rounds, not 3" in str(error), error
            else:
                assert late, "a missing round went unnoticed"


def check_finish():
    """The summary comes last and tells of a failed cleanup."""
    spec = importlib.util.spec_from_file_location(
        "integrated_experiment_run", ROOT / "scripts/host/integrated-experiment-run.py"
    )
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    for started, failure, broken, expected, steps in (
        (True, None, False, None, ["stop", "reset", "close", "results"]),
        (True, "x", False, "x", ["stop", "close", "results"]),
        (True, None, True, "cleanup failed: no reset", ["stop", "reset", "close", "results"]),
        (False, "x", False, "x", ["close", "results"]),
    ):
        done = []

        def reset():
            done.append("reset")
            if broken:
                raise RuntimeError("no reset")

        run = runner.IntegratedRun.__new__(runner.IntegratedRun)
        run.runtime_started, run.keep_state, run.callbacks = started, False, None
        run.directory = Path("results")
        run.scenario = SimpleNamespace(timeline=SimpleNamespace(
            poll=lambda: None, add=lambda item, node: None,
        ))
        run.environment = SimpleNamespace(
            stop_all=lambda: done.append("stop"), reset=reset,
            transport=SimpleNamespace(close=lambda: None),
        )
        run.collector = SimpleNamespace(
            interruptions=dict, close=lambda: done.append("close"),
        )
        results = []
        run.write_results = lambda value, finished, interruptions: (
            done.append("results"), results.append(value)
        )
        with contextlib.redirect_stdout(io.StringIO()):
            assert run.finish(failure) == expected
        assert (done, results) == (steps, [expected])


def main():
    check_times()
    check_timeline()
    check_traffic()
    check_stream()
    check_container_log()
    check_late_records()
    check_finish()
    print("INTEGRATED_RUN_TEST status=passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
