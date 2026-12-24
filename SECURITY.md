# Security Policy & Boundaries (`AnalogCoSim`)

## 1. Always-On Pre-Execution Safety Fence (`backend/safety_fence.py`)

AnalogCoSim embeds a hard-coded pre-execution safety layer for all MCP and agent tool invocations:

| Threat Surface | Enforced Rule (`rule_id`) | Verdict |
| :--- | :--- | :--- |
| Bare SSH command bypass (`ssh`, `ssh.exe`, nested `bash -c "ssh ..."`) | `FENCE_BARE_SSH` | **DENY** |
| Reading/downloading confidential foundry PDK files (`.nxtgrd`, `.proc`, `model.scs`, `/pdk/`) | `FENCE_PDK_CONFIDENTIALITY` | **DENY** |
| Touching SSH credential / server inventory stores (`dsh-ssh.json`, `servers_config.json`, `.ssh/id_*`) | `FENCE_CREDENTIAL_FILE` | **DENY** |
| Force-deleting active Cadence Virtuoso `.cdslck` files (`rm ... .cdslck`) | `FENCE_ACTIVE_CDSLK` | **DENY** |
| Shell probes referencing a PDK directory | `FENCE_PDK_SHELL_APPROVAL` | **ASK_APPROVAL** |

## 2. Network & Air-Gapped Deployment Boundaries

- `acs_server.py` binds to loopback (`127.0.0.1`) by default. Never bind to `0.0.0.0` on untrusted networks without placing an authenticated reverse proxy or SSH port-forwarding tunnel (`ssh -L 8765:127.0.0.1:8765`) in front of it.
- Standalone HTML snapshots (`docs/demo_snapshot.html`) contain only sanitized non-NDA state. Before sharing any exported snapshot or archive externally, run the built-in leak scan in `scripts/verify_public_release.py`.

## 3. Honest Limitations

- No open-source agent wrapper can provide absolute secrecy if a user manually pastes proprietary foundry models into an external cloud LLM prompt. For NDA-sensitive tape-outs, combine AnalogCoSim with restricted host accounts, VPN/bastion access, and on-premise/private LLM endpoints.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories rather than opening a public issue.
