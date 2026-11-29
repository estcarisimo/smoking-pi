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
                               "fleet_node_overview.json", "fleet_node_target_detail.json"}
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
    # Packaged mode drops its mount: grafana's volumes are overridden.
    packaged = (PRO / "docker-compose.packaged.yml").read_text()
    assert "  grafana:\n    volumes: !override" in packaged


def _run_entrypoint(tmp_path: Path, env: dict) -> tuple[str, dict, Path]:
    """The entrypoint with /etc/grafana and /run.sh moved under tmp_path:
    (its output, the environment Grafana would start with, its data dir)."""
    etc = tmp_path / "etc/grafana"
    shutil.copytree(PROVISIONING, etc / "provisioning")
    shutil.copytree(PROVISIONING / "datasources", etc / "datasources-available")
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
