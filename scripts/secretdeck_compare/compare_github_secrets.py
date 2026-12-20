#!/usr/bin/env python3
"""Compare one repository's GitHub Secrets with its signed NAS candidates.

Only key names and MATCH/MISMATCH/MISSING/UNKNOWN statuses are emitted.
The caller supplies an explicit JSON list of names; no GitHub secret values
are read through the GitHub API or written to disk.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path


DEVICE_ID = "nas-docker"
CONSUMER = "secret-deck/github-comparison"
ENVIRONMENT = "production"
NAMESPACE = "secret-deck-runtime-bundle-v1"
SCHEMA = "secret-deck-github-comparison-bundle-v1"
MAX_LIFETIME = 31 * 86400
RECIPIENT_RE = re.compile(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}")
NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
ID_RE = re.compile(r"[a-z0-9][a-z0-9_.:/-]{0,127}")
CHILD = (
    "import hmac,os,sys; i=sys.argv[1]; n=sys.argv[2]; "
    "a=os.getenv('SD_INPUT_'+i,''); b=os.getenv(n,''); "
    "sys.exit(12 if not a or not b else "
    "(0 if hmac.compare_digest(a.encode('utf-8'),b.encode('utf-8')) else 11))"
)


class Denied(Exception):
    pass


def require(condition, code):
    if not condition:
        raise Denied(code)


def protected(path, *, mode=0o600, limit=1024 * 1024):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and not path.is_symlink()
            and info.st_uid == 0 and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == mode
            and 0 < info.st_size <= limit, "unsafe_runtime_file")
    return path.read_bytes()


def secure_dir(path):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and not path.is_symlink()
            and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
            "unsafe_runtime_directory")


def parse_expected_names():
    raw = os.environ.get("SECRET_DECK_NAMES_JSON", "")
    try:
        names = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise Denied("expected_names_invalid")
    require(isinstance(names, list) and bool(names)
            and all(isinstance(name, str) and NAME_RE.fullmatch(name)
                    for name in names)
            and names == sorted(set(names)), "expected_names_invalid")
    return names


def validate_runtime(device, bundle, expected_repository, expected_names):
    secure_dir(device)
    secure_dir(bundle)
    identity = device / "age-identity.txt"
    protected(identity, limit=16384)
    recipient = protected(device / "recipient.pub", limit=256).decode("ascii").strip()
    require(RECIPIENT_RE.fullmatch(recipient) is not None, "invalid_recipient")
    device_doc = json.loads(protected(device / "device.json", limit=4096))
    require(device_doc.get("schema") == "secret-deck-device-identity-v1"
            and device_doc.get("device_id") == DEVICE_ID
            and device_doc.get("recipient") == recipient, "device_metadata_mismatch")

    manifest_raw = protected(bundle / "manifest.json", limit=16384)
    signature = protected(bundle / "manifest.json.sig", limit=16384)
    runtime_raw = protected(bundle / "runtime.toml")
    allowed = protected(device / "allowed_signers", limit=16384)
    floor = json.loads(protected(bundle.parent / "version-floor.json", limit=4096))
    manifest = json.loads(manifest_raw)
    fields = {"schema", "device_id", "platform", "repository", "consumer",
              "environment", "canonical_ids", "names", "bindings", "recipient",
              "version", "issued_at", "expires_at", "bundle_sha256", "principal"}
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True).encode("ascii")
    now = int(time.time())
    require(isinstance(manifest, dict) and set(manifest) == fields
            and canonical == manifest_raw, "manifest_schema")
    require(manifest.get("schema") == SCHEMA
            and manifest.get("device_id") == DEVICE_ID
            and manifest.get("platform") == "nas"
            and manifest.get("repository") == expected_repository
            and manifest.get("consumer") == CONSUMER
            and manifest.get("environment") == ENVIRONMENT
            and manifest.get("recipient") == recipient, "manifest_scope")
    bindings = manifest.get("bindings")
    require(isinstance(bindings, list) and bool(bindings), "manifest_bindings")
    names_to_ids = {}
    expected_ids = []
    for binding in bindings:
        require(isinstance(binding, dict)
                and set(binding) == {"canonical_id", "name", "consumer", "kind"}
                and isinstance(binding.get("canonical_id"), str)
                and ID_RE.fullmatch(binding["canonical_id"])
                and isinstance(binding.get("name"), str)
                and NAME_RE.fullmatch(binding["name"])
                and binding.get("consumer") == expected_repository
                and binding.get("kind") in ("secret", "config"),
                "manifest_binding_invalid")
        require(binding["name"] not in names_to_ids, "manifest_binding_duplicate")
        names_to_ids[binding["name"]] = binding["canonical_id"]
        expected_ids.append(binding["canonical_id"])
    expected_ids.sort()
    require(sorted(names_to_ids) == expected_names
            and manifest.get("canonical_ids") == expected_ids
            and manifest.get("names") == {
                names_to_ids[name]: name for name in expected_names},
            "manifest_names")
    require(type(manifest.get("version")) is int and manifest["version"] >= 1
            and type(floor.get("version")) is int and floor.get("version") >= 1
            and floor.get("schema") == "secret-deck-runtime-version-v1"
            and floor.get("device_id") == DEVICE_ID
            and floor.get("consumer") == CONSUMER
            and manifest["version"] >= floor["version"], "manifest_version")
    require(type(manifest.get("issued_at")) is int
            and type(manifest.get("expires_at")) is int
            and manifest["issued_at"] <= now < manifest["expires_at"]
            and manifest["expires_at"] - manifest["issued_at"] <= MAX_LIFETIME,
            "manifest_time")
    require(hashlib.sha256(runtime_raw).hexdigest() == manifest.get("bundle_sha256"),
            "bundle_integrity")
    try:
        runtime = tomllib.loads(runtime_raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise Denied("bundle_format")
    require(set(runtime) == {"providers", "secrets"}, "bundle_schema")
    provider = runtime["providers"].get("age", {})
    secrets = runtime["secrets"]
    require(set(provider) == {"type", "recipients"}
            and provider["type"] == "age" and provider["recipients"] == [recipient]
            and isinstance(secrets, dict) and set(secrets) <= set(expected_names),
            "bundle_recipient_or_names")
    for item in secrets.values():
        require(isinstance(item, dict) and set(item) == {"provider", "value"}
                and item["provider"] == "age" and isinstance(item["value"], str),
                "bundle_entry")
        try:
            ciphertext = base64.b64decode(item["value"], validate=True)
        except (ValueError, TypeError):
            raise Denied("bundle_ciphertext")
        require(ciphertext.startswith(b"age-encryption.org/v1\n"), "bundle_ciphertext")

    principal = manifest.get("principal")
    require(isinstance(principal, str)
            and re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", principal),
            "manifest_principal")
    with tempfile.TemporaryDirectory(prefix="sd-compare-signature-") as temp:
        sig = Path(temp) / "manifest.sig"
        sig.write_bytes(signature)
        result = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", str(device / "allowed_signers"),
             "-I", principal, "-n", NAMESPACE, "-s", str(sig)],
            input=manifest_raw, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, check=False)
    require(result.returncode == 0, "manifest_signature")
    return identity, runtime_raw, secrets


def compare(device, bundle, repository, expected_names):
    results = {name: "UNKNOWN" for name in expected_names}
    reason = None
    try:
        identity, runtime_raw, ciphertexts = validate_runtime(
            device, bundle, repository, expected_names)
        with tempfile.TemporaryDirectory(prefix="sd-compare-config-", dir="/dev/shm") as tmp:
            os.chmod(tmp, 0o700)
            config = Path(tmp) / "runtime.toml"
            text = runtime_raw.decode("utf-8")
            marker = "[providers.age]"
            require(text.count(marker) == 1, "bundle_provider_format")
            text = text.replace(marker, marker + "\nkey_file = "
                                + json.dumps(str(identity)), 1)
            fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            fnox = "/usr/local/bin/fnox"
            require(hashlib.sha256(Path(fnox).read_bytes()).hexdigest()
                    == "319d982aef5a3adcdc05f6baeb36a0549cb5098b7763f6a5f48b5a2e236a4326",
                    "fnox_binary_untrusted")
            for index, name in enumerate(expected_names):
                if name not in ciphertexts:
                    results[name] = "MISSING"
                    continue
                if not os.environ.get("SD_INPUT_" + str(index), ""):
                    results[name] = "MISSING"
                    continue
                env = {"PATH": os.defpath, "HOME": "/tmp", "PYTHONUNBUFFERED": "1",
                       "SD_INPUT_" + str(index): os.environ["SD_INPUT_" + str(index)]}
                command = [fnox, "--config", str(config), "--no-daemon",
                           "--non-interactive", "--if-missing", "empty", "exec",
                           "--only", name, "--", sys.executable, "-I", "-c", CHILD,
                           str(index), name]
                try:
                    proc = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          timeout=30, check=False)
                except (OSError, subprocess.SubprocessError):
                    continue
                if proc.returncode == 0:
                    results[name] = "MATCH"
                elif proc.returncode == 11:
                    results[name] = "MISMATCH"
                elif proc.returncode == 12:
                    results[name] = "MISSING"
    except Denied as exc:
        reason = str(exc)
    except OSError:
        reason = "protected_runtime_unavailable"
    except (ValueError, TypeError, KeyError, subprocess.SubprocessError, UnicodeError):
        reason = "runtime_validation_failed"
    report = {"schema": "secret-deck-github-compare-v1", "results": results,
              "secret_values_emitted": False}
    if reason:
        report["reason"] = reason
    return report


def main():
    try:
        repository = os.environ.get("GITHUB_REPOSITORY", "")
        require(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}", repository)
                is not None, "github_repository_invalid")
        names = parse_expected_names()
        device = Path(os.environ.get("SECRET_DECK_DEVICE_DIR", "/run/secret-deck/device"))
        bundle = Path(os.environ.get("SECRET_DECK_BUNDLE_DIR", "/run/secret-deck/bundle/current"))
        report = compare(device, bundle, repository, names)
        print(json.dumps(report, sort_keys=True))
        return 0 if all(value == "MATCH" for value in report["results"].values()) else 1
    except Denied as exc:
        print(json.dumps({"schema": "secret-deck-github-compare-v1",
                          "results": {}, "reason": str(exc),
                          "secret_values_emitted": False}, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
