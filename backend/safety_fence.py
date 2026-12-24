#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
safety_fence.py — Always-On Pre-Execution Security & NDA Red-Line Fence for AnalogCoSim.

Enforces deterministic, non-overridable guardrails before any agent tool action:
  1. No bare `ssh` command bypass in shell calls (must use managed host aliases).
  2. No reading/downloading foundry NDA PDK model cards, rule decks, or SSH credential stores.
  3. No destructive deletion of active Cadence Virtuoso `.cdslck` lock files.
  4. Recursive repository NDA / personal-fingerprint leak scanner for safe open-source release.

Zero third-party dependencies (100% Python 3 stdlib).
"""
from __future__ import annotations

import pathlib
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Bare ssh command token (case-insensitive, catches ssh, ssh.exe, /usr/bin/ssh, bash -c "ssh ...")
# Deliberately does NOT trip on dsh-ssh, ssh-keygen, sshpass, ssh_exec, or foo.ssh.
_BARE_SSH_RE = re.compile(
    r"(?:^|(?<=[^A-Za-z0-9_.\-]))(?:(?:[A-Za-z]:)?(?:[/\\][^/\\\s'\"]+)*[/\\])?ssh(?:\.exe)?(?=$|[\s'\";|&)])",
    re.IGNORECASE,
)

# Protected credential / server config files that an agent must never read, upload, or print
_CRED_FILE_RE = re.compile(
    r"(dsh-ssh\.json|servers_config\.json|\.ssh[/\\]id_[A-Za-z0-9_.-]+|authorized_keys|known_hosts|credentials\.json)",
    re.IGNORECASE,
)

# Foundry NDA PDK path markers (read/download/exfiltration blocked)
_PDK_SECRET_RE = re.compile(
    r"(\.nxtgrd|\.proc\b|calibre[/\\](?:drc|lvs)|model\.scs\b|models?[/\\].*\.scs\b|[/\\]pdk(?:_|$|[/\\])|foundry_nda)",
    re.IGNORECASE,
)

# Active Virtuoso .cdslck force-deletion guard
_CDSLK_DELETE_RE = re.compile(
    r"(?:^|[\s;&|])(?:rm|del|erase|remove-item|unlink|rmdir)\b[^\n;]*\.cdslck\b",
    re.IGNORECASE,
)

# Shell-like tool names subject to command inspection
SHELL_TOOLS = {"bash", "pwsh", "powershell", "shell", "local_exec", "ssh_exec", "run_command"}
FILE_READ_TOOLS = {"read", "read_file", "ssh_download", "ssh_upload", "cat", "open_file"}


def check_tool_call_safety(
    tool_name: str,
    args: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Evaluate an agent tool invocation against AnalogCoSim's always-on red lines.
    Returns:
      {
        "allowed": bool,
        "verdict": "ALLOW" | "DENY" | "ASK_APPROVAL",
        "rule_id": str,
        "reason": str,
      }
    """
    t = str(tool_name or "").strip().lower()
    payload = args or {}

    # Flatten string arguments for inspection
    cmd_text = " ".join(
        str(payload.get(k, ""))
        for k in ("command", "cmd", "CommandLine", "script")
        if payload.get(k) is not None
    )
    path_texts = [
        str(payload.get(k, ""))
        for k in ("path", "file_path", "Path", "remotePath", "localPath", "spf_path", "gds_path", "s2p_path")
        if payload.get(k) is not None
    ]
    all_text = " ".join([cmd_text] + path_texts)

    # Rule 1: Never touch SSH credential / host-inventory files in ANY tool
    m_cred = _CRED_FILE_RE.search(all_text)
    if m_cred:
        return {
            "allowed": False,
            "verdict": "DENY",
            "rule_id": "FENCE_CREDENTIAL_FILE",
            "reason": f"Blocked access to protected credential/config file token '{m_cred.group(0)}'. Use managed host aliases instead.",
        }

    # Rule 2: Never force-delete active Virtuoso .cdslck lock files
    if _CDSLK_DELETE_RE.search(cmd_text):
        return {
            "allowed": False,
            "verdict": "DENY",
            "rule_id": "FENCE_ACTIVE_CDSLK",
            "reason": "Blocked force-deletion of Cadence Virtuoso '.cdslck' lock file. Write to a parallel cell/view instead of breaking live GUI locks.",
        }

    # Rule 3: No bare `ssh` bypass in local shell commands
    if t in (SHELL_TOOLS - {"ssh_exec"}) and _BARE_SSH_RE.search(cmd_text):
        return {
            "allowed": False,
            "verdict": "DENY",
            "rule_id": "FENCE_BARE_SSH",
            "reason": "Blocked bare 'ssh' invocation in shell tool. Route remote execution through AnalogCoSim's managed RemoteConnector or dsh-ssh alias.",
        }

    # Rule 4: Block direct reading / exfiltrating confidential foundry PDK files
    if t in FILE_READ_TOOLS or t == "local_exec":
        for txt in path_texts + ([cmd_text] if t == "local_exec" else []):
            m_pdk = _PDK_SECRET_RE.search(txt)
            if m_pdk:
                return {
                    "allowed": False,
                    "verdict": "DENY",
                    "rule_id": "FENCE_PDK_CONFIDENTIALITY",
                    "reason": f"Blocked reading/downloading protected PDK asset matching '{m_pdk.group(0)}'. Only include model section names or sanitized simulation outputs.",
                }

    # Rule 5: Shell commands touching PDK paths require explicit human one-shot approval
    if t in SHELL_TOOLS and _PDK_SECRET_RE.search(cmd_text):
        return {
            "allowed": False,
            "verdict": "ASK_APPROVAL",
            "rule_id": "FENCE_PDK_SHELL_APPROVAL",
            "reason": "Shell command references a PDK path; requires explicit one-shot human approval to ensure model cards are not printed into LLM context.",
        }

    return {
        "allowed": True,
        "verdict": "ALLOW",
        "rule_id": "PASS",
        "reason": "Passed all AnalogCoSim always-on safety red lines.",
    }


def scan_directory_for_leaks(
    root_dir: pathlib.Path,
    forbidden_regexes: Sequence[Tuple[str, str]],
    skip_suffixes: Sequence[str] = (".png", ".jpg", ".jpeg", ".gif", ".gds", ".zip", ".pyc", ".mp4"),
) -> Dict[str, Any]:
    """Scan all text files under root_dir for NDA or personal-information leaks."""
    root = pathlib.Path(root_dir)
    compiled = [(re.compile(pat, re.IGNORECASE), label) for pat, label in forbidden_regexes]
    skip_set = {s.lower() for s in skip_suffixes}
    scanned = 0
    leaks: List[Dict[str, str]] = []

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if any(part in (".git", "__pycache__") for part in p.parts):
            continue
        if p.suffix.lower() in skip_set:
            continue
        scanned += 1
        txt = p.read_text(encoding="utf-8", errors="ignore")
        rel = p.relative_to(root).as_posix()
        for rx, label in compiled:
            m = rx.search(txt)
            if m:
                leaks.append({"file": rel, "rule": label, "match": m.group(0)})

    return {
        "ok": len(leaks) == 0,
        "files_scanned": scanned,
        "leak_count": len(leaks),
        "leaks": leaks,
    }
