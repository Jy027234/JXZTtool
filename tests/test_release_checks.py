"""Exercise the real report producers with entirely synthetic stage results."""

import contextlib
import io
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tools import corpus_manifest, provider_comparison_report, release_checks, self_check


def test_real_manifest_command_stops_before_self_check_on_empty_corpus(tmp_path, monkeypatch, capsys):
    root, fixtures, private = (tmp_path / name for name in ("source", "fixtures", "private"))
    suites = root / "var" / "regression"
    suites.mkdir(parents=True)
    (suites / "suite.full.json").write_text('{"entries":[]}', encoding="utf-8")
    fixtures.mkdir()
    (root / "tools").mkdir()
    shutil.copyfile(corpus_manifest.__file__, root / "tools" / "corpus_manifest.py")
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "a" * 40)
    with pytest.raises(RuntimeError, match="Full corpus"):
        release_checks.run_checks(root, private, fixtures)
    reports = private / "release-checks"
    assert json.loads((reports / "corpus.json").read_text(encoding="utf-8"))["verified"] is False
    assert not (reports / "self-check.log").exists()
    assert capsys.readouterr() == ("", "")


@pytest.fixture
def run(tmp_path, monkeypatch):
    root, fixtures, private = (tmp_path / name for name in ("source", "fixtures", "private"))
    suites = root / "var" / "regression"
    suites.mkdir(parents=True)
    fixtures.mkdir()
    fixture = fixtures / "sample.txt"
    fixture.write_text("synthetic", encoding="utf-8")
    baseline = {"fixtures": [{"fixture_relative_path": fixture.name, "fixture_name": fixture.name}]}
    (suites / "baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
    entries = [{"name": str(i), "baseline": "baseline.json"} for i in range(5)]
    (suites / "suite.full.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")
    provider_suite = suites / "provider-suite.full.json"
    provider_suite.write_text(json.dumps({"entries": entries}), encoding="utf-8")
    commit = "a" * 40
    monkeypatch.setattr(self_check, "ROOT", root)
    monkeypatch.setattr(self_check, "_git_commit", lambda: commit)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: commit)
    monkeypatch.setattr(provider_comparison_report, "render_markdown", lambda report: "private")
    monkeypatch.setenv("PYTHONPATH", "local-dependencies")
    monkeypatch.setenv("GITHUB_OUTPUT", "must-not-be-used")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k filtered")

    def passed(name, **details):
        return self_check.CheckResult(name, "passed", 0, 0, "", details, [])

    tests = passed("unit_tests", tests_ran=3, tests_passed=2, tests_failed=0, tests_errors=0, skipped=1)
    monkeypatch.setattr(self_check, "_run_unit_tests", lambda: tests)
    monkeypatch.setattr(self_check, "_run_runtime_describe", lambda config: passed("runtime_describe"))
    contracts = passed("payload_contracts", status="passed", summary={
        "schema_count": 1, "payload_count": 1, "failed_schema_count": 0, "failed_payload_count": 0,
    })
    monkeypatch.setattr(self_check, "_run_payload_contract_check", lambda: contracts)
    runs = [{"provider_id": name, "status": "done"} for name in sorted(release_checks._PROVIDERS)]
    runs.append({"provider_id": "optional", "status": "skipped"})
    payload = {
        "suite": str(provider_suite), "fixture_root": str(fixtures),
        "summary": {"sample_count": 5, "provider_run_count": 20, "completed_provider_runs": 15,
                    "failed_provider_runs": 0, "skipped_provider_runs": 5},
        "gate_summary": {"passed": True, "gate": "accept_with_warning",
                         "failed_provider_runs": 0, "skipped_provider_runs": 5},
        "samples": [{"document": str(fixture), "providers": runs}] * 5,
    }

    def stage(name, args, **kwargs):
        if name == "regression_suite":
            return passed(name), "[check] OK: all metrics within budget\n" * 5
        assert name == "provider_comparison_suite"
        return passed(name), json.dumps(payload)

    monkeypatch.setattr(self_check, "_run_subprocess", stage)
    calls = []

    def invoke(mutate=None, fail=None):
        def child(args, *, env, cwd, stdout, stderr, check, stdin):
            name = Path(args[1]).stem
            calls.append((name, args))
            assert cwd == root and check and stderr == subprocess.STDOUT and stdin == subprocess.DEVNULL
            assert env["PYTHONPATH"].split(os.pathsep)[-1] == "local-dependencies"
            assert env["PARSECORE_REGRESSION_FIXTURE_ROOT"] == str(fixtures)
            assert "GITHUB_OUTPUT" not in env and "PYTEST_ADDOPTS" not in env
            stdout.write(b"synthetic-private")
            if fail == name:
                raise subprocess.CalledProcessError(1, ["synthetic-private"])
            main = corpus_manifest.main if name == "corpus_manifest" else self_check.main
            with (
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
                monkeypatch.context() as scope,
            ):
                scope.delenv("GITHUB_OUTPUT", raising=False)
                scope.setenv("PARSECORE_REGRESSION_FIXTURE_ROOT", str(fixtures))
                assert main(args[2:]) == 0
            if mutate and name == "self_check":
                path = Path(args[-1])
                data = json.loads(path.read_text(encoding="utf-8"))
                mutate(data)
                path.write_text(json.dumps(data), encoding="utf-8")

        monkeypatch.setattr(subprocess, "run", child)
        return release_checks.run_checks(root, private, fixtures)

    return invoke, calls, private


def test_full_checks_are_fresh_and_return_only_counts(run, capsys):
    invoke, calls, private = run
    assert invoke() == {
        "tests_passed": 2, "tests_skipped": 1, "regression_passed": 5,
        "providers_completed": 15, "providers_skipped": 5,
    }
    assert [name for name, _ in calls] == ["corpus_manifest", "self_check"]
    assert "--require-verified" in calls[0][1] and calls[0][1][3].endswith("suite.full.json")
    assert calls[1][1][2:5] == ["--profile", "slow", "--require-verified-corpus"]
    assert (private / "release-checks" / "self-check.log").read_bytes() == b"synthetic-private"
    with pytest.raises(RuntimeError):
        invoke()
    assert len(calls) == 2
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("fail", ["corpus_manifest", "self_check"])
def test_child_errors_are_private(run, fail, capsys):
    invoke, _, _ = run
    with pytest.raises(RuntimeError) as error:
        invoke(fail=fail)
    assert "synthetic-private" not in str(error.value)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("change", [
    lambda data: data.update(status="failed"),
    lambda data: data.update(profile="fast"),
    lambda data: data["verification"].update(commit="b" * 40),
    lambda data: data["verification"].update(release_acceptance=False),
    lambda data: data["verification"]["counts"].update(unit_tests_passed=True),
    lambda data: data["verification"]["regression"].update(skip_count=1),
    lambda data: data["verification"]["regression"].update(ok_count=4),
    lambda data: data["checks"].pop(),
    lambda data: data["checks"][0].update(status="skipped"),
    lambda data: data["checks"][0].update(exit_code=1),
    lambda data: data["checks"][-2]["details"]["gate_summary"].update(passed=False),
    lambda data: data["checks"][-2]["details"]["summary"].update(completed_provider_runs=0),
])
def test_report_disagreements_block_release(run, change):
    invoke, _, _ = run
    with pytest.raises(RuntimeError):
        invoke(change)


def test_provider_totals_cannot_hide_missing_required_adapter(run):
    def replace(data):
        path = Path(data["provider_comparison_artifacts"]["json"])
        artifact = json.loads(path.read_text(encoding="utf-8"))
        artifact["samples"][0]["providers"][0]["provider_id"] = "another"
        path.write_text(json.dumps(artifact), encoding="utf-8")

    invoke, _, _ = run
    with pytest.raises(RuntimeError, match="provider comparison"):
        invoke(replace)
