"""The diagrams cannot drift from the Compose files, the exporters the SmokePing
container starts, or its own committed drawings."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from itertools import combinations, pairwise
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("architecture", HERE.parent / "architecture.py")
arch = importlib.util.module_from_spec(spec)
sys.modules["architecture"] = arch  # dataclasses look their module up
spec.loader.exec_module(arch)
ROOT = arch.ROOT


class ComposeLoader(yaml.SafeLoader):
    """Compose's !override / !reset tags, read as plain values."""


ComposeLoader.add_multi_constructor(
    "!", lambda loader, suffix, node: (
        loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
        else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode)
        else loader.construct_scalar(node)))


def compose_services() -> dict[str, set[str]]:
    """Every service of every edition's base Compose file -> its profiles."""
    out: dict[str, set[str]] = {}
    for path in sorted(ROOT.glob("editions/*/docker-compose.yml")):
        data = yaml.load(path.read_text(), Loader=ComposeLoader) or {}
        for name, svc in (data.get("services") or {}).items():
            out.setdefault(name, set()).update((svc or {}).get("profiles") or [])
    return out


def drawn() -> dict[str, arch.Node]:
    return {s: n for n in arch.NODES for s in n.services}


def test_every_compose_service_is_drawn():
    missing = sorted(set(compose_services()) - set(drawn()))
    assert not missing, f"add these services to NODES in architecture.py: {missing}"


def test_nothing_drawn_that_compose_does_not_run():
    assert set(drawn()) <= set(compose_services())


def test_profiles_match_compose():
    for name, profiles in compose_services().items():
        assert len(profiles) <= 1, f"{name}: one box cannot show profiles {sorted(profiles)}"
        n = drawn()[name]
        expected = next(iter(profiles)) if profiles else None
        assert n.profile == expected, f"{name}: Compose profile {profiles or 'none'}"
        if expected is None:
            assert n.kind != "optional", f"{name} is always on"
        elif n.kind != "store":
            assert n.kind == "optional", f"{name} is behind the {expected} profile"


def test_every_exporter_the_container_starts_is_listed():
    script = (ROOT / "editions/pro/custom-cont-init.d/99-run-exporter.sh").read_text()
    started = set(re.findall(r"/exporters/(\w+)\.py", script))
    listed = set(arch.node("smokeping").exporters)
    assert started == listed, f"started {sorted(started)}, listed {sorted(listed)}"
    text = "\n".join(arch.node("smokeping").lines)
    assert all(x in text for x in listed)


def test_edges_join_drawn_boxes():
    ids = {n.id for n in arch.NODES}
    for e in arch.EDGES:
        assert e.src in ids and e.dst in ids, e


def test_excalidraw_references_resolve():
    els = arch.excalidraw()["elements"]
    ids = {e["id"] for e in els}
    assert len(ids) == len(els), "duplicate ids"
    for e in els:
        if e["type"] == "text" and e["containerId"]:
            assert e["containerId"] in ids
        for b in e["boundElements"] or []:
            assert b["id"] in ids
        for key in ("startBinding", "endBinding"):
            if e.get(key):
                assert e[key]["elementId"] in ids


def test_committed_drawings_are_current():
    for path, text in arch.outputs().items():
        assert path.read_text() == text, (
            f"{path.relative_to(ROOT)} is stale: run python tools/architecture/architecture.py")
    json.loads(arch.EXCALIDRAW_OUT.read_text())


# -- the deployment drawings -------------------------------------------------------


def excluded_by(role: str) -> set[str]:
    """The services that a role's Compose file leaves out of the host."""
    path = ROOT / f"editions/pro/docker-compose.role-{role}.yml"
    services = yaml.load(path.read_text(), Loader=ComposeLoader)["services"]
    return {name for name, svc in services.items() if "profiles" in svc}


def services_in(frame) -> dict[str, str]:
    """service -> the kind of its box, for the boxes inside one machine of PLANES."""
    return {s: n.kind for n in arch.PLANES.nodes for s in n.services
            if frame.y < n.y < frame.y + frame.h}


def test_the_planes_match_what_each_role_runs():
    probe, lead = (services_in(f) for f in arch.PLANES.frames)
    assert set(probe) | set(lead) <= set(compose_services())
    assert not set(lead) & excluded_by("lead")
    left_out = {s for s, kind in probe.items() if kind == "optional"}
    assert left_out == set(probe) & excluded_by("probe")


def test_the_leads_in_hosting_run_what_a_dedicated_lead_runs():
    compose = yaml.load((ROOT / "editions/pro/docker-compose.yml").read_text(),
                        Loader=ComposeLoader)["services"]
    drawn_here = [n for n in arch.HOSTING.nodes if n.services]
    assert drawn_here
    for n in drawn_here:
        (service,) = n.services
        assert service not in excluded_by("lead")
        (published,) = compose[service]["ports"]
        assert n.lines == (f"port {published.rsplit(':', 1)[1]}",)


def overlap(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def box(n) -> tuple:
    return n.x, n.y, n.x + n.w, n.y + n.h


def pill(d, e) -> tuple:
    x, y = arch.label_point(e, arch.route(e, d.nodes))
    w = arch.pill_width(e.label)
    return x - w / 2, y - 11, x + w / 2, y + 11


@pytest.mark.parametrize("d", arch.DRAWINGS, ids=lambda d: d.out.stem)
def test_no_arrow_crosses_a_box_and_no_label_covers_one(d):
    for a, b in combinations(d.nodes, 2):
        assert not overlap(box(a), box(b)), (a.id, b.id)
    for e in d.edges:
        for (x1, y1), (x2, y2) in pairwise(arch.route(e, d.nodes)):
            run = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
            for n in d.nodes:
                assert not overlap(run, box(n)), f"{e.src} to {e.dst} crosses {n.id}"
    pills = [pill(d, e) for e in d.edges if e.label]
    for p in pills:
        assert not any(overlap(p, box(n)) for n in d.nodes), p
    for a, b in combinations(pills, 2):
        assert not overlap(a, b), (a, b)
