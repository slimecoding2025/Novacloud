# Changelog

All notable changes are listed here. The project follows [Semantic Versioning](https://semver.org/); while the
major version is 0, minor releases may change behaviour.

## v0.1.0

First tagged release (pre-alpha, no external security review).

### Platform
- Modular monolith: IAM (organizations, roles, sessions, CSRF, shared PostgreSQL rate limiting), hash-chained
  append-only audit log, PostgreSQL job queue with idempotency and reconciliation, compute state machine,
  object storage with quotas, Prometheus metrics and Grafana provisioning.
- Isolated runner: the only component with the Docker socket; template allow-list, hardened container flags,
  argument lists only, no shell.
- React/TypeScript console (overview, instances, jobs, objects, networks, audit, members; light/dark theme).

### Networking
- Subnets are real Docker bridges, internal by default; instances are attached with allocated IPv4 addresses.
- Per-subnet outbound policy (`egress`), optional destination allow-lists of IPv4 CIDRs and DNS host names
  (iptables in `DOCKER-USER` via helper containers; gap-free periodic re-resolution).
- One loopback-only published port per instance on egress subnets; optional Caddy reverse-proxy profile.
- IPv6 is disabled on purpose so it cannot bypass egress rules.

### Quality gates (GitHub Actions)
- ruff, mypy, bandit, pip-audit, pytest on PostgreSQL 16, Alembic upgrade/downgrade, npm typecheck/build/audit,
  gitleaks, hadolint, trivy, compose validation.
- End-to-end test of the full stack on a real Docker daemon and Playwright browser tests.

### Known limitations
See the README ("Known limitations") and `docs/threat-model.md`.
