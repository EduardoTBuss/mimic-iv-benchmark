"""Fabricated public-schema input fixtures for the transport adapters."""

import csv
import gzip
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pyarrow import csv as arrow_csv

from triagebench.transport.cohorts import (
    ABSENCE_COLUMNS,
    BOSTON_EDSTAYS,
    BOSTON_PATIENTS,
    BOSTON_TRIAGE,
    INVALID_COLUMNS,
    STANFORD_ESI,
    STANFORD_TIMES,
    STANFORD_VISITS,
    VITALS,
    CohortInputError,
    CohortRules,
    read_boston,
    read_stanford,
    write_synthetic_inputs,
)

PROJECTION = ("patient_id", "visit_id", "esi", *VITALS, *ABSENCE_COLUMNS, *INVALID_COLUMNS)


def _csv(path, header, rows):
    open_text = gzip.open if Path(path).suffix == ".gz" else open
    with open_text(path, "wt", newline="", encoding="utf-8") as sink:
        writer = csv.writer(sink)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def _boston(tmp_path, triage, stays, patients):
    return (
        _csv(
            tmp_path / "test_triage.csv.gz",
            (*BOSTON_TRIAGE, "pain", "chiefcomplaint"),
            [(*row, "excluded", "excluded") for row in triage],
        ),
        _csv(
            tmp_path / "test_edstays.csv.gz",
            (*BOSTON_EDSTAYS, "disposition"),
            [(*row, "excluded") for row in stays],
        ),
        _csv(
            tmp_path / "test_patients.csv.gz",
            (*BOSTON_PATIENTS, "gender"),
            [(*row, "excluded") for row in patients],
        ),
    )


def _stanford(tmp_path, records):
    return _csv(
        tmp_path / "test_visits.csv",
        (*STANFORD_VISITS, *STANFORD_TIMES, "Age", "CC"),
        [(*row, 17, "excluded") for row in records],
    )


def _visit(patient, visit, label, vitals=(36.7, 80, 18, 98, 128, 78), roomed="2333-02-15T00:02:00Z"):
    return patient, visit, label, *vitals, "2333-02-14T23:58:00Z", roomed


def test_boston_age_join_unit_conversion_and_missingness(tmp_path):
    triage = [
        (10, 1, "2.0000", 98.6, "", "xyz", "NA", 70, 80),
        (10, 2, 1, 36.7, 92, 15, 109, 120, 75),  # Documented possible Celsius entry.
        (11, 3, 3, 98.6, 92, 15, 98, 120, 75),
        (12, 4, 3, 98.6, 92, 15, 98, 120, 75),
        (13, 5, 3, 98.6, 92, 15, 98, 120, 75),
        (10, 6, "", 98.6, 92, 15, 98, 120, 75),
        (10, 7, "4.1", 98.6, 92, 15, 98, 120, 75),
        (14, 8, 5, 57.56, 0, 331, 99, 120, 75),
        (14, 9, 5, 116.6, 91, 17, 99, 120, 75),
    ]
    stays = [(row[0], row[1], "2182-12-31 20:30:00") for row in triage]
    stays.append((10, 100, "2182-01-01 12:30:00"))
    patients = [(10, 19, 2182), (11, 16, 2181), (12, 20, 2184), (14, 18, 2181)]
    cohort = read_boston(*_boston(tmp_path, triage, stays, patients))
    assert cohort.exclusions == {
        "no_triage": 1,
        "age_unavailable": 1,
        "age_below_boundary": 1,
        "age_boundary": 1,
        "esi_missing": 1,
        "esi_invalid": 1,
    }
    assert tuple(cohort.frame.columns) == PROJECTION
    assert len(cohort.frame) + sum(cohort.exclusions.values()) == len(stays)
    frame = cohort.frame.set_index("visit_id")
    assert frame["esi"].to_dict() == {"1": 2, "2": 1, "8": 5, "9": 5}
    assert frame["temperature"].to_dict() == pytest.approx({"1": 37, "2": 36.7, "8": 26, "9": 45})
    assert pd.isna(frame.loc["1", "heartrate"])
    assert frame.loc["1", "heartrate_missing"]
    assert not frame.loc["1", "heartrate_invalid"]
    for vital in ("resprate", "o2sat", "sbp", "dbp"):
        assert pd.isna(frame.loc["1", vital])
        assert frame.loc["1", f"{vital}_invalid"]
        assert not frame.loc["1", f"{vital}_missing"]
    assert frame.loc["2", "o2sat"] == 100
    assert not frame.loc["2", "o2sat_invalid"]
    assert frame.loc["8", "heartrate_invalid"]
    assert frame.loc["8", "resprate_invalid"]


def test_stanford_uses_exact_labels_public_units_and_adult_selection(tmp_path, monkeypatch):
    records = [_visit(1, i, label) for i, label in enumerate(STANFORD_ESI, start=1)]
    records.extend(
        _visit(2, i, label)
        for i, label in enumerate(
            ["", "Unknown", "1-Non-Urgent", "3", "XX3-Urgent", "3-Urgent-other", " 5-Non-Urgent "], start=6
        )
    )
    records.append(_visit(3, 13, "4-Semi-Urgent", ("98.6", "  ", "nan", "inf", 128, 78)))
    path = _stanford(tmp_path, records)
    projected = []
    read_csv = arrow_csv.read_csv

    def observed_projection(*args, **kwargs):
        projected.append(tuple(kwargs["convert_options"].include_columns))
        return read_csv(*args, **kwargs)

    monkeypatch.setattr(arrow_csv, "read_csv", observed_projection)
    cohort = read_stanford(path)
    assert projected == [STANFORD_VISITS]
    assert tuple(cohort.frame.columns) == PROJECTION
    assert cohort.exclusions == {"esi_missing": 2, "esi_invalid": 4}
    assert cohort.diagnostics == {}
    assert cohort.frame["esi"].to_list() == [1, 2, 3, 4, 5, 5, 4]
    assert cohort.frame.loc[0, "temperature"] == 36.7
    atypical = cohort.frame.loc[6]
    assert atypical["temperature_invalid"]
    assert atypical["heartrate_missing"] and not atypical["heartrate_invalid"]
    assert atypical["resprate_invalid"] and atypical["o2sat_invalid"]


@pytest.mark.parametrize(
    ("table", "reason"),
    [
        ("triage", "boston_triage_duplicate_key"),
        ("stays", "boston_edstays_duplicate_key"),
        ("patients", "boston_patients_duplicate_key"),
        ("patient_mismatch", "boston_triage_patient_mismatch"),
        ("orphan", "boston_triage_visit_without_edstay"),
    ],
)
def test_boston_rejects_ambiguous_or_inconsistent_joins(tmp_path, table, reason):
    triage = [(5, 1, 5, 98.6, 92, 15, 98, 120, 75)]
    stays = [(5, 1, "2182-12-31 20:30:00")]
    patients = [(5, 45, 2182)]
    if table == "triage":
        triage *= 2
    if table == "stays":
        stays *= 2
    if table == "patients":
        patients *= 2
    if table == "patient_mismatch":
        stays[0] = (6, 1, stays[0][2])
    if table == "orphan":
        stays[0] = (5, 2, stays[0][2])
    with pytest.raises(CohortInputError, match=f"^{reason}$"):
        read_boston(*_boston(tmp_path, triage, stays, patients))


def test_bad_stanford_ids_and_duplicate_keys_fail_without_echo(tmp_path):
    invalid = _stanford(tmp_path, [_visit("PRIVATE_MARKER", 1, "2-Emergent")])
    with pytest.raises(CohortInputError, match="^stanford_visits_invalid_id$"):
        read_stanford(invalid)
    duplicate = _stanford(tmp_path, [_visit(1, "01", "2-Emergent"), _visit(2, 1, "3-Urgent")])
    with pytest.raises(CohortInputError, match="^stanford_visits_duplicate_key$"):
        read_stanford(duplicate)


def test_invalid_header_fails_without_echo(tmp_path):
    path = _csv(tmp_path / "test_visits.csv", (*STANFORD_VISITS, "CSN", "PRIVATE_MARKER"), [])
    with pytest.raises(CohortInputError, match="^stanford_visits_invalid_header$"):
        read_stanford(path)


def test_rooming_uses_shifted_intervals_and_keeps_quality_failures_private(tmp_path):
    path = _stanford(
        tmp_path,
        [
            _visit(1, 1, "1-Resuscitation"),
            _visit(1, 2, "1-Resuscitation", vitals=("", 80, 18, 98, 128, 78)),
            _visit(2, 3, "2-Emergent", roomed="2333-02-14T23:57:00Z"),
            _visit(3, 4, "2-Emergent", roomed="2333-02-24T00:02:00Z"),
            _visit(4, 5, "2-Emergent", roomed="PRIVATE_MARKER"),
            _visit(5, 6, "2-Emergent", roomed=""),
            _visit(6, 7, "2-Emergent"),
        ],
    )
    outcome = read_stanford(path, include_rooming=True)
    assert tuple(outcome.frame.columns) == PROJECTION
    pd.testing.assert_frame_equal(outcome.frame, read_stanford(path).frame)
    rooming = outcome.diagnostics["rooming"]
    assert rooming["quality_by_esi"] == {"1": True, "2": False}
    assert rooming["visit_counts_by_esi_and_absence"] == {
        "esi1_complete": {"at_most_5min": 1},
        "esi1_missing": {"at_most_5min": 1},
        "esi2_complete": {
            "negative_interval": 1,
            "above_plausibility_bound": 1,
            "timestamp_invalid": 1,
            "timestamp_missing": 1,
            "plausible_interval": 1,
        },
    }


def test_fabricated_inputs_are_replayable_and_have_repeated_patients(tmp_path):
    first = write_synthetic_inputs(tmp_path / "first", seed=9, patients=80)
    second = write_synthetic_inputs(tmp_path / "second", seed=9, patients=80)
    assert [file.read_bytes() for file in first] == [file.read_bytes() for file in second]
    for cohort in (read_boston(*first[:3]), read_stanford(first[3])):
        frame = cohort.frame
        assert set(frame["esi"]) == {1, 2, 3, 4, 5}
        assert frame["patient_id"].nunique() < len(frame)
        assert frame[list(ABSENCE_COLUMNS)].any().all()
        assert not np.any(frame[list(INVALID_COLUMNS)])


def test_harmonization_config_rejects_inverted_bounds():
    rules = CohortRules()
    invalid_ranges = {**rules.ranges, "temperature": (45, 26, 14.2, 47)}
    with pytest.raises(ValueError, match="harmonization_invalid_range_bounds"):
        CohortRules(ranges=invalid_ranges)
