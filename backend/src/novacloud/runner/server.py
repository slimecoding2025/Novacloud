"""The runner: the only component that talks to Docker. Small, token-authenticated, template-only.

Run:  RUNNER_TOKEN=... python -m novacloud.runner.server
"""
import hmac
import ipaddress
import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from novacloud.core.netpolicy import forbidden_address, split_allow, validate_egress_allow
from novacloud.runner import firewall
from novacloud.runner.spec import build_network_args, build_run_args, container_name, network_name, validate_net_ref, validate_ref

TOKEN = os.environ.get("RUNNER_TOKEN", "")
FIREWALL_IMAGE = os.environ.get("RUNNER_FIREWALL_IMAGE", "")  # image with iptables (the runner image itself)
PATH_RE = re.compile(r"^/v1/containers(?:/(?P<ref>[^/]+)(?:/(?P<act>start|stop))?)?$")
NET_PATH_RE = re.compile(r"^/v1/networks(?:/(?P<net>[^/]+))?$")


def docker(*args: str) -> subprocess.CompletedProcess:
    p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, check=False)  # noqa: S603
    if p.returncode != 0 and args[:2] != ("network", "inspect") and args[0] != "inspect":
        print(f"docker {args[0]} {args[1] if len(args) > 1 else ''} failed: {p.stderr.strip()[:300]}", flush=True)  # diagnostics, no secrets
    return p


def status_of(ref: str):
    p = docker("inspect", "-f", "{{.State.Running}}|{{index .Config.Labels \"novacloud.managed\"}}", ref)
    if p.returncode != 0:
        return None
    running, managed = p.stdout.strip().split("|")
    if managed != "true":  # never touch containers we did not create
        return None
    return "running" if running == "true" else "stopped"


def network_managed(name: str) -> bool | None:
    """None = does not exist, False = exists but not ours, True = ours."""
    p = docker("network", "inspect", "-f", "{{index .Labels \"novacloud.managed\"}}", name)
    if p.returncode != 0:
        return None
    return p.stdout.strip() == "true"


RESOLVER_CODE = ("import socket,sys\n"
                 "for i in socket.getaddrinfo(sys.argv[1], None, socket.AF_INET, socket.SOCK_STREAM): print(i[4][0])")


def resolve_host(name: str) -> list[str]:
    """IPv4 A records of `name` as /32 CIDRs. The runner itself sits on an internal network without DNS, so the lookup
    runs in a short-lived helper container (the runner image, default bridge, no capabilities, read-only).
    Answers pointing at the host, link-local/metadata, multicast or any private range are dropped: a hostile or
    rebinding DNS answer must never open internal addresses."""
    if not FIREWALL_IMAGE or not validate_egress_allow([name]) == [name]:
        return []
    p = docker("run", "--rm", "--network", "bridge", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
               "--user", "65534", "--memory", "64m", "--pids-limit", "32", "--label", "novacloud.helper=true",
               FIREWALL_IMAGE, "python", "-c", RESOLVER_CODE, name)
    out: list[str] = []
    for line in p.stdout.split() if p.returncode == 0 else []:
        try:
            a = ipaddress.IPv4Address(line)
        except ValueError:
            continue
        if forbidden_address(a) or a.is_private or f"{a}/32" in out:
            continue
        out.append(f"{a}/32")
    return out[:8]


def effective_rules(allow: list[str]) -> list[str] | None:
    """CIDRs plus every resolved host name; None if any name does not resolve to a usable address."""
    cidrs, names = split_allow(allow)
    rules = list(cidrs)
    for n in names:
        ips = resolve_host(n)
        if not ips:
            return None
        rules += [i for i in ips if i not in rules]
    return rules


def refresh_dns_rules() -> int:
    """Re-resolve host names of every managed egress subnet and sync its chain (no traffic gap). Stateless: the
    allow-list is read back from the network label. Returns the number of subnets updated."""
    if not FIREWALL_IMAGE:
        return 0
    n = 0
    p = docker("network", "ls", "--filter", "label=novacloud.managed=true", "--filter", "label=novacloud.egress_allow",
               "--format", "{{.Name}}")
    for name in p.stdout.split():
        sid = name[len("novacloud-net-"):]
        if not name.startswith("novacloud-net-") or not firewall.ID_RE.match(sid):
            continue
        try:
            raw = docker("network", "inspect", "-f", "{{index .Labels \"novacloud.egress_allow\"}}", name).stdout.strip()
            allow = validate_egress_allow(json.loads(raw))
            if not split_allow(allow)[1]:
                continue  # CIDRs only: nothing to refresh
            rules = effective_rules(allow)
            if rules is not None and firewall.sync(docker, FIREWALL_IMAGE, sid, rules):
                n += 1
        except (ValueError, json.JSONDecodeError):
            continue
    return n


def _refresh_loop(interval: float) -> None:
    stop = threading.Event()
    while not stop.wait(interval):
        try:
            refresh_dns_rules()
        except Exception as e:  # noqa: BLE001 - never let the refresher die
            print(f"dns refresh failed: {type(e).__name__}", flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "novacloud-runner"

    def log_message(self, *a):  # keep tokens/paths out of default stderr noise
        pass

    def _send(self, code: int, body: dict):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self) -> bool:
        got = self.headers.get("Authorization", "")
        return bool(TOKEN) and hmac.compare_digest(got, f"Bearer {TOKEN}")

    def _route(self, method: str):
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        nm = NET_PATH_RE.match(self.path)
        if nm:
            return self._network_route(method, nm.group("net"))
        m = PATH_RE.match(self.path)
        if not m:
            return self._send(404, {"error": "not found"})
        ref, act = m.group("ref"), m.group("act")
        try:
            if method == "POST" and ref is None:
                n = int(self.headers.get("Content-Length", "0"))
                if n > 4096:
                    return self._send(413, {"error": "too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                net = body.get("network") or {}
                if net and network_managed(network_name(str(net.get("subnet_id", "")))) is not True:
                    return self._send(400, {"error": "unknown network"})
                args = build_run_args(str(body.get("instance_id", "")), str(body.get("organization_id", "")),
                                      str(body.get("template", "")),
                                      str(net["subnet_id"]) if net else None, str(net["ip"]) if net else None,
                                      net.get("published_port") if net else None)
                name = container_name(body["instance_id"])
                if status_of(name) is not None:  # idempotent create
                    return self._send(200, {"ref": name})
                p = docker(*args[1:])
                return self._send(200, {"ref": name}) if p.returncode == 0 else self._send(500, {"error": "create failed"})
            ref = validate_ref(ref or "")
            if method == "GET":
                s = status_of(ref)
                return self._send(200 if s else 404, {"status": s})
            if status_of(ref) is None:
                return self._send(404, {"error": "not found"})
            cmd = {"POST/start": ["start"], "POST/stop": ["stop"], "DELETE/": ["rm", "-f"]}.get(f"{method}/{act or ''}")
            if not cmd:
                return self._send(405, {"error": "method not allowed"})
            p = docker(*cmd, ref)
            return self._send(200 if p.returncode == 0 else 500, {"ok": p.returncode == 0})
        except (ValueError, KeyError, json.JSONDecodeError):
            return self._send(400, {"error": "bad request"})

    def _network_route(self, method: str, net_ref: str | None):
        try:
            if method == "POST" and net_ref is None:
                n = int(self.headers.get("Content-Length", "0"))
                if n > 4096:
                    return self._send(413, {"error": "too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                allow = validate_egress_allow(body.get("egress_allow") or [])
                args = build_network_args(str(body.get("subnet_id", "")), str(body.get("cidr", "")), str(body.get("gateway", "")),
                                          body.get("egress") is True, allow)
                name = args[-1]
                if allow and (body.get("egress") is not True or not FIREWALL_IMAGE):
                    return self._send(400, {"error": "egress allow-list needs egress and a firewall image"})
                rules = effective_rules(allow) if allow else []
                if rules is None:
                    return self._send(400, {"error": "a host name in the allow-list does not resolve to a public IPv4 address"})
                state = network_managed(name)
                if state is False:
                    return self._send(409, {"error": "name taken by a foreign network"})
                created = state is not True
                if created:
                    p = docker(*args[1:])
                    if p.returncode != 0:
                        overlap = "overlap" in p.stderr.lower() or "pool" in p.stderr.lower()
                        return self._send(409 if overlap else 500, {"error": "address range unavailable" if overlap else "create failed"})
                if allow:  # (re)apply the allow-list; on failure leave nothing half-configured
                    sid, cidr = str(body["subnet_id"]), str(body["cidr"])
                    if not firewall.apply(docker, FIREWALL_IMAGE, sid, cidr, rules):
                        firewall.remove(docker, FIREWALL_IMAGE, sid, cidr)
                        if created:
                            docker("network", "rm", name)
                        return self._send(500, {"error": "firewall setup failed"})
                return self._send(200, {"name": name})
            if method == "DELETE" and net_ref:
                name = validate_net_ref(net_ref)
                state = network_managed(name)
                if state is not True:  # missing or not ours: never touch
                    return self._send(404, {"error": "not found"})
                if FIREWALL_IMAGE:
                    sid = name[len("novacloud-net-"):]
                    cidr = docker("network", "inspect", "-f", "{{(index .IPAM.Config 0).Subnet}}", name).stdout.strip()
                    if cidr:
                        firewall.remove(docker, FIREWALL_IMAGE, sid, cidr)
                p = docker("network", "rm", name)
                return self._send(200, {"ok": True}) if p.returncode == 0 else self._send(409, {"error": "network in use"})
            return self._send(405, {"error": "method not allowed"})
        except (ValueError, KeyError, json.JSONDecodeError):
            return self._send(400, {"error": "bad request"})

    def do_GET(self): self._route("GET")
    def do_POST(self): self._route("POST")
    def do_DELETE(self): self._route("DELETE")


def main():
    if not TOKEN:
        raise SystemExit("RUNNER_TOKEN is required")
    if FIREWALL_IMAGE:
        threading.Thread(target=_refresh_loop, args=(float(os.environ.get("RUNNER_DNS_REFRESH", "300")),), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("RUNNER_PORT", "8100"))), Handler).serve_forever()  # noqa: S104


if __name__ == "__main__":
    main()
