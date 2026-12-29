"""What the module does to a Cloudflare account, seen from a fake of its API."""

import zipfile

from fake_cloudflare import CREATED

CREATED_IN_ORDER = [
    ("POST", "policies"),
    ("POST", "apps"),
    ("POST", "tunnels"),
    ("PUT", "configurations"),
    ("POST", "dns_records"),
]


def happened(api) -> list[tuple[str, str]]:
    return [(r.method, r.kind) for r in api.requests]


def test_the_login_comes_first_and_the_dns_record_last(api, tofu):
    tofu.apply()

    assert happened(api) == CREATED_IN_ORDER


def test_the_dns_record_goes_first_and_the_login_last(api, tofu):
    tofu.apply()
    api.requests.clear()

    tofu.destroy()

    assert happened(api) == [("DELETE", kind) for _, kind in reversed(CREATED_IN_ORDER)]
    assert api.left() == []


def test_cloudflare_is_asked_for_the_route_and_the_token_that_it_requires(api, tofu):
    tofu.apply()

    route, other = api.configurations[api.only("tunnels")["id"]]["config"]["ingress"]
    assert route == {
        "hostname": "grafana.example.com",
        "service": "http://grafana:3000",
        "originRequest": {
            "access": {
                "required": True,
                "teamName": "example",
                "audTag": [api.only("apps")["aud"]],
            }
        },
    }
    assert other["service"] == "http_status:404"
    assert "hostname" not in other


def test_the_application_has_one_policy_and_it_names_the_people(api, tofu):
    tofu.apply()

    app, policy = api.only("apps"), api.only("policies")
    assert app["domain"] == "grafana.example.com"
    assert [p["id"] for p in app["policies"]] == [policy["id"]]
    assert policy["decision"] == "allow"
    assert sorted(rule["email"]["email"] for rule in policy["include"]) == [
        "second@example.com",
        "you@example.com",
    ]
    assert all(set(rule) == {"email"} for rule in policy["include"])


def test_the_name_goes_to_the_tunnel_through_cloudflare(api, tofu):
    tofu.apply()

    record = api.only("dns_records")
    assert record["content"] == f"{api.only('tunnels')['id']}.cfargotunnel.com"
    assert record["proxied"] is True


def test_a_second_plan_changes_nothing(tofu, tmp_path):
    tofu.apply()
    assert not tofu.has_changes()

    (tmp_path / "connector").touch()
    assert not tofu.has_changes()


def test_a_tunnel_whose_connector_runs_keeps_the_login(api, tofu, tmp_path):
    tofu.apply()
    (tmp_path / "connector").touch()

    tofu.destroy(ok=(1,))

    assert api.left() == ["policies", "apps", "tunnels"]
    (tmp_path / "connector").unlink()
    tofu.destroy()
    assert api.left() == []


def test_a_tunnel_that_somebody_deleted_is_not_taken_for_ours(api, tofu):
    tofu.apply()
    api.only("tunnels")["deleted_at"] = CREATED

    assert "Somebody deleted this tunnel" in tofu.apply(ok=(1,))

    tofu.destroy()
    tofu.apply()
    assert api.left() == ["policies", "apps", "tunnels", "dns_records"]


def test_no_secret_reaches_the_state_a_plan_or_the_output(api, tofu, tmp_path):
    plan = tofu.with_vars("plan", f"-out={tmp_path / 'first'}").stdout
    output = plan + tofu.apply()
    output += tofu.with_vars("plan", f"-out={tmp_path / 'second'}").stdout
    output += tofu.run("output", "-json").stdout + tofu.run("show").stdout

    written = [output.encode(), (tmp_path / "terraform.tfstate").read_bytes()]
    for name in ("first", "second"):
        with zipfile.ZipFile(tmp_path / name) as saved:
            written += [saved.read(part) for part in saved.namelist()]
    # The fake answers a new tunnel with its secret and its token.
    assert len(api.secrets) == 2
    for secret in (api.token, *api.secrets):
        assert not any(secret.encode() in part for part in written)
    assert api.only("apps")["aud"].encode() in written[1]
