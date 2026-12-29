# Integrated Hierarchical FL

This deployment runs a complete 5G core with seven NWDAFs. The traffic of two tracking
areas changes, the prediction of the Leaves there becomes inaccurate, and the Root starts
one hierarchical FL procedure whose model replaces the initial one. No training request is
sent; the accuracy degradation is the trigger.

It is defined by
[`testbed.integrated-hierarchical.yaml`](../testbed.integrated-hierarchical.yaml) and uses
the `core`, `path-a`, and `path-b` VMs of the protocol-hierarchical deployment. The two
deployments have separate databases, model storage, and container projects. Run only one of
them at a time.

| Machine | Processes |
| --- | --- |
| `core` | MongoDB, NRF, NSSF, UDR, UDM, AUSF, PCF, AMF, SMF, ADRF, Root NWDAF |
| `path-a` | UPF A, Branch A, Leaves A1 and A2, two gNBs, UEs 1 to 6 |
| `path-b` | UPF B, Branch B, Leaves B1 and B2, two gNBs, UEs 7 to 12 |
| Host containers | seven PyMTLF and four PyAnLF backends, all on the CPU |

The UPFs replay generated traffic instead of measuring it, and choose a UE's traffic by its
address. The SMF hands out addresses in registration order, so the UEs start one tracking
area after another, and each start checks the addresses.

## Scenarios

`experiments/integrated-hierarchical/` has three lengths. Times are seconds of live
traffic, which begins after 1800 s of history that the UPFs send at once.

| | `smoke` | `short` | `full` |
| --- | --- | --- | --- |
| A1 and A2 change | 90 | 180 | 900 |
| B1 and B2 change | 300 | 1020 | 2700 |
| End | 390 | 1260 | 4500 |
| Wait after the degradation | 30 | 300 | 300 |
| Rounds × local epochs | 3 × 2 | 40 × 5 | 40 × 5 |
| Performance gate | off | on | on |
| WAPE must drop after the swap | no | yes | yes |
| WAPE targets | none | none | set |

`smoke` only shows that every step happens. Its training is too short for an accurate model,
so the degradation usually triggers further procedures.

## Prepare

The component sources need access to the private `ML/PyAnLF` repository.

```sh
git submodule update --init --recursive
uv sync --project ML/PyMTLF
uv sync --project ML/PyAnLF
export TESTBED=testbed.integrated-hierarchical.yaml
make vm-up
```

VMs that were provisioned for the other deployment get the 5G core, the UPF with its kernel
module, and UERANSIM from `make vm-provision`.

## Run

```sh
make config-create DEVICE=cpu NAME=integrated-smoke \
  FROM=experiments/integrated-hierarchical/smoke.yaml
make integrated-run CONFIG_DIR=config/local/integrated-smoke RUN_NAME=<name>
```

The runner validates the inputs, starts everything, checks nine steps, stops the processes,
and clears the deployment's databases and volumes. After a failed run it keeps them; review
`make reset-show` and use `make reset` before the next run. To keep them after a passed run,
call `scripts/host/integrated-experiment-run.py` with the same values and `--keep-state`.

## Results

`runs/integrated-hierarchical/<scenario>/<name>/` grows during the run:

| Path | Content |
| --- | --- |
| `live/run.json` | rounds, wait, accuracy policy, and the nodes of each area; written first |
| `live/timeline.jsonl` | each event as soon as it is known |
| `live/traffic.jsonl` | each prediction, and each period's traffic once every UE has reported |
| `logs/` | the log of every process |
| `records/` | the experiment records of the Root and Branches |
| `resources.jsonl` | memory in use of each VM, every five seconds |
| `timeline.jsonl`, `traffic.jsonl` | the events and traffic in time order; written at the end |
| `summary.json` | status, steps, phases, rounds, WAPE, and revisions; written last, after the processes have stopped |

`5g-viz` can follow this directory during the run and replay it afterwards.
