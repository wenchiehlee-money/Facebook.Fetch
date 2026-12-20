#!/usr/bin/env python3
"""Atomically store metadata-only GitHub comparison evidence on the NAS.

The input is the comparator's JSON status report. GitHub run identity comes
from Actions-provided environment variables. Values, hashes and ciphertext are
neither accepted nor persisted.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

try:
    from .registry import validate
except ImportError:
    from registry import validate


SCHEMA = "secret-deck-github-comparison-receipt-v2"
STATES = {"MATCH", "MISMATCH", "MISSING", "UNKNOWN"}
DEFAULT_REGISTRY = Path("/volume1/secret-deck/registry/registry.json")
DEFAULT_DIRECTORY = Path(
    "/volume1/secret-deck/runtime/acceptance/nas-docker/github-comparisons")


def require(condition, code):
    if not condition:
        raise ValueError(code)


def load_report(stream):
    raw = stream.read(128 * 1024 + 1)
    require(len(raw) <= 128 * 1024, "comparison_report_too_large")
    try:
        report = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError("comparison_report_invalid")
    require(isinstance(report, dict)
            and report.get("schema") == "secret-deck-github-compare-v1"
            and report.get("secret_values_emitted") is False
            and isinstance(report.get("results"), dict)
            and bool(report["results"]), "comparison_report_invalid")
    results = report["results"]
    require(all(isinstance(name, str) and
                re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", name)
                and isinstance(status, str) and status in STATES
                for name, status in results.items()), "comparison_report_invalid")
    return results


def validate_scope(registry_doc, repository, results):
    validate(registry_doc)
    entries = {entry["id"]: entry for entry in registry_doc["entries"]}
    expected = {}
    for entry in registry_doc["entries"]:
        if entry["scope"] != "repository" or entry["scope_id"].casefold() != repository.casefold():
            continue
        for target in entry["targets"]:
            if target["platform"] == "github" and target["environment"] == "production":
                expected[entry["id"]] = target["name"]
                break
    require(bool(expected), "github_repository_not_registered")
    # Comparator emits key names; the durable receipt is canonical-ID keyed.
    require(set(results.values()) <= STATES, "comparison_status_invalid")
    names_to_ids = {name: identifier for identifier, name in expected.items()}
    require(len(names_to_ids) == len(expected), "ambiguous_github_key_name")
    require(set(results) == set(names_to_ids), "comparison_scope_incomplete")
    return {names_to_ids[name]: results[name] for name in sorted(results)}


def run_id_from_environment(env):
    repo = env.get("GITHUB_REPOSITORY", "")
    branch = env.get("GITHUB_REF_NAME", "")
    commit = env.get("GITHUB_SHA", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    attempt = env.get("GITHUB_RUN_ATTEMPT", "")
    require(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}", repo),
            "github_run_identity_invalid")
    require(re.fullmatch(r"[A-Za-z0-9._/-]{1,128}", branch),
            "github_run_identity_invalid")
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "github_run_identity_invalid")
    require(re.fullmatch(r"[0-9]{1,20}", run_id)
            and re.fullmatch(r"[0-9]{1,6}", attempt),
            "github_run_identity_invalid")
    return repo, branch, commit, run_id, attempt


def write_receipt(directory, receipt):
    root = Path(directory)
    if not root.exists() and not root.is_symlink():
        parent = root.parent
        parent_info = parent.lstat()
        require(stat.S_ISDIR(parent_info.st_mode) and not parent.is_symlink()
                and parent_info.st_uid == 0
                and stat.S_IMODE(parent_info.st_mode) == 0o700,
                "unsafe_receipt_parent")
        root.mkdir(mode=0o700)
    info = root.lstat()
    require(stat.S_ISDIR(info.st_mode) and not root.is_symlink()
            and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
            "unsafe_receipt_directory")
    filename = receipt["repository"].lower().replace("/", "--") + ".json"
    destination = root / filename
    if destination.exists() or destination.is_symlink():
        old_info = destination.lstat()
        require(stat.S_ISREG(old_info.st_mode) and not destination.is_symlink()
                and old_info.st_uid == 0 and old_info.st_nlink == 1
                and stat.S_IMODE(old_info.st_mode) == 0o600,
                "unsafe_existing_receipt")
        try:
            previous = json.loads(destination.read_text(encoding="ascii"))
            previous_run = int(previous["run_id"])
            previous_attempt = int(previous["run_attempt"])
            current = (int(receipt["run_id"]), int(receipt["run_attempt"]))
            require(current > (previous_run, previous_attempt), "comparison_receipt_replay")
        except (UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, ValueError) and str(exc) == "comparison_receipt_replay":
                raise
            raise ValueError("existing_receipt_invalid")
    raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True) + "\n").encode("ascii")
    fd, temp_name = tempfile.mkstemp(prefix="." + filename + ".", dir=str(root))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, destination)
        dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    args = parser.parse_args(argv)
    try:
        require(os.geteuid() == 0, "root_required")
        repository, branch, commit, run_id, attempt = run_id_from_environment(os.environ)
        registry_doc = json.loads(args.registry.read_text(encoding="utf-8"))
        results = validate_scope(registry_doc, repository, load_report(sys.stdin.buffer))
        receipt = {
            "schema": SCHEMA,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "repository": repository,
            "branch": branch,
            "commit": commit,
            "run_id": run_id,
            "run_attempt": attempt,
            "results": results,
            "secret_values_emitted": False,
        }
        path = write_receipt(args.directory, receipt)
        print(json.dumps({"recorded": True, "repository": repository,
                          "keys": len(results), "receipt": str(path),
                          "secret_values_emitted": False}, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, ValueError) and re.fullmatch(r"[a-z0-9_]{1,80}", str(exc)):
            code = str(exc)
        elif isinstance(exc, FileNotFoundError):
            code = "receipt_registry_or_directory_unavailable"
        elif isinstance(exc, PermissionError):
            code = "receipt_permission_denied"
        else:
            code = "receipt_validation_failed"
        parser.exit(1, "Comparison receipt rejected: {}; no values emitted.\n".format(code))


if __name__ == "__main__":
    raise SystemExit(main())