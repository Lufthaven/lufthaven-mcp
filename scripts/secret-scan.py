#!/usr/bin/env python3
"""Find leaked keys in a git repo's whole history, or in any folder (an app build).

Our own scanner, standard library only. It never prints a secret: each hit shows the
rule, where it is, the first 4 characters, its length and a fingerprint. Put a
fingerprint in `.secret-scan-allow` (one per line, `#` comments) to accept a known
false positive.

  secret-scan.py git [REPO]          every blob ever committed on any ref
  secret-scan.py git [REPO] --diff BASE   only blobs added since BASE (for CI)
  secret-scan.py path DIR            every file under DIR, binaries included

Exit 1 when anything not allowed is found.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import threading

MAX_BLOB = 4_000_000

# (rule, severity, regex). Severity "high" = a working credential if real.
RULES: list[tuple[str, str, re.Pattern[bytes]]] = [
    ("aws-access-key-id", "high", re.compile(rb"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    ("aws-secret-key", "high", re.compile(rb"(?i)aws.{0,20}(?:secret|private).{0,20}['\"=:\s]([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+])")),
    ("private-key", "high", re.compile(rb"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----")),
    ("stripe-live-key", "high", re.compile(rb"\b(?:sk|rk)_live_[0-9A-Za-z]{20,}")),
    ("github-token", "high", re.compile(rb"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{60,}")),
    ("slack-token", "high", re.compile(rb"\bxox[abposr]-[0-9A-Za-z-]{10,}")),
    ("slack-webhook", "high", re.compile(rb"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{20,}")),
    ("anthropic-key", "high", re.compile(rb"\bsk-ant-(?:api|admin)\d{2}-[A-Za-z0-9_-]{40,}")),
    ("openai-key", "high", re.compile(rb"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}T3BlbkFJ[A-Za-z0-9_-]{20,}")),
    ("xai-key", "high", re.compile(rb"\bxai-[A-Za-z0-9]{70,}")),
    ("supabase-secret-key", "high", re.compile(rb"\bsb_secret_[A-Za-z0-9_-]{20,}")),
    ("google-api-key", "medium", re.compile(rb"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("google-oauth-secret", "high", re.compile(rb"\bGOCSPX-[A-Za-z0-9_-]{28}\b")),
    ("gcp-service-account", "high", re.compile(rb"\"type\"\s*:\s*\"service_account\"")),
    ("sendgrid-key", "high", re.compile(rb"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b")),
    ("twilio-key", "high", re.compile(rb"\bSK[0-9a-f]{32}\b")),
    ("sentry-token", "high", re.compile(rb"\bsntry[su]_[A-Za-z0-9_=+/.-]{40,}")),
    ("posthog-personal-key", "high", re.compile(rb"\bphx_[A-Za-z0-9]{30,}")),
    ("resend-key", "high", re.compile(rb"\bre_[A-Za-z0-9]{8}_[A-Za-z0-9]{20,}")),
    ("npm-token", "high", re.compile(rb"\bnpm_[A-Za-z0-9]{36}\b")),
    ("cloudflare-token", "high", re.compile(rb"(?i)(?:cloudflare|cf)_?(?:api)?_?(?:token|key)\s*[=:]\s*['\"]?([A-Za-z0-9_-]{40})\b")),
    ("db-url-with-password", "high", re.compile(rb"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss)://[^:/\s'\"@]+:([^@\s'\"/]{6,})@[^\s'\"]+")),
    ("jwt", "check", re.compile(rb"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("generic-secret-assignment", "low", re.compile(
        rb"(?i)\b[A-Z0-9_]*(?:SECRET|PASSWORD|PASSWD|API_?KEY|ACCESS_?KEY|AUTH_?TOKEN|PRIVATE_?KEY)[A-Z0-9_]*\s*[=:]\s*['\"]([^'\"\s$<>{}]{16,})['\"]")),
]

# Values that look like keys but are placeholders.
PLACEHOLDER = re.compile(
    rb"(?i)example|placeholder|your[_-]|xxxx|dummy|changeme|redacted|<|\*\*\*|0000000000|test_|fake|sample|unit[-_]?test"
    rb"|^(?:password|passw0rd|pass|secret|postgres|root|admin|local)$|^arn:aws|^\$\{|^process\.env"
    # Keys made to ship inside apps and web pages: PostHog project, Stripe and Supabase publishable, RevenueCat.
    rb"|^(?:phc_|pk_live_|pk_test_|sb_publishable_|appl_|goog_)")
# An environment variable's name ("HERCULES_APNS_CONFIGURATION"), not its value.
ENV_NAME = re.compile(rb"[A-Z][A-Z0-9_]+")
LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Package.resolved", "Podfile.lock", "go.sum", "Cargo.lock")


def fingerprint(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()[:16]


def jwt_role(token: bytes) -> str | None:
    """Supabase anon keys are public on purpose; service_role keys are not."""
    try:
        part = token.split(b".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + b"=" * (-len(part) % 4)))
    except Exception:
        return None
    role = payload.get("role") if isinstance(payload, dict) else None
    return str(role) if role else None


def scan_bytes(data: bytes, where: str, allow: set[str]) -> list[dict]:
    hits = []
    for rule, severity, pattern in RULES:
        for match in pattern.finditer(data):
            value = match.group(match.lastindex or 0)
            if PLACEHOLDER.search(value) or (rule != "private-key" and len(set(value)) < 6):
                continue
            if rule == "jwt":
                role = jwt_role(value)
                if role in ("service_role", "supabase_admin", "admin"):
                    severity = "high"
                elif role is None or role in ("anon", "authenticated"):
                    continue
                else:
                    severity = "medium"
            if rule == "generic-secret-assignment" and (where.endswith(LOCKFILES) or ENV_NAME.fullmatch(value)):
                continue
            fp = fingerprint(value)
            if fp in allow:
                continue
            line = data.count(b"\n", 0, match.start()) + 1
            hits.append({
                "rule": rule, "severity": severity, "where": where, "line": line,
                "preview": value[:4].decode("latin-1") + "…", "length": len(value), "fingerprint": fp,
            })
    return hits


def load_allow(root: str) -> set[str]:
    path = os.path.join(root, ".secret-scan-allow")
    if not os.path.exists(path):
        return set()
    with open(path) as handle:
        return {line.split("#")[0].strip() for line in handle if line.split("#")[0].strip()}


def git(repo: str, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if result.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def scan_git(repo: str, base: str | None) -> list[dict]:
    allow = load_allow(repo)
    revs = ["--all"] if base is None else [f"{base}..HEAD"]
    listing = git(repo, "rev-list", "--objects", *revs).decode("utf-8", "replace").splitlines()
    paths: dict[str, str] = {}
    for row in listing:
        sha, _, path = row.partition(" ")
        if path and sha not in paths:
            paths[sha] = path
    if base is not None:
        # Only blobs this branch added, not every blob the old commits already had.
        old = set(git(repo, "rev-list", "--objects", base).decode().split())
        paths = {sha: path for sha, path in paths.items() if sha not in old}
    if not paths:
        return []
    check = subprocess.run(["git", "-C", repo, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
                           input="\n".join(paths).encode(), capture_output=True, check=True).stdout.decode().splitlines()
    blobs = [row.split()[0] for row in check if row.split()[1:2] == ["blob"] and int(row.split()[2]) <= MAX_BLOB]
    hits: list[dict] = []
    proc = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdin and proc.stdout
    # Feed git from a thread: a big repo's object list fills the pipe before we read any output.
    def feed() -> None:
        proc.stdin.write(("\n".join(blobs) + "\n").encode())
        proc.stdin.close()
    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    for sha in blobs:
        header = proc.stdout.readline().split()
        size = int(header[2])
        data = proc.stdout.read(size)
        proc.stdout.read(1)
        # Images, archives and other binaries: keys are committed as text. (`path` mode still reads
        # binaries, for app builds.)
        if b"\0" in data[:8000]:
            continue
        for hit in scan_bytes(data, paths[sha], allow):
            hit["blob"] = sha
            hits.append(hit)
    proc.wait()
    head = git(repo, "ls-tree", "-r", "HEAD").decode() if base is None else ""
    # One pass over history: the oldest commit that wrote each blob a hit came from.
    wanted = {hit["blob"] for hit in hits}
    first: dict[str, str] = {}
    if wanted:
        revs_log = ["--all"] if base is None else [f"{base}..HEAD"]
        current = "?"
        log = subprocess.Popen(["git", "-C", repo, "log", *revs_log, "--format=C %H %cs", "--raw", "--no-abbrev", "--no-renames"],
                               stdout=subprocess.PIPE, text=True, errors="replace")
        assert log.stdout
        for line in log.stdout:
            if line.startswith("C "):
                sha, _, day = line[2:].strip().partition(" ")
                current = f"{sha[:9]} {day}"
            elif line.startswith(":"):
                blob = line.split()[3]
                if blob in wanted:
                    first[blob] = current  # log is newest first, so the last write seen is the oldest
        log.wait()
    for hit in hits:
        hit["first_commit"] = first.get(hit["blob"], "?")
        hit["in_head"] = hit["blob"] in head if base is None else True
    return hits


def scan_path(root: str) -> list[dict]:
    allow = load_allow(root)
    hits: list[dict] = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
        for name in files:
            full = os.path.join(folder, name)
            try:
                if os.path.islink(full) or os.path.getsize(full) > 200_000_000:
                    continue
                with open(full, "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            hits.extend(scan_bytes(data, os.path.relpath(full, root), allow))
    return hits


def main() -> int:
    args = sys.argv[1:]
    as_json = "--json" in args
    args = [a for a in args if a != "--json"]
    if not args or args[0] not in ("git", "path"):
        print(__doc__)
        return 2
    mode, rest = args[0], args[1:]
    base = None
    if "--diff" in rest:
        base = rest[rest.index("--diff") + 1]
        rest = [a for a in rest if a not in ("--diff", base)]
    target = rest[0] if rest else "."
    hits = scan_git(target, base) if mode == "git" else scan_path(target)
    order = {"high": 0, "medium": 1, "low": 2}
    hits.sort(key=lambda h: (order.get(h["severity"], 3), h["where"]))
    if as_json:
        print(json.dumps(hits, indent=1))
    else:
        for h in hits:
            extra = f"  first {h['first_commit']}{'  STILL IN HEAD' if h.get('in_head') else ''}" if "first_commit" in h else ""
            print(f"{h['severity']:6} {h['rule']:26} {h['where']}:{h['line']}  {h['preview']} len={h['length']} fp={h['fingerprint']}{extra}")
        print(f"{len(hits)} finding(s) in {target}", file=sys.stderr)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
