from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ai_experiment_runtime.independent import run_independent_experiment
from ai_experiment_runtime.qbatch import load_qbatch

Q_BATCH_PATH = os.environ.get("Q_BATCH_PATH")


@unittest.skipUnless(Q_BATCH_PATH, "Q_BATCH_PATH must point to the pinned Q-Batch checkout")
class IndependentQBatchTests(unittest.TestCase):
    def test_runs_are_independent_and_each_is_qbatch_verified_without_pairing(self) -> None:
        spec = {
            "schema_version": "1.0", "experiment_id": "independent-fixture",
            "title": "Independent runner fixture",
            "provider": {"type": "mock", "model": "fixture-v1"}, "system_prompt": "",
            "tasks": [{"id": "batch-01", "prompt": "One frozen batch."}],
            "conditions": [
                {"id": "plain", "label": "A", "system_instruction": "Plain instructions.", "mock_responses": {"batch-01": "plain answer"}},
                {"id": "mp", "label": "B", "system_instruction": "MP instructions.", "mock_responses": {"batch-01": "MP answer"}},
            ],
            "trials_per_task": 1, "random_seed": 42,
        }
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            spec_path = folder / "experiment.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            output = folder / "output"
            validate_run = load_qbatch(Q_BATCH_PATH)[2][0]
            with patch("ai_experiment_runtime.independent._verify_qbatch_revision", return_value=None):
                report = run_independent_experiment(spec_path, output, Q_BATCH_PATH)
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["comparison_mode"], "independent")
            self.assertEqual(report["run_count"], 2)
            self.assertEqual(report["qbatch_validated_runs"], 2)
            self.assertIn("validate_pair was not called", report["pair_verification"])
            self.assertEqual({row["condition_id"] for row in report["run_results"]}, {"plain", "mp"})
            self.assertEqual(len({row["run_id"] for row in report["run_results"]}), 2)
            self.assertTrue(all(row["run_validation"]["status"] == "PASS" for row in report["run_results"]))
            self.assertEqual(len({row["run_dir"] for row in report["run_results"]}), 2)
            top_manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(top_manifest["planned_runs"], 2)
            self.assertTrue((output / "controller" / "experiment-spec.json").is_file())
            self.assertTrue((output / "controller" / "execution-plan.json").is_file())
            for row in report["run_results"]:
                self.assertEqual(validate_run(row["run_dir"])["run_id"], row["run_id"])


class IndependentPreflightAndFailFastTests(unittest.TestCase):
    def _spec(self, folder: Path) -> Path:
        spec = {
            "schema_version": "1.0", "experiment_id": "preflight-fixture", "title": "Preflight fixture",
            "provider": {"type": "mock", "model": "fixture-v1"},
            "tasks": [{"id": "batch-01", "prompt": "First batch."}, {"id": "batch-02", "prompt": "Second batch."}],
            "conditions": [
                {"id": "plain", "label": "A", "system_instruction": "Plain."},
                {"id": "memory-prism", "label": "B", "system_instruction": "MP."},
            ],
            "trials_per_task": 1, "random_seed": 7,
        }
        path = folder / "experiment.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        return path

    def _load_qbatch(self, validate_run: Mock | None = None):
        versions = ("0.1.0", "1.0", lambda: "2026-12-10T00:00:00Z")
        return object, versions, (validate_run or Mock(return_value={"status": "succeeded"}), Mock(side_effect=AssertionError("pair validation forbidden")))

    def test_qbatch_revision_helper_compares_full_commit_sha(self) -> None:
        from ai_experiment_runtime import independent
        expected = "c" * 40
        with patch.object(independent, "qbatch_root", return_value=Path("/fake/qbatch")), \
             patch.object(independent.subprocess, "run", return_value=SimpleNamespace(stdout=expected)) as run_git:
            self.assertEqual(independent._verify_qbatch_revision("/fake/qbatch", expected), expected)
            run_git.assert_called_once()
        with patch.object(independent, "qbatch_root", return_value=Path("/fake/qbatch")), \
             patch.object(independent.subprocess, "run", return_value=SimpleNamespace(stdout="d" * 40)):
            with self.assertRaises(independent.QBatchUnavailable):
                independent._verify_qbatch_revision("/fake/qbatch", expected)

    def test_qbatch_pin_mismatch_fails_before_output_creation_or_model_call(self) -> None:
        from ai_experiment_runtime import independent
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            spec_path = self._spec(folder)
            output = folder / "output"
            with patch.object(independent, "_verify_qbatch_revision", side_effect=independent.QBatchUnavailable("pin mismatch")), \
                 patch.object(independent, "load_qbatch") as load_qbatch, \
                 patch.object(independent, "_execute_one") as execute_one:
                with self.assertRaises(independent.QBatchUnavailable):
                    independent.run_independent_experiment(spec_path, output)
                load_qbatch.assert_not_called()
                execute_one.assert_not_called()
            self.assertFalse(output.exists())

    def test_invalid_first_qbatch_log_stops_remaining_model_requests(self) -> None:
        from ai_experiment_runtime import independent
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            spec_path = self._spec(folder)
            output = folder / "output"
            validate_run = Mock(side_effect=ValueError("broken Q-Batch evidence"))
            fake = {"run_id": "first-run", "condition_label": "A", "task_id": "batch-01", "trial": 1,
                    "status": "COMPLETED", "response": "fixture", "error": None, "run_dir": str(folder / "fake-run")}
            with patch.object(independent, "_verify_qbatch_revision", return_value=None), \
                 patch.object(independent, "load_qbatch", return_value=self._load_qbatch(validate_run)), \
                 patch.object(independent, "_execute_one", return_value=fake) as execute_one:
                report = independent.run_independent_experiment(spec_path, output)
            self.assertEqual(execute_one.call_count, 1)
            self.assertEqual(validate_run.call_count, 1)
            self.assertEqual(report["status"], "FAIL")
            self.assertTrue(report["aborted_early"])
            self.assertEqual(report["run_count"], 1)
            self.assertEqual(report["planned_runs"], 4)
            self.assertEqual(report["unattempted_runs"], 3)
            self.assertEqual(report["qbatch_validation_failures"], ["first-run"])

    def test_setup_failure_is_reported_and_stops_before_next_request(self) -> None:
        from ai_experiment_runtime import independent
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            spec_path = self._spec(folder)
            output = folder / "output"
            with patch.object(independent, "_verify_qbatch_revision", return_value=None), \
                 patch.object(independent, "load_qbatch", return_value=self._load_qbatch()), \
                 patch.object(independent, "_execute_one", side_effect=OSError("workspace unavailable")) as execute_one:
                report = independent.run_independent_experiment(spec_path, output)
            self.assertEqual(execute_one.call_count, 1)
            self.assertEqual(report["status"], "FAIL")
            self.assertTrue(report["aborted_early"])
            self.assertEqual(report["run_count"], 1)
            self.assertEqual(report["runs_without_qbatch_log"], [report["run_results"][0]["run_id"]])


if __name__ == "__main__":
    unittest.main()
