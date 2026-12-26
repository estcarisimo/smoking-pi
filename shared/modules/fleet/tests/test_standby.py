"""A second lead, end to end in-process: a lead join token on the active
lead, the join on the new host (waiting while a person approves it), the
roster and lead list that follow, the standby's refusals, its registry
copy, the offline root key, removal, and every refusal on the way. Two
real leads in temporary directories; their HTTP goes through the WSGI
application in memory (no socket)."""

import io
import json
import os
import stat

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from leadkit import (LEAD_URL, NODE, Clock, FakeTLSSocket, cfg, enroll, heartbeat_body,
                     make_lead)

from fleet import admin, layout, lead, pki, protocol, roster, settings, standby, statefile, status
from fleet.registry import Registry
from fleet.transport import TransportError

STANDBY_URL = "https://standby.example:8443"


class Wsgi:
    """A transport to in-process leads by base URL; the client certificate
    the 'handshake' verified is the leaf of the Tls chain file, if any."""

    def __init__(self, **leads):
        self.leads = {url: svc for url, svc in leads.items()}
        self.calls = []

    def request(self, method, url, body, tls):
        base = next((b for b in self.leads if url.startswith(b + "/")), None)
        self.calls.append((method, url))
        if base is None:
            raise TransportError("refused")
        der = None
        if tls.chain is not None:
            pem = tls.chain.read_bytes()
            first = pem[pem.index(b"-----BEGIN CERTIFICATE-----"):]
            der = x509.load_pem_x509_certificate(first).public_bytes(
                serialization.Encoding.DER)
        data = body or b""
        environ = {"REQUEST_METHOD": method, "PATH_INFO": url[len(base):],
                   "REMOTE_ADDR": "192.0.2.9", "CONTENT_LENGTH": str(len(data)),
                   "wsgi.input": io.BytesIO(data), "gunicorn.socket": FakeTLSSocket(der)}
        seen = {}

        def start_response(status, headers):
            seen["status"] = int(status.split()[0])

        out = b"".join(self.leads[base](environ, start_response))
        return seen["status"], out


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def active(tmp_path):
    clock = Clock()
    paths, service = make_lead(tmp_path / "active", clock=clock)
    service.paths = paths
    return paths, service, clock


def token(paths, name="Staging"):
    text, _about = admin.lead_token(paths, cfg(), 3600, name)
    return protocol.LeadJoinString.parse(text)


def standby_cfg(urls=(STANDBY_URL,)):
    return settings.load({"FLEET_LEAD_URLS": ",".join(urls), "FLEET_NODE_NAME": "Staging"})


def run_join(tmp_path, active_paths, service, js, *, approve=True, root_key=None,
             name="Staging", wait=60, urls=(STANDBY_URL,), at=LEAD_URL):
    """Join the lead ``at`` that address; at the first wait, a person approves
    it on the active lead."""
    spaths = layout.lead_paths(tmp_path / "standby")
    transport = Wsgi(**{at: service})
    approved = {}

    def sleep(_seconds):
        if approve and not approved:
            ref = admin.lead_approve(active_paths, name, None)
            approved.update(admin.lead_approve(
                active_paths, name, f"{ref['lead_id']}:{ref['key_sha256']}", root_key))
        clock.t += _seconds

    class _C:
        t = 0.0

        def __call__(self):
            return self.t

    clock = _C()
    said = []
    result = standby.join(js, standby_cfg(urls), spaths, transport, name, wait, said.append,
                          clock=clock, sleep=sleep)
    return spaths, result, approved, said


def standby_service(spaths, clock=None):
    service, *_ = lead.build(standby_cfg(), spaths)
    service.paths = spaths
    if clock is not None:
        service.clock = clock
    return service


def fleet_json(paths):
    return json.loads(paths.fleet.read_text())


# -- joining --------------------------------------------------------------------


def test_a_standby_joins_after_a_person_approves_it(tmp_path, active):
    apaths, service, clock = active
    _key, resp = enroll(service, apaths)  # a probe, before the standby
    js = token(apaths)
    spaths, result, approved, said = run_join(tmp_path, apaths, service, js)
    assert result["joined"] and result["role"] == "standby" and result["epoch"] == 2
    assert approved["approved"] and approved["lead_name"] == "Staging"
    assert any("fleet lead approve Staging" in line for line in said)
    # The active lead: the standby in its roster, the list at the next epoch.
    leads = fleet_json(apaths)["leads"]
    assert [e["role"] for e in leads] == ["active", "standby"]
    assert leads[1]["urls"] == [STANDBY_URL] and leads[1]["name"] == "Staging"
    e = service.endpoints
    assert e.epoch == 2 and e.current == LEAD_URL and e.urls == (LEAD_URL, STANDBY_URL)
    assert e.lead_intermediates == (pki.fingerprint(service.ca.intermediate),
                                    result["intermediate_sha256"])
    assert Registry(apaths.registry).legacy_epoch() == 2
    # The standby: its own CA under the same root, files where and as they should be.
    sf = fleet_json(spaths)
    assert sf["fleet_id"] == fleet_json(apaths)["fleet_id"] and sf["lead_id"] == result["lead_id"]
    assert sf["lead_list"]["epoch"] == 2
    ca = pki.load(spaths)
    assert ca.root == service.ca.root and ca.root_key is None
    assert not spaths.root_key.exists()  # the root key never goes to a standby
    for name in ("intermediate_key", "registry", "server_key", "lead_client"):
        assert mode(getattr(spaths, name)) == 0o600, name
    assert [p.name for p in spaths.root.iterdir()] == ["lead"]  # no scratch left
    # A probe heartbeating there now gets the new list (epoch 2).
    status, out = _beat(service, resp, 1)
    (d,) = protocol.HeartbeatResponse.from_wire(out).directives
    assert d.lead_endpoints.urls == (LEAD_URL, STANDBY_URL)


def _beat(service, resp, epoch):
    from leadkit import call
    return call(service, "POST", "/fleet/heartbeat", heartbeat_body(epoch=epoch),
                cert_pem=resp.cert_chain[0])


def test_the_standby_serves_nothing_but_where_the_lead_is(tmp_path, active):
    apaths, service, clock = active
    _key, resp = enroll(service, apaths)
    spaths, result, _a, _s = run_join(tmp_path, apaths, service, token(apaths))
    sb = standby_service(spaths)
    assert sb.lead.role == "standby" and not sb.lead.serving
    status, out = _beat(sb, resp, 2)
    assert status == 421 and out["lead_endpoints"]["current"] == LEAD_URL
    # Its start publishes nothing and writes nothing new.
    assert fleet_json(spaths)["lead_list"]["epoch"] == 2


def test_the_root_key_offline_comes_on_stdin_and_is_never_written(tmp_path, active):
    apaths, service, clock = active
    root_key = apaths.root_key.read_bytes()
    apaths.root_key.unlink()  # offline, as `fleet ca offline-root` leaves it
    js = token(apaths)
    with pytest.raises(admin.Refusal):  # no key: nothing signed
        run_join(tmp_path / "a", apaths, service, js)
    # Two requests named alike would be ambiguous: the retry has its own name.
    spaths, result, approved, _ = run_join(tmp_path / "b", apaths, service,
                                           token(apaths, "Staging2"), root_key=root_key,
                                           name="Staging2")
    assert approved["approved"] and result["joined"]
    assert not apaths.root_key.exists()
    assert not any(b"PRIVATE KEY" in p.read_bytes() for p in apaths.root.rglob("*")
                   if p.is_file() and p.name not in ("intermediate-key.pem",
                                                     "server-key.pem"))
    with pytest.raises(admin.Refusal):
        admin.lead_approve(apaths, "x", None)
    # A key that is not the root's signs nothing.
    js3 = token(apaths, "Other")
    other = pki.key_pem(pki.new_key())
    with pytest.raises(admin.Refusal):
        run_join(tmp_path / "c", apaths, service, js3, root_key=other, name="Other",
                 urls=("https://other.example:8443",))


def test_nobody_approves_in_time_and_nothing_is_kept(tmp_path, active):
    apaths, service, _clock = active
    js = token(apaths)
    with pytest.raises(standby.StandbyFailed) as err:
        run_join(tmp_path, apaths, service, js, approve=False, wait=30)
    assert err.value.code == "not_approved"
    assert not (tmp_path / "standby" / "lead").exists()
    assert [e["role"] for e in fleet_json(apaths)["leads"]] == ["active"]
    # The string is tied to that request, and the message says to print a new one.
    assert "fleet lead token" in err.value.message
    with pytest.raises(standby.StandbyFailed) as again:
        run_join(tmp_path, apaths, service, js)
    assert again.value.code == "token_invalid"


@pytest.mark.parametrize("case", ["wrong_root", "used", "expired", "twice", "same_urls",
                                  "other_fleet"])
def test_the_refusals(tmp_path, active, case):
    apaths, service, clock = active
    js = token(apaths)
    if case == "wrong_root":
        js = protocol.LeadJoinString(fleet_id=js.fleet_id, lead_urls=js.lead_urls,
                                     token=js.token, root_sha256="ab" * 32)
        code = "root_mismatch"
    elif case == "used":
        run_join(tmp_path / "first", apaths, service, js)
        code = "token_invalid"
    elif case == "expired":
        service.registry.clock = lambda: clock() + 7200
        code = "token_invalid"
    elif case == "twice":
        run_join(tmp_path, apaths, service, js)
        js = token(apaths, "Again")
        code = "already_lead"
    elif case == "same_urls":
        code = "same_urls"
    else:
        js = protocol.LeadJoinString(fleet_id="0b1e2f3a-0000-4000-8000-0000000000ff",
                                     lead_urls=js.lead_urls, token=js.token,
                                     root_sha256=js.root_sha256)
        code = "token_invalid"
    with pytest.raises(standby.StandbyFailed) as err:
        run_join(tmp_path, apaths, service, js,
                 urls=(LEAD_URL,) if case == "same_urls" else (STANDBY_URL,),
                 name="Again" if case == "twice" else "Staging")
    assert err.value.code == code
    assert "token" not in err.value.message.lower() or "spfleetlead1_" not in err.value.message


def test_a_url_already_in_the_roster_is_refused(tmp_path, active):
    apaths, service, clock = active
    run_join(tmp_path / "a", apaths, service, token(apaths))
    with pytest.raises(standby.StandbyFailed) as err:
        run_join(tmp_path / "b", apaths, service, token(apaths, "Twin"), name="Twin")
    assert err.value.code == "lead_exists"


def test_only_the_active_lead_hands_out_lead_tokens(tmp_path, active):
    apaths, service, clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    with pytest.raises(admin.Refusal):
        admin.lead_token(spaths, standby_cfg(), 3600, "x")
    with pytest.raises(admin.Refusal):
        admin.lead_remove(spaths, "Staging", None)


# -- the registry copy --------------------------------------------------------------


def test_the_registry_copy_holds_no_key_and_no_token(tmp_path, active):
    apaths, service, clock = active
    _key, resp = enroll(service, apaths)
    admin.revoke(apaths, NODE, cfg())
    spaths, result, _a, _s = run_join(tmp_path, apaths, service, token(apaths))
    sb = standby_service(spaths)
    copy = standby.CopyState()
    ca = pki.load(spaths)
    transport = Wsgi(**{LEAD_URL: service})
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, ca, transport, copy, (STANDBY_URL,))
    assert copy.state == "ok" and copy.nodes == 1 and copy.from_url == LEAD_URL
    assert mode(spaths.snapshot) == 0o600
    text = spaths.snapshot.read_text()
    data = json.loads(text)
    assert set(data["registry"]) == {"sites", "nodes", "certs", "instances"}
    (node,) = data["registry"]["nodes"]
    assert node["node_id"] == NODE and node["state"] == "revoked"
    assert all(c["revoked"] == 1 for c in data["registry"]["certs"])
    for forbidden in ("PRIVATE KEY", "token_hash", "auth_id", "bucket_id", "store_id",
                      "join_token"):
        assert forbidden not in text, forbidden
    # The active lead knows when it was last copied.
    (done,) = [r for r in Registry(apaths.registry).lead_requests() if r["state"] == "done"]
    assert done["snapshot_at"] is not None
    facts = lead.lead_facts(apaths, service.ca, service.registry, None, service.lead)
    assert facts["standbys"][0]["copied_at"] is not None


def test_a_node_certificate_cannot_take_the_copy(tmp_path, active):
    from leadkit import call
    apaths, service, clock = active
    _key, resp = enroll(service, apaths)
    run_join(tmp_path, apaths, service, token(apaths))
    status, out = call(service, "GET", protocol.LEAD_SNAPSHOT_PATH,
                       cert_pem=resp.cert_chain[0])
    assert status == 401 and out["code"] == "unauthenticated"
    status, out = call(service, "GET", protocol.LEAD_SNAPSHOT_PATH)
    assert status == 401


def test_a_removed_standby_is_refused_the_copy_and_drops_from_the_list(tmp_path, active):
    apaths, service, clock = active
    spaths, result, _a, _s = run_join(tmp_path, apaths, service, token(apaths))
    about = admin.lead_remove(apaths, "Staging", None)
    assert about["removed"] is False and about["role"] == "standby"
    with pytest.raises(admin.Refusal):
        admin.lead_remove(apaths, "Staging", "wrong-id")
    assert admin.lead_remove(apaths, "Staging", result["lead_id"])["removed"]
    from leadkit import rebuild
    again = rebuild(apaths, clock=clock)
    again.paths = apaths
    assert again.endpoints.epoch == 3 and again.endpoints.urls == (LEAD_URL,)
    assert len(again.endpoints.lead_intermediates) == 1
    sb = standby_service(spaths)
    copy = standby.CopyState()
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, pki.load(spaths),
                      Wsgi(**{LEAD_URL: again}), copy, (STANDBY_URL,))
    # Told so, positively: it records it and copies no more.
    assert copy.state == "removed" and sb.lead.removed is not None
    assert admin.lead_self(spaths)["role"] == "removed"
    with pytest.raises(admin.Refusal):  # the active lead itself is never removed
        admin.lead_remove(apaths, again.lead.lead_id, None)


def test_the_standby_follows_a_newer_list_from_its_copy(tmp_path, active):
    from leadkit import rebuild
    apaths, service, clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    moved = rebuild(apaths, urls=("https://new.example:8443", LEAD_URL), clock=clock)
    moved.paths = apaths
    sb = standby_service(spaths)
    assert sb.endpoints.epoch == 2
    copy = standby.CopyState()
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, pki.load(spaths),
                      Wsgi(**{"https://new.example:8443": moved, LEAD_URL: moved}), copy,
                      (STANDBY_URL,))
    assert copy.state == "ok"
    assert sb.endpoints.epoch == 3 and sb.endpoints.current == "https://new.example:8443"
    assert fleet_json(spaths)["lead_list"]["epoch"] == 3 and sb.lead.role == "standby"


def test_lead_list_on_both(tmp_path, active):
    apaths, service, clock = active
    enroll(service, apaths)
    js = token(apaths)
    waiting = admin.lead_list(apaths)["waiting"]
    assert waiting[0]["state"] == "token not used yet" and waiting[0]["lead_name"] == "Staging"
    spaths, result, *_ = run_join(tmp_path, apaths, service, js)
    out = admin.lead_list(apaths)
    assert out["epoch"] == 2 and out["waiting"] == []
    assert [(e["role"], e["this_lead"]) for e in out["leads"]] == [("active", True),
                                                                  ("standby", False)]
    assert out["leads"][1]["intermediate_not_after"]
    assert out["probes"] == {"source": "registry", "active": 1, "on_epoch": 0, "epoch": 2,
                             "as_of": None}
    on_standby = admin.lead_list(spaths)
    assert [(e["role"], e["this_lead"]) for e in on_standby["leads"]] == [
        ("active", False), ("standby", True)]


def test_the_join_entry_point_reads_the_string_from_stdin_only(tmp_path, active, monkeypatch):
    apaths, service, clock = active
    monkeypatch.setenv("FLEET_LEAD_URLS", STANDBY_URL)
    out, err = io.StringIO(), io.StringIO()
    code = standby.main(["join"], stdin=io.StringIO("spfleet1_notalead\n"), stdout=out,
                        stderr=err, paths=layout.lead_paths(tmp_path / "s"))
    assert code == 2 and json.loads(out.getvalue()) == {"joined": False,
                                                        "code": "bad_join_string"}
    js = token(apaths)
    out, err = io.StringIO(), io.StringIO()
    code = standby.main(["join", "--wait", "10"], stdin=io.StringIO(js.to_string() + "\n"),
                        stdout=out, stderr=err, paths=layout.lead_paths(tmp_path / "s"),
                        transport=Wsgi(**{LEAD_URL: service}), sleep=lambda s: None)
    assert code == 1 and json.loads(out.getvalue())["code"] == "not_approved"
    assert js.token.reveal() not in out.getvalue() + err.getvalue()


def test_the_active_leads_tls_accepts_a_standbys_client_certificate(tmp_path, active):
    """A real handshake, in memory, with gunicorn's own TLS context of the
    active lead: the standby's chain (its client certificate, its own
    intermediate) verifies against the fleet root alone."""
    import ssl

    from test_lead_tls import _server_context, handshake

    apaths, service, clock = active
    spaths, result, *_ = run_join(tmp_path, apaths, service, token(apaths))
    client = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    client.load_verify_locations(cafile=str(spaths.root_cert))
    client.load_cert_chain(certfile=str(spaths.lead_client), keyfile=str(spaths.lead_client))
    der = handshake(_server_context(apaths), client, hostname="lead.example")
    cert = x509.load_der_x509_certificate(der)
    assert pki.lead_id_of(cert) == result["lead_id"] and pki.node_id_of(cert) is None



# -- the review's findings ---------------------------------------------------------


def _manual(service, apaths, name="Manual", urls=(STANDBY_URL,), lead_id=None, key=None,
            subject_lead=None):
    """A lead enrollment by hand: (join string, request, key, lead id)."""
    import uuid
    js = token(apaths, name)
    lead_id = lead_id or str(uuid.uuid4())
    key = key or pki.new_key()
    csr = pki.intermediate_csr(js.fleet_id, subject_lead or lead_id, key)
    req = protocol.LeadEnrollRequest(
        protocol=1, protocol_min=1, join_token=js.token, fleet_id=js.fleet_id,
        lead_id=lead_id, lead_name=name, urls=urls,
        csr_pem=csr.public_bytes(serialization.Encoding.PEM).decode(),
        software=protocol.Software(version="2.59.0", edition="pro"))
    return js, req, key, lead_id


def _post(service, req):
    from leadkit import call
    return call(service, "POST", protocol.LEAD_ENROLL_PATH, protocol.encode(req))


def test_a_request_for_another_leads_subject_is_never_signed(active):
    apaths, service, clock = active
    active_id = service.lead.lead_id
    # The active lead's own subject, asked under a new lead id.
    _js, req, key, lead_id = _manual(service, apaths, subject_lead=active_id)
    status, out = _post(service, req)
    assert status == 400 and out["code"] == "bad_request"
    csr = x509.load_pem_x509_csr(req.csr_pem.encode())
    ca = pki.load(apaths, with_root_key=True)
    with pytest.raises(pki.CsrRejected):
        pki.sign_intermediate(csr, ca.root, ca.root_key, lead_id)
    # Extra RDNs: refused too; and the subject signed is always built here.
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID
    extra = x509.Name(list(pki.intermediate_name(service.fleet.fleet_id, lead_id))
                      + [x509.NameAttribute(NameOID.COUNTRY_NAME, "AR")])
    csr2 = x509.CertificateSigningRequestBuilder().subject_name(extra).sign(
        key, hashes.SHA256())
    with pytest.raises(pki.CsrRejected):
        pki.sign_intermediate(csr2, ca.root, ca.root_key, lead_id)
    good = pki.sign_intermediate(pki.intermediate_csr(service.fleet.fleet_id, lead_id, key),
                                 ca.root, ca.root_key, lead_id)
    assert good.subject == pki.intermediate_name(service.fleet.fleet_id, lead_id)


def test_approval_signs_only_the_key_that_was_shown(active):
    apaths, service, clock = active
    _js, req, key, lead_id = _manual(service, apaths)
    assert _post(service, req)[0] == 200
    shown = admin.lead_approve(apaths, "Manual", None)
    assert shown["key_sha256"] == pki.public_key_sha256(key.public_key())
    for wrong in (f"{lead_id}:{'00' * 32}", f"{'1' * 8}-0000-4000-8000-000000000000:"
                  f"{shown['key_sha256']}", lead_id):
        with pytest.raises(admin.Refusal):
            admin.lead_approve(apaths, "Manual", wrong)
    assert admin.lead_approve(apaths, "Manual", f"{lead_id}:{shown['key_sha256']}")["approved"]


def test_the_join_shows_its_own_key_to_compare(tmp_path, active):
    apaths, service, clock = active
    spaths, result, approved, said = run_join(tmp_path, apaths, service, token(apaths))
    assert any(approved["key_sha256"] in line and result["lead_id"] in line for line in said)


def test_a_lost_answer_is_fetched_again_and_nothing_else(active):
    apaths, service, clock = active
    js, req, key, lead_id = _manual(service, apaths)
    _post(service, req)
    shown = admin.lead_approve(apaths, "Manual", None)
    admin.lead_approve(apaths, "Manual", f"{lead_id}:{shown['key_sha256']}")
    status, first = _post(service, req)
    assert status == 200 and first["state"] == "approved"
    epoch = service.endpoints.epoch
    # The same request again (the answer was lost): the same answer, no new epoch.
    status, again = _post(service, req)
    assert status == 200 and again["state"] == "approved"
    assert again["intermediate_pem"] == first["intermediate_pem"]
    assert service.endpoints.epoch == epoch
    assert len(fleet_json(apaths)["leads"]) == 2
    # Another key with the same token: spent.
    other = dataclass_replace(req, csr_pem=pki.intermediate_csr(
        js.fleet_id, lead_id, pki.new_key()).public_bytes(serialization.Encoding.PEM).decode())
    assert _post(service, other)[1]["code"] == "token_invalid"
    # After the replay window: spent.
    service.registry.clock = lambda: clock() + 3601
    assert _post(service, req)[1]["code"] == "token_invalid"


def test_a_replay_never_brings_a_removed_lead_back(active):
    from leadkit import rebuild
    apaths, service, clock = active
    js, req, key, lead_id = _manual(service, apaths)
    _post(service, req)
    shown = admin.lead_approve(apaths, "Manual", None)
    admin.lead_approve(apaths, "Manual", f"{lead_id}:{shown['key_sha256']}")
    _post(service, req)
    admin.lead_remove(apaths, lead_id, lead_id)
    again = rebuild(apaths, clock=clock)
    again.paths = apaths
    status, out = _post(again, req)
    assert out["code"] == "token_invalid"
    assert [e["role"] for e in fleet_json(apaths)["leads"]] == ["active"]


def test_an_invalid_token_is_refused_before_its_request_is_read(active):
    apaths, service, clock = active
    _js, req, _key, _lid = _manual(service, apaths)
    bad = dataclass_replace(req, join_token=protocol.Secret("X" * 43),
                            csr_pem="-----BEGIN CERTIFICATE REQUEST-----\nAAAA\n"
                                    "-----END CERTIFICATE REQUEST-----\n")
    status, out = _post(service, bad)
    assert status == 403 and out["code"] == "token_invalid"
    count, _wait = service.registry.failures_from("192.0.2.5")
    assert count == 1


def dataclass_replace(obj, **kw):
    import dataclasses
    return dataclasses.replace(obj, **kw)


def test_a_lead_service_idling_without_a_fleet_leaves_a_host_that_can_join(
        tmp_path, active, monkeypatch):
    """`role lead` starts the lead service before `fleet lead join`: what it
    writes while it idles is not lead state."""
    apaths, service, _clock = active
    spaths = layout.lead_paths(tmp_path / "standby")
    monkeypatch.setenv("FLEET_STATE_DIR", str(spaths.root))
    monkeypatch.setattr(lead.runner, "run",
                        lambda report, *_a, **_k: status.write(report, spaths.root))
    assert lead.main() == 0
    assert json.loads(spaths.status.read_text())["state"] == "no_fleet"
    assert admin.lead_self(spaths) == {"state": "none"}
    _spaths, result, *_ = run_join(tmp_path, apaths, service, token(apaths))
    assert result["joined"] is True


def test_lead_self_reads_only_fleet_json(tmp_path, active):
    apaths, service, clock = active
    assert admin.lead_self(layout.lead_paths(tmp_path / "nothing")) == {"state": "none"}
    me = admin.lead_self(apaths)
    assert me["state"] == "lead" and me["role"] == "active" and me["joined_as"] is None
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    sb = admin.lead_self(spaths)
    assert (sb["role"], sb["joined_as"], sb["name"]) == ("standby", "standby", "Staging")
    # Still read with a broken registry or CA (it opens neither).
    spaths.registry.write_bytes(b"not sqlite")
    spaths.intermediate_cert.unlink()
    assert admin.lead_self(spaths)["role"] == "standby"
    # A fleet.json from before the roster is an active lead's.
    f = fleet_json(apaths)
    for k in ("leads", "lead_list"):
        f.pop(k)
    apaths.fleet.write_text(json.dumps(f))
    assert admin.lead_self(apaths)["role"] == "active"
    apaths.fleet.write_text("{broken")
    assert admin.lead_self(apaths) == {"state": "corrupt"}
    apaths.fleet.unlink()
    assert admin.lead_self(apaths) == {"state": "partial"}


def test_a_restarted_active_lead_keeps_its_standby_and_its_epoch(tmp_path, active):
    """The roster with a standby (role standby, extra keys) is what PR 1's
    code reads too: same roster, same list, same epoch at a restart."""
    from leadkit import rebuild
    apaths, service, clock = active
    run_join(tmp_path, apaths, service, token(apaths))
    before = paths_bytes = apaths.fleet.read_bytes()
    again = rebuild(apaths, clock=clock)
    assert again.endpoints == service.endpoints and again.endpoints.epoch == 2
    assert apaths.fleet.read_bytes() == paths_bytes == before


# -- naming a lead (fleet lead name) ------------------------------------------------


def _named(paths, lead_id):
    return next(e.get("name") for e in fleet_json(paths)["leads"] if e["lead_id"] == lead_id)


def test_naming_a_lead_reaches_the_standby_at_its_next_copy(tmp_path, active):
    from leadkit import rebuild
    apaths, service, clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    me = fleet_json(apaths)["lead_id"]
    sb = standby_service(spaths)
    copy, ca = standby.CopyState(), pki.load(spaths)
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, ca, Wsgi(**{LEAD_URL: service}),
                      copy, (STANDBY_URL,))
    assert _named(spaths, me) is None  # the first lead: no name
    before = fleet_json(apaths)
    epoch = before["lead_list"]["epoch"]
    # The preview: what would change, nothing written.
    about = admin.lead_name(apaths, None, "Production", apply=False)
    assert about["lead_id"] == me and about["name"] is None and about["this_lead"]
    assert about["label"] == f"lead {me[:8]}" and not about["renamed"]
    assert fleet_json(apaths) == before
    # Applied (the command has stopped the lead): the name, at the next epoch,
    # the list's content otherwise the same.
    assert admin.lead_name(apaths, None, "Production", apply=True)["renamed"]
    after = fleet_json(apaths)
    assert _named(apaths, me) == "Production"
    assert after["lead_list"]["epoch"] == epoch + 1
    assert {k: v for k, v in after["lead_list"].items() if k != "epoch"} == {
        k: v for k, v in before["lead_list"].items() if k != "epoch"}
    # Started again: it publishes that epoch and writes nothing more.
    restarted = rebuild(apaths, clock=clock)
    assert restarted.lead.endpoints.epoch == epoch + 1
    assert fleet_json(apaths) == after
    assert any(e.get("name") == "Production" for e in restarted.lead.roster)
    # The standby takes the name with its next copy (the newer list), through
    # roster.adopt as a standby of v2.60.0 has it.
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, ca, Wsgi(**{LEAD_URL: restarted}),
                      copy, (STANDBY_URL,))
    assert copy.state == "ok" and _named(spaths, me) == "Production"
    assert sb.lead.endpoints.epoch == epoch + 1
    listed = {e["lead_id"]: e for e in admin.lead_list(spaths)["leads"]}
    assert listed[me]["label"] == "Production"
    # Renaming a lead that has a name says the old one; the standby by its
    # short id.
    sid = next(e["lead_id"] for e in after["leads"] if e["lead_id"] != me)
    again = admin.lead_name(apaths, sid[:8], "Lab", apply=True)
    assert again["name"] == "Staging" and again["renamed"] and not again["this_lead"]
    assert _named(apaths, sid) == "Lab"
    # The same name again: nothing to do, nothing written.
    snapshot = fleet_json(apaths)
    assert admin.lead_name(apaths, "Lab", "Lab", apply=True).get("unchanged")
    assert fleet_json(apaths) == snapshot


def test_without_a_new_epoch_a_standby_would_keep_the_old_name(tmp_path, active):
    # Why rename_lead raises the epoch: a standby (this release and v2.60.0
    # alike) takes a roster at the same epoch only when a role changed.
    apaths, service, clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    sb = standby_service(spaths)
    held = fleet_json(spaths)
    renamed = [dict(e, name="Production") for e in held["leads"]]
    assert not roster.adopt(spaths, sb.lead, renamed, held["lead_list"])


@pytest.mark.parametrize("bad", ["", "   ", " Lab", "Lab ", "x" * 65, "a/b", "Lab\n"])
def test_a_lead_name_is_checked_as_fleet_lead_join_checks_it(active, bad):
    apaths, _service, _clock = active
    before = fleet_json(apaths)
    with pytest.raises(admin.Refusal) as err:
        admin.lead_name(apaths, None, bad, apply=True)
    assert "fleet lead join --name" in str(err.value)
    assert fleet_json(apaths) == before


def test_a_lead_name_is_refused_where_it_would_be_ambiguous_or_not_on_the_active_lead(
        tmp_path, active):
    apaths, service, _clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    me = fleet_json(apaths)["lead_id"]
    sid = next(e["lead_id"] for e in fleet_json(apaths)["leads"] if e["lead_id"] != me)
    before = fleet_json(apaths)
    # Another lead's name, in any case; another lead's id prefix.
    for taken in ("Staging", "staging", sid[:8]):
        with pytest.raises(admin.Refusal) as err:
            admin.lead_name(apaths, None, taken, apply=True)
        assert "already called" in str(err.value)
    assert fleet_json(apaths) == before
    # What a lead without a name is shown as: never a name.
    for label_like in (f"lead {sid[:8]}", "Lead 0CA55C2B"):
        with pytest.raises(admin.Refusal) as err:
            admin.lead_name(apaths, None, label_like, apply=True)
        assert "without a name is shown" in str(err.value)
    # An unknown lead.
    with pytest.raises(admin.Refusal):
        admin.lead_name(apaths, "Nowhere", "Lab", apply=True)
    # On the standby: refused, saying where to run it.
    s_before = fleet_json(spaths)
    with pytest.raises(admin.Refusal) as err:
        admin.lead_name(spaths, None, "Lab", apply=True)
    assert "run this on the active lead" in str(err.value)
    assert fleet_json(spaths) == s_before


def test_a_lead_name_at_the_epoch_limit_changes_nothing(active):
    apaths, _service, _clock = active
    f = fleet_json(apaths)
    f["lead_list"]["epoch"] = roster.EPOCH_LIMIT
    statefile.write_bytes(apaths.fleet, (json.dumps(f, indent=1) + "\n").encode(), 0o644)
    with pytest.raises(admin.Refusal) as err:
        admin.lead_name(apaths, None, "Production", apply=True)
    assert "new lead list" in str(err.value)
    assert fleet_json(apaths) == f


# -- a lead's addresses (fleet lead addresses) --------------------------------------

STANDBY_TWO = "https://100.64.0.12:8443"


def _urls_of(paths, lead_id):
    return next(e["urls"] for e in fleet_json(paths)["leads"] if e["lead_id"] == lead_id)


def test_a_standbys_addresses_change_on_the_active_lead_and_reach_it_at_its_copy(
        tmp_path, active):
    """A standby joined with one address; adding a second once meant
    removing it, joining again and a new approval with the root key. The
    active lead replaces the list itself, at the next lead list epoch."""
    from leadkit import rebuild
    apaths, service, clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    me = fleet_json(apaths)["lead_id"]
    sid = next(e["lead_id"] for e in fleet_json(apaths)["leads"] if e["lead_id"] != me)
    sb = standby_service(spaths)
    copy, ca = standby.CopyState(), pki.load(spaths)
    before = fleet_json(apaths)
    epoch = before["lead_list"]["epoch"]
    wanted = [STANDBY_URL, STANDBY_TWO]
    # The preview: nothing written.
    about = admin.lead_addresses(apaths, "Staging", wanted, apply=False)
    assert about["lead_id"] == sid and about["urls"] == [STANDBY_URL]
    assert about["new_urls"] == wanted and not about["changed"] and not about["this_lead"]
    assert fleet_json(apaths) == before
    # Applied (the command has stopped the lead): the new addresses, at the
    # next epoch, in the list probes take; the pins are the same.
    assert admin.lead_addresses(apaths, sid[:8], [STANDBY_URL + "/", STANDBY_TWO],
                                apply=True)["changed"]
    after = fleet_json(apaths)
    assert _urls_of(apaths, sid) == wanted
    assert after["lead_list"]["epoch"] == epoch + 1
    assert STANDBY_TWO in after["lead_list"]["urls"]
    assert after["lead_list"]["lead_intermediates"] == before["lead_list"]["lead_intermediates"]
    # Started again: it publishes that epoch and writes nothing more.
    restarted = rebuild(apaths, clock=clock)
    assert restarted.lead.endpoints.epoch == epoch + 1
    assert fleet_json(apaths) == after
    # The standby takes them with its next copy; its server certificate then
    # names both (lead.housekeeping re-issues it at its next tick).
    assert lead.roster_hosts(sb.lead, ["standby.example"]) == ["standby.example"]
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, ca,
                      Wsgi(**{LEAD_URL: restarted}), copy, (STANDBY_URL,))
    assert copy.state == "ok" and _urls_of(spaths, sid) == wanted
    assert sorted(lead.roster_hosts(sb.lead, ["standby.example"])) == sorted(
        ["standby.example", "100.64.0.12"])
    assert lead.roster_hosts(restarted.lead, ["lead.example"]) == ["lead.example"]
    # Its next copy never asks itself at its new address (FLEET_LEAD_URLS
    # there still names only the first).
    seen = Wsgi(**{LEAD_URL: restarted})
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, ca, seen, copy, (STANDBY_URL,))
    assert copy.state == "ok", copy.last_error  # it skipped itself, not everything
    assert any(url.startswith(LEAD_URL) for _m, url in seen.calls)
    assert not any(STANDBY_TWO in url for _m, url in seen.calls)
    # One housekeeping tick re-issues its TLS certificate for the new
    # addresses (gunicorn serves it without a restart).
    assert "100.64.0.12" not in pki.server_hosts(pki.read_server_pair(spaths.server_key)[1])
    stop = _Ticks(1)
    lead.housekeeping({"role": "lead", "state": "serving"}, spaths, sb.ca, sb.lead.lead_id,
                      ["standby.example"], sb.registry, stop, tick=0, lead_state=sb.lead,
                      copy=copy)
    assert "100.64.0.12" in pki.server_hosts(pki.read_server_pair(spaths.server_key)[1])
    # The same addresses again: nothing to do, nothing written.
    assert admin.lead_addresses(apaths, sid, wanted, apply=True).get("unchanged")
    assert fleet_json(apaths) == after


class _Ticks:
    """A stop event for lead.housekeeping that lets ``n`` ticks run."""

    def __init__(self, n):
        self.left = n

    def wait(self, _timeout=None):
        self.left -= 1
        return self.left <= 0


def test_a_failed_reissue_for_new_addresses_is_tried_again_at_the_next_tick(
        tmp_path, active, monkeypatch):
    """The hourly check is not where a failed re-issue for new addresses
    waits: the hosts it holds move to the new ones only once it went through."""
    apaths, service, _clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    sb = standby_service(spaths)
    me = next(e for e in sb.lead.roster if e["lead_id"] == sb.lead.lead_id)
    me["urls"] = [STANDBY_URL, STANDBY_TWO]  # as a copy after the change brings it
    real, calls = pki.ensure_server_cert, []

    def flaky(paths, ca, lead_id, hosts, now=None):
        calls.append(list(hosts))
        if len(calls) == 1:
            raise OSError("disk full")
        return real(paths, ca, lead_id, hosts)

    monkeypatch.setattr(pki, "ensure_server_cert", flaky)
    lead.housekeeping({"role": "lead", "state": "serving"}, spaths, sb.ca, sb.lead.lead_id,
                      ["standby.example"], sb.registry, _Ticks(2), tick=0,
                      lead_state=sb.lead, copy=standby.CopyState())
    assert len(calls) == 2 and "100.64.0.12" in calls[1]
    assert "100.64.0.12" in pki.server_hosts(pki.read_server_pair(spaths.server_key)[1])


def test_lead_urls_compare_by_host_and_port_never_by_spelling():
    key = roster.url_key
    assert key("https://Lead.Example:8443/") == key("https://lead.example:8443")
    assert key("https://lead.example") == key("https://lead.example:443")
    assert key("https://[FD00::1]:8443") == key("https://[fd00::1]:8443")
    assert key("https://lead.example:8443") != key("https://lead.example:8444")
    taken = [{"urls": ["https://Lead.example:8443"]}]
    assert roster._urls_taken(taken, ["https://lead.example:8443/"])


def test_a_case_or_port_variant_of_another_leads_address_is_refused(tmp_path, active):
    """Given to a standby, a variant of the active lead's own address made
    that standby skip the real active lead (its copy skips its own URLs)."""
    apaths, service, _clock = active
    run_join(tmp_path, apaths, service, token(apaths))
    before = fleet_json(apaths)
    for variant in ("https://LEAD.example:8443", "https://lead.example:8443/"):
        with pytest.raises(admin.Refusal) as err:
            admin.lead_addresses(apaths, "Staging", [STANDBY_URL, variant], apply=True)
        assert "another lead's" in str(err.value) and "10 minutes" in str(err.value)
    assert fleet_json(apaths) == before
    # The same address in another spelling is no change at all.
    assert admin.lead_addresses(apaths, "Staging", ["https://STANDBY.example:8443/"],
                                apply=True).get("unchanged")
    # And a copy skips its own address in any spelling.
    sb = standby_service(spaths := layout.lead_paths(tmp_path / "standby"))
    seen = Wsgi(**{LEAD_URL: service})
    copy = standby.CopyState()
    sb.lead.endpoints = protocol.LeadEndpoints(
        epoch=sb.lead.endpoints.epoch, current=LEAD_URL,
        urls=(LEAD_URL, "https://STANDBY.example:8443"), lead_mode="node",
        lead_id=sb.lead.endpoints.lead_id,
        lead_intermediates=sb.lead.endpoints.lead_intermediates)
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, pki.load(spaths), seen, copy,
                      (STANDBY_URL,))
    assert not any("STANDBY" in url for _m, url in seen.calls)


@pytest.mark.parametrize("loop", ["https://localhost:8443", "https://127.0.0.1:8443",
                                  "https://[::1]:8443", "https://pi.localhost:8443"])
def test_a_loopback_lead_address_is_refused(active, loop):
    apaths, _service, _clock = active
    before = fleet_json(apaths)
    with pytest.raises(admin.Refusal) as err:
        admin.lead_addresses(apaths, None, [LEAD_URL, loop], apply=True)
    assert "each probe itself" in str(err.value)
    assert fleet_json(apaths) == before


def test_addresses_that_would_not_fit_the_published_list_are_refused(tmp_path, active):
    """The published list holds 16 URLs, all leads together (roster.list_for
    cuts the rest): a change that would leave a lead's address out of it is
    refused, nothing written. Here an active lead and a standby with 8 each
    would push out the one address of a retired lead, listed last."""
    apaths, service, _clock = active
    run_join(tmp_path, apaths, service, token(apaths))
    f = fleet_json(apaths)
    sb = next(e for e in f["leads"] if e["role"] == "standby")
    f["leads"].append(dict(sb, lead_id="7e1d2c3b-4a59-4687-9a0b-1c2d3e4f5a6b", name="Old",
                           role="retired", urls=["https://192.168.1.30:8443"]))
    statefile.write_bytes(apaths.fleet, (json.dumps(f, indent=1) + "\n").encode(), 0o644)
    eight = [f"https://192.168.1.{i}:8443" for i in range(10, 18)]
    assert admin.lead_addresses(apaths, None, eight, apply=True)["changed"]
    before = fleet_json(apaths)
    seven = [STANDBY_URL] + [f"https://100.64.0.{i}:8443" for i in range(10, 16)]
    assert admin.lead_addresses(apaths, "Staging", seven, apply=False)  # 16 in all: fits
    with pytest.raises(admin.Refusal) as err:
        admin.lead_addresses(apaths, "Staging", [*seven, "https://100.64.0.16:8443"],
                             apply=True)
    assert "at most 16" in str(err.value)
    assert fleet_json(apaths) == before


def test_this_leads_own_addresses_stay_as_the_command_also_sets_them(tmp_path, active):
    """On the active lead itself, its own URLs come from FLEET_LEAD_URLS at
    each start (roster.ensure): the command writes both, so the next start
    publishes the same list and no further epoch."""
    from leadkit import rebuild
    apaths, _service, clock = active
    me = fleet_json(apaths)["lead_id"]
    epoch = fleet_json(apaths)["lead_list"]["epoch"]
    wanted = [LEAD_URL, "https://192.168.1.10:8443"]
    out = admin.lead_addresses(apaths, None, wanted, apply=True)
    assert out["this_lead"] and out["changed"]
    after = fleet_json(apaths)
    assert _urls_of(apaths, me) == wanted and after["lead_list"]["epoch"] == epoch + 1
    restarted = rebuild(apaths, urls=tuple(wanted), clock=clock)
    assert restarted.lead.endpoints.epoch == epoch + 1
    assert fleet_json(apaths) == after


@pytest.mark.parametrize("bad", ["http://192.168.1.10:8443", "https://user:pw@lead.example",
                                 "https://lead.example:8443/?x=1", "https://", "lead example",
                                 "https://lead.example:99999"])
def test_a_lead_address_is_checked_as_fleet_lead_join_checks_it(active, bad):
    apaths, _service, _clock = active
    before = fleet_json(apaths)
    with pytest.raises(admin.Refusal) as err:
        admin.lead_addresses(apaths, None, [LEAD_URL, bad], apply=True)
    assert "fleet lead join --url" in str(err.value)
    assert fleet_json(apaths) == before


def test_lead_addresses_are_refused_where_ambiguous_or_not_on_the_active_lead(
        tmp_path, active):
    apaths, service, _clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    before = fleet_json(apaths)
    # Another lead's address (with or without a trailing slash).
    for taken in (STANDBY_URL, STANDBY_URL + "/"):
        with pytest.raises(admin.Refusal) as err:
            admin.lead_addresses(apaths, None, [LEAD_URL, taken], apply=True)
        assert "another lead's" in str(err.value)
    # None, or too many.
    with pytest.raises(admin.Refusal):
        admin.lead_addresses(apaths, None, [], apply=True)
    with pytest.raises(admin.Refusal) as err:
        admin.lead_addresses(apaths, None, [f"https://192.168.1.{i}:8443" for i in range(9)],
                             apply=True)
    assert "at most 8" in str(err.value)
    # An unknown lead.
    with pytest.raises(admin.Refusal):
        admin.lead_addresses(apaths, "Nowhere", [STANDBY_TWO], apply=True)
    assert fleet_json(apaths) == before
    # On the standby: refused, saying where to run it.
    s_before = fleet_json(spaths)
    with pytest.raises(admin.Refusal) as err:
        admin.lead_addresses(spaths, None, [STANDBY_URL, STANDBY_TWO], apply=True)
    assert "run this on the active lead" in str(err.value)
    assert LEAD_URL in str(err.value)
    assert fleet_json(spaths) == s_before


def test_lead_addresses_at_the_epoch_limit_change_nothing(active):
    apaths, _service, _clock = active
    f = fleet_json(apaths)
    f["lead_list"]["epoch"] = roster.EPOCH_LIMIT
    statefile.write_bytes(apaths.fleet, (json.dumps(f, indent=1) + "\n").encode(), 0o644)
    with pytest.raises(admin.Refusal) as err:
        admin.lead_addresses(apaths, None, [LEAD_URL, STANDBY_TWO], apply=True)
    assert "new lead list" in str(err.value)
    assert fleet_json(apaths) == f


def test_the_admin_command_takes_addresses_comma_separated(active, monkeypatch, capsys):
    apaths, _service, _clock = active
    monkeypatch.setattr(admin, "lead_paths", lambda: apaths)
    assert admin.main(["lead-addresses", f"{LEAD_URL},{STANDBY_TWO}"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["new_urls"] == [LEAD_URL, STANDBY_TWO] and not out["changed"]


# -- what a standby says it knows (staging, v2.61.0, 2026-12-03) ----------------


def test_a_standby_counts_the_probes_from_its_copy_never_from_its_own_registry(
        tmp_path, active):
    """A probe reports the list it holds to the lead it heartbeats: a
    standby's own registry never sees it (it is empty, or frozen at when it
    last led), so its `fleet lead list` once printed '0 of 1' while the
    active lead said '1 of 1'. It counts from its copy of the active lead's
    registry now, at that copy's list and with its time, or says it cannot."""
    apaths, service, clock = active
    _key, resp = enroll(service, apaths)
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    _beat(service, resp, 2)  # the probe takes the list with the standby in it
    on_active = admin.lead_list(apaths)["probes"]
    assert on_active == {"source": "registry", "active": 1, "on_epoch": 1, "epoch": 2,
                         "as_of": None}
    sb = standby_service(spaths)
    # No copy yet: no count, rather than one from a registry that is not the fleet's.
    assert admin.lead_list(spaths)["probes"] == {"source": "none", "active": 0,
                                                 "on_epoch": 0, "epoch": None,
                                                 "as_of": None}
    copy = standby.CopyState()
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, pki.load(spaths),
                      Wsgi(**{LEAD_URL: service}), copy, (STANDBY_URL,))
    assert copy.state == "ok"
    out = admin.lead_list(spaths)
    assert out["probes"] == {"source": "copy", "active": 1, "on_epoch": 1, "epoch": 2,
                             "as_of": copy.taken_at}
    assert out["epoch"] == 2
    # The standby's own registry holds no node at all: the count is the copy's.
    assert [n for n in sb.registry.nodes() if n["state"] == "active"] == []
    # A damaged copy is not counted from.
    spaths.snapshot.write_text("{}")
    assert admin.lead_list(spaths)["probes"]["source"] == "none"


def test_a_standby_says_its_store_is_not_used_never_unreachable(tmp_path, active):
    """A standby's lead service never asks its store (lead.housekeeping):
    the store's own 'unreachable: InfluxDB not asked yet' read as a fault.
    The active lead's store facts are its store's, unchanged."""
    from fakeinflux import FakeInflux
    from leadkit import attach_store
    apaths, service, clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    sb = standby_service(spaths)
    fake = FakeInflux()
    s = attach_store(sb, fake, clock=clock)
    assert s.state == "unreachable" and s.configured
    facts = lead.lead_facts(spaths, sb.ca, sb.registry, s, sb.lead)["store"]
    assert facts["state"] == "not_used" and "standby" in facts["detail"]
    assert "unreachable" not in json.dumps(facts) and fake.calls == []
    mine = attach_store(service, FakeInflux(), clock=clock)
    assert lead.lead_facts(apaths, service.ca, service.registry, mine,
                           service.lead)["store"]["state"] == mine.state == "unreachable"


def _set_fleet(paths, **changes):
    data = fleet_json(paths)
    data.update(changes)
    paths.fleet.write_text(json.dumps(data, indent=1) + "\n")


def _set_role(paths, role, others=None):
    """This lead's role in its roster (and the others', when given)."""
    data = fleet_json(paths)
    for e in data["leads"]:
        if e["lead_id"] == data["lead_id"]:
            e["role"] = role
        elif others is not None:
            e["role"] = others
    paths.fleet.write_text(json.dumps(data, indent=1) + "\n")


def _copy_at(paths, epoch):
    snap = json.loads(paths.snapshot.read_text())
    snap["lead_list"]["epoch"] = epoch
    paths.snapshot.write_text(json.dumps(snap))


NONE = {"source": "none", "active": 0, "on_epoch": 0, "epoch": None, "as_of": None}


def test_a_lead_that_serves_no_probe_never_counts_from_its_own_registry(tmp_path, active):
    """Superseded (an active lead a probe reported replaced) and retired
    leads serve no probe: their registry stopped hearing probes at that
    moment, so neither counts from it. Only the active lead that serves
    does (its role is still 'active' when superseded)."""
    apaths, service, clock = active
    _key, resp = enroll(service, apaths)
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    _beat(service, resp, 2)
    assert admin.lead_list(apaths)["probes"]["source"] == "registry"
    # Superseded: role active in the roster, yet no count from its registry.
    _set_fleet(apaths, superseded={"at": "2027-01-15T08:00:00Z", "epoch": 9,
                                   "lead_id": "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a",
                                   "node_id": NODE})
    out = admin.lead_list(apaths)
    assert [e["role"] for e in out["leads"] if e["this_lead"]] == ["active"]
    assert out["probes"] == NONE
    # Retired: no count from its frozen registry either.
    _set_fleet(apaths, superseded=None, retired_at="2027-01-15T08:00:00Z")
    _set_role(apaths, "retired")
    assert admin.lead_list(apaths)["probes"] == NONE


def test_an_old_copy_is_never_counted_from(tmp_path, active):
    """Nothing deletes lead/snapshot.json: a Pi that copied as a standby,
    then led, then retired or became a standby again keeps that copy. Its
    held list is above the copy's (taking the role publishes a newer one),
    so the copy is not counted from until a new copy at that list."""
    apaths, service, clock = active
    _key, resp = enroll(service, apaths)
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    _beat(service, resp, 2)
    sb = standby_service(spaths)
    copy = standby.CopyState()
    standby.copy_once(spaths, sb.lead, sb.fleet.fleet_id, pki.load(spaths),
                      Wsgi(**{LEAD_URL: service}), copy, (STANDBY_URL,))
    assert admin.lead_list(spaths)["probes"]["source"] == "copy"
    # It led since (its list went to 4), and is a standby again: the copy of epoch 2 is old.
    held = fleet_json(spaths)["lead_list"]
    _set_fleet(spaths, lead_list=dict(held, epoch=4))
    assert admin.lead_list(spaths)["probes"] == NONE
    # Retired after leading, the same old copy: not counted.
    _set_role(spaths, "retired")
    _set_fleet(spaths, retired_at="2027-01-15T08:00:00Z")
    assert admin.lead_list(spaths)["probes"] == NONE
    # Superseded while it led, the same old copy: not counted.
    _set_role(spaths, "active", others="retired")
    _set_fleet(spaths, retired_at=None, superseded={"at": "2027-01-15T08:00:00Z",
                                                    "epoch": 9, "lead_id": "x",
                                                    "node_id": NODE})
    assert admin.lead_list(spaths)["probes"] == NONE
    # A standby again, and its next copy is at the list it holds: counted.
    _set_role(spaths, "standby", others="active")
    _set_fleet(spaths, superseded=None)
    _copy_at(spaths, 4)
    out = admin.lead_list(spaths)["probes"]
    assert out["source"] == "copy" and out["epoch"] == 4 and out["as_of"] == copy.taken_at
    assert out["active"] == 1 and out["on_epoch"] == 0  # the probe held epoch 2 then


@pytest.mark.parametrize("role,superseded,says", [
    ("standby", None, "a standby serves no probe and asks no store; once promoted"),
    ("unlisted", None, "this lead's role is unlisted: it serves no probe and asks no store"),
    ("active", {"at": "2027-01-15T08:00:00Z", "epoch": 9, "lead_id": "x", "node_id": "y"},
     "this lead was replaced (a probe reported a newer lead list from another lead): it "
     "serves no probe and asks no store"),
])
def test_the_store_line_of_each_lead_that_serves_no_probe(tmp_path, active, role,
                                                          superseded, says):
    from fakeinflux import FakeInflux
    from leadkit import attach_store
    apaths, service, clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    sb = standby_service(spaths)
    s = attach_store(sb, FakeInflux(), clock=clock)
    sb.lead.role, sb.lead.superseded = role, superseded
    assert not sb.lead.serving
    facts = lead.lead_facts(spaths, sb.ca, sb.registry, s, sb.lead)["store"]
    assert facts["state"] == "not_used" and facts["detail"].startswith(says)
    # A retired lead asks its store (to delete the tokens it closed): its own state.
    sb.lead.role, sb.lead.superseded = "retired", None
    assert lead.lead_facts(spaths, sb.ca, sb.registry, s, sb.lead)["store"]["state"] \
        == "unreachable"


def test_the_status_file_carries_the_time_fleet_status_says_it_is_as_of(tmp_path, active):
    """`fleet status` says 'as of' the status file's top-level `at`: the
    housekeeping writes it with the lead's facts at each tick."""
    import threading

    from fleet import status
    apaths, service, clock = active
    spaths, *_ = run_join(tmp_path, apaths, service, token(apaths))
    sb = standby_service(spaths)
    stop = threading.Event()
    stop.set()  # one round, then return
    before = __import__("time").time()
    lead.housekeeping({"role": "lead", "state": "serving"}, spaths, sb.ca, sb.lead.lead_id,
                      ["standby.example"], sb.registry, stop, tick=0, lead_state=sb.lead,
                      copy=standby.CopyState())
    written = status.read(spaths.root)
    assert written["at"] >= before and written["lead"]["role"] == "standby"
    assert written["lead"]["epoch"] == sb.lead.endpoints.epoch
