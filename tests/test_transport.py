"""Independent numeric checks and local executor regressions using only fabricated inputs."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from triagebench.transport import __main__ as cli
from triagebench.transport.analysis import association, interval, log_or, protected_table, support
from triagebench.transport.cohorts import STANFORD_VISITS, VITALS, CohortInputError, read_stanford
from triagebench.transport.prediction import Imputation, _paired_bootstrap, partition, rps, run_prediction
from triagebench.transport.storage import Refused, sha256, task_result, write_json


def frame(seed=21, patients=100):
    random = np.random.default_rng(seed)
    groups = np.arange(2 * patients) // 2
    values = random.normal(size=(len(groups), len(VITALS)))
    masks = random.random(values.shape) < 0.25
    values[masks] = np.nan
    result = pd.DataFrame(values, columns=VITALS)
    result["patient_id"] = groups.astype(str)
    result["esi"] = np.tile(np.arange(1, 6), len(groups) // 5)
    for index, vital in enumerate(VITALS):
        result[f"{vital}_missing"] = masks[:, index]
        result[f"{vital}_invalid"] = False
    return result


def test_truncated_csv_cannot_become_all_absent(tmp_path):
    file = tmp_path / "fake_stanford.csv"
    header = ",".join(STANFORD_VISITS)
    file.write_text(header + "\n1,2,3-Urgent\n", encoding="utf-8")
    with pytest.raises(CohortInputError, match=r"^stanford_visits_unreadable_csv$"):
        read_stanford(file)
    file.write_text(header + "\n1,2,3-Urgent,,,,,,\n", encoding="utf-8")
    eligible = read_stanford(file).frame
    assert eligible.loc[:, [f"{vital}_missing" for vital in VITALS]].to_numpy().all()


def test_cluster_estimation_sign_support_and_inference_gate():
    # Identical profiles within a site make each bootstrap replicate exact.
    boston = np.tile((6, 12, 9, 3), (15, 1))
    stanford = np.tile((6, 18, 9, 3), (11, 1))
    assert np.exp(log_or(boston.sum(axis=0))) == pytest.approx(6)
    result = association(boston, stanford, 99, 12, (True, True), comparable=True)
    expected = np.log(1.5)
    assert result["stanford_minus_boston"]["ci95"] == pytest.approx([expected, expected])
    unavailable = stanford * np.array([1, 1, 1, 0])
    result = association(boston, unavailable, 99, 12, (True, False), comparable=True)
    assert result["boston"]["ci95"] == pytest.approx([np.log(6)] * 2)
    assert result["stanford"]["log_or"] is None
    assert result["stanford_minus_boston"]["ci95"] is None
    negative_review = association(boston, stanford, 99, 12, (True, True), comparable=False)
    assert negative_review["stanford_minus_boston"]["ci95"] is None
    assert negative_review["stanford_minus_boston"]["difference_log_or"] is None
    assert interval([0.0] * 99 + [np.nan]) == {"ci95": None, "draws": 100, "invalid": 1}


def test_effective_support_accounts_for_repeat_visits():
    source = frame()
    report, cells = support(source, 1, 1)
    assert report["visits"] == len(source)
    assert cells.sum() == len(source)
    assert np.asarray(report["pattern_counts"]).sum() == len(source)
    for cell in report["primary_cells"].values():
        assert cell["effective_patients"] <= cell["patients"] <= cell["visits"]


def test_probability_validation_and_paired_resampling():
    one_hot = np.eye(5)
    assert rps(one_hot, np.arange(1, 6)) == pytest.approx([0] * 5)
    assert rps(one_hot[[4, 0]], [1, 5]) == pytest.approx([1, 1])
    assert rps([[0.0, 0.25, 0.5, 0.0, 0.25]], [3])[0] == pytest.approx(0.046875)
    for invalid in ([[0, 0, 0, 1.1, 0]], [[0, 0, 0, np.nan, 1]], [[0, 0, -0.1, 1.1, 0]]):
        with pytest.raises(ValueError):
            rps(invalid, [3])
    grouped = pd.DataFrame({"patient_id": ["a", "a", "b"]})
    sample = _paired_bootstrap(grouped, np.array([[0.0, 0.0], [0.0, 0.0], [1.0, -1.0]]), 100, 21)
    assert set(sample[:, 0]) == {0, 1 / 3, 1}
    np.testing.assert_array_equal(sample[:, 0], -sample[:, 1])


def test_training_median_signature_and_aligned_values():
    source = frame()
    train, validation, test = partition(source, 17)
    groups = [set(source.patient_id.iloc[indices]) for indices in (train, validation, test)]
    assert not any(left & right for i, left in enumerate(groups) for right in groups[i + 1 :])
    imputer = Imputation.fit(source.iloc[train])
    target = source.iloc[test].copy()
    target["temperature"] = np.where(target.temperature.isna(), np.nan, 77.0)
    signature = imputer.signature(target)["temperature"]
    assert signature["observed_equal_to_training_median"] == 0
    assert signature["imputed_equal_to_training_median"] > 0
    assert imputer.medians[0] != 77.0
    arms = imputer.transform(target, np.random.default_rng(19), True)
    np.testing.assert_array_equal(arms["values"], arms["values_mask"][:, :6])
    np.testing.assert_array_equal(arms["stochastic"], arms["stochastic_mask"][:, :6])
    missing = target.temperature.isna().to_numpy()
    assert set(arms["stochastic"][missing, 0]) <= set(imputer.observed[0])


def test_frozen_decisions_ignore_external_label_and_extra_column():
    source = frame()
    external = frame(seed=910)
    changed = external.assign(esi=6 - external.esi, text="fabricated forbidden input")
    args = ("logistic", source, external, [{"C": 0.1}], 3, 1, 50, 0.01)
    first = run_prediction(*args)
    second = run_prediction(*args[:2], changed, *args[3:])
    assert first["frozen_boston"] == second["frozen_boston"]
    assert first["boston"] == second["boston"]
    assert first["stanford"] != second["stanford"]
    assert "stochastic" not in first["stanford"]["arms"]


def test_complementary_suppression_avoids_deduction_with_known_total():
    matrix = [[2, 41, 0, 13], [0, 0, 11, 39], [0, 0, 0, 1]]
    released = protected_table(matrix)
    assert released == [
        ["suppressed"] * 4,
        [0, 0, 11, 39],
        ["suppressed"] * 4,
    ]
    # Even with row sum 56, different values in the primary cell yield the same release.
    assert protected_table([[3, 40, 0, 13], matrix[1], matrix[2]]) == released


def test_refuses_missing_route_and_external_synthetic_paths(tmp_path):
    candidate = str(tmp_path / "secret-fabricated-csv-name")
    command = [
        cli.sys.executable,
        "-m",
        "triagebench.transport",
        "run",
        "--out",
        str(tmp_path / "run"),
        "--boston-triage",
        candidate,
    ]
    for mode in ("synthetic", "empirical"):
        execution = subprocess.run([*command, "--mode", mode], capture_output=True, text=True, check=False)
        assert execution.returncode == 2
        assert candidate not in execution.stdout + execution.stderr
        assert not (tmp_path / "run").exists()


def test_retry_preserves_partial_failure_and_uses_verified_receipt(tmp_path, monkeypatch, capsys):
    root = tmp_path.resolve()
    write_json(root / "manifest.json", {"bound": {"matrix": ["audit"], "protocol": {"max_attempts": 2}}})
    config = {"max_attempts": 2, "threads": 1, "timeouts_seconds": {"audit": 5, "prediction": 5}}
    monkeypatch.setattr(cli, "_resource_check", lambda *_: None)
    monkeypatch.setattr(cli, "private_dir", lambda _: None)
    calls = []

    def simulate(command, **_):
        work = Path(command[-1]).parent
        calls.append(work.name)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, 5)
        result = work / "result.json"
        write_json(result, {"synthetic": True})
        relative = result.relative_to(work.parent).as_posix()
        write_json(
            work.parent / "receipt.json",
            {
                "state": "complete",
                "exit_code": 0,
                "result": relative,
                "artifacts": {relative: sha256(result)},
                "manifest_sha256": sha256(root / "manifest.json"),
            },
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli.subprocess, "run", simulate)
    assert cli.run_task(root, "audit", config, {}) is False
    cli.status(SimpleNamespace(out=root))
    assert "timeout" in capsys.readouterr().out
    assert cli.run_task(root, "audit", config, {})
    assert cli.run_task(root, "audit", config, {})
    assert calls == ["attempt-01", "attempt-02"]
    state = root / "stages" / "audit" / "attempt-01" / "controller.json"
    assert json.loads(state.read_text(encoding="utf-8"))["exit_code"] == 124
    write_json(root / "manifest.json", {"bound": {"mode": "tampered"}})
    with pytest.raises(Refused, match="invalid_stage_receipt"):
        task_result(root, "audit")
