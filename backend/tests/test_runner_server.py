"""Exercises the runner's HTTP handler with a fake `docker` command (no Docker daemon needed)."""
import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from novacloud.runner import server

ID = "123e4567-e89b-12d3-a456-426614174000"
NAME = f"novacloud-{ID}"
TOKEN = "t" * 24


class FakeDocker:
    def __init__(self):
        self.running: dict[str, bool] = {}
        self.unmanaged = {"someone-elses-db", "bridge"}
        self.networks: dict[str, bool] = {}   # name -> managed
        self.overlap = False
        self.calls: list[tuple] = []
        self.jumps = 0
        self.chains: dict[str, list[str]] = {}
        self.labels: dict[str, str] = {}

    def deleted_ok(self) -> bool:
        return True

    def __call__(self, *args):
        self.calls.append(args)
        cmd, ok = args[0], lambda out="": subprocess.CompletedProcess(args, 0, out, "")
        bad = subprocess.CompletedProcess(args, 1, "", "no such container")
        if cmd == "inspect":
            ref = args[-1]
            if ref in self.running:
                return ok(f"{'true' if self.running[ref] else 'false'}|true")
            return ok("true|") if ref in self.unmanaged else bad
        if cmd == "network":
            sub, name = args[1], args[-1]
            if sub == "inspect":
                if name in self.networks and any("egress_allow" in a for a in args):
                    return ok(self.labels.get(name, ""))
                if name in self.networks and any("IPAM" in a for a in args):
                    return ok("10.0.1.0/24")
                if name in self.networks:
                    return ok("true" if self.networks[name] else "")
                return ok("") if name in self.unmanaged else bad
            if sub == "ls":
                return ok("\n".join(n for n in self.networks if n in self.labels))
            if sub == "create":
                for i, a in enumerate(args):
                    if a == "--label" and args[i + 1].startswith("novacloud.egress_allow="):
                        self.labels[name] = args[i + 1].split("=", 1)[1]
                if self.overlap:
                    return subprocess.CompletedProcess(args, 1, "", "Pool overlaps with other one on this address space")
                self.networks[name] = True
                return ok()
            if sub == "rm":
                self.networks.pop(name, None)
                return ok()
        if cmd == "run" and "--rm" in args:  # firewall helper container: a tiny iptables model
            t = list(args[args.index("iptables") + 3:])
            op, chain = t[0], (t[1] if len(t) > 1 else "")
            dest = t[t.index("-d") + 1] if "-d" in t and chain != "DOCKER-USER" else None
            if chain == "DOCKER-USER":
                if op == "-I":
                    self.jumps += 1
                    return ok()
                if op == "-C":
                    return ok() if self.jumps else bad
                if op == "-D":
                    self.jumps -= 1 if self.jumps else 0
                    return ok() if self.jumps >= 0 and self.calls and self.deleted_ok() else bad
            if op == "-N":
                if chain in self.chains:
                    return bad
                self.chains[chain] = []
            elif op == "-F":
                self.chains[chain] = []
            elif op == "-X":
                self.chains.pop(chain, None)
            elif op in ("-A", "-I") and dest and t[-1] == "RETURN":
                self.chains.setdefault(chain, []).append(dest)
            elif op == "-D" and dest:
                if dest not in self.chains.get(chain, []):
                    return bad
                self.chains[chain].remove(dest)
            elif op == "-S":
                if chain not in self.chains:
                    return bad
                return ok("\n".join([f"-N {chain}"] + [f"-A {chain} -d {d} -j RETURN" for d in self.chains[chain]] + [f"-A {chain} -j DROP"]))
            return ok()
        if cmd == "run":
            self.running[args[args.index("--name") + 1]] = True
            return ok()
        ref = args[-1]
        if cmd == "start":
            self.running[ref] = True
        elif cmd == "stop":
            self.running[ref] = False
        elif cmd == "rm":
            self.running.pop(ref, None)
        return ok()


@pytest.fixture
def runner(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(server, "docker", fake)
    monkeypatch.setattr(server, "TOKEN", TOKEN)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(method, path, body=None, token=TOKEN):
        req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    yield call, fake
    httpd.shutdown()


def test_auth_required(runner):
    call, fake = runner
    assert call("GET", f"/v1/containers/{NAME}", token=None)[0] == 401
    assert call("GET", f"/v1/containers/{NAME}", token="wrong")[0] == 401
    assert fake.calls == []  # nothing reaches docker without a valid token


def test_create_is_idempotent_and_hardened(runner):
    call, fake = runner
    body = {"instance_id": ID, "organization_id": ID, "template": "alpine-small"}
    assert call("POST", "/v1/containers", body) == (200, {"ref": NAME})
    assert call("POST", "/v1/containers", body) == (200, {"ref": NAME})
    runs = [c for c in fake.calls if c[0] == "run"]
    assert len(runs) == 1 and "--cap-drop" in runs[0] and "--privileged" not in runs[0]


def test_rejects_unknown_template_and_bad_ids(runner):
    call, fake = runner
    assert call("POST", "/v1/containers", {"instance_id": ID, "organization_id": ID, "template": "ubuntu"})[0] == 400
    assert call("POST", "/v1/containers", {"instance_id": "x; rm -rf /", "organization_id": ID, "template": "alpine-small"})[0] == 400
    assert not [c for c in fake.calls if c[0] == "run"]


def test_lifecycle(runner):
    call, fake = runner
    call("POST", "/v1/containers", {"instance_id": ID, "organization_id": ID, "template": "alpine-small"})
    assert call("GET", f"/v1/containers/{NAME}") == (200, {"status": "running"})
    assert call("POST", f"/v1/containers/{NAME}/stop")[0] == 200
    assert call("GET", f"/v1/containers/{NAME}")[1] == {"status": "stopped"}
    assert call("POST", f"/v1/containers/{NAME}/start")[0] == 200
    assert call("DELETE", f"/v1/containers/{NAME}")[0] == 200
    assert call("GET", f"/v1/containers/{NAME}")[0] == 404


def test_never_touches_foreign_containers(runner):
    call, fake = runner
    assert call("DELETE", "/v1/containers/someone-elses-db")[0] == 400  # not a novacloud-<uuid> reference
    assert not [c for c in fake.calls if c[0] in ("rm", "stop", "start")]
    fake.running["novacloud-" + ID.replace("1", "2")] = True
    other = "novacloud-" + ID.replace("1", "3")
    assert call("DELETE", f"/v1/containers/{other}")[0] == 404  # unknown to docker


SUB = "223e4567-e89b-12d3-a456-426614174000"
NET = f"novacloud-net-{SUB}"


def test_network_create_idempotent_conflict_and_delete(runner):
    call, fake = runner
    body = {"subnet_id": SUB, "cidr": "10.0.1.0/24", "gateway": "10.0.1.1"}
    assert call("POST", "/v1/networks", body) == (200, {"name": NET})
    assert call("POST", "/v1/networks", body) == (200, {"name": NET})
    assert len([c for c in fake.calls if c[:2] == ("network", "create")]) == 1
    assert call("DELETE", f"/v1/networks/{NET}")[0] == 200 and NET not in fake.networks
    fake.overlap = True
    assert call("POST", "/v1/networks", body)[0] == 409


def test_network_rejects_bad_input_and_foreign_networks(runner):
    call, fake = runner
    assert call("POST", "/v1/networks", {"subnet_id": SUB, "cidr": "8.8.8.0/24", "gateway": "8.8.8.1"})[0] == 400
    assert call("DELETE", "/v1/networks/bridge")[0] == 400
    assert not [c for c in fake.calls if c[:2] == ("network", "rm")]


def test_container_needs_an_existing_managed_network(runner):
    call, fake = runner
    body = {"instance_id": ID, "organization_id": ID, "template": "alpine-small", "network": {"subnet_id": SUB, "ip": "10.0.1.5"}}
    assert call("POST", "/v1/containers", body)[0] == 400  # network not created yet
    call("POST", "/v1/networks", {"subnet_id": SUB, "cidr": "10.0.1.0/24", "gateway": "10.0.1.1"})
    assert call("POST", "/v1/containers", body) == (200, {"ref": NAME})
    run = [c for c in fake.calls if c[0] == "run"][0]
    assert NET in run and "10.0.1.5" in run and "none" not in run


def test_egress_flag_controls_internal_and_published_port_is_loopback(runner):
    call, fake = runner
    call("POST", "/v1/networks", {"subnet_id": SUB, "cidr": "10.0.1.0/24", "gateway": "10.0.1.1", "egress": True})
    create = [c for c in fake.calls if c[:2] == ("network", "create")][0]
    assert "--internal" not in create
    body = {"instance_id": ID, "organization_id": ID, "template": "nginx-small",
            "network": {"subnet_id": SUB, "ip": "10.0.1.5", "published_port": 20080}}
    assert call("POST", "/v1/containers", body) == (200, {"ref": NAME})
    run = [c for c in fake.calls if c[0] == "run"][0]
    assert "127.0.0.1:20080:8080" in run
    bad = dict(body, instance_id="b" * 8 + ID[8:], network={"subnet_id": SUB, "ip": "10.0.1.6", "published_port": 80})
    assert call("POST", "/v1/containers", bad)[0] == 400


def test_allowlist_builds_chain_in_helper_containers_and_cleans_up(runner, monkeypatch):
    monkeypatch.setattr(server, "FIREWALL_IMAGE", "novacloud-runner:local")
    call, fake = runner
    code, _ = call("POST", "/v1/networks", {"subnet_id": SUB, "cidr": "10.0.1.0/24", "gateway": "10.0.1.1",
                                            "egress": True, "egress_allow": ["93.184.216.0/24", "1.1.1.1/32"]})
    assert code == 200
    ipt = [c for c in fake.calls if c[0] == "run" and "iptables" in c]
    flat = [" ".join(c[c.index("iptables") + 3:]) for c in ipt]
    ch = "NOVA-" + SUB.replace("-", "")[:20]
    assert f"-A {ch} -d 93.184.216.0/24 -j RETURN" in flat and f"-A {ch} -d 1.1.1.1/32 -j RETURN" in flat
    assert flat.index(f"-A {ch} -j DROP") > flat.index(f"-A {ch} -d 1.1.1.1/32 -j RETURN")
    assert any(f.startswith("-I DOCKER-USER 1 -s 10.0.1.0/24 ! -d 10.0.1.0/24") for f in flat)
    assert all("--network host" in " ".join(c) and "--cap-drop ALL" in " ".join(c) for c in ipt)
    fake.calls.clear()
    assert call("DELETE", f"/v1/networks/{NET}")[0] == 200
    cleanup = [" ".join(c[c.index("iptables") + 3:]) for c in fake.calls if c[0] == "run"]
    assert f"-F {ch}" in cleanup and f"-X {ch}" in cleanup


def test_allowlist_is_validated_and_needs_egress(runner, monkeypatch):
    monkeypatch.setattr(server, "FIREWALL_IMAGE", "novacloud-runner:local")
    call, fake = runner
    base = {"subnet_id": SUB, "cidr": "10.0.1.0/24", "gateway": "10.0.1.1"}
    for allow in (["127.0.0.0/8"], ["169.254.169.254/32"], ["0.0.0.0/0"], ["8.8.8.8; reboot"], ["8.8.8.0/24"] * 20):
        assert call("POST", "/v1/networks", dict(base, egress=True, egress_allow=allow))[0] == 400
    assert call("POST", "/v1/networks", dict(base, egress=False, egress_allow=["8.8.8.0/24"]))[0] == 400
    assert not [c for c in fake.calls if c[:2] == ("network", "create")]


def test_hostname_allowlist_resolves_filters_and_refreshes(runner, monkeypatch):
    monkeypatch.setattr(server, "FIREWALL_IMAGE", "novacloud-runner:local")
    answers = {"api.example.com": ["93.184.216.34", "10.0.0.5", "169.254.169.254", "127.0.0.1"]}
    def getaddrinfo(n, *a, **k):
        if n not in answers:
            raise OSError("no such host")
        return [(2, 1, 6, "", (ip, 0)) for ip in answers[n]]
    import types
    monkeypatch.setattr(server, "socket", types.SimpleNamespace(getaddrinfo=getaddrinfo, AF_INET=2, SOCK_STREAM=1))
    call, fake = runner
    body = {"subnet_id": SUB, "cidr": "10.0.1.0/24", "gateway": "10.0.1.1", "egress": True,
            "egress_allow": ["API.example.com.", "1.1.1.1/32"]}
    assert call("POST", "/v1/networks", body)[0] == 200
    ch = "NOVA-" + SUB.replace("-", "")[:20]
    assert sorted(fake.chains[ch]) == ["1.1.1.1/32", "93.184.216.34/32"]  # private/metadata/loopback answers dropped
    assert fake.labels[f"novacloud-net-{SUB}"] == '["api.example.com","1.1.1.1/32"]'
    answers["api.example.com"] = ["93.184.216.99"]  # the service moved
    assert server.refresh_dns_rules() == 1
    assert sorted(fake.chains[ch]) == ["1.1.1.1/32", "93.184.216.99/32"]
    answers.pop("api.example.com")  # resolver failure: keep the last known rules instead of dropping everything
    assert server.refresh_dns_rules() == 0
    assert sorted(fake.chains[ch]) == ["1.1.1.1/32", "93.184.216.99/32"]
    bad = dict(body, subnet_id="b" * 8 + SUB[8:], egress_allow=["nope.example.org"])
    assert call("POST", "/v1/networks", bad)[0] == 400


def test_host_names_are_validated():
    from novacloud.core.netpolicy import validate_egress_allow
    assert validate_egress_allow(["Example.COM.", "1.1.1.1/32", "example.com"]) == ["example.com", "1.1.1.1/32"]
    for bad in (["localhost"], ["a_b.example.com"], ["*.example.com"], ["1.2.3"], ["http://x.com"], ["x.com/path"],
                ["169.254.169.254"], ["10.0.0.1/8"], ["-a.example.com"]):
        with pytest.raises(ValueError):
            validate_egress_allow(bad)
