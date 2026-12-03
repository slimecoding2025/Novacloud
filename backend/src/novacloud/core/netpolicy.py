"""Validation of per-subnet egress allow-lists, shared by the API and the runner (stdlib only).

An entry is either an IPv4 CIDR or a DNS host name. Host names are resolved by the runner (A records only) and
refreshed periodically; wildcards are not supported."""
import ipaddress
import re

MAX_ALLOW = 16
HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")


def forbidden_address(net: "ipaddress.IPv4Network | ipaddress.IPv4Address") -> bool:
    """Addresses an allow-list may never open: the host itself, cloud metadata, multicast, 'everything'."""
    n = net if isinstance(net, ipaddress.IPv4Network) else ipaddress.IPv4Network(net)
    return (n.prefixlen == 0 or n.is_loopback or n.is_link_local or n.is_multicast or n.is_unspecified
            or n.is_reserved)


def validate_egress_allow(items: object) -> list[str]:
    """Return a normalised, de-duplicated list of CIDRs / lowercase host names, or raise ValueError."""
    if not isinstance(items, (list, tuple)) or len(items) > MAX_ALLOW:
        raise ValueError(f"egress_allow must be a list of at most {MAX_ALLOW} entries")
    out: list[str] = []
    for raw in items:
        if not isinstance(raw, str) or len(raw) > 253:
            raise ValueError("invalid egress entry")
        entry = raw.strip().lower().rstrip(".")
        if entry and entry[0].isdigit() and "/" in entry or re.fullmatch(r"[0-9.]+(/[0-9]+)?", entry):
            net = ipaddress.IPv4Network(entry, strict=True)
            if forbidden_address(net):
                raise ValueError(f"egress CIDR not allowed: {net}")
            entry = str(net)
        elif not HOST_RE.match(entry):
            raise ValueError("egress entry must be an IPv4 CIDR or a host name")
        if entry not in out:
            out.append(entry)
    return out


def split_allow(items: list[str]) -> tuple[list[str], list[str]]:
    """(CIDRs, host names) of an already validated list."""
    cidrs = [i for i in items if re.fullmatch(r"[0-9.]+(/[0-9]+)?", i)]
    return cidrs, [i for i in items if i not in cidrs]
