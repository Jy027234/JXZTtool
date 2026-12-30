"""Bind the private, offline acceptance to the exact commit and annotated tag."""

import argparse
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
DOMAIN = "parsecore/full-release/v1"
PREFIX = "ParseCore-Acceptance: "
COUNTS = {"tests_passed", "tests_skipped", "regression_passed",
          "providers_completed", "providers_skipped"}
CHECKS = ["corpus_verified", "slow", "provider_comparison", "real_218",
          "synthetic_1235", "scan_checkpoints", "cell_review"]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True,
                                   encoding="utf-8", stderr=subprocess.DEVNULL).strip()


def identity(tag, commit):
    with (ROOT / "pyproject.toml").open("rb") as source:
        version = tomllib.load(source)["project"]["version"]
    if not re.fullmatch(r"v" + re.escape(version) + r"(?:-rc\.\d+(?:\.\d+)*)?", tag):
        raise ValueError("unexpected version")
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("unexpected commit")
    return {"domain": DOMAIN, "tag": tag, "commit": commit, "version": version}


def statement(tag, commit, counts):
    if set(counts) != COUNTS or any(type(n) is not int or n < 0 for n in counts.values()):
        raise ValueError("invalid counts")
    if (counts["regression_passed"] != 5 or counts["providers_completed"] < 15
            or counts["tests_passed"] <= 0):
        raise ValueError("incomplete acceptance")
    return json.dumps({**identity(tag, commit), "passed": CHECKS, "counts": counts},
                      sort_keys=True, separators=(",", ":")).encode("ascii")


def encode(data):
    return base64.b64encode(data).decode("ascii")


def decode(data):
    result = base64.b64decode(data, validate=True)
    if encode(result) != data:
        raise ValueError("noncanonical encoding")
    return result


def verify(message, public_key, tag, commit):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    if len(message) > 4096 or not message.startswith(PREFIX):
        raise ValueError("missing acceptance")
    payload, signature = message[len(PREFIX):].split(".")
    data = decode(payload)
    key = serialization.load_der_public_key(decode(public_key))
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("incorrect release key type")
    key.verify(decode(signature), data, ec.ECDSA(hashes.SHA256()))
    counts = json.loads(data)["counts"]
    if data != statement(tag, commit, counts):
        raise ValueError("release mismatch")
    return counts


def verify_tag(tag):
    commit = git("rev-parse", "HEAD")
    identity(tag, commit)
    ref = "refs/tags/" + tag
    if git("cat-file", "-t", ref) != "tag" or git("rev-parse", ref + "^{commit}") != commit:
        raise ValueError("not the checked-out annotated release")
    message = git("for-each-ref", "--format=%(contents)", ref)
    return verify(message, os.environ["PARSECORE_RELEASE_PUBLIC_KEY"], tag, commit)


def ensure_clean(commit):
    if git("rev-parse", "HEAD") != commit or git("status", "--porcelain"):
        raise RuntimeError("candidate must be a clean fixed checkout")


def extended_checks(private, fixture_root):
    """Always run the real sample and generated scan; neither substitutes for the other."""
    import sqlite3
    from contextlib import closing

    bench = ROOT / "tmp/scan-benchmark"
    commands = [
        ("real_218", ["tools/regression_baseline.py", "--fixture-root", str(fixture_root),
                      "check", "--baseline", "var/regression/baseline.portable.cmm-32-48-21.json"]),
        ("generate", ["tools/scan_benchmark.py"]),
        ("synthetic_1235", ["tools/regression_baseline.py", "--fixture-root", str(bench),
                            "check", "--baseline", "var/regression/baseline.synthetic-rc2.json"]),
        ("scan_checkpoints", ["tools/verify_scan.py", "--out", str(private / "qa-1235.json")]),
    ]
    failures = []
    for name, args in commands:
        with (private / (name + ".log")).open("xb") as log:
            result = subprocess.run([sys.executable, *args], cwd=ROOT,
                                    stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            failures.append(name)
        print(name, "failed" if result.returncode else "passed", flush=True)
        if name == "generate" and result.returncode:
            break
    db = (ROOT / "var/parsecore.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db, uri=True)) as con:
        unresolved = 0
        runs = set()
        for rid, raw in con.execute(
            "SELECT r.parse_run_id,b.payload_json FROM parse_runs r JOIN run_blocks b "
            "ON r.parse_run_id=b.parse_run_id WHERE r.doc_id LIKE 'regression:%' "
            "AND r.sealed_at IS NOT NULL AND r.execution_status='succeeded' "
            "AND r.doc_id != 'regression:synthetic-1235.pdf'"
        ):
            runs.add(rid)
            block = json.loads(raw)
            if block.get("type") == "table":
                meta = block["metadata"]
                if (meta.get("ocr_unresolved_cells")
                        or any(n.get("status") == "needs_review" for n in meta.get("native_cell_review", []))
                        or any(line.get("context_candidate") is not None for line in meta.get("lines", []))):
                    unresolved += 1
        pending_items = 0
        for rid, raw in con.execute(
            "SELECT parse_run_id,validation_report_json FROM parse_runs "
            "WHERE doc_id LIKE 'regression:%' AND sealed_at IS NOT NULL AND execution_status='succeeded'"
        ):
            if rid in runs:
                report = json.loads(raw or "{}")
                pending_items += len(report.get("metrics", {}).get("review_items", []))
        print("pending_recognition_items", pending_items, flush=True)
        if len(runs) < 6 or unresolved or pending_items:
            failures.append("cell_review")
        print("real_runs", len(runs), "pending_tables", unresolved, flush=True)
    return failures


def accept(tag, private, fixture_root):
    from tools.release_checks import run_checks

    commit = git("rev-parse", "HEAD")
    identity(tag, commit)
    ensure_clean(commit)
    if (private.is_relative_to(ROOT) or private.is_relative_to(fixture_root)
            or not fixture_root.is_dir() or (ROOT / "var/parsecore.db").exists()
            or (ROOT / "tmp/scan-benchmark").exists()):
        raise ValueError("use a fresh checkout and separate private output")
    private.mkdir(parents=True, exist_ok=False)
    failures = []
    try:
        counts = run_checks(ROOT, private, fixture_root)
    except RuntimeError:
        failures.append("full")
        print("full failed", flush=True)
    failures.extend(extended_checks(private, fixture_root))
    if failures:
        print("Blocked:", ", ".join(failures), flush=True)
        return 1
    ensure_clean(commit)
    data = statement(tag, commit, counts)
    signer = ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(ROOT / "tools/release_key.ps1")]
    signature = subprocess.check_output([*signer, "-Action", "Sign"], input=encode(data) + "\n",
                                        text=True, stderr=subprocess.DEVNULL).strip()
    message = PREFIX + encode(data) + "." + signature
    verify(message, os.environ["PARSECORE_RELEASE_PUBLIC_KEY"], tag, commit)
    with (private / "tag-message.txt").open("x", encoding="ascii") as target:
        target.write(message + "\n")
    print("Signed acceptance for", tag, commit)
    return 0


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    local = sub.add_parser("accept")
    local.add_argument("--fixture-root", type=Path, required=True)
    local.add_argument("--private", type=Path, required=True)
    for command in (local, sub.add_parser("verify")):
        command.add_argument("--tag", required=True)
    args = parser.parse_args()
    try:
        if args.action == "verify":
            print("Verified acceptance", verify_tag(args.tag))
            return 0
        return accept(args.tag, args.private.resolve(), args.fixture_root.resolve())
    except Exception as exc:
        print("Acceptance blocked", type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
