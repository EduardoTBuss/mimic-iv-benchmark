"""Offline campaign CLI. Standard output contains fixed operational status only."""

import argparse
import importlib.metadata
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from .storage import (
    CONFIG_DIR,
    DATASETS,
    ROOT,
    Refused,
    build_identity,
    check_route,
    confined,
    input_identity,
    outside_git,
    private_dir,
    read_json,
    run_lock,
    sha256,
    task_result,
    write_json,
)

INPUT_KEYS = ("boston_triage", "boston_edstays", "boston_patients", "stanford_visits")
EXIT_CODES = {"ok": 0, "failed": 1, "refused": 2, "gated": 3}
PACKAGE_NAMES = (
    "numpy",
    "pandas",
    "scipy",
    "scikit-learn",
    "catboost",
    "matplotlib",
    "psutil",
    "threadpoolctl",
)


def now():
    return datetime.now(UTC).isoformat()


def tell(**state):
    print(json.dumps(state, sort_keys=True), flush=True)


class OperationalParser(argparse.ArgumentParser):
    def error(self, message):
        tell(status="refused", reason="invalid_arguments")
        raise SystemExit(EXIT_CODES["refused"])


def parse_command():
    parser = OperationalParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--mode", choices=("synthetic", "empirical"), required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--stage", choices=("audit", "all"), default="all")
    run.add_argument("--route", type=Path)
    run.add_argument("--comparability", type=Path)
    for key in INPUT_KEYS:
        run.add_argument(f"--{key.replace('_', '-')}", type=Path)
    status = commands.add_parser("status")
    status.add_argument("--out", type=Path, required=True)
    export = commands.add_parser("export")
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--destination", type=Path, required=True)
    export.add_argument("--route", type=Path)
    worker = commands.add_parser("_worker", help=argparse.SUPPRESS)
    worker.add_argument("request", type=Path)
    return parser.parse_args()


def setup(args):
    config_path = CONFIG_DIR / ("campaign.json" if args.mode == "empirical" else "synthetic.json")
    config = read_json(config_path)
    output = args.out.resolve()
    if not outside_git(output):
        raise Refused("output_must_be_outside_git")
    values = [getattr(args, key) for key in INPUT_KEYS]
    if args.mode == "empirical":
        if any(value is None for value in values) or args.route is None:
            raise Refused("complete_empirical_route_required")
        inputs = {key: value.resolve() for key, value in zip(INPUT_KEYS, values, strict=True)}
        route_path = args.route.resolve()
        route = check_route(route_path, output, inputs, config)
    else:
        if any(value is not None for value in values) or args.route or args.comparability:
            raise Refused("synthetic_accepts_generated_inputs_only")
        inputs, route, route_path = {}, {}, None
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_dir(output)
    return output, config_path, config, inputs, route, route_path


def synthetic_inputs(root):
    from .cohorts import write_synthetic_inputs

    location = root / "synthetic-inputs"
    location.mkdir(mode=0o700)
    paths = write_synthetic_inputs(location, seed=20261127, patients=1200)
    return dict(zip(INPUT_KEYS, paths, strict=True))


def tasks(config):
    seeds = [f"{family}-{seed}" for family in config["grids"] for seed in config["prediction_seeds"]]
    return ["audit", "association", *seeds, "report"]


def runtime_identity():
    return {
        "python": platform.python_version(),
        "os": platform.platform(),
        "architecture": platform.machine(),
        "packages": {name: importlib.metadata.version(name) for name in PACKAGE_NAMES},
        "host": socket.gethostname(),
    }


def bind_run(root, args, config_path, config, route_path, input_state):
    git = build_identity()
    if args.mode == "empirical" and git["dirty"]:
        raise Refused("empirical_requires_clean_campaign_tree")
    identity = {
        "mode": args.mode,
        "run_id": root.name,
        "protocol": config,
        "config_sha256": sha256(config_path),
        "datasets": DATASETS if args.mode == "empirical" else config["input_versions"],
        "inputs": input_state,
        "generated_inputs": {"seed": 20261127, "patients_per_site": 1200}
        if args.mode == "synthetic"
        else None,
        "git": git,
        "environment": runtime_identity(),
        "cwd": str(ROOT),
        "route_sha256": sha256(route_path) if route_path else None,
        "route_path": str(route_path) if route_path else None,
        "matrix": tasks(config),
    }
    manifest = confined(root, root / "manifest.json")
    if manifest.exists():
        if read_json(manifest)["bound"] != identity:
            raise Refused("run_identity_changed")
    else:
        write_json(
            manifest,
            {
                "bound": identity,
                "started_at": now(),
                "command": [sys.executable, "-m", __package__, *sys.argv[1:]],
            },
        )
    return identity


def _read_cohorts(config, inputs):
    from .cohorts import CohortRules, read_boston, read_stanford

    rules = CohortRules(**config["harmonization"])
    boston = read_boston(
        inputs["boston_triage"], inputs["boston_edstays"], inputs["boston_patients"], rules=rules
    )
    stanford = read_stanford(
        inputs["stanford_visits"], rules=rules, include_rooming=config["stanford_rooming_diagnostic"]
    )
    return boston, stanford


def _compute(root, scratch, task, identity, gated):
    config = identity["protocol"]
    if task == "report":
        from .reporting import build_report

        prediction_results = {} if gated else {name: task_result(root, name) for name in tasks(config)[2:-1]}
        scope = "synthetic" if identity["mode"] == "synthetic" else "empirical"
        if gated:
            scope += ", inconclusive or subject to the local gate"
        return build_report(
            scratch,
            task_result(root, "audit"),
            task_result(root, "association"),
            prediction_results,
            scope,
            config["primary_prediction_seed"],
            gated,
        )

    from .analysis import association, support

    if identity["mode"] == "synthetic":
        paths = synthetic_inputs(scratch)
        write_json(scratch / "fixture-hashes.json", {key: sha256(path) for key, path in paths.items()})
        boston, stanford = _read_cohorts(config, paths)
    else:
        paths = {key: Path(value["path"]) for key, value in identity["inputs"].items()}
        expected_hashes = {key: value["provisioned_sha256"] for key, value in identity["inputs"].items()}
        if input_identity(paths, expected_hashes) != identity["inputs"]:
            raise Refused("input_identity_changed")
        boston, stanford = _read_cohorts(config, paths)
        if input_identity(paths, expected_hashes) != identity["inputs"]:
            raise Refused("input_identity_changed")
    if task in ("audit", "association"):
        supported = [
            support(
                site.frame, config["minimum_effective_patients_per_cell"], config["minimum_patients_per_esi"]
            )
            for site in (boston, stanford)
        ]
        if task == "audit":
            return {
                label: {
                    "support": evaluated[0],
                    "exclusions": site.exclusions,
                    "diagnostics": site.diagnostics,
                }
                for label, site, evaluated in zip(
                    ("boston", "stanford"), (boston, stanford), supported, strict=True
                )
            }
        return association(
            supported[0][1],
            supported[1][1],
            config["association_bootstrap_draws"],
            config["association_seed"],
            tuple(evaluated[0]["association_support"] for evaluated in supported),
            config["maximum_invalid_bootstrap_fraction_exclusive"],
            comparable=not gated,
        )

    from .prediction import run_prediction

    family, seed = task.rsplit("-", 1)
    return run_prediction(
        family,
        boston.frame,
        stanford.frame,
        config["grids"][family],
        int(seed),
        config["threads"],
        config["prediction_bootstrap_draws"],
        config["maximum_invalid_bootstrap_fraction_exclusive"],
        on_frozen=lambda record: write_json(scratch / "frozen-boston.json", record),
    )


def run_worker(request_path):
    root = request_path.parents[3]
    private_dir(root)
    work = request_path.parent
    task_dir = work.parent
    task = task_dir.name
    if task_dir.parent.name != "stages" or not work.name.startswith("attempt-"):
        raise Refused("worker_request_invalid")
    request = read_json(confined(root, request_path))
    with run_lock(task_dir):
        try:
            identity = read_json(confined(root, root / "manifest.json"))["bound"]
            mode = identity["mode"]
            if mode not in ("synthetic", "empirical"):
                raise Refused("worker_request_invalid")
            config_path = CONFIG_DIR / ("campaign.json" if mode == "empirical" else "synthetic.json")
            config = read_json(config_path)
            if (
                identity["protocol"] != config
                or identity["config_sha256"] != sha256(config_path)
                or identity["matrix"] != tasks(config)
                or task not in identity["matrix"]
                or task_result(root, task) is not None
                or identity["git"] != build_identity()
                or (mode == "empirical" and identity["git"]["dirty"])
            ):
                raise Refused("worker_request_invalid")
            if mode == "empirical":
                paths = {key: Path(value["path"]) for key, value in identity["inputs"].items()}
                route_path = Path(identity["route_path"])
                route = check_route(route_path, root, paths, identity["protocol"])
                if sha256(route_path) != identity["route_sha256"]:
                    raise Refused("route_record_changed")
                check_artifacts(route, [_artifact(task)])
            elif identity["inputs"] or identity["route_path"]:
                raise Refused("worker_request_invalid")
            decision = None
            gated = False
            if task != "audit":
                decision = read_json(confined(root, root / "decision.json"))
                if decision != request["decision"] or decision["audit_receipt_sha256"] != _audit_digest(root):
                    raise Refused("decision_changed")
                if mode == "empirical" and decision["review_path"] is not None:
                    review_path = Path(decision["review_path"])
                    if _review_decision(root, review_path) != decision:
                        raise Refused("decision_changed")
                elif mode == "empirical" and decision["comparable"] is not None:
                    raise Refused("decision_changed")
                gated = decision["comparable"] is not True
                if task == "report":
                    gated = gated or not _prediction_supported(root)
                if task not in ("association", "report") and (gated or not _prediction_supported(root)):
                    raise Refused("prediction_gate_required")
            os.environ["MPLCONFIGDIR"] = str(work / "mpl-cache")
            result = _compute(root, work, task, identity, gated)
            write_json(work / "result.json", result)
            artifacts = {}
            for artifact in (
                "result.json",
                "fixture-hashes.json",
                "frozen-boston.json",
                "technical-report.md",
                "missingness-by-esi.png",
            ):
                path = work / artifact
                if path.is_file():
                    location = path.relative_to(task_dir).as_posix()
                    artifacts[location] = sha256(path)
            write_json(
                task_dir / "receipt.json",
                {
                    "state": "complete",
                    "started_at": request["started_at"],
                    "finished_at": now(),
                    "attempt": work.name,
                    "command": request["command"],
                    "exit_code": 0,
                    "manifest_sha256": sha256(root / "manifest.json"),
                    "decision_sha256": sha256(root / "decision.json") if decision else None,
                    "result": f"{work.name}/result.json",
                    "artifacts": artifacts,
                },
            )
        except Exception as error:
            reason = str(error) if isinstance(error, Refused) else type(error).__name__
            write_json(work / "failure.json", {"reason": reason, "finished_at": now()})
            return EXIT_CODES["failed"]
    return EXIT_CODES["ok"]


def _artifact(task):
    return f"local_{task}" if task in ("audit", "association", "report") else "local_prediction"


def check_artifacts(route, needs):
    if route and not set(needs).issubset(route.get("authorized_artifacts", [])):
        raise Refused("stage_artifact_scope_missing")


def _resource_check(root, config):
    import psutil

    gib = 1024**3
    if shutil.disk_usage(root).free < config["min_free_gib"] * gib:
        raise Refused("insufficient_disk")
    if psutil.virtual_memory().available < config["min_available_ram_gib"] * gib:
        raise Refused("insufficient_ram")


def run_task(root, task, config, route, *, decision=None):
    if task_result(root, task) is not None:
        tell(task=task, status="complete")
        return True
    check_artifacts(route, [_artifact(task)])
    _resource_check(root, config)
    task_dir = confined(root, root / "stages" / task)
    task_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A surviving worker owns this lock. Reconcile on the next invocation.
    with run_lock(task_dir):
        if task_result(root, task) is not None:
            tell(task=task, status="complete")
            return True
        earlier = sorted(task_dir.glob("attempt-*"))
        for path in earlier:
            attempt = confined(root, path)
            if not (attempt / "controller.json").exists():
                write_json(
                    attempt / "controller.json",
                    {"state": "interrupted", "checked_at": now(), "exit_code": None},
                )
        if len(earlier) >= config["max_attempts"]:
            tell(task=task, status="retry_budget_exhausted")
            return False
        work = task_dir / f"attempt-{len(earlier) + 1:02d}"
        work.mkdir(mode=0o700)
        req = work / "request.json"
        command = [sys.executable, "-m", __package__, "_worker", str(req)]
        write_json(
            req,
            {
                "started_at": now(),
                "command": command,
                "decision": decision,
            },
        )
    timeout = config["timeouts_seconds"].get(task, config["timeouts_seconds"]["prediction"])
    env = os.environ.copy()
    for variable in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS", "BLIS_NUM_THREADS"):
        env[variable] = str(config["threads"])
    env["PYTHONHASHSEED"] = "0"
    tell(task=task, status="started")
    try:
        status = subprocess.run(
            command,
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        ).returncode
    except subprocess.TimeoutExpired:
        status = 124
    complete = status == 0 and task_result(root, task) is not None
    state = "complete" if complete else "timeout" if status == 124 else "failed"
    write_json(work / "controller.json", {"state": state, "finished_at": now(), "exit_code": status})
    tell(task=task, status=state)
    return complete


def _prediction_supported(root):
    audit = task_result(root, "audit")
    estimate = task_result(root, "association")
    return bool(
        audit
        and estimate
        and all(
            row["support"]["association_support"] and row["support"]["prediction_support"]
            for row in audit.values()
        )
        and estimate["stanford_minus_boston"]["ci95"] is not None
    )


def _audit_digest(root):
    return sha256(confined(root, root / "stages" / "audit" / "receipt.json"))


def _review_decision(root, record_path):
    if record_path is None:
        return {
            "comparable": None,
            "review_path": None,
            "review_sha256": None,
            "audit_receipt_sha256": _audit_digest(root),
        }
    record_path = record_path.resolve()
    if not outside_git(record_path) or not record_path.is_relative_to(root):
        raise Refused("comparability_record_location_mismatch")
    verdict = read_json(record_path)
    if (
        verdict.get("audit_receipt_sha256") != _audit_digest(root)
        or not verdict.get("reviewer_reference")
        or not verdict.get("rationale")
        or verdict.get("scope") != "observed_cohorts"
        or type(verdict.get("comparable")) is not bool
    ):
        raise Refused("comparability_record_mismatch")
    return {
        "comparable": verdict["comparable"],
        "review_path": str(record_path),
        "review_sha256": sha256(record_path),
        "audit_receipt_sha256": _audit_digest(root),
    }


def run(args):
    root, config_path, config, inputs, route, route_path = setup(args)
    check_artifacts(route, ["local_audit"])
    with run_lock(root):
        hashes = route.get("provisioned_input_sha256", {})
        identity = bind_run(root, args, config_path, config, route_path, input_identity(inputs, hashes))
        if not run_task(root, "audit", config, route):
            return EXIT_CODES["failed"]
        if args.stage == "audit":
            return EXIT_CODES["ok"]

        decision = _review_decision(root, args.comparability)
        if not route:
            decision["comparable"] = True
        audit = task_result(root, "audit")
        enough_for_comparison = all(item["support"]["association_support"] for item in audit.values())
        if enough_for_comparison and decision["comparable"] is None:
            raise Refused("local_comparability_review_required")
        decision_path = confined(root, root / "decision.json")
        if decision_path.exists() and read_json(decision_path) != decision:
            raise Refused("decision_changed")
        if not decision_path.exists():
            write_json(decision_path, decision)
        if not run_task(root, "association", config, route, decision=decision):
            return EXIT_CODES["failed"]
        gated = not _prediction_supported(root) or decision["comparable"] is not True
        seeds = identity["matrix"][2:-1]
        if not gated:
            accepted = [run_task(root, task, config, route, decision=decision) for task in seeds]
            if not all(accepted):
                return EXIT_CODES["failed"]
        if not run_task(root, "report", config, route, decision=decision):
            return EXIT_CODES["failed"]
        write_json(
            root / "closeout.json",
            {
                "completed_at": now(),
                "mode": args.mode,
                "state": "gated" if gated else "complete",
                "decision_sha256": sha256(decision_path),
                "matrix": {
                    name: "gated" if gated and name in seeds else "complete" for name in identity["matrix"]
                },
            },
        )
        if gated:
            tell(status="gated")
            return EXIT_CODES["gated"]
        return EXIT_CODES["ok"]


def status(args):
    root = args.out.resolve()
    private_dir(root)
    manifest = read_json(confined(root, root / "manifest.json"))["bound"]
    closeout_path = confined(root, root / "closeout.json")
    closeout = read_json(closeout_path) if closeout_path.exists() else {}
    for task in manifest["matrix"]:
        state = closeout.get("matrix", {}).get(task, "pending")
        task_dir = confined(root, root / "stages" / task)
        if task_result(root, task, load=False) is not None:
            state = "complete"
        elif task_dir.is_dir():
            try:
                with run_lock(task_dir):
                    attempts = sorted(task_dir.glob("attempt-*"))
                    if attempts:
                        last = confined(root, attempts[-1] / "controller.json")
                        ended = read_json(last).get("state") if last.exists() else None
                        state = ended if ended in ("failed", "timeout") else "interrupted"
                        if len(attempts) >= manifest["protocol"]["max_attempts"]:
                            state = "retry_budget_exhausted"
            except Refused as error:
                if str(error) != "run_is_active":
                    raise
                state = "running"
        tell(task=task, status=state)
    return EXIT_CODES["ok"]


def export(args):
    from .analysis import protected_table

    root = args.out.resolve()
    private_dir(root)
    manifest = read_json(confined(root, root / "manifest.json"))["bound"]
    destination = args.destination.resolve()
    if not outside_git(destination) or destination.is_relative_to(root) or destination.suffix != ".json":
        raise Refused("export_location_mismatch")
    if manifest["mode"] == "empirical":
        route_path = args.route.resolve() if args.route else None
        if route_path is None or sha256(route_path) != manifest["route_sha256"]:
            raise Refused("route_record_required")
        inputs = {key: Path(value["path"]) for key, value in manifest["inputs"].items()}
        route = check_route(route_path, root, inputs, manifest["protocol"])
        permission = route.get("export", {})
        if (
            permission.get("artifact") != "pattern_counts_v1"
            or not permission.get("authorization_reference")
            or permission.get("destination") != str(destination)
        ):
            raise Refused("export_not_authorized")
    elif manifest["mode"] != "synthetic" or manifest["inputs"] or args.route:
        raise Refused("export_mode_mismatch")
    private_dir(destination.parent)
    with run_lock(root):
        audit = task_result(root, "audit")
        if audit is None or destination.exists():
            raise Refused("missing_audit_or_existing_export")
        write_json(
            destination,
            {
                "classification": manifest["mode"],
                "artifact": "pattern_counts_v1",
                "pattern_bit_order": audit["boston"]["support"]["vital_order"],
                "rows_esi": list(range(1, 6)),
                "counts": {
                    site: protected_table(
                        values["support"]["pattern_counts"], manifest["protocol"]["disclosure_threshold"]
                    )
                    for site, values in audit.items()
                },
            },
        )
    tell(status="protected_export_written")
    return EXIT_CODES["ok"]


def main():
    os.umask(0o077)
    args = parse_command()
    try:
        match args.command:
            case "run":
                return run(args)
            case "status":
                return status(args)
            case "export":
                return export(args)
            case "_worker":
                return run_worker(args.request.resolve())
    except Refused as error:
        tell(status="refused", reason=str(error))
        return EXIT_CODES["refused"]
    except KeyboardInterrupt:
        tell(status="interrupted")
        return 130
    except Exception as error:
        # Parsing errors can include source substrings. Report only the type.
        tell(status="failed", reason=type(error).__name__)
        return EXIT_CODES["failed"]


if __name__ == "__main__":
    sys.exit(main())
