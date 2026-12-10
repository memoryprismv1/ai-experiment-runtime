"""Execute condition/task combinations as independent Q-Batch runs.

This is intentionally separate from the paired runner. Every scheduled item
gets a fresh workspace and a fresh TestingLogger run directory. Only the
canonical Q-Batch validate_run function is used; validate_pair is never called.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import random
import re
import secrets
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .hashing import canonical_json, sha256_bytes
from .providers import ProviderError, call_provider
from .qbatch import QBatchUnavailable, load_qbatch, qbatch_root
from .runner import _effective_system_prompt
from .spec import LoadedCondition, LoadedExperiment, load_experiment

SAFE_ID = re.compile(r"[^a-zA-Z0-9._-]+")


def _safe(value: str) -> str:
    return SAFE_ID.sub("-", value).strip("-.") or "item"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _verify_qbatch_revision(qbatch_path: str | Path | None, expected_commit: str | None) -> str | None:
    """Fail before output creation unless the required Q-Batch pin is present."""
    root = qbatch_root(qbatch_path)
    if expected_commit is None:
        return None
    if not isinstance(expected_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", expected_commit):
        raise ValueError("metadata.qbatch_commit must be a full 40-character commit SHA")
    try:
        actual = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, check=True,
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise QBatchUnavailable(f"Cannot verify Q-Batch checkout revision at {root}: {type(exc).__name__}") from exc
    if actual != expected_commit:
        raise QBatchUnavailable(f"Q-Batch revision mismatch: expected {expected_commit}, found {actual}")
    return actual


def _execute_one(
    experiment: LoadedExperiment,
    condition: LoadedCondition,
    task: dict[str, str],
    trial: int,
    output_root: Path,
    logger_type: Any,
    logger_version: str,
    schema_version: str,
    execution_order_index: int,
    randomization_seed: int,
) -> dict[str, Any]:
    run_id = f"{experiment.experiment_id}-{condition.label}-{_safe(task['id'])}-r{trial:02d}"
    run_dir = output_root / "runs" / condition.label / f"{_safe(task['id'])}-r{trial:02d}"
    workspace = output_root / "workspaces" / condition.label / f"{_safe(task['id'])}-r{trial:02d}"
    workspace.mkdir(parents=True, exist_ok=False)

    provider = experiment.provider
    manifest = {
        "run_id": run_id,
        "condition_label": condition.label,
        "condition_id": condition.condition_id,
        "experiment_metadata": experiment.raw.get("metadata", {}),
        "task_brief_sha256": sha256_bytes(canonical_json(task)),
        "condition_config_sha256": condition.config_sha256,
        "logger_version": logger_version,
        "schema_version": schema_version,
        "started_at_utc": _utc_now(),
        "model": {
            "provider": provider["type"],
            "model_id": provider["model"],
            "model_digest": os.environ.get("AI_RUNTIME_MODEL_DIGEST"),
        },
        "environment": {
            "runtime": "ai-experiment-runtime",
            "runtime_version": "0.1.0",
            "runtime_commit": os.environ.get("AI_RUNTIME_COMMIT"),
            "python": platform.python_version(),
            "execution": "independent_run_fresh_workspace_no_agent_code_execution",
        },
        "resource_limits": {
            "trials_per_task": experiment.trials_per_task,
            "randomization_seed": randomization_seed,
            "provider_timeout_seconds": provider.get("timeout_seconds", 120),
            "max_requests_in_trial": 1,
        },
        "base_commit": f"experiment-spec-sha256:{experiment.spec_sha256}",
        "experiment_id": experiment.experiment_id,
        "task_id": task["id"],
        "trial": trial,
        "execution_order_index": execution_order_index,
        "randomization_seed": randomization_seed,
        "resource_hashes": [
            {"name": item.name, "sha256": item.sha256} for item in condition.resources
        ],
    }
    logger = logger_type(run_dir, workspace, manifest)
    result: dict[str, Any] = {
        "run_id": run_id,
        "condition_id": condition.condition_id,
        "condition_label": condition.label,
        "task_id": task["id"],
        "trial": trial,
        "status": "FAILED",
        "response": None,
        "error": None,
        "run_dir": str(run_dir),
    }
    request_id = uuid.uuid4().hex
    system_prompt = _effective_system_prompt(experiment, condition)
    try:
        prompt_bundle = json.dumps(
            {"system": system_prompt, "user": task["prompt"]},
            ensure_ascii=False, indent=2,
        )
        prompt_ref = logger.capture_artifact("model-request.json", prompt_bundle, "application/json")
        logger.emit(
            "model_request", "runner", "implementation", "observed",
            {
                "request_id": request_id,
                "provider": provider["type"],
                "model_id": provider["model"],
                "condition_config_sha256": condition.config_sha256,
            },
            [prompt_ref],
        )
        try:
            response = call_provider(
                provider, system_prompt, task["prompt"],
                condition.mock_responses.get(task["id"]),
            )
        except ProviderError as exc:
            error_ref = logger.capture_artifact("provider-error.txt", str(exc), "text/plain; charset=utf-8")
            logger.emit(
                "model_request_failed", "runtime", "implementation", "failed",
                {"request_id": request_id, "error_type": type(exc).__name__}, [error_ref],
            )
            result["error"] = str(exc)
            logger.finish("failed", f"Provider request failed: {type(exc).__name__}")
            return result

        response_ref = logger.capture_artifact(
            "model-response.txt", response.text, "text/plain; charset=utf-8",
        )
        raw_ref = logger.capture_artifact(
            "provider-response.json", response.raw_response, "application/json",
        )
        logger.emit(
            "model_response", "runtime", "implementation", "observed",
            {
                "request_id": request_id,
                "provider": provider["type"],
                "model_id": provider["model"],
                "provider_request_id": response.provider_request_id,
                "latency_ms": response.latency_ms,
                "finish_reason": response.finish_reason,
                "usage": response.usage,
            },
            [response_ref, raw_ref],
        )
        result.update({
            "response": response.text,
            "usage": response.usage,
            "latency_ms": response.latency_ms,
            "finish_reason": response.finish_reason,
        })
        complete = response.finish_reason == "stop" and bool(response.text.strip())
        if complete:
            result["status"] = "COMPLETED"
            logger.finish("succeeded", "Model request and evidence capture completed. This is not a quality score.")
        else:
            reason = "empty response" if not response.text.strip() else f"unexpected finish_reason={response.finish_reason!r}"
            result["status"] = "INCOMPLETE"
            result["error"] = f"Model response incomplete: {reason}"
            logger.finish("failed", result["error"])
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        try:
            logger.finish("failed", f"Run failed: {type(exc).__name__}")
        except Exception:
            logger.close()
    return result


def run_independent_experiment(
    spec_path: str | Path,
    output: str | Path,
    qbatch_path: str | Path | None = None,
) -> dict[str, Any]:
    # All deterministic/dependency checks happen before output creation or model calls.
    experiment = load_experiment(spec_path)
    metadata = experiment.raw.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("experiment metadata must be an object")
    expected_commit = metadata.get("qbatch_commit")
    verified_commit = _verify_qbatch_revision(qbatch_path, expected_commit)
    logger_type, versions, validators = load_qbatch(qbatch_path)
    logger_version, schema_version, _ = versions
    validate_run = validators[0]
    if not callable(validate_run):
        raise QBatchUnavailable("Q-Batch validate_run is not callable")

    root = Path(output).expanduser().resolve()
    if root.exists() and any(root.iterdir()):
        raise FileExistsError(f"output must be new or empty: {root}")

    seed = experiment.random_seed if experiment.random_seed is not None else secrets.randbits(64)
    rng = random.Random(seed)
    schedule = [
        (task, trial, condition)
        for task in experiment.tasks
        for trial in range(1, experiment.trials_per_task + 1)
        for condition in experiment.conditions
    ]
    rng.shuffle(schedule)
    planned_runs = len(schedule)
    run_keys = [(condition.label, task["id"], trial) for task, trial, condition in schedule]
    if len(run_keys) != len(set(run_keys)):
        raise ValueError("execution plan contains duplicate condition/task/trial identities")

    root.mkdir(parents=True, exist_ok=True)
    (root / "runs").mkdir()
    (root / "workspaces").mkdir()
    (root / "reports").mkdir()
    (root / "controller").mkdir()
    (root / "controller" / "experiment-spec.json").write_bytes(experiment.path.read_bytes())
    plan = [
        {
            "execution_order_index": index,
            "condition_id": condition.condition_id,
            "condition_label": condition.label,
            "task_id": task["id"],
            "trial": trial,
        }
        for index, (task, trial, condition) in enumerate(schedule, start=1)
    ]
    (root / "controller" / "execution-plan.json").write_text(
        json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    condition_map = {
        condition.label: {
            "condition_id": condition.condition_id,
            "condition_config_sha256": condition.config_sha256,
        }
        for condition in experiment.conditions
    }
    (root / "controller" / "condition-map.json").write_text(
        json.dumps(condition_map, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    (root / "manifest.json").write_text(
        json.dumps({
            "schema": "aier-independent-run-manifest/v1",
            "experiment_id": experiment.experiment_id,
            "spec_sha256": experiment.spec_sha256,
            "task_set_sha256": experiment.task_set_sha256,
            "provider": experiment.provider,
            "model_digest": os.environ.get("AI_RUNTIME_MODEL_DIGEST"),
            "runtime_commit": os.environ.get("AI_RUNTIME_COMMIT"),
            "qbatch_logger_version": logger_version,
            "qbatch_schema_version": schema_version,
            "qbatch_commit_expected": expected_commit,
            "qbatch_commit_verified": verified_commit,
            "randomization_seed": seed,
            "planned_runs": planned_runs,
            "execution_plan": plan,
        }, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )

    results: list[dict[str, Any]] = []
    validation_failures: list[str] = []
    aborted_early = False
    abort_reason: str | None = None
    for execution_index, (task, trial, condition) in enumerate(schedule, start=1):
        print(
            f"[{execution_index}/{planned_runs}] START condition={condition.condition_id} task={task['id']} trial={trial}",
            flush=True,
        )
        try:
            result = _execute_one(
                experiment, condition, task, trial, root, logger_type,
                logger_version, schema_version, execution_index, seed,
            )
        except Exception as exc:
            # Setup failures can happen before a logger/run directory exists.
            # Preserve the failure and stop; do not attempt a subsequent request.
            run_id = f"{experiment.experiment_id}-{condition.label}-{_safe(task['id'])}-r{trial:02d}"
            result = {
                "run_id": run_id,
                "condition_id": condition.condition_id,
                "condition_label": condition.label,
                "task_id": task["id"],
                "trial": trial,
                "status": "FAILED",
                "response": None,
                "error": f"{type(exc).__name__}: {exc}",
                "run_dir": None,
                "run_validation": {"status": "NOT_RUN", "error": "setup failed before a Q-Batch run was available"},
            }
            results.append(result)
            aborted_early = True
            abort_reason = f"Run setup failed for {run_id}: {result['error']}"
            break

        try:
            checked = validate_run(result["run_dir"])
            result["run_validation"] = {"status": "PASS", "details": checked}
        except Exception as exc:
            result["run_validation"] = {"status": "FAIL", "error": f"{type(exc).__name__}: {exc}"}
            validation_failures.append(result["run_id"])
        results.append(result)
        print(
            f"[{execution_index}/{planned_runs}] {result['status']} condition={condition.condition_id} "
            f"task={task['id']} trial={trial} qbatch={result['run_validation']['status']}",
            flush=True,
        )
        if result["run_validation"]["status"] != "PASS":
            aborted_early = True
            abort_reason = f"Q-Batch validation failed for {result['run_id']}"
            break
        if result["status"] != "COMPLETED":
            aborted_early = True
            abort_reason = f"Trial did not complete for {result['run_id']}: {result.get('error') or result['status']}"
            break

    report: dict[str, Any] = {
        "report_version": "1.1",
        "classification": "INDEPENDENT_QBATCH_RUNS_AND_EVIDENCE_INTEGRITY_ONLY",
        "comparison_mode": "independent",
        "experiment_id": experiment.experiment_id,
        "title": experiment.title,
        "spec_sha256": experiment.spec_sha256,
        "task_set_sha256": experiment.task_set_sha256,
        "experiment_metadata": metadata,
        "provider": {"type": experiment.provider["type"], "model": experiment.provider["model"]},
        "trials_per_task": experiment.trials_per_task,
        "randomization_seed": seed,
        "run_count": len(results),
        "planned_runs": planned_runs,
        "unattempted_runs": planned_runs - len(results),
        "aborted_early": aborted_early,
        "abort_reason": abort_reason,
        "completed_trials": sum(item["status"] == "COMPLETED" for item in results),
        "failed_trials": sum(item["status"] != "COMPLETED" for item in results),
        "qbatch_validated_runs": sum(item.get("run_validation", {}).get("status") == "PASS" for item in results),
        "qbatch_validation_failures": validation_failures,
        "runs_without_qbatch_log": [item["run_id"] for item in results if item.get("run_validation", {}).get("status") == "NOT_RUN"],
        "conditions": [
            {"condition_id": c.condition_id, "condition_label": c.label, "condition_config_sha256": c.config_sha256}
            for c in experiment.conditions
        ],
        "run_results": results,
        "pair_verification": "NOT_APPLICABLE: runs were executed and verified independently; validate_pair was not called.",
        "quality_scoring": "NOT_PERFORMED: Q-Batch verifies run evidence integrity; it does not grade response quality or establish intervention efficacy.",
    }
    report["status"] = (
        "PASS" if not aborted_early and len(results) == planned_runs
        and report["failed_trials"] == 0 and report["qbatch_validated_runs"] == planned_runs
        else "FAIL"
    )
    (root / "reports" / "batch-report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8",
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aier-independent",
        description="Run independent condition/task batches and verify each run with Q-Batch.",
    )
    parser.add_argument("--spec", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--qbatch-path")
    args = parser.parse_args(argv)
    try:
        report = run_independent_experiment(args.spec, args.output, args.qbatch_path)
    except (OSError, ValueError, QBatchUnavailable) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({key: value for key, value in report.items() if key != "run_results"}, indent=2, sort_keys=True))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
