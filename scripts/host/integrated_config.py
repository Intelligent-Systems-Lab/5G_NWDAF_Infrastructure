"""Native configs of the integrated deployment: 5G core, RAN, user plane, and NWDAFs."""

import copy
import json
import subprocess

from configlib import (
    INTERNAL_API_PORT,
    ROOT,
    dump_yaml,
    guest_network_configs,
    load_yaml,
    nwdaf_definitions,
    subscriber_supis,
)


TEMPLATE_ROOT = ROOT / "config" / "templates"
ACTIVE_CONFIG = "/etc/5g-nwdaf-infrastructure/active"
REPORT_PERIOD_SECONDS = 5
MONITOR_PERIOD_SECONDS = 15
# What each area's UEs do after its change, which they make one after another.
LIVE_ACTIVITY = {"A1": "watching", "A2": "broadcasting", "B1": "broadcasting", "B2": "watching"}
UE_STAGGER_SECONDS = 15
# Replay data beyond a scenario's end, for a procedure that is still running then.
REPLAY_MARGIN_SECONDS = 1800
# Every Leaf retrieves the same 20 minutes. They end two periods ago, because the newest one
# may still be arriving while a Leaf retrieves its UEs one by one.
DATA_WINDOW_SECONDS = 1200
DATA_DELAY_SECONDS = 2 * REPORT_PERIOD_SECONDS
TRAINING = {
    "batch_size": 32,
    "learning_rate": 0.001,
    # Of 20 minutes, this validates on two minutes at each end, one read and one predicted.
    "validation_ratio": 0.12,
    "validation_split": "oldest_and_newest",
}
# A WAPE above the floor counts, whatever the area's usual WAPE. While an area's UEs change
# one after another, a few reports are high even with a model that knows the new traffic;
# the required hits leave them out.
ACCURACY_POLICY = {
    "compare_with_reference": False,
    "fixed_floor": 0.4,
    "decision_window_size": 5,
    "required_hits": 4,
}


def uri(host, port):
    return "http://{}:{}".format(host, port)


def endpoint_uri(endpoint):
    return uri(endpoint["address"], endpoint["port"])


def slice_id(testbed):
    return dict(testbed["mobileNetwork"]["snssai"])


def plmn_id(testbed):
    return dict(testbed["mobileNetwork"]["plmn"])


def tai(testbed, area):
    return {"plmnId": plmn_id(testbed), "tac": testbed["areas"][area]["tac"]}


def direct_children(definitions, item):
    """The Branches of the Root, or the Leaves whose area belongs to a Branch."""
    if item["role"] == "root":
        return [other for other in definitions if other["role"] == "branch"]
    if item["role"] == "branch":
        return [
            other for other in definitions
            if other["role"] == "leaf" and set(other["areas"]) <= set(item["areas"])
        ]
    return []


def _core_configs(testbed):
    core = testbed["coreServices"]
    network = testbed["mobileNetwork"]
    plmn, snssai, dnn = plmn_id(testbed), slice_id(testbed), network["dnn"]
    areas = testbed["areas"]
    mongodb = {
        "name": core["mongodb"]["database"],
        "url": "mongodb://{}:{}".format(
            core["mongodb"]["endpoint"]["address"], core["mongodb"]["endpoint"]["port"]
        ),
    }
    nrf_uri = endpoint_uri(core["nrf"]["sbi"])

    configs = {"nrf": load_yaml(TEMPLATE_ROOT / "nrfcfg.yaml")}
    for name in ("nssf", "udr", "udm", "ausf", "amf", "pcf", "smf"):
        configs[name] = load_yaml(TEMPLATE_ROOT / "free5gc" / (name + "cfg.yaml"))
    for name, config in configs.items():
        native = config["configuration"]
        native["nfInstanceId"] = core[name]["nfInstanceId"]
        native["sbi"].update({
            "scheme": "http",
            "registerIPv4": core[name]["sbi"]["address"],
            "bindingIPv4": core[name]["sbi"]["address"],
            "port": core[name]["sbi"]["port"],
        })
        if name != "nrf":
            native["nrfUri"] = nrf_uri

    configs["nrf"]["configuration"].update({
        "MongoDBName": mongodb["name"],
        "MongoDBUrl": mongodb["url"],
        "DefaultPlmnId": dict(plmn),
    })
    configs["nrf"]["configuration"]["sbi"]["oauth"] = False
    configs["udr"]["configuration"]["mongodb"] = dict(mongodb)
    udm = configs["udm"]["configuration"]
    udm["internalGroupIdentifiersRanges"] = [
        {"start": network["internalGroupId"], "end": network["internalGroupId"]}
    ]
    udm["serviceNameList"] = sorted(
        set(udm.get("serviceNameList", [])) | {"nudm-sdm", "nudm-uecm"}
    )
    configs["ausf"]["configuration"]["plmnSupportList"] = [dict(plmn)]
    configs["nssf"]["configuration"].update({
        "supportedPlmnList": [dict(plmn)],
        "supportedNssaiInPlmnList": [
            {"plmnId": dict(plmn), "supportedSnssaiList": [dict(snssai)]}
        ],
        "nsiList": [{
            "snssai": dict(snssai),
            "nsiInformationList": [
                {"nrfId": nrf_uri + "/nnrf-nfm/v1/nf-instances", "nsiId": "1"}
            ],
        }],
        "amfSetList": [],
        "amfList": [],
        "taList": [
            {
                "tai": tai(testbed, area),
                "accessType": "3GPP_ACCESS",
                "supportedSnssaiList": [dict(snssai)],
            }
            for area in areas
        ],
        "mappingListFromPlmn": [],
    })
    configs["amf"]["configuration"].update({
        "ngapIpList": [core["amf"]["sbi"]["address"]],
        "ngapPort": core["amf"]["ngapPort"],
        "servedGuamiList": [{"plmnId": dict(plmn), "amfId": core["amf"]["amfId"]}],
        "supportTaiList": [tai(testbed, area) for area in areas],
        "plmnSupportList": [{"plmnId": dict(plmn), "snssaiList": [dict(snssai)]}],
        "supportDnnList": [dnn],
    })
    pcf = configs["pcf"]["configuration"]
    pcf["mongodb"] = dict(mongodb)
    pcf["bsf"] = {"enable": False}

    smf = configs["smf"]["configuration"]
    smf_address = core["smf"]["sbi"]["address"]
    smf.update({
        "plmnList": [dict(plmn)],
        "snssaiInfos": [{
            "sNssai": dict(snssai),
            "dnnInfos": [
                {"dnn": dnn, "dns": {"ipv4": "8.8.8.8", "ipv6": "2001:4860:4860::8888"}}
            ],
        }],
        "pfcp": {
            "nodeID": smf_address,
            "listenAddr": smf_address,
            "externalAddr": smf_address,
            "assocFailAlertInterval": "10s",
            "assocFailRetryInterval": "30s",
            "heartbeatInterval": "10s",
        },
        "urrPeriod": REPORT_PERIOD_SECONDS,
    })
    nodes = {
        area["gnb"]: {"type": "AN", "anIP": area["endpoint"]["address"]}
        for area in areas.values()
    }
    for name, upf in testbed["userPlane"].items():
        address = upf["endpoint"]["address"]
        nodes[name] = {
            "type": "UPF",
            "nodeID": address,
            "addr": address,
            "tais": [tai(testbed, area) for area in areas if areas[area]["upf"] == name],
            "nupfEeApiRoot": uri(address, upf["eventExposurePort"]),
            "sNssaiUpfInfos": [{
                "sNssai": dict(snssai),
                "dnnUpfInfoList": [{"dnn": dnn, "pools": [{"cidr": upf["uePool"]}]}],
            }],
            "interfaces": [{
                "interfaceType": "N3",
                "endpoints": [address],
                "networkInstances": [dnn],
            }],
        }
    smf["userplaneInformation"] = {
        "upNodes": nodes,
        "links": [{"A": area["gnb"], "B": area["upf"]} for area in areas.values()],
    }
    configs = {name + "cfg.yaml": config for name, config in configs.items()}
    configs["uerouting.yaml"] = {
        "info": {
            "version": "1.0.7",
            "description": "No UE routes beside the configured gNB-to-UPF links",
        },
        "ueRoutingInfo": {},
        "routeProfile": {},
        "pfdDataForApp": [],
    }

    adrf = load_yaml(TEMPLATE_ROOT / "adrfcfg.yaml")
    native = adrf["configuration"]
    native.update({
        "nfInstanceId": core["adrf"]["nfInstanceId"],
        "nrfUri": nrf_uri,
        "mongodb": {"name": core["adrf"]["mongodb"]["database"], "url": mongodb["url"]},
        "mlModelStorage": {
            "localDirectory": core["adrf"]["modelStorage"]["localDirectory"]
        },
        "plmnSupportList": [{"plmnId": dict(plmn), "snssaiList": [dict(snssai)]}],
        "locality": testbed["name"],
    })
    native["sbi"].update({
        "registerIPv4": core["adrf"]["sbi"]["address"],
        "bindingIPv4": core["adrf"]["sbi"]["address"],
        "port": core["adrf"]["sbi"]["port"],
        "oauth": False,
    })
    configs["adrfcfg.yaml"] = adrf
    return configs


def _user_plane_configs(testbed):
    configs = {}
    for name, upf in testbed["userPlane"].items():
        address = upf["endpoint"]["address"]
        config = load_yaml(TEMPLATE_ROOT / "free5gc" / "upfcfg.yaml")
        config["description"] = name + " with event exposure and traffic replay"
        config["pfcp"].update({"addr": address, "nodeID": address})
        config["gtpu"]["ifList"] = [
            {"addr": address, "type": "N3", "ifname": upf["gtpInterface"]}
        ]
        config["dnnList"] = [
            {"dnn": testbed["mobileNetwork"]["dnn"], "cidr": upf["uePool"]}
        ]
        config["ees"] = {
            "enabled": True,
            "listenAddr": "{}:{}".format(address, upf["eventExposurePort"]),
            "periodSec": REPORT_PERIOD_SECONDS,
            "logLevel": "info",
            "parquetDir": "{}/replay/{}".format(ACTIVE_CONFIG, name),
        }
        configs["upfcfg-{}.yaml".format(name[len("upf-"):])] = config
    return configs


def _radio_configs(testbed):
    configs = {}
    supis = subscriber_supis(testbed)
    amf = testbed["coreServices"]["amf"]
    index = 0
    for position, (area_name, area) in enumerate(testbed["areas"].items(), start=1):
        address = area["endpoint"]["address"]
        gnb = load_yaml(TEMPLATE_ROOT / "ueransim-gnb.yaml")
        # idLength 32 of the 36-bit NCI: the gNB ID starts at the fifth bit.
        gnb["nci"] = "0x{:09x}".format(position << 4)
        gnb["tac"] = int(area["tac"], 16)
        gnb.update({"linkIp": address, "ngapIp": address, "gtpIp": address})
        gnb["amfConfigs"] = [
            {"address": amf["sbi"]["address"], "port": amf["ngapPort"]}
        ]
        configs["ueransim/{}.yaml".format(area["gnb"])] = gnb
        for unit in area["ues"]:
            ue = load_yaml(TEMPLATE_ROOT / "ueransim-ue.yaml")
            ue["supi"] = supis[index]
            ue["imei"] = "35693803564{:04d}".format(3803 + index)
            ue["imeiSv"] = "43708161258{:05d}".format(16151 + index)
            ue["nsNamePrefix"] = "nwdaf-{}-{}".format(area_name.lower(), index + 1)
            ue["gnbSearchList"] = [address]
            configs["ueransim/{}.yaml".format(unit)] = ue
            index += 1
    return configs


def _nwdaf_config(testbed, item, scenario):
    config = load_yaml(TEMPLATE_ROOT / (
        "nwdafcfg-root.yaml" if item["role"] == "root" else "nwdafcfg-branch-leaf.yaml"
    ))
    config["info"]["description"] = "Integrated {} NWDAF".format(item["role"])
    native = config["configuration"]
    address = item["sbi"]["address"]
    native["nwdafName"] = item["unit"].upper()
    native["nfInstanceId"] = item["nfInstanceId"]
    native["sbi"].update({
        "scheme": "http",
        "registerIPv4": address,
        "bindingIPv4": address,
        "port": item["sbi"]["port"],
    })
    native["nrfRegistrationEnabled"] = True
    native["nrfUri"] = endpoint_uri(testbed["coreServices"]["nrf"]["sbi"])
    event = scenario["workload"]["event"]
    analytics = {
        "mlAnalyticsIds": [event],
        "mlModelInterInfo": {
            "vendorList": [scenario["workload"]["modelInteroperability"]]
        },
        "flCapabilityType": {
            "root": "FL_SERVER",
            "branch": "FL_SERVER_AND_CLIENT",
            "leaf": "FL_CLIENT",
        }[item["role"]],
    }
    if item["role"] != "root":
        analytics["trackingAreaList"] = [tai(testbed, area) for area in item["areas"]]
    native["nwdafInfo"] = {"mlAnalyticsList": [analytics]}
    if item["role"] == "leaf":
        analytics["nfTypeList"] = ["UPF"]
        native["nwdafInfo"]["nwdafEvents"] = [event]
    native["serviceNameList"] = {
        "root": ["nnwdaf-mlmodelprovision", "nnwdaf-mlmodelmonitor"],
        "branch": ["nnwdaf-mlmodeltraining"],
        "leaf": [
            "nnwdaf-eventssubscription",
            "nnwdaf-mlmodelmonitor",
            "nnwdaf-mlmodeltraining",
        ],
    }[item["role"]]
    native["backend"] = {
        "bindingIPv4": address,
        "port": INTERNAL_API_PORT,
        "requestTimeout": 35,
    }
    for backend, container in item["backends"].items():
        native["backend"][backend] = {
            "endpoint": uri(
                testbed["mlRuntime"]["advertisedAddress"],
                testbed["mlRuntime"]["services"][container]["publishedPort"],
            ),
        }
    return config


def _pymtlf_config(testbed, item, scenario, allowed_origins):
    template = {
        "root": "fl-server-tracking-area.yaml",
        "branch": "fl-server-client.yaml",
        "leaf": "fl-client.yaml",
    }[item["role"]]
    config = load_yaml(ROOT / "ML" / "PyMTLF" / "config" / template)
    service = testbed["mlRuntime"]["services"][item["backends"]["mtlf"]]
    state = service["volume"]["target"]
    timeouts = {
        "preparation_timeout_seconds": testbed["operations"]["preparationTimeoutSeconds"],
        "round_timeout_seconds": testbed["operations"]["roundTimeoutSeconds"],
    }
    config["server"] = {"binding_host": "0.0.0.0", "port": service["containerPort"]}
    config["external_server"] = {
        "binding_host": "0.0.0.0",
        "port": service["externalContainerPort"],
        "base_url": uri(
            testbed["mlRuntime"]["advertisedAddress"], service["externalPublishedPort"]
        ),
    }
    config["containing_nwdaf"]["internal_api_root"] = uri(
        item["sbi"]["address"], INTERNAL_API_PORT
    )
    config["storage"]["artifact_root"] = state + "/artifacts"
    config["model_state"]["directory"] = state + "/model-state"
    config["publication"]["directory"] = state + "/publications"
    federated = config["federated_learning"]
    federated["workspace_root"] = state + "/fl-workspaces"
    federated["artifact_download"]["allowed_origins"] = list(allowed_origins)
    federated["experiment_recording"] = {"directory": state + "/experiment-records"}
    if "server" in federated:
        federated["server"].update(timeouts)
        federated["server"]["round_count"] = scenario["training"]["acceptedRounds"]
    if "client" in federated:
        federated["client"]["fallback_deadlines"] = dict(timeouts)
        federated["client"]["training"].update(TRAINING)
        federated["client"]["training"]["device"] = service["device"]
    if item["role"] == "root":
        orchestration = scenario["orchestration"]
        federated["orchestration"]["trigger_delay_seconds"] = orchestration[
            "triggerDelaySeconds"
        ]
        federated["server"].update({
            "client_training": {"epochs": scenario["training"]["localEpochs"]},
            "preparation_data_window_seconds": DATA_WINDOW_SECONDS,
            "preparation_data_delay_seconds": DATA_DELAY_SECONDS,
            "final_validation": {
                "enforce_performance_gate": orchestration["enforcePerformanceGate"],
                "max_scope_wape_regression": orchestration["maxScopeWapeRegression"],
            },
        })
        workload = scenario["workload"]
        config["model_provision"] = {
            "store_seed_models_in_adrf": True,
            "seed_models": [{
                "family_id": workload["modelFamilyId"],
                "model_id": workload["seedModelId"],
                "artifact_key": workload["seedArtifactKey"],
                "event": workload["event"],
                "event_filter": {},
                "target_ue": None,
                "model_interoperability": workload["modelInteroperability"],
                "use_case_context": "",
            }],
        }
        config["model_monitor"]["report_period_seconds"] = MONITOR_PERIOD_SECONDS
        config["accuracy_policy"].update(ACCURACY_POLICY)
    return config


def _pyanlf_config(testbed, item):
    config = load_yaml(TEMPLATE_ROOT / "pyanlf.yaml")
    service = testbed["mlRuntime"]["services"][item["backends"]["anlf"]]
    config["server"]["port"] = service["containerPort"]
    config["containing_nwdaf"]["internal_api_root"] = uri(
        item["sbi"]["address"], INTERNAL_API_PORT
    )
    # The ADRF serves every model, the initial one included.
    config["model"]["artifact_download"]["allowed_origins"] = [
        endpoint_uri(testbed["coreServices"]["adrf"]["sbi"])
    ]
    config["analytics"]["ue_communication"]["sampling_interval_seconds"] = (
        REPORT_PERIOD_SECONDS
    )
    config["accuracy_monitor"]["report_period_seconds"] = MONITOR_PERIOD_SECONDS
    return config


def _subscribers(testbed):
    network = testbed["mobileNetwork"]
    with (TEMPLATE_ROOT / "ue-subscribers.json").open(encoding="utf-8") as stream:
        fixture = json.load(stream)
    supis = subscriber_supis(testbed)
    fixture["servingPlmnId"] = network["plmn"]["mcc"] + network["plmn"]["mnc"]
    fixture["defaults"]["snssai"] = slice_id(testbed)
    fixture["defaults"]["dnn"] = network["dnn"]
    fixture["subscribers"] = [
        {"supi": supi, "gpsi": "msisdn-{}{}".format(
            fixture["servingPlmnId"], supi[-6:]
        )}
        for supi in supis
    ]
    groups = {
        "schemaVersion": 1,
        "groups": [{
            "intGroupId": network["internalGroupId"],
            "ueIdList": [{"supi": supi} for supi in supis],
        }],
    }
    return {
        "subscriber/ue-subscribers.json": fixture,
        "subscriber/group-memberships.json": groups,
    }


def allowed_origins(testbed):
    """Each PyMTLF's model sources: the Root, its parent, its children, and the ADRF."""
    definitions = nwdaf_definitions(testbed)
    services = testbed["mlRuntime"]["services"]
    origin = {
        item["unit"]: uri(
            testbed["mlRuntime"]["advertisedAddress"],
            services[item["backends"]["mtlf"]]["externalPublishedPort"],
        )
        for item in definitions
    }
    root = next(item for item in definitions if item["role"] == "root")
    result = {}
    for item in definitions:
        parents = [
            other for other in definitions
            if item["unit"] in {child["unit"] for child in direct_children(definitions, other)}
        ]
        peers = [root] + parents + direct_children(definitions, item)
        origins = [origin[peer["unit"]] for peer in peers]
        origins.append(endpoint_uri(testbed["coreServices"]["adrf"]["sbi"]))
        result[item["unit"]] = list(dict.fromkeys(origins))
    return result


def _replay_data(scenario, directory):
    interpreter = ROOT / "ML" / "PyMTLF" / ".venv" / "bin" / "python"
    if not interpreter.is_file():
        raise SystemExit("PyMTLF project interpreter is required for traffic preparation")
    traffic = scenario["traffic"]
    result = subprocess.run(
        [
            str(interpreter),
            str(ROOT / "scripts" / "host" / "traffic-replay.py"),
            "--output", str(directory),
            "--seed", str(traffic["seed"]),
            "--history-seconds", str(traffic["historySeconds"]),
            "--live-seconds", str(traffic["endSeconds"] + REPLAY_MARGIN_SECONDS),
            "--change-a-seconds", str(traffic["changeASeconds"]),
            "--change-b-seconds", str(traffic["changeBSeconds"]),
        ],
        cwd=str(ROOT),
        universal_newlines=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.returncode:
        raise SystemExit("traffic preparation failed:\n" + result.stdout.strip())


def render_integrated(testbed, output, scenario):
    """Write every native config, the subscriber data, and the replay data."""
    configs = _core_configs(testbed)
    configs.update(_user_plane_configs(testbed))
    configs.update(_radio_configs(testbed))
    for machine, network in guest_network_configs(testbed).items():
        configs["network/{}.yaml".format(machine)] = network
    origins = allowed_origins(testbed)
    for item in nwdaf_definitions(testbed):
        configs["nwdafcfg-{}.yaml".format(item["unit"][len("nwdaf-"):])] = (
            _nwdaf_config(testbed, item, scenario)
        )
        configs[item["backends"]["mtlf"] + ".yaml"] = _pymtlf_config(
            testbed, item, scenario, origins[item["unit"]]
        )
        if "anlf" in item["backends"]:
            configs[item["backends"]["anlf"] + ".yaml"] = _pyanlf_config(testbed, item)
    for name, config in configs.items():
        dump_yaml(output / name, copy.deepcopy(config))
    for name, value in _subscribers(testbed).items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    _replay_data(scenario, output / "replay")
