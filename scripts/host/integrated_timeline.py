"""The events and traffic of an integrated run, read from its result directory as it grows.

Ported from nwdaf-resources commit 8cb4a72e5b1f1104febb528e8bebce0377bc3833
(deployments/integrated_fl/scripts/timeline.py and traffic_series.py).
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path


# PyMTLF log message of each event; the named groups become the event's fields.
PYMTLF_MESSAGES = {
    "degradation_accepted": (
        r"Accepted FL request request_id=\S+ plan_id=(?P<processId>\S+) family=\S+ "
        r"trigger=(?P<trigger>\S+)"
    ),
    "fl_started": r"Federated process started process_id=(?P<processId>\S+)",
    "preparation_complete": r"Federated preparation complete process_id=(?P<processId>\S+)",
    "validation_evaluated": (
        r"Federated final validation evaluated process_id=(?P<processId>\S+) "
        r"base_wape=(?P<baseWape>\S+) candidate_wape=(?P<candidateWape>\S+) "
        r"gate_would_accept=(?P<gateWouldAccept>\S+) enforced=(?P<enforced>\S+)"
    ),
    "candidate_rejected": (
        r"Federated candidate rejected process_id=(?P<processId>\S+) reasons=(?P<reasons>.*)"
    ),
    "model_published": r"Federated model published publication_id=\S+ model_id=(?P<modelId>\d+)",
    "cutover_complete": r"Federated model cutover complete model_id=(?P<modelId>\d+)",
    "fl_finished": r"Federated process finished process_id=(?P<processId>\S+) state=(?P<state>\S+)",
    "fl_failed": r"Federated process failed process_id=(?P<processId>\S+)",
    "leaf_round_trained": (
        r"FL client local result ready subscription_id=\S+ round=(?P<round>\d+) "
        r"samples=(?P<samples>\d+)"
    ),
    "leaf_validation_ready": (
        r"FL client final validation ready subscription_id=\S+ round=\d+ samples=(?P<samples>\d+)"
    ),
}
FIELD_TYPES = {
    "modelId": int,
    "round": int,
    "samples": int,
    "baseWape": float,
    "candidateWape": float,
    "gateWouldAccept": lambda value: value == "True",
    "enforced": lambda value: value == "True",
}
PYMTLF_TIME = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}")
PYANLF_WAPE = re.compile(
    r"Accuracy measurement ready measurement_id=(?P<measurement>\S+) "
    r"model_id=(?P<model>\d+) deviation=(?P<deviation>\S+)"
)
PYANLF_ACTIVATED = re.compile(r"Provisioned model activated .* model_id=(?P<model>\d+) ")
RFC3339 = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)$")


def parse_time(value: str) -> datetime:
    """An RFC 3339 time with any number of fractional digits, in UTC."""
    match = RFC3339.match(value)
    if match is None:
        raise ValueError("invalid time: {!r}".format(value))
    second, fraction, zone = match.groups()
    zone = "+0000" if zone == "Z" else zone.replace(":", "")
    text = "{}.{}{}".format(second, (fraction or "0")[:6], zone)
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(timezone.utc)


def timestamp(value: datetime) -> str:
    text = value.astimezone(timezone.utc).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


def pymtlf_event(line: str) -> dict | None:
    # "%(asctime)s" in the container's time zone, UTC; other lines, such as tracebacks,
    # hold no event.
    stamp = PYMTLF_TIME.match(line)
    if stamp is None:
        return None
    for kind, pattern in PYMTLF_MESSAGES.items():
        match = re.search(pattern, line)
        if match is None:
            continue
        time = datetime.strptime(stamp[0], "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=timezone.utc)
        fields = {
            name: FIELD_TYPES.get(name, str)(value) for name, value in match.groupdict().items()
        }
        return dict(time=time, type=kind, **fields)
    return None


def pyanlf_event(line: str, observed_at: datetime) -> dict | None:
    """PyAnLF's log carries no timestamp, so the event takes the time the line was read."""
    match = PYANLF_WAPE.search(line)
    if match:
        try:
            value = float(match["deviation"])
        except ValueError:
            return None
        if not math.isfinite(value):
            return None
        return {
            "time": observed_at,
            "type": "wape",
            "modelId": int(match["model"]),
            "wape": value,
            "measurementId": match["measurement"],
        }
    match = PYANLF_ACTIVATED.search(line)
    if match:
        return {"time": observed_at, "type": "model_activated", "modelId": int(match["model"])}
    return None


def upf_record(line: str) -> tuple[str, dict] | None:
    """The message and JSON fields of a UPF replay log line."""
    for message in ("grid alignment established", "pushing Phase 2 data"):
        if "pseudo driver: " + message in line:
            return message, json.loads(line[line.index("{"):])
    return None


class Follower:
    """The complete lines appended to a file since the last read."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0

    def lines(self) -> list[str]:
        if not self.path.exists():
            return []
        with self.path.open("rb") as stream:
            stream.seek(self.offset)
            data = stream.read()
        data = data[: data.rfind(b"\n") + 1]
        self.offset += len(data)
        return data.decode("utf-8", errors="replace").splitlines()


class Timeline:
    """Events of one run, collected by polling the files in its result directory.

    areas maps each Leaf to its area, names each NF instance ID to its node, and
    switches each UPF to {replay window index: [(area, activity), ...]}. Every event is
    also appended to live, in the order of discovery.
    """

    def __init__(
        self,
        directory: Path,
        *,
        areas: dict[str, str],
        names: dict[str, str],
        coordinators: tuple[str, ...],
        switches: dict[str, dict[int, list[tuple[str, str]]]],
        stagger_seconds: int,
        live: Path | None = None,
    ) -> None:
        self.directory = directory
        self.areas = areas
        self.names = names
        self.coordinators = coordinators
        self.switches = switches
        self.stagger_seconds = stagger_seconds
        self.live = live
        self.events: list[dict] = []
        # When each UPF's live replay began.
        self.anchors: dict[str, datetime] = {}
        self._followers: dict[Path, Follower] = {}
        self._seen: set = set()

    def of(self, kind: str, **fields) -> list[dict]:
        return [
            item
            for item in self.events
            if item["type"] == kind and all(item.get(k) == v for k, v in fields.items())
        ]

    def add(self, item: dict, node: str) -> None:
        item["node"] = node
        if node in self.areas:
            item["area"] = self.areas[node]
        self.events.append(item)
        if self.live is not None:
            append_lines(self.live, [serialized(item)])

    def _lines(self, path: Path) -> list[str]:
        return self._followers.setdefault(path, Follower(path)).lines()

    def poll(self) -> None:
        logs, records = self.directory / "logs", self.directory / "records"
        for node in dict.fromkeys((*self.coordinators, *self.areas)):
            for line in self._lines(logs / "pymtlf-{}.log".format(node)):
                item = pymtlf_event(line)
                if item:
                    self.add(item, node)
        for node in self.areas:
            for line in self._lines(logs / "pyanlf-{}.log".format(node)):
                item = pyanlf_event(line, datetime.now(timezone.utc))
                if item and self._new((node, item.get("measurementId", line))):
                    self.add(item, node)
        for upf, switches in self.switches.items():
            for line in self._lines(logs / (upf + ".log")):
                self._upf(upf, switches, line)
        for node in self.coordinators:
            for path in sorted((records / node).glob("*/*.jsonl")):
                for line in self._lines(path):
                    self._record(node, json.loads(line))
        for line in self._lines(records / "validations.jsonl"):
            self._validation(json.loads(line))

    def _new(self, key: object) -> bool:
        if key in self._seen:
            return False
        self._seen.add(key)
        return True

    def _upf(self, upf: str, switches: dict, line: str) -> None:
        record = upf_record(line)
        if record is None:
            return
        message, fields = record
        if message == "grid alignment established":
            if upf not in self.anchors:
                self.anchors[upf] = parse_time(str(fields["anchorTime"]))
                self.add({"time": self.anchors[upf], "type": "replay_anchor"}, upf)
            return
        for area, activity in switches.get(int(fields["windowIndex"]), []):
            if self._new((upf, area)):
                self.add(
                    {
                        "time": parse_time(str(fields["wallClockNow"])),
                        "type": "traffic_switch",
                        "area": area,
                        "activity": activity,
                        "staggerSeconds": self.stagger_seconds,
                    },
                    upf,
                )

    def _record(self, node: str, record: dict) -> None:
        time = parse_time(str(record["recordedAt"]))
        process_id = record["mlCorreId"]
        if record["recordType"] == "ROUND_AGGREGATION":
            self.add(
                {
                    "time": time,
                    "type": "round_aggregated",
                    "processId": process_id,
                    "round": record["roundInd"],
                    "accepted": record["accepted"],
                    "participants": sorted(
                        self.names.get(i, i) for i in record["successfulNfInstanceIds"]
                    ),
                },
                node,
            )
        elif (
            record["recordType"] == "MODEL_TRAINING_OPERATION"
            and record["direction"] == "SENT"
            and record["operation"] in {"CREATE", "DELETE"}
        ):
            target = str(record.get("targetNfInstanceId", ""))
            self.add(
                {
                    "time": time,
                    "type": "training_subscription",
                    "processId": process_id,
                    "operation": record["operation"],
                    "target": self.names.get(target, target),
                    "outcome": record["outcome"],
                    "subscriptionId": record.get("subscriptionId"),
                },
                node,
            )

    def _validation(self, result: dict) -> None:
        """A Branch's final validation result holds the sums of each of its Leaves."""
        metadata = result["metadata"]
        for summary in metadata["subordinate_validation_summaries"]:
            wapes = {
                name: summary[part]["absolute_error_sum"] / summary[part]["absolute_actual_sum"]
                for name, part in (("baseWape", "base"), ("candidateWape", "candidate"))
            }
            self.add(
                dict(
                    time=datetime.fromtimestamp(result["modifiedAt"], timezone.utc),
                    type="leaf_validation",
                    processId=metadata["ml_corre_id"],
                    samples=summary["evaluation_sample_count"],
                    **wapes,
                ),
                self.names[summary["participant_nf_instance_id"]],
            )

    def write(self, path: Path) -> None:
        ordered = sorted(self.events, key=lambda value: value["time"])
        path.write_text("", encoding="utf-8")
        append_lines(path, [serialized(item) for item in ordered])


def serialized(item: dict) -> dict:
    return {**item, "time": timestamp(item["time"])}


def append_lines(path: Path, values: list[dict]) -> None:
    if values:
        with path.open("a", encoding="utf-8") as stream:
            stream.write("".join(json.dumps(value) + "\n" for value in values))


def fl_phases(events: list[dict], process_id: str) -> dict:
    """When the procedure was triggered and how long each of its phases took.

    A phase that was not reached is None.
    """

    def times(kind: str, **fields) -> list[datetime]:
        return sorted(
            item["time"]
            for item in events
            if item["type"] == kind and all(item.get(k) == v for k, v in fields.items())
        )

    def first(values: list[datetime], after: datetime | None) -> datetime | None:
        if after is None:
            return None
        return next((value for value in values if value >= after), None)

    triggered = next(iter(times("degradation_accepted", processId=process_id)), None)
    started = next(iter(times("fl_started", processId=process_id)), None)
    prepared = next(iter(times("preparation_complete", processId=process_id)), None)
    rounds = times("round_aggregated", processId=process_id, node="root")
    trained = rounds[-1] if rounds else None
    validated = next(iter(times("validation_evaluated", processId=process_id)), None)
    published = first(times("model_published"), validated)
    swapped = first(times("cutover_complete"), published)
    marks = [triggered, started, prepared, trained, validated, published, swapped]
    names = ("wait", "preparation", "training", "validation", "publish", "swap")
    phases = {"triggeredAt": timestamp(triggered) if triggered else None}
    for name, begin, end in zip(names, marks[:-1], marks[1:]):
        phases[name + "Seconds"] = (
            round((end - begin).total_seconds(), 3) if begin and end else None
        )
    return phases


def round_times(events: list[dict], process_id: str) -> list[dict]:
    """Each Root round and how long after the one before (or preparation) it ended."""
    previous = next(
        (
            item["time"]
            for item in events
            if item["type"] == "preparation_complete" and item["processId"] == process_id
        ),
        None,
    )
    result = []
    for item in sorted(events, key=lambda value: value["time"]):
        if (
            item["type"] != "round_aggregated"
            or item["processId"] != process_id
            or item["node"] != "root"
        ):
            continue
        result.append(
            {
                "round": item["round"],
                "completedAt": timestamp(item["time"]),
                "durationSeconds": (
                    round((item["time"] - previous).total_seconds(), 3) if previous else None
                ),
            }
        )
        previous = item["time"]
    return result


class TrafficSeries:
    """Actual and predicted traffic of every area, one slot per report period.

    Data is added as it arrives; it is placed once the live replay's start is known.
    """

    def __init__(
        self, *, supi_areas: dict[str, str], leaf_areas: dict[str, str],
        period: int, ues_per_area: int, live: Path | None = None,
    ) -> None:
        self.supi_areas = supi_areas
        self.leaf_areas = leaf_areas
        self.period = period
        self.ues_per_area = ues_per_area
        self.live = live
        self.anchors: dict[str, datetime] = {}
        self.addresses: dict[str, set] = {supi: set() for supi in supi_areas}
        self._pending_records: list[dict] = []
        self._pending_notifications: list[dict] = []
        # (area, slot) -> SUPI -> (report time, uplink, downlink)
        self._reports: dict[tuple[str, int], dict] = defaultdict(dict)
        self._predictions: dict[tuple[str, int], tuple[int, int]] = {}
        self._written: set = set()

    def add_record(self, record: dict) -> None:
        self._pending_records.append(record)
        for notification in record["dataNotif"]["upfEventNotifs"]:
            for item in notification["notificationItems"]:
                address = str(item.get("ueIpv4Addr", "")).strip()
                if address:
                    self.addresses[record["supi"]].add(address)

    def add_notification(self, notification: dict) -> None:
        self._pending_notifications.append(notification)

    def update(self, anchors: dict[str, datetime]) -> None:
        """Place what has arrived, and write each new live value; anchors is by area."""
        self.anchors = anchors
        if set(anchors) != set(self.leaf_areas.values()):
            return
        records, self._pending_records = self._pending_records, []
        notifications, self._pending_notifications = self._pending_notifications, []
        changed = {}
        for record in records:
            for key in self._place_record(record):
                changed["actual", key] = None
        for notification in notifications:
            for key in self._place_notification(notification):
                changed["predicted", key] = None
        lines = []
        for kind, key in changed:
            if key[1] < 0 or (kind, key) in self._written:
                continue
            if kind == "actual" and not self._complete(key):
                continue
            self._written.add((kind, key))
            row = self._row(key)
            lines.append({
                name: row[name] for name in ("time", "area", kind + "Ul", kind + "Dl")
            })
        if self.live is not None:
            append_lines(self.live, lines)

    def _complete(self, key: tuple[str, int]) -> bool:
        """Whether every UE has sent its report of the slot's end, not only an earlier one."""
        ues = self._reports[key]
        end = self.anchors[key[0]] + timedelta(seconds=(key[1] + 1) * self.period)
        return len(ues) == self.ues_per_area and all(
            parse_time(value[0]) >= end - timedelta(seconds=1) for value in ues.values()
        )

    def _slot(self, value: str, area: str) -> int:
        return round((parse_time(value) - self.anchors[area]).total_seconds() / self.period)

    def _place_record(self, record: dict) -> list[tuple[str, int]]:
        supi = record["supi"]
        area = self.supi_areas[supi]
        keys = []
        for notification in record["dataNotif"]["upfEventNotifs"]:
            for item in notification["notificationItems"]:
                key = (area, self._slot(item["startTime"], area))
                volumes = [m["volumeMeasurement"] for m in item["userDataUsageMeasurements"]]
                reported = (
                    item["timeStamp"],
                    sum(int(volume["ulVolume"]) for volume in volumes),
                    sum(int(volume["dlVolume"]) for volume in volumes),
                )
                # Like PyAnLF, keep a UE's last report of a slot: the UPF can send an
                # empty one before the first replayed one.
                known = self._reports[key].get(supi)
                if known is None or reported[0] >= known[0]:
                    self._reports[key][supi] = reported
                    keys.append(key)
        return keys

    def _place_notification(self, notification: dict) -> list[tuple[str, int]]:
        """The predicted bytes of one analytics callback."""
        area = self.leaf_areas[notification["notifCorrId"]]
        keys = []
        for event in notification["eventNotifications"]:
            for communication in event["ueComms"]:
                if not communication.get("confidence"):
                    continue
                key = (area, self._slot(communication["ts"], area))
                traffic = communication["trafChar"]
                self._predictions[key] = (traffic["ulVol"], traffic["dlVol"])
                keys.append(key)
        return keys

    def _row(self, key: tuple[str, int]) -> dict:
        area, slot = key
        ues = self._reports.get(key, {})
        prediction = self._predictions.get(key)
        return {
            "time": timestamp(self.anchors[area] + timedelta(seconds=slot * self.period)),
            "area": area,
            "live": slot >= 0,
            "ues": len(ues),
            "actualUl": sum(value[1] for value in ues.values()) if ues else None,
            "actualDl": sum(value[2] for value in ues.values()) if ues else None,
            "predictedUl": prediction[0] if prediction else None,
            "predictedDl": prediction[1] if prediction else None,
        }

    def rows(self) -> list[dict]:
        """Every slot in time order, history included."""
        keys = {key for key, ues in self._reports.items() if ues} | set(self._predictions)
        return [self._row(key) for key in sorted(keys, key=lambda key: (key[1], key[0]))]


def missing_reports(rows: list[dict], ues_per_area: int) -> int:
    """UE reports that never reached the ADRF, leaving out each area's last live slots."""
    missing = 0
    for area in {row["area"] for row in rows}:
        live = [row["ues"] for row in rows if row["area"] == area and row["live"]]
        while live and live[-1] < ues_per_area:
            live.pop()
        missing += sum(ues_per_area - count for count in live)
    return missing
