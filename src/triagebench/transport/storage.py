"""Local storage, task receipts and explicit route binding."""

import getpass
import hashlib
import json
import os
import socket
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = ROOT / "configs" / "transport"
DATASETS = {"boston_ed": "2.2", "boston_age": "MIMIC-IV 2.2", "stanford": "1.0.1"}


class Refused(Exception):
    """Known, fixed operational status suitable for controller output."""


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, record):
    temp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    with temp.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(record, indent=2, allow_nan=False, sort_keys=True) + "\n")
    temp.replace(path)


def outside_git(path):
    return not any((ancestor / ".git").exists() for ancestor in (path, *path.parents))


def private_dir(path):
    if not path.is_dir() or not outside_git(path):
        raise Refused("private_directory_required")
    if os.name != "nt":
        mode = path.stat()
        if mode.st_uid != os.getuid() or stat.S_IMODE(mode.st_mode) & 0o077:
            raise Refused("private_directory_required")


def confined(root, path):
    """Reject linked or redirected paths below the selected local run root."""
    if not path.is_relative_to(root) or path.resolve() != path:
        raise Refused("run_path_redirected")
    return path


def check_route(path, output, inputs, config):
    if path is None or not outside_git(path):
        raise Refused("route_record_required")
    route = read_json(path)
    required_text = ("authorization_reference", "purpose", "executor", "institutional_scope")
    if (
        not all(isinstance(route.get(key), str) and route[key].strip() for key in required_text)
        or route["executor"] != "triagebench.transport"
        or route.get("protocol") != config["id"]
        or route.get("datasets") != DATASETS
        or route.get("host") != socket.gethostname()
        or route.get("account") != getpass.getuser()
        or route.get("verified_private_inputs_and_outputs") is not True
        or route.get("external_telemetry_disabled") is not True
    ):
        raise Refused("route_scope_mismatch")
    private_root = Path(route["private_root"]).resolve()
    private_dir(private_root)
    if path == output or not path.is_relative_to(private_root) or path.is_relative_to(output):
        raise Refused("route_record_location_mismatch")
    if not output.is_relative_to(private_root) or output == private_root:
        raise Refused("output_scope_mismatch")
    expected = {key: Path(value).resolve() for key, value in route["input_paths"].items()}
    if inputs != expected or any(
        not outside_git(value) or value.is_relative_to(output) for value in inputs.values()
    ):
        raise Refused("input_scope_mismatch")
    return route


def input_identity(inputs, source_hashes):
    identity = {}
    for key, path in inputs.items():
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise Refused("regular_input_required")
        identity[key] = {
            "path": str(path),
            "size": metadata.st_size,
            "mtime_ns": metadata.st_mtime_ns,
            "device": metadata.st_dev,
            "inode": metadata.st_ino,
            "provisioned_sha256": source_hashes.get(key),
        }
    return identity


def build_identity():
    def git(*arguments):
        return subprocess.check_output(
            ["git", *arguments], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()

    sources = sorted((ROOT / "src" / "triagebench" / "transport").glob("*.py"))
    sources.extend((ROOT / "pyproject.toml", ROOT / "uv.lock"))
    return {
        "branch": git("branch", "--show-current"),
        "commit": git("rev-parse", "HEAD"),
        "dirty": bool(git("status", "--porcelain")),
        "code_sha256": {path.relative_to(ROOT).as_posix(): sha256(path) for path in sources},
    }


@contextmanager
def run_lock(root):
    # OS locks disappear with the controlling process, including on interruption.
    path = confined(root, root / ".run.lock")
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if not stream.tell():
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused("run_is_active") from None
        yield


def task_result(root, task, *, load=True):
    receipt = confined(root, root / "stages" / task / "receipt.json")
    if not receipt.exists():
        return None
    record = read_json(receipt)
    if (
        record.get("state") != "complete"
        or record.get("exit_code") != 0
        or record.get("result") not in record.get("artifacts", {})
        or record.get("manifest_sha256") != sha256(confined(root, root / "manifest.json"))
        or (
            task != "audit"
            and record.get("decision_sha256") != sha256(confined(root, root / "decision.json"))
        )
    ):
        raise Refused("invalid_stage_receipt")
    result = confined(receipt.parent, receipt.parent / record["result"])
    for filename, digest in record["artifacts"].items():
        if sha256(confined(receipt.parent, receipt.parent / filename)) != digest:
            raise Refused("stage_artifact_changed")
    return read_json(result) if load else True
