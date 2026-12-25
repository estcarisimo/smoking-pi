"""What the modules do to a Hetzner project, seen from a fake of its API."""

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
import yaml
from conftest import require

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExampleExampleExampleExampleExampleExa operator@example"
KEY_WITHOUT_COMMENT = KEY.removesuffix(" operator@example")
OTHER_KEY = KEY_WITHOUT_COMMENT.replace("Example", "Another")


@pytest.fixture
def lead(make_tofu):
    """Returns a function that applies both modules, as `cloud apply` does."""

    def apply(public: bool):
        mode = {"name": "office", "public": str(public).lower()}
        keep = make_tofu("keep", location="nbg1", **mode)
        keep.apply()
        host = make_tofu(
            "host",
            location=keep.output("location"),
            server_type="cx23",
            volume_id=keep.output("volume_id"),
            ssh_public_key=KEY,
            ssh_from='["203.0.113.9/32"]',
            **mode,
        )
        if public:
            host.variables["ipv4_id"] = keep.output("ipv4_id")
        host.apply()
        return keep, host

    return apply


def open_ports(api) -> dict[str, list[str]]:
    return {r["port"]: r["source_ips"] for r in api.only("firewalls")["rules"]}


def server_requests(api) -> list[dict]:
    return [
        r.body for r in api.requests if (r.method, r.path) == ("POST", "/v1/servers")
    ]


def test_the_server_is_created_behind_its_firewall(api, lead):
    lead(public=False)

    (request,) = server_requests(api)
    assert request["firewalls"] == [{"firewall": api.only("firewalls")["id"]}]
    assert open_ports(api) == {"22": ["203.0.113.9/32"]}


@pytest.mark.parametrize("public", [False, True])
def test_a_second_plan_changes_nothing(lead, public):
    keep, host = lead(public)

    assert not keep.has_changes()
    assert not host.has_changes()


def test_outputs_name_what_was_created(api, lead):
    keep, host = lead(public=True)

    volume, address = api.only("volumes"), api.only("primary_ips")
    assert keep.output("ipv4") == address["ip"]
    assert host.output("ssh_address") == address["ip"]
    assert host.output("public_ipv4_on_host") == address["ip"]
    assert host.output("data_device") == volume["linux_device"]
    assert volume["server"] == api.only("servers")["id"]


def test_destroying_the_host_leaves_the_volume_and_the_address(api, lead):
    keep, host = lead(public=True)
    volume, address = api.only("volumes")["id"], api.only("primary_ips")["ip"]

    host.destroy()

    assert [kind for kind, found in api.resources.items() if found] == [
        "volumes",
        "primary_ips",
    ]
    assert not keep.has_changes()

    host.apply()
    assert host.output("ssh_address") == address
    assert api.only("volumes")["id"] == volume
    assert api.only("volumes")["server"] == api.only("servers")["id"]


def test_in_tailnet_mode_destroying_the_host_leaves_only_the_volume(api, lead):
    _, host = lead(public=False)
    assert api.only("primary_ips")

    host.destroy()

    assert [kind for kind, found in api.resources.items() if found] == ["volumes"]


def test_a_new_operator_address_does_not_replace_the_server(api, lead):
    _, host = lead(public=False)
    server = api.only("servers")["id"]

    host.apply(ssh_from='["198.51.100.4/32"]')

    assert open_ports(api) == {"22": ["198.51.100.4/32"]}
    assert api.only("servers")["id"] == server


def test_a_larger_type_can_be_made_smaller_again(api, lead):
    """Hetzner gives no smaller type to a server whose disk grew with it."""
    _, host = lead(public=False)
    server = api.only("servers")

    for name in ("cx33", "cx23"):
        host.apply(server_type=name)
        assert server["server_type"]["name"] == name
        assert server["primary_disk_size"] == 40
    assert len(server_requests(api)) == 1


def test_a_new_cloud_init_does_not_replace_the_server(lead):
    """A release that edits cloud-init.yaml must not rebuild a running lead."""
    _, host = lead(public=False)

    template = host.module / "cloud-init.yaml"
    template.chmod(0o644)
    template.write_text(template.read_text() + "timezone: Etc/UTC\n")

    assert not host.has_changes()


def test_a_new_ssh_key_replaces_the_server_with_a_whole_cloud_init(api, lead):
    """The replacement gets the text of cloud-init, not the hash in the state."""
    _, host = lead(public=False)

    host.apply(ssh_public_key=OTHER_KEY)

    first, second = server_requests(api)
    assert second["ssh_keys"] == [api.only("ssh_keys")["id"]] != first["ssh_keys"]
    assert second["user_data"] == first["user_data"].replace(
        KEY_WITHOUT_COMMENT, OTHER_KEY
    )
    assert api.only("volumes")["server"] == api.only("servers")["id"]


def test_a_new_comment_on_the_ssh_key_changes_nothing(lead):
    _, host = lead(public=False)

    assert not host.has_changes(ssh_public_key=f"{KEY_WITHOUT_COMMENT} new@laptop")


def test_a_key_deleted_in_the_console_does_not_replace_the_server(api, lead):
    _, host = lead(public=False)
    server = api.only("servers")["id"]
    api.resources["ssh_keys"].clear()

    host.apply()

    assert api.only("servers")["id"] == server
    assert api.only("ssh_keys")["public_key"] == KEY_WITHOUT_COMMENT


def test_an_apply_after_a_refused_ssh_key_finishes_the_lead(api, lead):
    """Hetzner refuses a key that the project already has.

    By then the old server is gone, so the next apply has to create it.
    """
    _, host = lead(public=False)
    volume = api.only("volumes")["id"]
    api.create("ssh_keys", {"name": "from-the-console", "public_key": OTHER_KEY})

    refused = host.with_vars(
        "apply", "-auto-approve", ok=(1,), ssh_public_key=OTHER_KEY
    )
    assert "uniqueness_error" in refused.stderr

    host.apply()
    assert api.only("volumes")["id"] == volume
    assert api.only("volumes")["server"] == api.only("servers")["id"]


@pytest.mark.parametrize("change", [{"public": "false"}, {"location": "fsn1"}])
def test_a_plan_that_would_delete_what_is_kept_sends_nothing(api, lead, change):
    """Hetzner refuses the delete too, but only after the provider has taken
    the volume or the address from the running server."""
    keep, _ = lead(public=True)
    before = list(api.requests)

    refused = keep.with_vars("apply", "-auto-approve", ok=(1,), **change)

    assert "prevent_destroy" in refused.stderr
    assert api.requests == before


def test_leaving_public_mode_releases_the_address_and_nothing_else(api, lead):
    """The server must be off the kept address before `keep` releases it."""
    keep, host = lead(public=True)
    kept, volume = api.only("primary_ips"), api.only("volumes")

    del host.variables["ipv4_id"]
    host.variables["public"] = "false"
    host.apply()
    assert host.output("ssh_address") != kept["ip"]
    assert kept["assignee_id"] is None
    assert open_ports(api).keys() == {"22"}

    keep.apply(protect_ipv4="false")
    keep.apply(protect_ipv4="false", public="false")
    assert api.only("primary_ips")["ip"] == host.output("ssh_address")
    assert api.only("volumes") == volume
    assert volume["protection"]["delete"]
    assert volume["server"] == api.only("servers")["id"]


def test_entering_public_mode_moves_the_lead_to_the_kept_address(api, lead):
    keep, host = lead(public=False)

    keep.variables["public"] = "true"
    keep.apply()
    host.variables |= {"public": "true", "ipv4_id": keep.output("ipv4_id")}
    host.apply()

    assert host.output("ssh_address") == keep.output("ipv4")
    assert open_ports(api).keys() == {"22", "8443"}
    assert api.only("volumes")["server"] == api.only("servers")["id"]


def test_deleting_the_data_takes_two_steps(api, lead):
    """Provider 1.72.0 does not lift delete_protection by itself.

    When this fails at the second destroy, a newer provider does lift it, and
    one step is enough.
    """
    keep, host = lead(public=True)
    host.destroy()

    assert "prevent_destroy" in keep.destroy(ok=(1,))
    unprotected = {"protect_volume": "false", "protect_ipv4": "false"}
    assert "protected" in keep.destroy(ok=(1,), **unprotected)
    assert api.only("volumes") and api.only("primary_ips")

    keep.apply(**unprotected)
    keep.destroy(**unprotected)
    assert not any(api.resources.values())


def test_no_file_holds_the_token_or_the_cloud_init_text(api, lead):
    keep, host = lead(public=True)
    for tofu in (keep, host):
        tofu.with_vars("plan", f"-out={tofu.work / 'saved.plan'}")
        # A second write makes the backup of the state too.
        tofu.apply()

    texts: dict[str, bytes] = {}
    for tofu in (keep, host):
        for path in tofu.work.rglob("*"):
            if path.is_symlink() or not path.is_file() or "providers" in path.parts:
                continue
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as plan:
                    texts |= {f"{path}:{n}": plan.read(n) for n in plan.namelist()}
            else:
                texts[str(path)] = path.read_bytes()

    assert {Path(name).name for name in texts} >= {
        "terraform.tfstate",
        "saved.plan:tfplan",
        "saved.plan:tfstate",
    }
    assert [name for name, text in texts.items() if api.token.encode() in text] == []

    (request,) = server_requests(api)
    assert "#cloud-config" in request["user_data"]
    assert b"#cloud-config" not in host.state.read_bytes()


def test_cloud_init_only_prepares_the_login(api, lead):
    lead(public=False)
    (request,) = server_requests(api)

    config = yaml.safe_load(request["user_data"])
    (user,) = config["users"]
    assert user["name"] == "smokingpi"
    assert user["ssh_authorized_keys"] == [KEY_WITHOUT_COMMENT]
    assert user["lock_passwd"] and config["disable_root"] and not config["ssh_pwauth"]
    # Installing the package here would start Docker before the volume is
    # mounted.
    assert not config.keys() & {"runcmd", "bootcmd", "write_files", "apt"}
    assert not [p for p in config["packages"] if "docker" in p or "smoking" in p]


def test_cloud_init_matches_the_schema(api, lead, tmp_path):
    require(shutil.which("cloud-init"), "cloud-init is not installed")
    lead(public=False)
    (request,) = server_requests(api)

    def check(text: str) -> subprocess.CompletedProcess:
        path = tmp_path / "user-data"
        path.write_text(text)
        return subprocess.run(
            ["cloud-init", "schema", "--config-file", path],
            capture_output=True,
            text=True,
        )

    valid = check(request["user_data"])
    assert valid.returncode == 0, valid.stdout + valid.stderr
    assert (
        check(request["user_data"].replace("lock_passwd", "lock_pass")).returncode != 0
    )
