"""Execute the original Full release checks in an approved offline worktree."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_FULL_COUNT = 5
_PROVIDERS = {"docling-local", "pdf-text", "pymupdf4llm-local"}
_CHECKS = {
    "unit_tests", "runtime_describe", "payload_contracts", "corpus_manifest",
    "regression_suite", "provider_comparison_suite", "release_acceptance",
}


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("inconsistent gate evidence")


def _count(data: dict, field: str) -> int:
    value = data[field]
    _require(type(value) is int and value >= 0)
    return value


def _read(path: Path) -> dict:
    _require(not path.is_symlink())
    return json.loads(path.read_text(encoding="utf-8"))


def _manifest(data: dict, suite: Path, fixture_root: Path) -> None:
    _require(data["suite"] == str(suite) and data["status"] == "verified")
    _require(data["verified"] is True and data["available"] is True)
    totals = data["totals"]
    _require(_count(totals, "selected_entries") == _count(totals, "verified_entries") == _FULL_COUNT)
    _require(_count(totals, "skipped_entries") == 0)
    selected = [item for item in data["entries"] if not item["disabled"]]
    _require(len(selected) == _FULL_COUNT)
    fixtures = 0
    for entry in selected:
        _require(entry["status"] == "verified" and not entry["skipped"] and entry["fixtures"])
        for fixture in entry["fixtures"]:
            _require(fixture["status"] == "verified" and fixture["hash_verified"] is True)
            _require(Path(fixture["resolved"]).resolve().is_relative_to(fixture_root))
            fixtures += 1
    _require(_count(totals, "fixtures") == _count(totals, "verified_fixtures") == fixtures)


def _providers(data: dict, details: dict, suite: Path, fixture_root: Path) -> tuple[int, int]:
    _require(data["suite"] == str(suite) and data["fixture_root"] == str(fixture_root))
    gate, summary = data["gate_summary"], data["summary"]
    _require(gate == details["gate_summary"] and summary == details["summary"])
    _require(gate["passed"] is True and gate["gate"] in {"accept", "accept_with_warning"})
    _require(_count(summary, "sample_count") == len(data["samples"]) == _FULL_COUNT)
    completed = skipped = 0
    for sample in data["samples"]:
        _require(Path(sample["document"]).resolve().is_relative_to(fixture_root))
        runs = sample["providers"]
        by_id = {run["provider_id"]: run["status"] for run in runs}
        _require(len(by_id) == len(runs) and set(by_id.values()) <= {"done", "skipped"})
        _require(all(by_id.get(name) == "done" for name in _PROVIDERS))
        completed += sum(status == "done" for status in by_id.values())
        skipped += sum(status == "skipped" for status in by_id.values())
    _require(_count(summary, "provider_run_count") == completed + skipped)
    _require(_count(summary, "completed_provider_runs") == completed)
    _require(_count(summary, "skipped_provider_runs") == _count(gate, "skipped_provider_runs") == skipped)
    _require(_count(summary, "failed_provider_runs") == _count(gate, "failed_provider_runs") == 0)
    return completed, skipped


def _verify(data: dict, corpus: dict, commit: str) -> tuple[int, int, dict]:
    _require(data["status"] == "ok" and data["profile"] == "full" and data["suite"] == corpus["suite"])
    checks = {item["name"]: item for item in data["checks"]}
    _require(checks.keys() == _CHECKS and len(data["checks"]) == len(checks))
    for name, item in checks.items():
        # The in-process manifest has no subprocess exit code.
        _require(item["status"] == "passed")
        if name == "corpus_manifest":
            _require(item["exit_code"] is None)
        else:
            _require(_count(item, "exit_code") == 0)
    _require(checks["corpus_manifest"]["details"] == {**corpus, "require_verified_corpus": True})
    verification = data["verification"]
    _require(verification["status"] == "verified" and verification["commit"] == commit)
    _require(all(verification[key] is True for key in ("enforced", "verified", "release_acceptance")))
    _require(verification["reasons"] == [] and verification["suite"] == corpus["suite"])
    _require(verification["corpus"]["totals"] == corpus["totals"])
    _require(verification["corpus"]["suite_sha256"] == corpus["suite_sha256"])
    counts = verification["counts"]
    regression = verification["regression"]
    _require(regression["ran"] is True and regression["skipped"] is False and regression["status"] == "passed")
    details = checks["regression_suite"]["details"]
    _require(details["require_verified_corpus"] is True and details["corpus_unverified"] is False)
    for key, expected in (("ok_count", _FULL_COUNT), ("skip_count", 0)):
        _require(_count(details, key) == _count(regression, key) == _count(counts, "regression_" + key) == expected)
    contracts = checks["payload_contracts"]["details"]
    _require(contracts["status"] == "passed")
    for kind in ("schema", "payload"):
        _require(_count(contracts["summary"], kind + "_count") > 0)
        _require(_count(contracts["summary"], "failed_" + kind + "_count") == 0)
    tests = checks["unit_tests"]["details"]
    passed, skipped = _count(tests, "tests_passed"), _count(tests, "skipped")
    _require(passed > 0 and _count(tests, "tests_ran") == passed + skipped)
    _require(_count(tests, "tests_failed") == _count(tests, "tests_errors") == 0)
    for key in ("passed", "skipped", "failed", "errors", "ran"):
        _require(_count(counts, "unit_tests_" + key) == tests["skipped" if key == "skipped" else "tests_" + key])
    return passed, skipped, checks["provider_comparison_suite"]["details"]


def run_checks(root: Path, private: Path, fixture_root: Path) -> dict[str, int]:
    """Return aggregate counts only. The caller provisions an isolated clean worktree and read-only corpus."""
    stage = "setup"
    try:
        root, fixture_root = root.resolve(strict=True), fixture_root.resolve(strict=True)
        out = private.resolve() / "release-checks"
        _require(fixture_root.is_dir() and not out.is_relative_to(root) and not out.is_relative_to(fixture_root))
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
        env = os.environ.copy()
        for key in ("GITHUB_OUTPUT", "GITHUB_SHA", "PARSECORE_BUILD_COMMIT", "PYTEST_ADDOPTS",
                    "PARSECORE_TEST_POSTGRES_URL", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            env.pop(key, None)
        env["PARSECORE_REGRESSION_FIXTURE_ROOT"] = str(fixture_root)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(root / "src"), str(root), env.get("PYTHONPATH"))))
        commit = subprocess.check_output(
            ["git", "rev-parse", "--verify", "HEAD"], cwd=root, env=env, stderr=subprocess.DEVNULL, text=True,
        ).strip()
        _require(bool(commit))
        suites = root / "var" / "regression"
        suite = suites / "suite.full.json"
        provider_suite = suites / "provider-suite.full.json"

        def execute(tool: str, name: str, *args: str) -> dict:
            target = out / (name + ".json")
            _require(not target.exists())
            with (out / (name + ".log")).open("xb") as log:
                subprocess.run(
                    [sys.executable, "tools/" + tool + ".py", *args, "--out", str(target)],
                    cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, check=True,
                )
            return _read(target)

        stage = "Full corpus"
        corpus = execute("corpus_manifest", "corpus", "--suite", str(suite), "--require-verified")
        _manifest(corpus, suite, fixture_root)
        stage = "Full self-check"
        report = execute("self_check", "self-check", "--profile", "slow", "--require-verified-corpus")
        passed, skipped, details = _verify(report, corpus, commit)
        stage = "Full provider comparison"
        artifact = out / "provider-comparison.full.json"
        _require(details["report_json"] == report["provider_comparison_artifacts"]["json"] == str(artifact))
        completed, optional = _providers(_read(artifact), details, provider_suite, fixture_root)
        return {
            "tests_passed": passed, "tests_skipped": skipped, "regression_passed": _FULL_COUNT,
            "providers_completed": completed, "providers_skipped": optional,
        }
    except Exception:
        # Never include child output, document paths or parser exceptions in signing/CI output.
        raise RuntimeError(f"Release checks failed at {stage}. Inspect the private reports locally.") from None
