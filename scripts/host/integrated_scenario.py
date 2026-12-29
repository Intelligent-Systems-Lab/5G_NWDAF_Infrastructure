"""The checks of an integrated run: one method per step, against the run's timeline.

Ported from nwdaf-resources commit 8cb4a72e5b1f1104febb528e8bebce0377bc3833
(deployments/integrated_fl/scripts/scenario.py).
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from typing import Callable

from configlib import nwdaf_definitions
from integrated_config import (
    LIVE_ACTIVITY,
    MONITOR_PERIOD_SECONDS,
    REPORT_PERIOD_SECONDS,
    UE_STAGGER_SECONDS,
    direct_children,
)
from integrated_timeline import Timeline


INITIAL_MODEL_ID = 1
# What a Client may ask to extend a deadline by, per the Root's delay policy.
EXTENSION_SECONDS = 300
# How long a record may follow the log line of the same moment.
RECORD_DELAY_SECONDS = 15


def seconds(value: float) -> timedelta:
    return timedelta(seconds=value)


def utc_time() -> datetime:
    return datetime.now(timezone.utc)


class Node:
    """An NWDAF of the deployment under the short name that the results use."""

    def __init__(self, definition: dict) -> None:
        self.definition = definition
        self.unit = definition["unit"]
        self.name = self.unit[len("nwdaf-"):]
        self.role = definition["role"]
        self.areas = tuple(definition.get("areas", ()))
        self.nf_instance_id = definition["nfInstanceId"]
        self.sbi = "http://{address}:{port}".format(**definition["sbi"])


class Scenario:
    """check_health raises when a process of the run has stopped; delete_analytics deletes
    the analytics subscription of one Leaf."""

    def __init__(
        self,
        testbed: dict,
        scenario: dict,
        directory: Path,
        *,
        check_health: Callable[[], None],
        delete_analytics: Callable[[str], None],
    ) -> None:
        self.traffic = scenario["traffic"]
        self.rounds = scenario["training"]["acceptedRounds"]
        self.trigger_delay = scenario["orchestration"]["triggerDelaySeconds"]
        self.acceptance = scenario["acceptance"]
        self.preparation_timeout = testbed["operations"]["preparationTimeoutSeconds"]
        self.round_timeout = testbed["operations"]["roundTimeoutSeconds"]
        self.check_health = check_health
        self.delete_analytics = delete_analytics
        self.started = utc_time()
        definitions = nwdaf_definitions(testbed)
        self.nodes = tuple(Node(item) for item in definitions)
        by_unit = {node.unit: node for node in self.nodes}
        self.children = {
            node.name: tuple(
                by_unit[child["unit"]] for child in direct_children(definitions, node.definition)
            )
            for node in self.nodes
        }
        self.root = next(node for node in self.nodes if node.role == "root")
        self.branches = tuple(node for node in self.nodes if node.role == "branch")
        self.leaves = tuple(node for node in self.nodes if node.role == "leaf")
        self.steps: list[dict] = []
        self.process_id: str | None = None
        # Each phase over its whole length: mean, max and number of reports.
        self.phase_wape: dict[str, dict] = {}
        self.wape: dict[str, dict[str, float]] = {leaf.name: {} for leaf in self.leaves}
        # From an area's change until a report covers only the new traffic.
        ues_per_area = max(len(area["ues"]) for area in testbed["areas"].values())
        self.settle_seconds = ues_per_area * UE_STAGGER_SECONDS + MONITOR_PERIOD_SECONDS
        self.upf_of_area = {name: area["upf"] for name, area in testbed["areas"].items()}
        switches: dict[str, dict] = {upf: {} for upf in testbed["userPlane"]}
        for area, upf in self.upf_of_area.items():
            window = (self.traffic["historySeconds"] + self._change(area)) // REPORT_PERIOD_SECONDS
            switches[upf].setdefault(window, []).append((area, LIVE_ACTIVITY[area]))
        self.timeline = Timeline(
            directory,
            areas={leaf.name: leaf.areas[0] for leaf in self.leaves},
            names={node.nf_instance_id: node.name for node in self.nodes},
            coordinators=tuple(node.name for node in (self.root, *self.branches)),
            switches=switches,
            stagger_seconds=UE_STAGGER_SECONDS,
            live=directory / "live" / "timeline.jsonl",
        )

    def _change(self, area: str) -> int:
        return self.traffic["changeASeconds" if area.startswith("A") else "changeBSeconds"]

    def area_anchors(self) -> dict[str, datetime]:
        """When each area's live replay began, for the areas where it has."""
        anchors = self.timeline.anchors
        return {a: anchors[upf] for a, upf in self.upf_of_area.items() if upf in anchors}

    def switch(self, leaf: str) -> datetime:
        """When the Leaf's area changes: its UPF's live replay start plus the scenario's time."""
        area = self.timeline.areas[leaf]
        return self.timeline.anchors[self.upf_of_area[area]] + seconds(self._change(area))

    def say(self, text: str) -> None:
        minutes, rest = divmod(int((utc_time() - self.started).total_seconds()), 60)
        print("[{:02d}:{:02d}] {}".format(minutes, rest, text), flush=True)

    def passed(self, step: int, text: str) -> None:
        elapsed = round((utc_time() - self.started).total_seconds(), 1)
        self.steps.append(
            {"step": step, "result": "passed", "elapsedSeconds": elapsed, "detail": text}
        )
        self.say("STEP {} {}".format(step, text))

    def poll(self) -> None:
        self.check_health()
        self.timeline.poll()

    def wait(
        self, description: str, predicate: Callable[[], object], deadline: datetime
    ) -> object:
        """Poll until predicate is true, the deadline passes or the procedure fails."""
        while True:
            self.poll()
            value = predicate()
            if value:
                return value
            if self.process_id is not None:
                for kind in ("fl_failed", "candidate_rejected"):
                    failed = self.timeline.of(kind, processId=self.process_id)
                    if failed:
                        raise RuntimeError(f"the FL procedure ended with {kind}: {failed[0]}")
            if utc_time() > deadline:
                raise RuntimeError(f"deadline passed waiting for {description}")
            time.sleep(1)

    def wapes(
        self,
        leaf: str,
        *,
        after: datetime | None = None,
        before: datetime | None = None,
        model: int | None = None,
    ) -> list[float]:
        return [
            item["wape"]
            for item in self.timeline.of("wape", node=leaf)
            if (after is None or item["time"] >= after)
            and (before is None or item["time"] < before)
            and (model is None or item["modelId"] == model)
        ]

    def run(self) -> None:
        self.stable()
        changed = self.degraded()
        self.procedure_started()
        self.rounds_completed()
        self.validated()
        self.model_swapped(changed)
        self.area_b_changed()
        self.wait_for_the_end()
        self.accuracy_held()
        self.cleaned_up()

    def stable(self) -> None:
        changed = self.switch("leaf-a1")
        limit = changed + seconds(MONITOR_PERIOD_SECONDS)

        def measured() -> bool:
            if any(i["time"] < changed for i in self.timeline.of("degradation_accepted")):
                raise RuntimeError("an FL procedure started before any traffic changed")
            return all(len(self.wapes(leaf.name, before=limit)) >= 3 for leaf in self.leaves)

        self.wait("three WAPE reports of every area before the change", measured,
                  limit + seconds(5))
        for leaf in self.leaves:
            self.wape[leaf.name]["beforeChange"] = mean(self.wapes(leaf.name, before=limit))
        self.passed(1, "stable traffic, no FL: " + self.wape_text("beforeChange", self.leaves))

    def degraded(self) -> dict[str, datetime]:
        """Areas A1 and A2 must report a higher WAPE; returns from when each is measured."""
        leaves = self.children[self.branches[0].name]
        switches = {leaf.name: self.switch(leaf.name) for leaf in leaves}
        settled = {name: value + seconds(self.settle_seconds) for name, value in switches.items()}
        self.wait(
            "two WAPE reports of A1 and A2 after the change",
            lambda: all(
                len(self.wapes(name, after=value, model=INITIAL_MODEL_ID)) >= 2
                for name, value in settled.items()
            ),
            max(settled.values()) + seconds(4 * MONITOR_PERIOD_SECONDS),
        )
        for name, after in settled.items():
            before = mean(self.wapes(name, before=switches[name]))
            value = mean(self.wapes(name, after=after, model=INITIAL_MODEL_ID))
            self.wape[name].update(beforeChange=before, afterChange=value)
            if value <= before:
                raise RuntimeError(f"{name} WAPE did not rise: {before:.3f} to {value:.3f}")
        self.passed(2, "A1 and A2 degraded: " + self.wape_text("afterChange", leaves))
        return settled

    def procedure_started(self) -> None:
        accepted = self.wait(
            "the Root to accept a degradation",
            lambda: self.timeline.of("degradation_accepted"),
            self.switch("leaf-a1") + seconds(self.settle_seconds + 8 * MONITOR_PERIOD_SECONDS),
        )[0]
        self.process_id = accepted["processId"]
        started = self.wait(
            "the FL procedure to start",
            lambda: self.timeline.of("fl_started", processId=self.process_id),
            accepted["time"] + seconds(self.trigger_delay + 60),
        )[0]
        self.wait(
            "preparation to complete",
            lambda: self.timeline.of("preparation_complete", processId=self.process_id),
            started["time"]
            + seconds(self.preparation_timeout + EXTENSION_SECONDS + 30),
        )
        if len(self.timeline.of("fl_started")) != 1:
            raise RuntimeError("the Root did not start exactly one FL procedure")
        for node in (self.root, *self.branches):
            targets = {
                item["target"]
                for item in self.timeline.of(
                    "training_subscription",
                    node=node.name,
                    processId=self.process_id,
                    operation="CREATE",
                    outcome="SUCCESS",
                )
            }
            expected = {child.name for child in self.children[node.name]}
            if targets != expected:
                raise RuntimeError(
                    f"{node.name} subscribed {sorted(targets)}, expected {sorted(expected)}"
                )
        self.passed(3, "one FL procedure; Root to two Branches, each to its two Leaves")

    def rounds_completed(self) -> None:
        rounds = self.rounds
        prepared = self.timeline.of("preparation_complete", processId=self.process_id)[0]
        # One more for final validation.
        self.wait(
            "the rounds and final validation",
            lambda: self.timeline.of("validation_evaluated", processId=self.process_id),
            prepared["time"] + seconds((rounds + 1) * self.round_timeout + EXTENSION_SECONDS),
        )

        def completed() -> dict[str, int]:
            return {
                node.name: len(self.timeline.of(
                    "round_aggregated", node=node.name, processId=self.process_id, accepted=True
                ))
                for node in (self.root, *self.branches)
            }

        # The records are read less often than the log that ended the wait above.
        deadline = utc_time() + seconds(RECORD_DELAY_SECONDS)
        while min(completed().values()) < rounds and utc_time() < deadline:
            time.sleep(0.5)
            self.poll()
        for name, count in completed().items():
            if count != rounds:
                raise RuntimeError(f"{name} aggregated {count} rounds, not {rounds}")
        self.passed(4, f"{rounds} rounds aggregated by the Root and by each Branch")

    def validated(self) -> None:
        def every_leaf() -> list | None:
            found = self.timeline.of("leaf_validation", processId=self.process_id)
            return found if len(found) == len(self.leaves) else None

        results = self.wait(
            "every Leaf's validation result", every_leaf, utc_time() + seconds(30)
        )
        gate = self.timeline.of("validation_evaluated", processId=self.process_id)[0]
        text = ", ".join(
            f"{item['area']} {item['baseWape']:.3f}->{item['candidateWape']:.3f}"
            for item in sorted(results, key=lambda value: value["area"])
        )
        verdict = "accept" if gate["gateWouldAccept"] else "reject"
        self.passed(5, f"validation old->new: {text}; gate would {verdict}")

    def model_swapped(self, settled: dict[str, datetime]) -> None:
        published = self.wait(
            "the model to be published",
            lambda: self.timeline.of("model_published"),
            utc_time() + seconds(360),
        )
        model_id = published[0]["modelId"]
        self.wait(
            "every PyAnLF to use the new model",
            lambda: self.timeline.of("cutover_complete", modelId=model_id)
            and all(
                self.timeline.of("model_activated", node=leaf.name, modelId=model_id)
                for leaf in self.leaves
            ),
            published[0]["time"] + seconds(180),
        )
        if len(self.timeline.of("model_published")) != 1:
            raise RuntimeError("more than one model was published")
        leaves = self.children[self.branches[0].name]
        self.wait(
            "two WAPE reports of A1 and A2 with the new model",
            lambda: all(len(self.wapes(leaf.name, model=model_id)) >= 2 for leaf in leaves),
            utc_time() + seconds(6 * MONITOR_PERIOD_SECONDS),
        )
        for leaf in leaves:
            before = mean(
                self.wapes(leaf.name, after=settled[leaf.name], model=INITIAL_MODEL_ID)
            )
            after = mean(self.wapes(leaf.name, model=model_id))
            self.wape[leaf.name].update(afterChange=before, afterSwap=after)
            if self.acceptance["requireLowerWapeAfterSwap"] and after >= before:
                raise RuntimeError(
                    f"{leaf.name} WAPE did not drop with the new model: "
                    f"{before:.3f} to {after:.3f}"
                )
        self.passed(6, f"model {model_id} in all four PyAnLFs: "
                    + self.wape_text("afterSwap", leaves))

    def area_b_changed(self) -> None:
        leaves = self.children[self.branches[1].name]
        settled = {
            leaf.name: self.switch(leaf.name) + seconds(self.settle_seconds) for leaf in leaves
        }
        self.wait(
            "two WAPE reports of B1 and B2 after their change",
            lambda: all(len(self.wapes(n, after=t)) >= 2 for n, t in settled.items()),
            max(utc_time(), *settled.values()) + seconds(6 * MONITOR_PERIOD_SECONDS),
        )
        for name, after in settled.items():
            self.wape[name]["afterChange"] = mean(self.wapes(name, after=after))
        self.passed(7, "B1 and B2 still measured: " + self.wape_text("afterChange", leaves))

    def wait_for_the_end(self) -> None:
        """Play the traffic to its end and let a later procedure, if any, finish."""
        end = max(self.timeline.anchors.values()) + seconds(self.traffic["endSeconds"])
        self.wait("the end of the traffic", lambda: utc_time() >= end, end + seconds(60))
        for later in self.timeline.of("degradation_accepted"):
            if later["processId"] == self.process_id:
                continue
            self.say(f"a later FL procedure was triggered: {later['processId']}")
            self.wait(
                "the later FL procedure to end",
                lambda process_id=later["processId"]: self.timeline.of(
                    "fl_finished", processId=process_id
                )
                or self.timeline.of("fl_failed", processId=process_id),
                later["time"]
                + seconds(
                    self.trigger_delay
                    + self.preparation_timeout
                    + (self.rounds + 1) * self.round_timeout
                    + 2 * EXTENSION_SECONDS
                ),
            )

    def accuracy_held(self) -> None:
        """Average every phase over its whole length; a scenario may set targets for it."""
        published = self.timeline.of("model_published")[0]
        trained = {leaf.name for leaf in self.children[self.branches[0].name]}
        targets = self.acceptance.get("wapeTargets")
        missed = []
        for leaf in self.leaves:
            name, switch = leaf.name, self.switch(leaf.name)
            settled = switch + seconds(self.settle_seconds)
            phases = {"beforeChange": self.wapes(name, before=switch)}
            if name in trained:
                phases["oldModel"] = self.wapes(
                    name, after=settled, before=published["time"], model=INITIAL_MODEL_ID
                )
                # The report that spans the swap still counts the old model.
                settled = published["time"] + seconds(2 * MONITOR_PERIOD_SECONDS)
            phases["newModel"] = self.wapes(name, after=settled)
            values = {phase: mean(reports) for phase, reports in phases.items()}
            self.phase_wape[name] = {
                phase: {"mean": value, "max": max(phases[phase]), "reports": len(phases[phase])}
                for phase, value in values.items()
            }
            if targets is None:
                continue
            limit = targets["retrainedAreaBelow" if name in trained else "unseenAreaBelow"]
            if values["beforeChange"] >= targets["beforeChangeBelow"]:
                missed.append(f"{leaf.areas[0]} before its change {values['beforeChange']:.3f}")
            if "oldModel" in values and values["oldModel"] <= targets["afterChangeAbove"]:
                missed.append(f"{leaf.areas[0]} with the old model {values['oldModel']:.3f}")
            if values["newModel"] >= limit:
                missed.append(f"{leaf.areas[0]} with the new model {values['newModel']:.3f}")
        if missed:
            raise RuntimeError("WAPE targets missed: " + ", ".join(missed))
        text = ", ".join(
            f"{leaf.areas[0]} {self.phase_wape[leaf.name]['newModel']['mean']:.3f}"
            for leaf in self.leaves
        )
        self.passed(8, f"mean WAPE on changed traffic with the new model: {text}")

    def cleaned_up(self) -> None:
        for leaf in self.leaves:
            self.delete_analytics(leaf.name)

        def subscriptions(operation: str) -> set[tuple[object, ...]]:
            return {
                (item["node"], item["processId"], item["target"], item["subscriptionId"])
                for item in self.timeline.of(
                    "training_subscription", operation=operation, outcome="SUCCESS"
                )
            }

        self.wait(
            "a DELETE of every training subscription",
            lambda: subscriptions("CREATE") <= subscriptions("DELETE"),
            utc_time() + seconds(120),
        )
        self.passed(
            9,
            "analytics subscriptions deleted; "
            f"all {len(subscriptions('CREATE'))} training subscriptions deleted",
        )

    def wape_text(self, key: str, leaves: tuple) -> str:
        return ", ".join(
            f"{leaf.areas[0]} {self.wape[leaf.name][key]:.3f}" for leaf in leaves
        )
