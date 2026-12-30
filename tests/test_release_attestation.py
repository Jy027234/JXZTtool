"""Exercise the exact tag verifier with disposable, synthetic evidence."""
import json
import os
import subprocess
from unittest.mock import patch

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from tools import release_attestation as release


# On Windows, restoring os.environ through patch.dict in another test can
# delete inherited empty values while keeping their numbered Git keys.
# Preserve just the empty entries from collection for the disposable repo.
_EMPTY_GIT_VALUES = {k: "" for k, v in os.environ.items()
                     if k.startswith("GIT_CONFIG_VALUE_") and v == ""}


COUNTS = dict(tests_passed=1, tests_skipped=0, regression_passed=5,
              providers_completed=15, providers_skipped=15)


def pair():
    key = ec.generate_private_key(ec.SECP256R1())
    public = release.encode(key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))
    return key, public


def sign(key, data):
    signature = key.sign(data, ec.ECDSA(hashes.SHA256()))
    return release.PREFIX + release.encode(data) + "." + release.encode(signature)


def test_annotation_binds_commit_version_and_checks():
    tag, commit = "v0.1.0", "a" * 40
    key, public = pair()
    data = release.statement(tag, commit, COUNTS)
    note = sign(key, data)
    assert release.verify(note, public, tag, commit) == COUNTS
    for actual_tag, actual_commit in [(tag, "b" * 40), ("v0.1.0-rc.4", commit), ("v0.1.1", commit)]:
        with pytest.raises(ValueError):
            release.verify(note, public, actual_tag, actual_commit)
    with pytest.raises(InvalidSignature):
        release.verify(note, pair()[1], tag, commit)
    wrong = json.loads(data)
    wrong["passed"].pop()
    with pytest.raises(ValueError):
        release.verify(sign(key, json.dumps(wrong).encode()), public, tag, commit)
    with pytest.raises(ValueError):
        release.verify(note + "\nextra", public, tag, commit)
    with pytest.raises(ValueError):
        release.verify("", public, tag, commit)


@pytest.mark.parametrize("change", [
    {"tests_passed": False}, {"providers_completed": 14},
    {"regression_passed": 4}, {"path": "private"}, {"tests_skipped": -1},
])
def test_incomplete_or_non_aggregate_reports_are_rejected(change):
    with pytest.raises(ValueError):
        release.statement("v0.1.0", "a" * 40, COUNTS | change)


def test_verify_real_annotated_git_tag(tmp_path):
    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=tmp_path, text=True, env={**_EMPTY_GIT_VALUES, **os.environ}
        ).strip()

    git("init", "-q")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="0.1.0"\n')
    git("add", "pyproject.toml")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "synthetic")
    key, public = pair()
    tag = "v0.1.0"
    note = sign(key, release.statement(tag, git("rev-parse", "HEAD"), COUNTS))
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "tag.gpgsign=false", "tag", "-a", tag, "-m", note)
    with patch.object(release, "ROOT", tmp_path), patch.object(release, "git", git), patch.dict(
        os.environ, PARSECORE_RELEASE_PUBLIC_KEY=public
    ):
        assert release.verify_tag(tag) == COUNTS
        git("-c", "tag.gpgsign=false", "tag", "v0.1.0-rc.3")
        with pytest.raises(ValueError):
            release.verify_tag("v0.1.0-rc.3")


def test_checkpoints_write_outside_the_clean_candidate(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tools import verify_scan

    monkeypatch.chdir(tmp_path)
    report = tmp_path / "private" / "qa.json"
    report.parent.mkdir()
    cursor = iter([SimpleNamespace(fetchone=lambda: ("run", "expected", "succeeded")), []])
    db = SimpleNamespace(execute=lambda *args: next(cursor))
    monkeypatch.setattr(verify_scan.sqlite3, "connect", lambda *args, **kwargs: db)
    monkeypatch.setattr(verify_scan, "COUNT", 1)
    monkeypatch.setattr(verify_scan.sys, "argv", ["verify_scan.py", "--out", str(report)])
    with patch.object(verify_scan, "json", wraps=json) as codec:
        codec.loads.return_value = {"fixtures": [{"fixture_sha256": "expected"}]}
        with pytest.raises(SystemExit) as error:
            verify_scan.main()
    assert error.value.code == 1
    assert json.loads(report.read_text())["failed_pages"]["page_control"] == [1]
    assert not (tmp_path / "qa-1.json").exists()
