"""Follows the logs, records, and ADRF data of an integrated run into its result directory.

Every source runs in its own process and resumes where it stopped after an interruption, so
the files neither miss nor repeat a line.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import threading
import time
from collections import deque
from pathlib import Path


CONTAINER_LINE = re.compile(r"(\d{4}-\d\d-\d\dT\S+Z) ?(.*)$", re.DOTALL)
RETRY_SECONDS = 1
HEALTH_SECONDS = 5
# How long the state of the run's processes may be unknown, such as after a lost connection.
MAXIMUM_SILENCE_SECONDS = 60
# Runs a command in a VM until it ends or the host closes the connection.
GUEST_COMMAND = """exec 3<&0
{{ {} ; }} &
child=$!
( cat <&3; sudo kill $child ) >/dev/null 2>&1 &
wait $child"""
# Streams the experiment records below a directory, and with a second directory the final
# validation results that a Root downloads into its workspaces. sent holds the bytes of each
# file and the results that an earlier run of the program already printed.
CONTAINER_FOLLOWER = r"""
import json, os, sys, tarfile, threading, time
from pathlib import Path

threading.Thread(target=lambda: (sys.stdin.read(), os._exit(0)), daemon=True).start()
records, workspaces, sent = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
while True:
    for path in sorted(records.glob("*/*.jsonl")):
        name = str(path.relative_to(records))
        with path.open("rb") as stream:
            stream.seek(sent.get(name, 0))
            data = stream.read()
        data = data[: data.rfind(b"\n") + 1]
        if data:
            sent[name] = sent.get(name, 0) + len(data)
            print(json.dumps({"file": name, "text": data.decode("utf-8")}), flush=True)
    for path in sorted(Path(workspaces).glob("*/downloads/validation-*.tar.gz")) if workspaces else ():
        if str(path) in sent:
            continue
        with tarfile.open(path, "r:gz") as archive:
            metadata = json.load(archive.extractfile("config.json"))["fl_metadata"]
        sent[str(path)] = 1
        print(json.dumps({"validation": str(path), "modifiedAt": path.stat().st_mtime,
                          "metadata": metadata}), flush=True)
    time.sleep(0.5)
"""
# A record can become visible after one with a later identity, so each read goes back a few
# seconds and leaves out what was already printed.
ADRF_FOLLOWER = r"""
const records = db.data_store_records, printed = new Map();
let since = 0;
while (true) {
  const now = Math.floor(Date.now() / 1000);
  records.find({_id: {$gte: ObjectId.createFromTime(since)}},
      {supi: 1, "dataNotif.upfEventNotifs": 1}).sort({_id: 1}).forEach(record => {
    const id = record._id.toHexString();
    if (!printed.has(id)) {
      printed.set(id, now);
      print(EJSON.stringify({id: id, supi: record.supi, dataNotif: record.dataNotif}));
    }
  });
  since = Math.max(0, now - 30);
  printed.forEach((time, id) => { if (time < now - 120) printed.delete(id); });
  sleep(500);
}
"""


class Stream(threading.Thread):
    """Passes each output line of a command to handle, and restarts the command if it ends."""

    def __init__(self, name: str, command, handle) -> None:
        super().__init__(name=name, daemon=True)
        self.command = command
        self.handle = handle
        self.stopping = threading.Event()
        self.interruptions = 0
        self.error: Exception | None = None
        self.last_message = ""
        self.last_output = time.monotonic()
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def run(self) -> None:
        try:
            while not self.stopping.is_set():
                with self._lock:
                    if self.stopping.is_set():
                        return
                    # The program ends when its input closes. Its errors say why a source was
                    # interrupted.
                    self._process = subprocess.Popen(
                        self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                errors = threading.Thread(target=self._read_errors, args=(self._process,))
                errors.start()
                for line in self._process.stdout:
                    self.last_output = time.monotonic()
                    if line.endswith(b"\n"):
                        self.handle(line[:-1].decode("utf-8", errors="replace"))
                self._process.wait()
                errors.join()
                if not self.stopping.is_set():
                    self.interruptions += 1
                    self.stopping.wait(RETRY_SECONDS)
        except Exception as error:
            self.error = error

    def _read_errors(self, process: subprocess.Popen) -> None:
        for line in process.stderr:
            self.last_message = line.decode("utf-8", errors="replace").strip()

    def stop(self) -> None:
        self.stopping.set()
        with self._lock:
            process = self._process
        if process is not None and process.poll() is None:
            process.terminate()
        if self.is_alive():
            self.join(10)


def journal_text(message) -> str:
    """journald gives a message with control characters, such as colors, as its bytes."""
    if isinstance(message, list):
        return bytes(message).decode("utf-8", errors="replace")
    return message or ""


class Collector:
    def __init__(self, directory: Path, *, ssh_configs: Path) -> None:
        self.directory = directory
        self.ssh_configs = ssh_configs
        self.streams: list[Stream] = []
        # Latest state of each systemd unit and container: (is running, number of restarts).
        self.states: dict[str, tuple[bool, int]] = {}
        self._lock = threading.Lock()
        self._files: dict[Path, object] = {}
        self._health: list[Stream] = []
        for name in ("logs", "records", "live"):
            (directory / name).mkdir(parents=True, exist_ok=True)

    def _guest(self, machine: str, command: str) -> list[str]:
        return [
            "ssh", "-F", str(self.ssh_configs / (machine + ".conf")),
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3",
            machine, GUEST_COMMAND.format(command),
        ]

    def _write(self, path: Path, text: str) -> None:
        with self._lock:
            stream = self._files.get(path)
            if stream is None:
                path.parent.mkdir(parents=True, exist_ok=True)
                stream = self._files[path] = path.open("a", encoding="utf-8")
            stream.write(text)
            stream.flush()

    def _start(self, name: str, command, handle) -> Stream:
        stream = Stream(name, command, handle)
        self.streams.append(stream)
        stream.start()
        return stream

    def follow_journal(self, machine: str, units: list[str], cursor: str) -> None:
        """Each unit's log from the cursor on, as logs/<unit>.log."""
        position = {"cursor": cursor}
        selected = " ".join("-u 5g-nwdaf@{}.service".format(unit) for unit in units)

        def command() -> list[str]:
            return self._guest(
                machine,
                "sudo journalctl --follow --lines=all --no-pager --output=json "
                "--output-fields=MESSAGE,_SYSTEMD_UNIT --after-cursor={} {}".format(
                    shlex.quote(position["cursor"]), selected
                ),
            )

        def handle(line: str) -> None:
            entry = json.loads(line)
            position["cursor"] = entry["__CURSOR"]
            # systemd's own messages about a unit carry its init scope here.
            match = re.match(r"5g-nwdaf@(.+)\.service$", entry.get("_SYSTEMD_UNIT", ""))
            if match:
                text = journal_text(entry.get("MESSAGE"))
                self._write(self.directory / "logs" / (match[1] + ".log"), text + "\n")

        self._start("journal-" + machine, command, handle)

    def follow_container_log(self, service: str, container: str, since: str) -> None:
        """A container's log as logs/<service>.log, from the time it was started; a container
        that is started again keeps the log of the run before."""
        path = self.directory / "logs" / (service + ".log")
        path.touch()
        position = {"since": since}
        # The last lines, some of which a follower that is started again repeats.
        recent: deque[str] = deque(maxlen=1000)
        repeated: set[str] = set()

        def command() -> list[str]:
            repeated.clear()
            repeated.update(recent)
            return [
                "sh", "-c", 'exec docker logs --follow --timestamps --since "$1" "$2" 2>&1',
                "sh", position["since"], container,
            ]

        def handle(line: str) -> None:
            # Docker's own messages have no time.
            match = CONTAINER_LINE.match(line)
            if match is None:
                stream.last_message = line
                return
            if line in repeated:
                return
            recent.append(line)
            position["since"] = match[1]
            self._write(path, match[2] + "\n")

        stream = Stream("log-" + service, command, handle)
        self.streams.append(stream)
        stream.start()

    def follow_records(self, node: str, container: str, state: str) -> None:
        """A coordinator's experiment records as records/<node>/, and the Root's final
        validation results as records/validations.jsonl."""
        sent: dict[str, int] = {}
        workspaces = state + "/fl-workspaces" if node == "root" else ""

        def command() -> list[str]:
            return [
                "docker", "exec", "--interactive", container, "python", "-u", "-c", CONTAINER_FOLLOWER,
                state + "/experiment-records", workspaces, json.dumps(sent),
            ]

        def handle(line: str) -> None:
            value = json.loads(line)
            if "validation" in value:
                sent[value["validation"]] = 1
                self._write(self.directory / "records" / "validations.jsonl", line + "\n")
            else:
                sent[value["file"]] = (
                    sent.get(value["file"], 0) + len(value["text"].encode("utf-8"))
                )
                self._write(self.directory / "records" / node / value["file"], value["text"])

        self._start("records-" + node, command, handle)

    def follow_adrf(self, machine: str, uri: str, handle_record) -> None:
        """The usage reports that the ADRF stores."""
        seen: set[str] = set()

        def command() -> list[str]:
            return self._guest(
                machine, "mongosh --quiet {} --eval {}".format(
                    shlex.quote(uri), shlex.quote(ADRF_FOLLOWER)
                ),
            )

        def handle(line: str) -> None:
            record = json.loads(line)
            if record["id"] not in seen:
                seen.add(record["id"])
                handle_record(record)

        self._start("adrf", command, handle)

    def follow_health(self, machine: str, units: list[str]) -> None:
        """The unit states and the memory in use of a VM, as resources.jsonl."""
        script = (
            "while sleep {}; do echo \"MEMORY $(awk '/MemTotal|MemAvailable/ {{print $2}}' "
            "/proc/meminfo | paste -sd' ')\"; systemctl show {} "
            "--property=Id,ActiveState,NRestarts | paste -sd' ' | sed 's/  /\\n/g'; done"
        ).format(HEALTH_SECONDS, " ".join("5g-nwdaf@{}.service".format(u) for u in units))

        def handle(line: str) -> None:
            if line.startswith("MEMORY "):
                total, available = (int(value) // 1024 for value in line.split()[1:])
                self._write(self.directory / "resources.jsonl", json.dumps({
                    "time": time.time(), "machine": machine,
                    "memoryMiB": total, "usedMiB": total - available,
                }) + "\n")
                return
            fields = dict(item.split("=", 1) for item in line.split() if "=" in item)
            match = re.match(r"5g-nwdaf@(.+)\.service$", fields.get("Id", ""))
            if match:
                self.states[match[1]] = (
                    fields["ActiveState"] == "active", int(fields["NRestarts"])
                )

        self._health.append(
            self._start("health-" + machine, lambda: self._guest(machine, script), handle)
        )

    def follow_container_health(self, containers: dict[str, str]) -> None:
        names = {container: service for service, container in containers.items()}
        script = "while sleep {}; do docker inspect --format {} {}; done".format(
            HEALTH_SECONDS,
            shlex.quote("{{.Id}} {{.State.Running}} {{.RestartCount}}"),
            " ".join(containers.values()),
        )

        def handle(line: str) -> None:
            container, running, restarts = line.split()
            self.states[names[container]] = (running == "true", int(restarts))

        self._health.append(
            self._start("health-containers", lambda: ["bash", "-c", script], handle)
        )

    def check(self) -> None:
        """Raise if a source cannot be read or a process of the run stopped or restarted."""
        for stream in self.streams:
            if stream.error is not None:
                raise RuntimeError("{} failed: {!r}".format(stream.name, stream.error))
        for stream in self._health:
            if time.monotonic() - stream.last_output > MAXIMUM_SILENCE_SECONDS:
                raise RuntimeError("{} is silent: {}".format(stream.name, stream.last_message))
        stopped = sorted(
            name for name, (running, restarts) in list(self.states.items())
            if not running or restarts
        )
        if stopped:
            raise RuntimeError("stopped or restarted during the run: " + ", ".join(stopped))

    def interruptions(self) -> dict[str, dict]:
        return {
            stream.name: {"count": stream.interruptions, "last": stream.last_message}
            for stream in self.streams if stream.interruptions
        }

    def close(self) -> None:
        for stream in self.streams:
            stream.stopping.set()
        for stream in self.streams:
            stream.stop()
        for stream in self._files.values():
            stream.close()
        self._files.clear()
