"""The lead's Fleet views (docs/fleet.md, "Seeing the fleet"): the
generated dashboards are current, read only what the node directory
(fleet/directory.py) writes, and appear on a lead only. A standalone
install or a node provisions nothing new.

Reads the repository (the generator, the Grafana provisioning tree, the
compose files, the grafana entrypoint); runs the entrypoint under bash
with its paths moved into a temporary directory. No Docker, no Grafana,
no network."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from fleet import directory

ROOT = Path(__file__).resolve().parents[4]
PROVISIONING = ROOT / "shared/modules/grafana/provisioning"
FLEET_TREE = PROVISIONING / "dashboards-fleet"
ENTRYPOINT = ROOT / "shared/modules/grafana/docker-entrypoint.sh"
PRO = ROOT / "editions/pro"


def _generator():
    spec = importlib.util.spec_from_file_location(
        "build_fleet_dashboards", ROOT / "shared/scripts/build-fleet-dashboards.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dashboards() -> dict[str, dict]:
    return {p.name: json.loads(p.read_text()) for p in sorted((FLEET_TREE / "Fleet").glob("*.json"))}


# -- generated, and current -------------------------------------------------------------


def test_generated_dashboards_are_current():
    """Edit a standalone dashboard (Overview, Target Detail) or the
    generator, and this fails until the copies are regenerated:
    python3 shared/scripts/build-fleet-dashboards.py"""
    gen = _generator()
    files = gen.render()
    on_disk = {p.name: p.read_text() for p in (FLEET_TREE / "Fleet").glob("*.json")}
    assert sorted(on_disk) == sorted(files), "a Fleet dashboard that is not generated"
    stale = [name for name, text in files.items() if on_disk[name] != text]
    assert not stale, f"stale: {stale}: run python3 shared/scripts/build-fleet-dashboards.py"
    assert gen.main(["--check"]) == 0


def test_every_dashboard_is_valid_and_in_the_fleet_folder():
    dashboards = _dashboards()
    assert set(dashboards) == {"fleet_nodes.json", "fleet_compare.json",
                               "fleet_node_overview.json", "fleet_node_connectivity_quality.json",
                               "fleet_node_target_detail.json",
                               "fleet_node_internet_topology.json"}
    uids = set()
    for name, data in dashboards.items():
        assert data["uid"].startswith("fleet-") and data["uid"].endswith("-v1"), name
        assert data["title"].startswith("Fleet – "), name
        assert "fleet" in data["tags"] and "smokeping" not in data["tags"], name
        uids.add(data["uid"])
        ids = [p["id"] for p in data["panels"]]
        assert len(ids) == len(set(ids)), f"{name}: duplicate panel ids"
    standalone = {json.loads(p.read_text()).get("uid")
                  for p in (PROVISIONING / "dashboards").rglob("*.json")}
    assert not uids & standalone


def test_per_node_copies_read_the_picked_bucket_and_link_to_each_other():
    gen = _generator()
    for uid, (source, name, new_uid, _title) in gen.COPIES.items():
        original = json.loads((PROVISIONING / "dashboards" / source).read_text())
        copy = _dashboards()[name]
        text = json.dumps(copy)
        # Every query the standalone dashboard has, on the node's bucket.
        before = len(re.findall(r'bucket:\s*\\"smokeping\\"', json.dumps(original)))
        after = len(re.findall(r'bucket:\s*\\"\$\{node\}\\"', text))
        assert before > 10 and after == before, name
        assert copy["templating"]["list"][0]["name"] == "node"
        # Same panels, same order (titles may name the node).
        assert [p.get("type") for p in copy["panels"]] == [
            p.get("type") for p in original["panels"]]
        for link in re.findall(r"/d/([A-Za-z0-9_-]+)", text):
            assert link.startswith("fleet-"), f"{name}: links the lead's own /d/{link}"


def test_each_copy_links_the_others_for_the_same_node():
    """Production, 2026-12-04: Internet Topology on the lead showed only the
    lead's own traces, and nothing led from a probe to its own. Each per-node
    copy links the other two, carrying the node and nothing else."""
    gen = _generator()
    copies = {new_uid: name for _src, name, new_uid, _t in gen.COPIES.values()}
    assert "fleet-node-internet-topology-v1" in copies
    for own, name in copies.items():
        links = _dashboards()[name]["links"]
        urls = [link.get("url", "") for link in links if link["type"] == "link"]
        assert urls[0] == "/d/fleet-nodes-v1", name
        assert sorted(urls[1:]) == sorted(
            f"/d/{uid}?var-node=${{node}}" for uid in copies if uid != own), name
    overview_text = json.dumps(_dashboards()["fleet_node_overview.json"])
    assert "/d/fleet-node-internet-topology-v1?var-node=${node}" in overview_text
    assert "/d/fleet-node-connectivity-quality-v1?var-node=${node}" in overview_text


def test_connectivity_quality_has_a_per_node_copy_open_from_fleet_nodes():
    """Connectivity & Quality (loss and latency over time, when it happens)
    existed only for the lead's own data: a probe's could not be seen."""
    gen = _generator()
    assert gen.COPIES["connectivity-quality-v1"][2] == "fleet-node-connectivity-quality-v1"
    nodes = json.dumps(_dashboards()["fleet_nodes.json"])
    assert ("/d/fleet-node-connectivity-quality-v1?var-node=${__data.fields.Bucket}"
            in nodes)
    quality = _dashboards()["fleet_node_connectivity_quality.json"]
    assert quality["panels"][0]["title"].startswith("${node:text}: ")
    text = json.dumps(quality)
    # Its annotations read the node's bucket too, and the incident's "zoom"
    # link opens this copy for the same node.
    assert "/d/fleet-node-connectivity-quality-v1?var-node=${node}&from=" in text
    buckets = [b for a in quality["annotations"]["list"]
               for b in re.findall(r'bucket:\s*"([^"]+)"', (a.get("target") or {}).get(
                   "query", ""))]
    assert len(buckets) >= 2 and set(buckets) == {"${node}"}


def test_a_node_without_inference_or_path_meter_is_told_so_never_all_clear():
    """On a node whose inference module (or path meter) is off, the
    standalone's green "none found" reads as checked and clear. The copy
    says the module may be off, names the command to run on the node, and
    colors the empty state neutral."""
    gen = _generator()
    quality = {p["id"]: p for p in _dashboards()["fleet_node_connectivity_quality.json"]["panels"]}
    inference = {p["id"] for p in quality.values() if re.search(
        r"loss_degradation|persistent_congestion|shared_degradation|shared_segment",
        json.dumps(p.get("targets", [])))}
    assert inference == set(gen.QUALITY_NOTES)
    for pid in inference:
        defaults = quality[pid]["fieldConfig"]["defaults"]
        # A stat tile's note is short; its whole note is in the description.
        note = quality[pid]["description"] if quality[pid]["type"] == "stat" \
            else defaults["noValue"]
        assert "smoking-pi enable inference" in note, pid
        assert "run on the node itself" in note, pid
        assert gen.NEUTRAL_EMPTY in defaults["mappings"], pid
    assert "smoking-pi enable pathmeter" in quality[17]["fieldConfig"]["defaults"]["noValue"]


def test_the_period_tiles_note_is_short_enough_to_read():
    """A stat tile sizes its text to fit: the whole note ("none found, or
    this node's inference module may be off (...)") shrank to a few pixels,
    seen on a node without the inference module. The tile says it in a few
    words, neutral, and its description says the rest."""
    gen = _generator()
    quality = {p["id"]: p for p in _dashboards()["fleet_node_connectivity_quality.json"]["panels"]}
    for pid in (4, 5):
        panel = quality[pid]
        assert panel["type"] == "stat", pid
        defaults = panel["fieldConfig"]["defaults"]
        assert defaults["noValue"] == "none found / module may be off", pid
        assert len(defaults["noValue"]) <= 32, pid
        assert gen.NEUTRAL_EMPTY in defaults["mappings"], pid
        assert panel["description"].endswith(gen.QUALITY_TILE_NOTE), pid
        assert "may be off (experimental, off by default; smoking-pi enable inference, " \
            "run on the node itself)" in panel["description"], pid


def test_the_episodes_timeline_says_why_it_is_empty():
    """Empty, a state timeline reads Grafana's "Data does not have a time
    field", never its noValue: seen on a node without the inference module,
    while the tables beside it showed their note. The query draws one
    transparent row across the range that says why, in the standalone and,
    with the node's words, in the Fleet copy; with periods, it draws them
    as before."""
    standalone = json.loads((PROVISIONING / "dashboards/Connection/connectivity_quality.json")
                            .read_text())
    copy = _dashboards()["fleet_node_connectivity_quality.json"]
    for dashboard, kind, value in (
            (standalone, "none detected, or the inference module is off",
             "No episode in the range: none detected, or the inference module is off "
             "(experimental, off by default; smoking-pi enable inference)"),
            (copy, "none detected, or this node's inference module may be off",
             "No episode in the range: none detected, or this node's inference module "
             "may be off (experimental, off by default; smoking-pi enable inference, "
             "run on the node itself)")):
        panel = {p["id"]: p for p in dashboard["panels"]}[13]
        assert panel["type"] == "state-timeline"
        query = panel["targets"][0]["query"]
        # Whether there is a period is one narrow read of the end fields, one
        # row per series at most: never a third run of the six sources.
        seen = query[query.index("seen = "):query.index("empty = ")]
        assert seen.count("from(bucket:") == 1 and "periods" not in seen
        assert 'r._field == "end" and r._value >= start_s' in seen
        assert "|> limit(n: 1) |> group() |> count()" in seen
        assert "empty = length(arr: seen) == 0\n" in query
        assert f'target: "No episode in the range", kind: "{kind}"' in query
        assert f'_value: "{value}"' in query
        assert query.rstrip().endswith('|> group(columns: ["target", "kind"])\nelse drawn')
        assert query.count("drawn = union(tables: [starts, ends])") == 1
        mappings = panel["fieldConfig"]["defaults"]["mappings"]
        empty_row = [m for m in mappings if m["type"] == "regex"
                     and m["options"]["pattern"] == "^No episode in the range\\b.*"]
        assert empty_row and empty_row[0]["options"]["result"]["color"] == "transparent"
        # No period mapping claims the empty row first.
        assert not any(re.match(m["options"]["pattern"], value) for m in mappings
                       if m["type"] == "regex" and m not in empty_row)


def test_a_node_without_traces_is_told_its_path_meter_is_off():
    """A node with its path meter off has no path_trace: every panel that reads the
    traces says the node traced nothing and names the command to run on the
    node itself, not on the lead. Panel 3 (destinations by their network)
    reads the traces too, through the target picker: it is named here."""
    topology = _dashboards()["fleet_node_internet_topology.json"]
    reads_traces = {p["id"] for p in topology["panels"]
                    if re.search(r"path_(trace|hop)", json.dumps(p.get("targets", [])))}
    assert {3, 4, 5, 7, 8, 10, 11} <= reads_traces
    told = {p["id"] for p in topology["panels"]
            if "this node traced none" in p.get("fieldConfig", {}).get("defaults", {}).get(
                "noValue", "")}
    assert told == reads_traces
    for panel in topology["panels"]:
        if panel["id"] in told:
            note = panel["fieldConfig"]["defaults"]["noValue"]
            assert "smoking-pi enable pathmeter, run on the node itself" in note
        elif panel["type"] not in ("row", "text"):
            assert panel["fieldConfig"]["defaults"].get("noValue"), panel["title"]
    intro = topology["panels"][0]["options"]["content"]
    assert intro.startswith("**${node:text}**") and "smoking-pi enable pathmeter" in intro
    assert "house" not in intro and "house" not in topology["description"]


def test_the_path_evolution_starts_on_a_destination_the_node_traced():
    """The standalone topology opens on the lead's uba_ar, and accepts any
    typed value; on a node that never traced uba_ar, the copy would open the
    path evolution on a destination that is not the node's."""
    topology = _dashboards()["fleet_node_internet_topology.json"]
    focus = next(v for v in topology["templating"]["list"] if v["name"] == "focus")
    assert focus["current"] == {} and "allowCustomValue" not in focus
    assert 'bucket: "${node}"' in focus["query"] and "path_trace" in focus["query"]


def test_the_flux_check_fixture_traces_on_the_lead_and_one_node_only():
    """So the topology's queries run on rows, and on a node with none."""
    chk = _checker()
    lines = chk.fixture_lines(1_800_000_000)
    for bucket in (chk.LOCAL, chk.NODE_A):
        assert any(l.startswith("path_trace,") for l in lines[bucket]), bucket
        assert any(l.startswith("path_hop,") and "asn=" in l for l in lines[bucket]), bucket
        assert any("trigger=episode" in l for l in lines[bucket]), bucket
        assert any(l.startswith("target_labels,") for l in lines[bucket]), bucket
    assert lines[chk.NODE_B] == []


def test_the_node_picker_shows_names_and_sends_buckets():
    picker = _dashboards()["fleet_node_overview.json"]["templating"]["list"][0]
    regex = picker["regex"].strip("/").replace("(?<", "(?P<")
    entry = f"node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b|{directory.label({'node_name': 'Kitchen Pi', 'site_name': 'Home'})}"
    found = re.match(regex, entry)
    assert found.group("value") == "node-6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
    assert found.group("text") == "Kitchen Pi · Home"
    # Only the last minutes of the directory: no ghost of a renamed node,
    # nor of one whose data was deleted (its entry is empty).
    assert "range(start: -10m)" in picker["query"] and '_value != ""' in picker["query"]


def test_dashboards_read_only_what_the_directory_writes():
    """Every fleet_* measurement, field and tag a Fleet dashboard names is
    one fleet/directory.py writes (the doctor checks measurements and tag
    names for every dashboard; this checks the fields too)."""
    src = (ROOT / "shared/modules/fleet/fleet/directory.py").read_text()
    # The summaries' fields (_summary), and the node buckets' own latency
    # fields the Compare slots read.
    summary = re.search(r"def _summary.*?return fields", src, re.DOTALL).group(0)
    written_fields = (set(re.findall(r'\.field\("([a-z_]+)"', src))
                      | set(re.findall(r'fields(?:\[|: dict\[str, Any\] = \{)"([a-z_]+)"', summary))
                      | {"median", "loss"})
    assert {"latency", "loss", "targets"} <= written_fields
    written_tags = set(re.findall(r'\.tag\("([a-z_]+)"', src))
    for name, data in _dashboards().items():
        if name.startswith("fleet_node_"):
            continue
        text = json.dumps(data)
        for measurement in set(re.findall(r'_measurement == \\"(fleet_[a-z]+)\\"', text)):
            assert f'Point("{measurement}")' in src, (name, measurement)
        for field in set(re.findall(r'_field == \\"([a-z_]+)\\"', text)):
            assert field in written_fields, (name, field)
        for tag in set(re.findall(r"\br\.(node_id|layer|target|category)\b", text)):
            assert tag in written_tags, (name, tag)
        assert f'bucket: \\"{directory.BUCKET}\\"' in text


def test_compare_draws_at_most_its_slots_and_pads_the_rest():
    gen = _generator()
    data = _dashboards()["fleet_compare.json"]
    names = [v["name"] for v in data["templating"]["list"]]
    assert names[:3] == ["layer", "target", "nodes"]
    slots = [n for n in names if n.startswith("slot")]
    assert slots == [f"slot{i}" for i in range(1, gen.SLOTS + 1)]
    latency = data["panels"][1]
    assert [t["refId"] for t in latency["targets"]] == [chr(65 + i) for i in range(gen.SLOTS)]
    # A slot with no node reads the directory's bucket, where no latency is.
    assert '"fleet|"' in data["templating"]["list"][3]["query"]
    # Layer values are the measurements, in the InfluxDB vocabulary.
    assert [o["value"] for o in data["templating"]["list"][0]["options"]] == [
        "latency", "tcp_latency", "http_latency", "dns_latency"]
    assert set(directory.LAYERS) == {"latency", "tcp_latency", "http_latency", "dns_latency"}


# -- a lead only ------------------------------------------------------------------------


def test_the_standalone_tree_and_compose_file_carry_nothing_of_fleet():
    for path in (PROVISIONING / "dashboards").rglob("*"):
        assert "fleet" not in path.name.lower(), path
    base = (PRO / "docker-compose.yml").read_text()
    grafana = re.search(r"\n  grafana:\n(.*?)\n  [a-z][\w-]*:\n", base, re.DOTALL).group(1)
    assert "grafana-data:/var/lib/grafana" in grafana
    assert "dashboards-fleet" not in grafana and "FLEET_VIEWS" not in grafana
    overlay = (PRO / "docker-compose.fleet-lead.yml").read_text()
    assert 'FLEET_VIEWS: "on"' in overlay and "dashboards-fleet" in overlay
    # Only the command adds the overlay, and only with the fleet-lead profile.
    core = (ROOT / "cli/lib/core.sh").read_text()
    assert '[[ ",$p," == *,fleet-lead,* ]]' in core
    assert '[[ ",$p," != *,clickhouse,* ]]' in core
    # Packaged mode drops its mount: grafana's volumes are overridden.
    packaged = (PRO / "docker-compose.packaged.yml").read_text()
    assert "  grafana:\n    volumes: !override" in packaged


def _run_entrypoint(tmp_path: Path, env: dict, prepare=None) -> tuple[str, dict, Path]:
    """The entrypoint with /etc/grafana and /run.sh moved under tmp_path:
    (its output, the environment Grafana would start with, its data dir).
    `prepare(etc)` may change the copied tree first."""
    etc = tmp_path / "etc/grafana"
    shutil.copytree(PROVISIONING, etc / "provisioning")
    shutil.copytree(PROVISIONING / "datasources", etc / "datasources-available")
    if prepare:
        prepare(etc)
    data = tmp_path / "data"
    data.mkdir()
    run_sh = tmp_path / "run.sh"
    run_sh.write_text("#!/bin/sh\nenv > \"$ENV_OUT\"\n")
    run_sh.chmod(0o755)
    script = ENTRYPOINT.read_text().replace("/etc/grafana", str(etc)).replace(
        "exec /run.sh", f"exec {run_sh}")
    # Read-only like the bind mounts of a clone.
    for sub in ("dashboards", "datasources"):
        for path in [etc / "provisioning" / sub, *(etc / "provisioning" / sub).rglob("*")]:
            if path.is_dir():
                path.chmod(0o555)
    path = tmp_path / "entrypoint.sh"
    path.write_text(script)
    out = tmp_path / "env.out"
    full = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GF_PATHS_DATA": str(data),
            "ENV_OUT": str(out), **env}
    proc = subprocess.run(["bash", str(path)], env=full, capture_output=True, text=True,
                          timeout=60)
    for p in [etc / "provisioning" / s for s in ("dashboards", "datasources")]:
        for d in [p, *p.rglob("*")]:
            if d.is_dir():
                d.chmod(0o755)
    assert proc.returncode == 0, proc.stderr
    started = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    return proc.stdout + proc.stderr, started, data


@pytest.mark.parametrize("env", [{}, {"FLEET_VIEWS": ""}, {"FLEET_VIEWS": "off"}])
def test_without_fleet_views_grafana_starts_exactly_as_before(tmp_path, env):
    output, started, data = _run_entrypoint(tmp_path, env)
    assert "GF_PATHS_PROVISIONING" not in started
    assert not (data / "provisioning-active").exists()
    assert "FLEET_VIEWS" not in output and "Fleet dashboard provider" not in output


def test_a_lead_gets_one_more_provider_and_the_same_datasources(tmp_path):
    output, started, data = _run_entrypoint(tmp_path, {"FLEET_VIEWS": "on"})
    active = data / "provisioning-active"
    assert started["GF_PATHS_PROVISIONING"] == str(active)
    assert "adding the Fleet dashboard provider" in output
    assert sorted(p.name for p in (active / "dashboards").iterdir()) == [
        "dashboard.yaml", "fleet-dashboards.yaml"]
    # The standalone provider is the same file, still pointing at the same tree.
    assert (active / "dashboards/dashboard.yaml").read_text() == (
        PROVISIONING / "dashboards/dashboard.yaml").read_text()
    assert sorted(p.name for p in (active / "datasources").iterdir()) == sorted(
        p.name for p in (PROVISIONING / "datasources").iterdir())
    fleet = (active / "dashboards/fleet-dashboards.yaml").read_text()
    assert "path: /etc/grafana/provisioning/dashboards-fleet" in fleet
    assert "foldersFromFilesStructure: true" in fleet
    assert not (active / "dashboards-fleet").exists()


def test_a_clickhouse_lead_has_no_fleet_folder(tmp_path):
    output, started, data = _run_entrypoint(
        tmp_path, {"FLEET_VIEWS": "on", "TSDB_TYPE": "clickhouse"})
    assert "runs ClickHouse (no fleet store): no Fleet folder" in output
    active = data / "provisioning-active"
    assert sorted(p.name for p in (active / "dashboards").iterdir()) == [
        "clickhouse-dashboards.yaml"]
    assert not (active / "dashboards-fleet").exists()


def test_a_dedicated_lead_shows_the_fleet_folder_only_and_no_postgresql(tmp_path):
    # docs/fleet.md, "A dedicated lead": docker-compose.role-lead.yml sets
    # SMOKING_PI_ROLE=lead; with the Fleet views on, the local provider and
    # the PostgreSQL datasource (no database on that host) are left out.
    output, started, data = _run_entrypoint(
        tmp_path, {"FLEET_VIEWS": "on", "SMOKING_PI_ROLE": "lead"})
    active = data / "provisioning-active"
    assert started["GF_PATHS_PROVISIONING"] == str(active)
    assert "dedicated lead — the Fleet folder only" in output
    assert sorted(p.name for p in (active / "dashboards").iterdir()) == [
        "fleet-dashboards.yaml"]
    assert sorted(p.name for p in (active / "datasources").iterdir()) == ["influxdb.yaml"]
    kept = (active / "datasources/influxdb.yaml").read_text()
    whole = (PROVISIONING / "datasources/influxdb.yaml").read_text()
    assert re.findall(r"(?m)^    type: (\w+)$", whole) == ["influxdb", "postgres"]
    # Everything before the PostgreSQL item, byte for byte: the InfluxDB
    # datasource exactly as a lead that measures has it. Then its deletion
    # by name: a host provisioned before it became a lead keeps a datasource
    # only dropped from the file (staging, PR #545); on a fresh Grafana the
    # deletion is a no-op.
    assert kept == whole[:whole.index("  - name: PostgreSQL")] + (
        "\n# A dedicated lead has no PostgreSQL: delete what an earlier role provisioned.\n"
        "deleteDatasources:\n  - name: PostgreSQL\n    orgId: 1\n")
    assert re.findall(r"(?m)^    type: (\w+)$", kept) == ["influxdb"]
    # Without the admin password (as here) no cleanup is started, and that
    # is said: `smoking-pi role lead` promises the folders go.
    assert "in the background" not in output
    assert "no admin password or no curl" in output


# A Grafana API for the folder cleanup: folders in $STUB/folders.json, a
# folder's contents in $STUB/in-<uid>.json ("[]" when absent), the first
# $STUB/down calls unanswered; every request logged in $STUB/log.
_STUB_CURL = """#!/usr/bin/env python3
import json, os, pathlib, re, sys
stub = pathlib.Path(os.environ["STUB"])
cfg = sys.stdin.read()
url = re.search(r'^url = "(.*)"$', cfg, re.M).group(1)
req = re.search(r'^request = "(.*)"$', cfg, re.M).group(1)
assert re.search(r'^user = "admin:s3cret"$', cfg, re.M), cfg
path = url.split("3000", 1)[1]
with open(stub / "log", "a") as log:
    log.write(f"{req} {path}\\n")
down = stub / "down"
if down.exists() and int(down.read_text()) > 0:
    down.write_text(str(int(down.read_text()) - 1))
    sys.exit(7)
status = stub / "status"
if status.exists():
    sys.stdout.write(f'{{"message":"Unauthorized"}}\\n{status.read_text()}')
    sys.exit(0)
folders = json.loads((stub / "folders.json").read_text())
if req == "GET" and path == "/api/folders":
    body, code = json.dumps(folders, separators=(",", ":")), 200
elif req == "GET" and path.startswith("/api/search?folderUIDs="):
    uid = path.split("=", 1)[1].split("&")[0]
    f = stub / f"in-{uid}.json"
    body, code = (f.read_text() if f.exists() else "[]"), 200
elif req == "DELETE" and path.startswith("/api/folders/"):
    uid = path.split("/")[3].split("?")[0]
    (stub / "folders.json").write_text(json.dumps([x for x in folders if x["uid"] != uid]))
    body, code = "{}", 200
else:
    body, code = "", 404
sys.stdout.write(f"{body}\\n{code}")
"""


def _cleanup_env(tmp_path, folders, contents=None, down=0, status=None):
    stub = tmp_path / "stub"
    stub.mkdir()
    if status:
        (stub / "status").write_text(status)
    (stub / "folders.json").write_text(json.dumps(folders))
    for uid, items in (contents or {}).items():
        (stub / f"in-{uid}.json").write_text(json.dumps(items))
    (stub / "down").write_text(str(down))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    curl = bindir / "curl"
    curl.write_text(_STUB_CURL)
    curl.chmod(0o755)
    (bindir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (bindir / "sleep").chmod(0o755)
    env = {"PATH": f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}", "STUB": str(stub),
           "GF_SECURITY_ADMIN_PASSWORD": "s3cret", "LEAD_CLEANUP_WAIT": "0"}
    return stub, env


def _cleanup(tmp_path, folders, contents=None, down=0, tries=5, status=None):
    """lead_folders_cleanup from the entrypoint, against the stub API."""
    stub, env = _cleanup_env(tmp_path, folders, contents, down, status)
    text = ENTRYPOINT.read_text()
    start = text.index("GRAFANA_LOCAL_URL=")
    funcs = text[start:text.index("\nif [ \"$LEAD_ONLY\" = 1 ] && [ \"${FLEET_VIEWS", start)]
    script = tmp_path / "cleanup.sh"
    script.write_text(funcs + "\nlead_folders_cleanup \"$(printf 'Advanced\\nNetwork\\nTargets')\"\n")
    proc = subprocess.run(["bash", str(script)], env={**env, "LEAD_CLEANUP_TRIES": str(tries)},
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    remaining = [f["title"] for f in json.loads((stub / "folders.json").read_text())]
    return proc.stdout + proc.stderr, remaining, (stub / "log").read_text()


def test_a_converted_lead_loses_its_emptied_local_folders_and_keeps_the_rest(tmp_path):
    # Staging, PR #545: a host provisioned as `all`, then a lead, kept the
    # five local folders, empty. Grafana's API is not up at first.
    folders = [{"id": 1, "uid": "net", "title": "Network"},
               {"id": 2, "uid": "tgt", "title": "Targets", "parentUid": ""},
               {"id": 3, "uid": "flt", "title": "Fleet"},
               {"id": 4, "uid": "own", "title": "My things"}]
    output, remaining, log = _cleanup(tmp_path, folders, {"tgt": [{"uid": "mine"}]}, down=2)
    assert remaining == ["Targets", "Fleet", "My things"]
    assert "removed the empty local folder Network" in output
    # Targets holds a dashboard of someone's: kept, and said.
    assert "local folder(s) kept, not empty: Targets" in output
    # Only a local folder is ever looked into, and only an empty one deleted.
    assert "DELETE /api/folders/net?forceDeleteRules=false" in log
    assert "flt" not in log and "own" not in log
    assert "DELETE /api/folders/tgt" not in log


def test_the_cleanup_stops_once_every_local_folder_is_gone(tmp_path):
    output, remaining, log = _cleanup(
        tmp_path, [{"uid": "adv", "title": "Advanced"}, {"uid": "flt", "title": "Fleet"}])
    assert remaining == ["Fleet"]
    assert log.count("GET /api/folders\n") == 1
    assert "kept" not in output


def test_a_grafana_that_never_answers_is_said(tmp_path):
    output, remaining, _ = _cleanup(tmp_path, [{"uid": "net", "title": "Network"}],
                                    down=99, tries=3)
    assert remaining == ["Network"]
    assert "API did not answer" in output


def test_a_grafana_that_refuses_the_password_is_named_not_called_silent(tmp_path):
    # Review of PR #545: every call answered 401 (a wrong admin password)
    # was reported as "did not answer".
    output, remaining, _ = _cleanup(tmp_path, [{"uid": "net", "title": "Network"}],
                                    tries=3, status="401")
    assert remaining == ["Network"]
    assert "did not answer" not in output
    assert "answered HTTP 401 to the folder listing" in output
    assert "GF_SECURITY_ADMIN_PASSWORD" in output


def test_a_lead_without_local_dashboard_folders_still_starts_grafana(tmp_path):
    # Review of PR #545: an unmatched glob ended the title loop with status
    # 1, and set -e stopped the entrypoint before /run.sh.
    def no_local_folders(etc):
        for sub in (etc / "provisioning/dashboards").iterdir():
            if sub.is_dir():
                shutil.rmtree(sub)
    stub, env = _cleanup_env(tmp_path, [])
    output, started, _ = _run_entrypoint(tmp_path, {
        **env, "FLEET_VIEWS": "on", "SMOKING_PI_ROLE": "lead", "LEAD_CLEANUP_TRIES": "1"},
        prepare=no_local_folders)
    assert started["GF_PATHS_PROVISIONING"]
    assert "in the background" not in output
    assert "handing off to /run.sh" in output


def test_a_lead_with_the_admin_password_starts_the_cleanup(tmp_path):
    stub, env = _cleanup_env(tmp_path, [])
    output, started, _ = _run_entrypoint(tmp_path, {
        **env, "FLEET_VIEWS": "on", "SMOKING_PI_ROLE": "lead", "LEAD_CLEANUP_TRIES": "1"})
    assert "removing the local dashboards' folders in the background" in output
    # Not on a lead that measures.
    output, started, _ = _run_entrypoint(tmp_path / "all", {
        **env, "FLEET_VIEWS": "on", "LEAD_CLEANUP_TRIES": "1"})
    assert "in the background" not in output


@pytest.mark.parametrize("cli", ["grafana", "grafana-cli"])
def test_an_admin_password_that_starts_with_a_dash_is_applied_and_not_an_argument(tmp_path, cli):
    stub = tmp_path / "bin"
    stub.mkdir()
    # As the real CLI: a leading dash is an option, and stdin is read when asked.
    (stub / cli).write_text(
        '#!/bin/sh\necho "$@" > "$CLI_ARGS"\n'
        'case "$*" in *" --password-from-stdin") cat > "$CLI_STDIN" ;; *) exit 1 ;; esac\n')
    (stub / cli).chmod(0o755)
    args, stdin, data = tmp_path / "args", tmp_path / "stdin", tmp_path / "grafana"
    data.mkdir()
    (data / "grafana.db").touch()
    output, _, _ = _run_entrypoint(tmp_path, {
        "PATH": f"{stub}:/usr/bin:/bin", "CLI_ARGS": str(args), "CLI_STDIN": str(stdin),
        "GF_PATHS_DATA": str(data), "GF_SECURITY_ADMIN_PASSWORD": "-dash $x"})
    assert "syncing admin password" in output
    assert "ERROR" not in output
    assert stdin.read_text() == "-dash $x\n"
    assert "dash" not in args.read_text()


def test_the_lead_role_without_the_fleet_views_changes_nothing_but_says_so(tmp_path):
    output, started, data = _run_entrypoint(tmp_path, {"SMOKING_PI_ROLE": "lead"})
    assert "GF_PATHS_PROVISIONING" not in started
    assert "the Fleet views are off" in output


def test_the_lead_role_overlay_and_its_home_dashboard():
    overlay = (PRO / "docker-compose.role-lead.yml").read_text()
    assert "SMOKING_PI_ROLE: lead" in overlay
    home = re.search(r"GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH: (\S+)", overlay).group(1)
    prefix = "/etc/grafana/provisioning/dashboards-fleet/"
    assert home.startswith(prefix)
    nodes = json.loads((PROVISIONING / "dashboards-fleet" / home[len(prefix):]).read_text())
    assert nodes["uid"] == "fleet-nodes-v1"
    # Only the command adds it, and only for the lead role.
    core = (ROOT / "cli/lib/core.sh").read_text()
    assert '[ "$(host_role)" = lead ] && [ -f "$EDITION_DIR/docker-compose.role-lead.yml" ]' in core
    # The base file names no role overlay setting for Grafana.
    base = (PRO / "docker-compose.yml").read_text()
    grafana = re.search(r"\n  grafana:\n(.*?)\n  [a-z][\w-]*:\n", base, re.DOTALL).group(1)
    assert "SMOKING_PI_ROLE" not in grafana


# -- Compare: what the pickers send is what the directory writes ------------------------


def test_every_layer_the_picker_sends_is_a_layer_the_directory_writes():
    """Staging, a20cf1f: the picker sent measurement names, the directory
    wrote icmp/tcp/http/dns, and Compare offered no target at all. This
    runs the picker's VALUES through target_points."""
    compare = _dashboards()["fleet_compare.json"]
    layer = compare["templating"]["list"][0]
    sent = [o["value"] for o in layer["options"]]
    # The custom query's "text : value" pairs say the same as its options.
    assert [part.split(" : ")[1] for part in layer["query"].split(", ")] == sent
    rows = [{"_measurement": m, "_field": "median", "_value": "0.01", "target": "Google",
             "category": "topsites"} for m in sent]
    written = {p.tags["layer"] for p in directory.target_points("n", rows)}
    assert written == set(sent)
    text = json.dumps(compare)
    # Every query on fleet_target filters the tag on the picked value, and
    # the slots filter the measurement on the same value.
    assert text.count('r.layer == \\"${layer}\\"') >= 4
    assert 'r._measurement =~ /^${layer}$/' in text


def _slot_order(entries: list[str], picked: list[str], slots: int) -> list[str]:
    """What slot_query does, in Python: the picked nodes by name, then the
    pads, ranked first so that no name sorts after a pad."""
    real = [{"_value": e, "k": e.split("|")[1], "rank": 0} for e in entries
            if e.split("|")[0] in picked]
    pads = [{"_value": "fleet|", "k": "", "rank": 1} for _ in range(slots)]
    ordered = sorted(real + pads, key=lambda r: (r["rank"], r["k"], r["_value"]))
    return [r["_value"] for r in ordered][:slots]


def test_slots_take_every_picked_node_whatever_its_script_then_pads():
    gen = _generator()
    query = gen.slot_query(1)
    assert 'sort(columns: ["rank", "k", "_value"])' in query
    assert "rank: 0" in query and "rank: 1" in query
    entries = ["node-a|Ñandú · Río", "node-b|東京 · 日本", "node-c|Élodie · Lyon",
               "node-d|Zed · Home"]
    order = _slot_order(entries, ["node-a", "node-b", "node-c", "node-d"], gen.SLOTS)
    assert order[:4] == ["node-d|Zed · Home", "node-c|Élodie · Lyon", "node-a|Ñandú · Río",
                         "node-b|東京 · 日本"]
    assert order[4:] == ["fleet|"] * (gen.SLOTS - 4)


def test_an_empty_node_selection_is_still_valid_flux():
    # ${nodes:csv} sits inside a string: nothing picked is "", split to
    # [""], which matches no bucket; never a bare ${...} in the code.
    query = _generator().slot_query(3)
    assert 'picked = strings.split(v: "${nodes:csv}", t: ",")' in query
    assert "${nodes:json}" not in json.dumps(_dashboards()["fleet_compare.json"])


def test_the_lead_row_says_this_lead_and_only_nodes_with_data_have_views():
    nodes = _dashboards()["fleet_nodes.json"]
    text = json.dumps(nodes)
    assert "not_joined" not in text
    table = next(p for p in nodes["panels"] if p["title"] == "Nodes" and p["type"] == "table")
    overrides = {o["matcher"]["options"]: o for o in table["fieldConfig"]["overrides"]}
    assert "links" not in json.dumps(overrides.get("Name", {}))
    assert 'Views: if l.bucket != \\"\\" then \\"Open\\" else \\"\\"' in text


def test_compare_names_the_lead_and_keeps_near_identical_lines_apart():
    compare = _dashboards()["fleet_compare.json"]
    who = next(p for p in compare["panels"] if p["title"].startswith("Who measures"))
    # The lead's own wording, written by the lead: no relabeling in Flux.
    assert "r.state_text" in who["targets"][0]["query"]
    latency = compare["panels"][1]
    styles = [json.dumps(o["properties"]) for o in latency["fieldConfig"]["overrides"]]
    assert len(styles) == len(set(styles)) == len(latency["targets"])


def test_every_view_reads_the_state_the_lead_writes_and_never_relabels_it():
    """Staging, 79e4b8f: a map() that turned not_joined into "this lead"
    dropped the lead's row on InfluxDB 2.9.1. The lead writes state_text;
    the stat, the table and "Who measures" read it as it is."""
    for name in ("fleet_nodes.json", "fleet_compare.json"):
        assert "not_joined" not in json.dumps(_dashboards()[name]), name
    nodes = _dashboards()["fleet_nodes.json"]["panels"]
    stat = next(p for p in nodes if p["title"] == "Nodes" and p["type"] == "stat")
    query = stat["targets"][0]["query"]
    assert 'r._field == "state_text"' in query and "map(" not in query
    assert query.index("count(") < query.index('set(key: "row"') < query.index('rowKey: ["row"]')
    lead = {"node_id": "x", "state": None, "is_lead": True}
    assert directory.state_text(lead) == "this lead"
    assert directory.state_text(dict(lead, state="active")) == "active (this lead)"
    assert directory.state_text({"state": "active", "stale": True}) == "silent"
    table = next(p for p in nodes if p["title"] == "Nodes" and p["type"] == "table")
    views = next(o for o in table["fieldConfig"]["overrides"]
                 if o["matcher"]["options"] == "Views")
    # "Open", not "Overview": the link text was cut ("Overvi…") at any width.
    assert {"id": "custom.width", "value": 110} in views["properties"]
    assert [link["title"].split(" of ")[0] for link in next(
        p["value"] for p in views["properties"] if p["id"] == "links")] == [
        "Overview", "Connectivity & quality", "Target detail", "Internet topology"]


# -- a lead no node has joined (production, 2026-11-30) ---------------------------------
#
# `smoking-pi fleet init` on a lead with no probe: Fleet – Nodes said "table is
# missing label last_seen" and "cannot join on an empty table". Flux's join.left()
# refuses a side with no row, and an l.<field> or r.<field> that no row has, even
# under `exists`. No test can run Flux (check-fleet-flux.py --fixture does, on a
# throwaway InfluxDB, with a lone-lead fixture); this pins the shape that avoids it.


def _fleet_queries():
    for name in ("fleet_nodes.json", "fleet_compare.json"):
        for panel in _dashboards()[name]["panels"]:
            for target in panel.get("targets") or []:
                yield f"{name}: {panel['title']}", target["query"]


#: A padded side: union(tables: [<stream>, array.from(rows: [{<pad>}])]).
_PADDED = re.compile(r"^union\(tables: \[\w+, array\.from\(rows: \[\{([^}]*)\}\]\)\]\)")


def _pad_columns(statement: str) -> set[str] | None:
    """The pad row's columns when the statement is a padded union, else None."""
    found = _PADDED.match(statement)
    return set(re.findall(r"([A-Za-z_]+):", found.group(1))) if found else None


def _side(query: str, name: str) -> set[str] | None:
    """The pad columns of the definition ``name = union(...)``."""
    found = re.search(rf"^{name} = (.*)$", query, re.MULTILINE)
    return _pad_columns(found.group(1)) if found else None


def _join_sides(query: str) -> tuple[set[str] | None, set[str] | None, str]:
    """(left pad, right pad, the join and what follows) of the query's join.
    The left side is ``left: <name>``, or the statement piped into the join
    (it starts at the last unindented line before it)."""
    at = query.index("join.left(")
    body = query[at:]
    right = _side(query, re.search(r"right: (\w+)", body).group(1))
    named = re.match(r"join\.left\(left: (\w+)", body)
    if named:
        left = _side(query, named.group(1))
    else:
        lines = query[:at].split("\n")
        first = max(i for i, line in enumerate(lines) if line and not line[0].isspace())
        left = _pad_columns(lines[first])
    return left, right, body


def test_every_join_pads_each_side_with_every_column_it_reads_and_drops_the_pad():
    """Each side of each join is a union with its own pad row (traced to that
    side, not just anywhere in the query), the pad has every column the join
    reads from that side, and a filter drops it right after the join."""
    gen = _generator()
    joins = 0
    for where, query in _fleet_queries():
        if "join.left(" not in query:
            continue
        joins += 1
        left, right, body = _join_sides(query)
        assert left is not None, f"{where}: the left side has no pad row"
        assert right is not None, f"{where}: the right side has no pad row"
        assert "node_id" in left and "node_id" in right, where
        fn = body.split("as:", 1)[1].split("}))", 1)[0]
        read_l = set(re.findall(r"\bl\.([A-Za-z_]+)", fn))
        read_r = set(re.findall(r"\br\.([A-Za-z_]+)", fn))
        assert read_l <= left, (where, "left", read_l - left)
        assert read_r <= right, (where, "right", read_r - right)
        after = body.split("}))", 1)[1]
        assert re.search(r'filter\(fn: \(r\) => r\.(NodeId|node_id) != "%s"\)' % gen.PAD_ID,
                         after), where
    assert joins == 7   # Nodes table and its 3 charts; Who measures and 2 category charts


def test_the_pad_check_catches_a_side_whose_pad_is_gone():
    # The right side keeps a pad with the same columns: still caught.
    query = ('labels = union(tables: [named, array.from(rows: [{node_id: "", _value: ""}])]) |> group()\n'
             'series = from(bucket: "fleet") |> range(start: -1h)\n'
             'series\n'
             '  |> join.left(right: labels, on: (l, r) => l.node_id == r.node_id,\n'
             '      as: (l, r) => ({_value: l._value, node: r._value}))\n')
    left, right, _ = _join_sides(query)
    assert left is None and right == {"node_id", "_value"}


def test_the_nodes_pad_row_has_every_directory_field_of_the_type_the_lead_writes():
    gen = _generator()
    assert set(gen._DIR_PAD) == set(gen._DIR_FIELDS)
    view = {"node_id": "n", "node_name": "Pi", "site_name": "Home", "state": "active",
            "is_lead": False, "last_seen": "2026-11-30T00:00:00Z", "version": "2.57.0",
            "data": {"state": "replicating", "bucket_name": "node-x"},
            "replication": {"remaining_bytes": 5, "max_queue_bytes": 10,
                            "queue_full_seen": False, "latest_response_code": 204},
            "seed": {"state": "done"}}
    written = directory.node_point(view, 1_800_000_000).fields
    for field in gen._DIR_FIELDS:
        value, literal = written[field], gen._DIR_PAD[field]
        if isinstance(value, bool):
            assert literal in ("true", "false"), field
        elif isinstance(value, int):
            assert re.fullmatch(r"-?\d+", literal), field
        elif isinstance(value, float):
            assert re.fullmatch(r"-?\d+\.\d+", literal), field
        else:
            assert literal == '""', field
    # The pad id is no node's: every node is tagged with its id.
    assert gen.PAD_ID == "" and "node_id" not in directory.Point("x").tag("node_id", "").tags


def test_an_empty_lead_says_so_instead_of_no_data():
    panels = {p["title"]: p for p in _dashboards()["fleet_nodes.json"]["panels"]}
    for title in ("Median latency per node", "Loss per node",
                  "Queued on each node for this lead"):
        assert panels[title]["fieldConfig"]["defaults"]["noValue"], title
    queue = panels["Queued on each node for this lead"]["targets"][0]["query"]
    # queue_bytes is an integer field: an int pad, or a schema collision.
    assert "_value: 0, node_id" in queue


# -- the maintainer's Flux check (shared/scripts/check-fleet-flux.py) --------------------


def _checker():
    spec = importlib.util.spec_from_file_location(
        "check_fleet_flux", ROOT / "shared/scripts/check-fleet-flux.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_flux_check_sends_every_query_fully_substituted():
    chk = _checker()

    class Fake(chk.Client):
        def __init__(self):
            super().__init__("http://x", "t", "smokeping")
            self.sent = []

        def query(self, flux):
            self.sent.append(flux)
            if 'r._field == "entry")' in flux or "picked = " in flux:
                return None, [{"_value": "node-a|Cabaña Ñandú · Río"},
                              {"_value": "smokeping|Lead Pi · Home"}]
            if 'distinct(column: "target")' in flux:
                return None, [{"_value": "Google"}]
            return None, []

    fake = Fake()
    report = chk.check(fake, ["smokeping", "node-a"])
    assert not report.failed
    # Lead-side: 3 queries x 2 buckets; every dashboard query at least once.
    assert sum(1 for q in fake.sent if "keep(columns" in q and "node-a" in q) >= 3
    for flux in fake.sent:
        assert "${" not in flux and "v.timeRange" not in flux and "v.windowPeriod" not in flux, flux
    compare = [q for q in fake.sent if 'strings.split(v: "' in q]
    assert any('v: "node-a,smokeping"' in q for q in compare)   # all
    assert any('v: "node-a"' in q for q in compare)             # one
    assert any('v: ""' in q for q in compare)                   # none
    assert any('node: "Cabaña Ñandú · Río"' in q for q in fake.sent)  # ${slotN:text}


def test_the_flux_check_runs_each_per_node_view_on_every_node_bucket():
    """Grafana opens a per-node view on the picker's first node; the check
    used to run only that one, so a node with no Wi-Fi, inference or traces
    was never queried. Now every bucket, in each per-node view."""
    chk = _checker()

    class Fake(chk.Client):
        def __init__(self):
            super().__init__("http://x", "t", "smokeping")
            self.sent = []

        def query(self, flux):
            self.sent.append(flux)
            if 'r._field == "entry")' in flux:
                return None, [{"_value": "node-a|Cabaña Ñandú · Río"},
                              {"_value": "smokeping|Lead Pi · Home"}]
            return None, []

    fake = Fake()
    report = chk.check(fake, ["smokeping", "node-a", "node-b"])
    assert not report.failed
    for name in ("Fleet – Node overview", "Fleet – Node connectivity & quality",
                 "Fleet – Node target detail", "Fleet – Node internet topology"):
        for bucket in ("smokeping", "node-a", "node-b"):
            assert any(line.startswith(f"ok   {name} [{bucket}]") for line in report.lines), \
                (name, bucket)
    # A textbox (Connectivity & Quality's window) is a value, never a query.
    assert not [line for line in report.lines if "variable $window" in line]
    wifi = [q for q in fake.sent if 'r._field == "signal_dbm") |> group() |> last()' in q]
    assert {b for q in wifi for b in ("smokeping", "node-a", "node-b")
            if f'bucket: "{b}"' in q} == {"smokeping", "node-a", "node-b"}


def test_the_flux_check_asserts_what_each_wifi_tile_answers_on_each_node():
    """--fixture checks values, not only that the tiles ran: a wrong
    sentinel (or a wired node read as Wi-Fi) is a failure."""
    chk = _checker()
    assert chk.WIFI_EXPECTED[chk.NODE_A] == {3: "wired / not measured", 20: "1", 35: "-1"}
    assert set(chk.WIFI_EXPECTED) == {chk.LOCAL, chk.NODE_A, chk.NODE_B}

    class Fake(chk.Client):
        def __init__(self):
            super().__init__("http://x", "t", "smokeping")

        def query(self, flux):
            # Every node answers as if it were on Wi-Fi.
            return None, [{"_value": "Casa" if "ssid" in flux else (
                "-58" if "signal_dbm" in flux else "0")}]

    report = chk.Report()
    chk.check_wifi_tiles(Fake(), report)
    failed = " ".join(report.failed)
    assert chk.NODE_A in failed and chk.NODE_B in failed
    assert not [f for f in report.failed if f"on {chk.LOCAL}:" in f]


def test_the_flux_check_fixture_has_a_wifi_lead_and_a_wired_node():
    chk = _checker()
    lines = chk.fixture_lines(1_800_000_000)
    lead, node = lines[chk.LOCAL], lines[chk.NODE_A]
    assert any(l.startswith("host_uplink ") and 'kind="wireless"' in l for l in lead)
    assert any(l.startswith("wifi_link,") and "signal_dbm=" in l for l in lead)
    assert any(l.startswith("host_uplink ") and 'kind="wired"' in l for l in node)
    assert not any(l.startswith("wifi_link") for l in node)


def test_the_flux_check_fixture_has_the_awkward_cases():
    chk = _checker()
    lines = chk.fixture_lines(1_800_000_000)
    lead = [l for l in lines["fleet"] if "state=\"not_joined\"" in l]
    assert lead and all("queue_bytes" not in l and "last_seen" not in l for l in lead)
    assert lines[chk.NODE_B] == []                       # a node with no data
    assert all("step=" not in l for l in lines[chk.NODE_A])  # points without step
    assert any("step=300i" in l for l in lines[chk.LOCAL])
    assert any("東京" in l for l in lines["fleet"]) and any("Ñandú" in l for l in lines["fleet"])


def test_the_flux_check_also_runs_on_a_lead_no_node_has_joined():
    chk = _checker()
    assert chk.SCENARIOS == ("fleet", "lone-lead")
    lines = chk.fixture_lines(1_800_000_000, "lone-lead")
    assert set(lines) == {"fleet", chk.LOCAL}
    assert lines["fleet"] and all(l.startswith("fleet_node,") for l in lines["fleet"])
    assert all("this lead" in l and "last_seen" not in l and "queue_bytes" not in l
               for l in lines["fleet"])


def test_the_flux_check_sends_the_range_as_times_like_grafana_and_has_an_upgrade():
    """Production, 2026-11-30: the Upgrades annotation compares r._time with
    v.timeRangeStart. Grafana sends a time; the check sent -24h, a duration,
    which InfluxDB refused only once an upgrade marker reached the filter."""
    chk = _checker()
    v = chk.grafana_v(1_800_000_000)
    assert v["v.timeRangeStart"] == "2027-01-14T08:00:00Z"
    assert v["v.timeRangeStop"] == "2027-01-15T08:00:00Z"
    flux = chk.substitute("r._time >= v.timeRangeStart and r._time < v.timeRangeStop", {})
    assert "-24h" not in flux and "now()" not in flux and re.search(r">= \d{4}-\d\d-\d\dT", flux)
    for scenario in chk.SCENARIOS:
        local = chk.fixture_lines(1_800_000_000, scenario)[chk.LOCAL]
        assert any(l.startswith("upgrade,") and "phase=start" in l for l in local), scenario
        assert any(l.startswith("upgrade,") and "phase=end" in l for l in local), scenario


def test_the_flux_check_deletes_the_buckets_it_made_when_loading_fails():
    chk = _checker()

    class Fake(chk.Client):
        def __init__(self):
            super().__init__("http://x", "t", "smokeping")
            self.made, self.deleted = 0, []

        def request(self, method, path, body=None, content_type="application/json"):
            if path.startswith("/api/v2/orgs"):
                return 200, '{"orgs": [{"id": "o"}]}'
            if method == "GET" and path.startswith("/api/v2/buckets"):
                return 200, '{"buckets": []}'
            if method == "POST" and path == "/api/v2/buckets":
                self.made += 1
                return 201, '{"id": "b%d"}' % self.made
            if path.startswith("/api/v2/write"):
                return 500, "refused"        # the first write fails
            if method == "DELETE":
                self.deleted.append(path.rsplit("/", 1)[1])
                return 204, ""
            raise AssertionError(path)

    fake = Fake()
    with pytest.raises(SystemExit):
        chk.main(["--fixture"], client=fake)
    assert fake.made == 1 and fake.deleted == ["b1"]


# -- a probe that reports in and sends nothing (2026-11-30 21:15 UTC on) ------------


def test_a_probe_that_reports_in_without_new_data_is_named():
    from fleet import directory
    now = 1_800_000_000.0
    view = {"node_id": "n1", "node_name": "Staging", "state": "active", "stale": False,
            "is_lead": False, "enrolled_at": "2027-01-01T00:00:00Z",
            "data": {"state": "replicating"}}
    assert directory.sends_nothing(view, int(now) - 3 * 3600, now)
    assert not directory.sends_nothing(view, int(now) - 600, now)
    for change in ({"stale": True}, {"state": "revoked"}, {"is_lead": True},
                   {"data": {"state": "none"}}):
        assert not directory.sends_nothing(dict(view, **change), int(now) - 3 * 3600, now)
    # Never a point: only once it joined long enough ago.
    assert not directory.sends_nothing(dict(view, enrolled_at="2027-01-15T07:50:00Z"), None,
                                       directory._rfc_epoch("2027-01-15T08:00:00Z"))
    assert directory.sends_nothing(dict(view, enrolled_at="2027-01-15T07:00:00Z"), None,
                                   directory._rfc_epoch("2027-01-15T08:00:00Z"))
    assert directory.DATA_TEXT["stalled"] == "STALLED: its queue does not move"
    assert directory.DATA_TEXT["no_new_data"] == "no new data"


def test_a_replicating_node_is_shown_stalled_from_either_side():
    from fleet import admin
    node = {"node_id": "n1", "node_name": "Staging", "site_id": "s", "site_name": "Home",
            "state": "active", "last_seen": 1_800_000_000, "enrolled_at": 1_700_000_000,
            "instance_id": "i", "reported_store_id": "store", "replication": None}
    row = {"bucket_name": "node-n1", "bucket_id": "b", "auth_id": "a", "closed_at": None}
    plain = admin.node_view(node, 1_800_000_000, row, "store")
    assert plain["data"]["state"] == "replicating"
    # The probe says its queue does not move.
    told = dict(node, replication='{"stalled_since": "2027-01-15T08:00:00Z", '
                                  '"remaining_bytes": 712105}')
    v = admin.node_view(told, 1_800_000_000, row, "store")
    assert v["data"]["state"] == "stalled"
    assert v["data"]["stalled_since"] == "2027-01-15T08:00:00Z"
    # The lead sees nothing new from it (an agent too old to say): it cannot
    # tell why, so it says only that.
    v = admin.node_view(node, 1_800_000_000, row, "store",
                        {"n1": {"node_name": "Staging", "newest_point": 1_799_989_200}})
    assert v["data"]["state"] == "no_new_data" and v["data"]["newest_point"]
    # A node given its token but not replicating yet: the same, in every view.
    sent = dict(node, reported_store_id=None)
    assert admin.node_view(sent, 1_800_000_000, row, "store")["data"]["state"] == "token_sent"
    v = admin.node_view(sent, 1_800_000_000, row, "store",
                        {"n1": {"node_name": "Staging", "newest_point": None}})
    assert v["data"]["state"] == "no_new_data"
    # Without the lead's own view (`fleet nodes` while it is not running).
    assert admin.node_view(node, 1_800_000_000, row, "store",
                           checked=False)["data"]["state"] == "unchecked"


def test_who_is_never_listed_as_sending_nothing():
    from fleet import directory
    now = directory._rfc_epoch("2027-01-15T08:00:00Z")
    old = int(now) - 3 * 3600
    base = {"node_id": "n1", "node_name": "P", "state": "active", "stale": False,
            "is_lead": False, "enrolled_at": "2027-01-01T00:00:00Z",
            "data": {"state": "replicating"}}
    # A probe that joined minutes ago and is still copying its history: no
    # point yet, joined less than 30 minutes ago.
    assert not directory.sends_nothing(dict(base, enrolled_at="2027-01-15T07:45:00Z"),
                                       None, now)
    # A ClickHouse probe: given no store, it sends nothing by design.
    assert not directory.sends_nothing(dict(base, data={"state": "none"}), old, now)
    # The lead's own row (lead mode node): its data is its own bucket.
    assert not directory.sends_nothing(dict(base, is_lead=True,
                                            data={"state": "local"}), old, now)
    # A silent probe (no heartbeats): already "silent", not this.
    assert not directory.sends_nothing(dict(base, stale=True), old, now)
    # A dedicated lead has no row of its own at all (admin.node_views adds
    # one only in lead mode node), so there is nothing to list.
    # Each of the data states a probe sending here can have, is listed.
    for state in ("replicating", "stalled", "no_new_data", "token_sent", "unchecked"):
        assert directory.sends_nothing(dict(base, data={"state": state}), old, now)


TOPOLOGIES = ("dashboards/Advanced/internet_topology.json",
              "dashboards-fleet/Fleet/fleet_node_internet_topology.json")


def _topology(rel: str) -> dict[int, dict]:
    board = json.loads((PROVISIONING / rel).read_text())
    return {p["id"]: p for p in board["panels"]}


@pytest.mark.parametrize("rel", TOPOLOGIES)
def test_an_empty_table_cell_is_a_dash_not_the_panel_note(rel):
    """Grafana shows an empty string cell as the panel's whole no-data note:
    a network no destination crosses read "No path in the range: ..." in
    "crossed by". The queries write "–" there; no field override, so a panel
    with no rows still shows its note."""
    panels = _topology(rel)
    assert 'which: if l.which == "" then "–" else l.which' in panels[4]["targets"][0]["query"]
    assert 'r.organization == "" or r.organization == "AS" + string(v: r.asn) then "–"' \
        in panels[3]["targets"][0]["query"]
    five = panels[5]["targets"][0]["query"]
    assert 'as_path: if l.as_path == "" then "–" else l.as_path' in five
    assert 'before: if l.as_path == "" or (own != "" and l.as_path == own) then "–"' in five
    for panel in panels.values():
        if panel["type"] == "table":
            assert all(o["matcher"]["id"] == "byName"
                       for o in panel["fieldConfig"]["overrides"]), panel["title"]
            assert len(panel["fieldConfig"]["defaults"]["noValue"]) > 1, panel["title"]


@pytest.mark.parametrize("rel", TOPOLOGIES)
def test_an_as_without_a_name_reads_its_number_once(rel):
    """AS2Org names some networks by nothing but their number: "AS64511
    AS64511" in the tables and the legends. Recorded traces keep that name,
    so the dashboard drops a name that only repeats the number."""
    panels = _topology(rel)
    guard = 'r.name != "AS" + string(v: l.asn)'
    for pid in (4, 7, 8):
        query = panels[pid]["targets"][0]["query"]
        assert guard in query, pid
        assert 'if exists r.name then " " + r.name' not in query, pid
    assert 'r.operator == "AS" + own then "AS" + own' in panels[5]["targets"][0]["query"]
    assert ('r.organization == "AS" + string(v: r.asn) then "–"'
            in panels[3]["targets"][0]["query"])


@pytest.mark.parametrize("rel", TOPOLOGIES)
def test_path_per_trace_says_why_it_is_empty(rel):
    """Empty, the state timeline reads "Data does not have a time field",
    never its note: one bar across the range says it, kept neutral. Whether
    it is empty is one count of the traces: the joined rows run once."""
    panel = _topology(rel)[11]
    query = panel["targets"][0]["query"]
    assert "empty = length(arr: traced) == 0 or traced[0] == 0" in query
    assert "No destination picked: choose one in \u201cPath evolution of\u201d" in query
    assert '"No trace of " + base + " in the range"' in query
    assert query.rstrip().endswith("|> group(columns: [\"_field\"])\nelse rows")
    assert query.count("rows = union(") == 1 and "= rows |> group() |> count" not in query
    patterns = [m["options"]["pattern"] for m in panel["fieldConfig"]["defaults"]["mappings"]
                if m["type"] == "regex"]
    assert "^No (destination picked|trace of)\\b.*" in patterns


# -- a wired host: no Wi-Fi is not a fault (2026-12, a wired server) ---------------------

OVERVIEWS = ("dashboards/Connection/smoking_pi_overview.json",
             "dashboards-fleet/Fleet/fleet_node_overview.json")


@pytest.mark.parametrize("rel", OVERVIEWS)
def test_a_wired_host_reads_wired_not_a_red_no_wifi(rel):
    """The Wi-Fi tiles of a host whose uplink is wired showed "no Wi-Fi" in
    red, as if its radio had failed. With a wired uplink (host_uplink, which
    every host writes) and no Wi-Fi sample, they say "wired / not measured"
    in the text color; a host whose uplink is not wired and has no sample
    still reads red."""
    panels = {p["id"]: p for p in json.loads((PROVISIONING / rel).read_text())["panels"]}
    for pid, sentinel in ((3, "wired / not measured"), (20, "1"), (35, "-1")):
        panel = panels[pid]
        query = panel["targets"][0]["query"]
        # The row the query emits on a wired host, and the key Grafana
        # matches it with: the value as InfluxDB's CSV prints it (1.0 is "1").
        emitted = re.search(r"array\.from\(rows: \[\{[^}]*_value: ([^}]+)\}\]\)", query).group(1)
        if emitted.startswith('"'):
            as_grafana = json.loads(emitted)
        else:
            number = float(emitted)
            as_grafana = str(int(number)) if number.is_integer() else str(number)
        assert as_grafana == sentinel, (pid, emitted)
        assert 'r._measurement == "host_uplink" and r._field == "kind"' in query, pid
        # The newest kind across series decides, not the last of each.
        assert '|> group() |> last() |> filter(fn:(r) => r._value == "wired")' in query, pid
        assert "length(arr: heard) == 0 and length(arr: wired) > 0" in query, pid
        mapping = panel["fieldConfig"]["defaults"]["mappings"][0]["options"][sentinel]
        assert mapping["color"] == "text", pid
        assert mapping.get("text", sentinel) == "wired / not measured", pid
    # The sentinels are values no measurement has: a received signal is
    # never positive, a count never negative.
    assert "_value: 1.0}" in panels[20]["targets"][0]["query"]
    assert "_value: -1.0}" in panels[35]["targets"][0]["query"]
    # Drops is over the dashboard's range: the uplink at its end decides.
    assert "range(start: date.sub(d: 1h, from: v.timeRangeStop), stop: v.timeRangeStop)" \
        in panels[35]["targets"][0]["query"]
    # A wireless uplink with no signal is still the fault it was.
    signal = panels[20]["fieldConfig"]["defaults"]
    assert signal["noValue"] == "no Wi-Fi signal"
    assert signal["thresholds"]["steps"][0]["color"] == "red"


def test_the_traffic_panels_say_their_two_figures_need_not_nest():
    """On a wired server "Internet only" read above the interface
    total. The two meters count different interfaces (the default route's;
    every physical one) over their own running time; the panels say so."""
    panels = {p["id"]: p for p in json.loads(
        (PROVISIONING / OVERVIEWS[0]).read_text())["panels"]}
    for pid in (61, 62, 63):
        description = panels[pid]["description"]
        assert "every physical interface unless NETMETER_INTERFACES" in description, pid
        assert "Internet only can exceed the total" in description, pid


def test_the_directory_says_which_nodes_the_leads_alerter_answers_for():
    """alerter/fleet_nodes.py reads fleet_node.alerts_by_lead: true only for a
    node whose last heartbeat listed the capability (a probe with no store)."""
    import json as _json

    from fleet import admin
    view = {"node_id": "n", "node_name": "Pi", "site_name": "Home", "state": "active",
            "is_lead": False}
    assert directory.node_point(dict(view, alerts_by_lead=True), None).fields[
        "alerts_by_lead"] is True
    assert directory.node_point(view, None).fields["alerts_by_lead"] is False

    def node(caps):
        return {"last_heartbeat": _json.dumps({"inventory": {"capabilities": caps}})}

    assert admin._capable(node(["replication", "alerts_by_lead"]), "alerts_by_lead")
    assert not admin._capable(node(["replication", "seed"]), "alerts_by_lead")
    assert not admin._capable({}, "alerts_by_lead")  # no heartbeat yet: never assumed
