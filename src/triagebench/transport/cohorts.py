"""Minimal local projections for Boston MIMIC-IV-ED v2.2 and Stanford MC-MED v1.0.1.

Boston triage field definitions: https://mimic.mit.edu/docs/iv/modules/ed/triage.html
Boston age metadata: https://mimic.mit.edu/docs/iv/modules/hosp/patients.html
Stanford field definitions, ESI labels and shifting: https://physionet.org/content/mc-med/1.0.1/
"""

from __future__ import annotations

import csv
import gzip
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
from pyarrow import csv as arrow_csv

from triagebench.data.schema import VITALS

BOSTON_TRIAGE = ("subject_id", "stay_id", "acuity", *VITALS)
BOSTON_EDSTAYS = ("subject_id", "stay_id", "intime")
BOSTON_PATIENTS = ("subject_id", "anchor_age", "anchor_year")
STANFORD_VITALS = ("Triage_Temp", "Triage_HR", "Triage_RR", "Triage_SpO2", "Triage_SBP", "Triage_DBP")
STANFORD_VISITS = ("MRN", "CSN", "Triage_acuity", *STANFORD_VITALS)
STANFORD_TIMES = ("Arrival_time", "Roomed_time")
STANFORD_ESI = {
    "1-Resuscitation": 1,
    "2-Emergent": 2,
    "3-Urgent": 3,
    "4-Semi-Urgent": 4,
    "5-Non-Urgent": 5,
}
ABSENCE_COLUMNS = tuple(f"{vital}_missing" for vital in VITALS)
INVALID_COLUMNS = tuple(f"{vital}_invalid" for vital in VITALS)


class CohortInputError(ValueError):
    """Input validation stopped. Messages contain only fixed reason codes."""


@dataclass(frozen=True)
class CohortRules:
    """Two-tier physiological bounds from the COTB/Xie protocol in common units."""

    ranges: dict[str, tuple[float, float, float, float]] = field(
        default_factory=lambda: {
            "temperature": (14.2, 26.0, 45.0, 47.0),
            "heartrate": (0.0, 0.0, 350.0, 390.0),
            "resprate": (0.0, 0.0, 300.0, 330.0),
            "o2sat": (0.0, 0.0, 100.0, 150.0),
            "sbp": (0.0, 0.0, 375.0, 375.0),
            "dbp": (0.0, 0.0, 375.0, 375.0),
        }
    )
    boston_celsius_like: tuple[float, float] = (25.0, 45.0)
    rooming_min_valid_fraction: float = 0.9
    rooming_max_minutes: float = 10080.0

    def __post_init__(self) -> None:
        if set(self.ranges) != set(VITALS):
            raise ValueError("harmonization_invalid_range_keys")
        for bounds in self.ranges.values():
            if len(bounds) != 4 or not all(np.isfinite(bounds)) or sorted(bounds) != list(bounds):
                raise ValueError("harmonization_invalid_range_bounds")
        celsius = self.boston_celsius_like
        if len(celsius) != 2 or not all(np.isfinite(celsius)) or celsius[0] >= celsius[1]:
            raise ValueError("harmonization_invalid_boston_celsius_range")
        if not 0 < self.rooming_min_valid_fraction <= 1 or not np.isfinite(self.rooming_max_minutes):
            raise ValueError("harmonization_invalid_rooming_rules")
        if self.rooming_max_minutes < 1440:
            raise ValueError("harmonization_invalid_rooming_rules")


@dataclass(frozen=True, repr=False)
class Cohort:
    """Private harmonized frame, mutually exclusive exclusions and private diagnostics."""

    frame: pd.DataFrame
    exclusions: dict[str, int]
    diagnostics: dict = field(default_factory=dict)


def _projection(path: str | Path, fields: tuple[str, ...], table: str) -> pd.DataFrame:
    """Validate only names on the header and materialize only allowlisted fields."""
    path = Path(path)
    compressed = path.suffix.lower() == ".gz"
    open_text = gzip.open if compressed else open
    try:
        with open_text(path, "rt", encoding="utf-8-sig", newline="") as source:
            header = next(csv.reader(source, strict=True))
        if len(set(header)) != len(header) or not set(fields).issubset(header):
            raise CohortInputError(f"{table}_invalid_header")
        with pa.input_stream(path, compression="gzip" if compressed else None) as source:
            table_data = arrow_csv.read_csv(
                source,
                read_options=arrow_csv.ReadOptions(use_threads=False),
                parse_options=arrow_csv.ParseOptions(newlines_in_values=True),
                convert_options=arrow_csv.ConvertOptions(
                    include_columns=list(fields),
                    column_types={field: pa.string() for field in fields},
                    strings_can_be_null=False,
                    quoted_strings_can_be_null=False,
                ),
            )
        return table_data.to_pandas().astype("string")
    except (OSError, EOFError, UnicodeError, csv.Error, StopIteration, pa.ArrowException):
        raise CohortInputError(f"{table}_unreadable_csv") from None


def _normalize_ids(frame: pd.DataFrame, keys: tuple[str, ...], unique: str, table: str) -> None:
    for key in keys:
        values = frame[key].str.strip()
        if not values.str.fullmatch(r"[0-9]+", na=False).all():
            raise CohortInputError(f"{table}_invalid_id")
        values = values.str.lstrip("0")
        if values.eq("").any():
            raise CohortInputError(f"{table}_invalid_id")
        frame[key] = values
    if frame[unique].duplicated().any():
        raise CohortInputError(f"{table}_duplicate_key")


def _counts(**masks: pd.Series) -> dict[str, int]:
    return {reason: int(mask.sum()) for reason, mask in masks.items()}


def _clean_vitals(frame: pd.DataFrame, rules: CohortRules, *, boston: bool) -> pd.DataFrame:
    values = pd.DataFrame(index=frame.index)
    masks = pd.DataFrame(index=frame.index)
    for vital in VITALS:
        raw = frame[vital].str.strip()
        masks[f"{vital}_missing"] = raw.eq("")
        numeric = pd.to_numeric(raw, errors="coerce").astype("float64")
        if vital == "temperature" and boston:
            typed_as_celsius = numeric.between(*rules.boston_celsius_like)
            numeric = numeric.where(typed_as_celsius, (numeric - 32) * (5 / 9))
        minimum, valid_min, valid_max, maximum = rules.ranges[vital]
        # The extremal threshold is inclusive. Round only comparison noise from °F conversion.
        comparisons = numeric.round(10) if vital == "temperature" and boston else numeric
        acceptable = comparisons.between(minimum, maximum)
        if vital != "temperature":
            acceptable &= comparisons.ne(0)
        values[vital] = numeric.where(acceptable).clip(valid_min, valid_max)

    crossed_pressures = values["dbp"].ge(values["sbp"])
    values.loc[crossed_pressures, ["sbp", "dbp"]] = np.nan
    for vital in VITALS:
        masks[f"{vital}_invalid"] = values[vital].isna() & ~masks[f"{vital}_missing"]
    return pd.concat([frame[["patient_id", "visit_id", "esi"]], values, masks], axis=1).reset_index(drop=True)


def read_boston(
    triage_path: str | Path,
    edstays_path: str | Path,
    patients_path: str | Path,
    *,
    rules: CohortRules | None = None,
) -> Cohort:
    """Read an authorized ED/Hosp linkage and retain a conservative adult cohort.

    Boston ED v2.2 does not expose age. The calendar-year proxy is anchor_age
    plus the shifted visit year minus anchor_year. Require a proxy of at least
    19 years so the one-year birthday ambiguity cannot include a 17-year-old.
    """
    rules = rules or CohortRules()
    triage = _projection(triage_path, BOSTON_TRIAGE, "boston_triage")
    stays = _projection(edstays_path, BOSTON_EDSTAYS, "boston_edstays")
    patients = _projection(patients_path, BOSTON_PATIENTS, "boston_patients")
    _normalize_ids(triage, ("subject_id", "stay_id"), "stay_id", "boston_triage")
    _normalize_ids(stays, ("subject_id", "stay_id"), "stay_id", "boston_edstays")
    _normalize_ids(patients, ("subject_id",), "subject_id", "boston_patients")

    joined = stays.merge(
        triage, on="stay_id", how="outer", validate="one_to_one", indicator=True, suffixes=("", "_triage")
    )
    if joined["_merge"].eq("right_only").any():
        raise CohortInputError("boston_triage_visit_without_edstay")
    no_triage = joined["_merge"].eq("left_only")
    frame = joined.loc[~no_triage].drop(columns="_merge")
    if frame["subject_id"].ne(frame["subject_id_triage"]).any():
        raise CohortInputError("boston_triage_patient_mismatch")
    frame = frame.merge(patients, on="subject_id", how="left", validate="many_to_one")

    # Calendar-year subtraction uses dates in the same shifted time coordinate.
    date_text = frame["intime"].str.extract(r"^(\d{4}-\d{2}-\d{2})(?=[ T]|$)", expand=False)
    shifted_year = pd.to_datetime(date_text, format="%Y-%m-%d", errors="coerce").dt.year
    anchor_age = pd.to_numeric(frame["anchor_age"].str.strip(), errors="coerce").astype("float64")
    anchor_year = pd.to_numeric(frame["anchor_year"].str.strip(), errors="coerce").astype("float64")
    age = anchor_age + shifted_year - anchor_year
    age_valid = (
        shifted_year.notna()
        & anchor_age.between(0, 91)
        & anchor_age.mod(1).eq(0)
        & anchor_year.between(2100, 2200)
        & anchor_year.mod(1).eq(0)
        & age.ge(0)
    )
    adult = age_valid & age.ge(19)
    acuity = frame["acuity"].str.strip()
    empty_esi = acuity.eq("")
    valid_esi = acuity.str.fullmatch(r"[1-5](?:\.0+)?", na=False)
    exclusions = {
        "no_triage": int(no_triage.sum()),
        **_counts(
            age_unavailable=~age_valid,
            age_below_boundary=age_valid & age.lt(18),
            age_boundary=age_valid & age.eq(18),
            esi_missing=adult & empty_esi,
            esi_invalid=adult & ~empty_esi & ~valid_esi,
        ),
    }
    eligible = frame.loc[adult & valid_esi].rename(
        columns={"subject_id": "patient_id", "stay_id": "visit_id"}
    )
    eligible = eligible.assign(esi=acuity.loc[eligible.index].str[0].astype("int8"))
    return Cohort(_clean_vitals(eligible, rules, boston=True), exclusions)


def _utc_timestamp(text: str) -> datetime | None:
    try:
        value = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    return value if value.utcoffset() is not None else None


def _rooming_bin(arrival: str, roomed: str, max_minutes: float) -> str:
    if not arrival.strip() or not roomed.strip():
        return "timestamp_missing"
    start, end = _utc_timestamp(arrival), _utc_timestamp(roomed)
    if start is None or end is None:
        return "timestamp_invalid"
    minutes = (end - start).total_seconds() / 60
    if minutes < 0:
        return "negative_interval"
    if minutes > max_minutes:
        return "above_plausibility_bound"
    if minutes <= 5:
        return "at_most_5min"
    if minutes <= 30:
        return "over_5_to_30min"
    if minutes <= 120:
        return "over_30_to_120min"
    if minutes <= 1440:
        return "over_120_to_1440min"
    return "over_1440min"


def _rooming_diagnostic(raw: pd.DataFrame, harmonized: pd.DataFrame, rules: CohortRules) -> dict:
    # Per-MRN datetime shift is documented as common across fields. An interval
    # still needs data quality checks and does not timestamp ESI/vital entry.
    categories = tuple(
        _rooming_bin(arrival, roomed, rules.rooming_max_minutes)
        for arrival, roomed in raw.loc[:, list(STANFORD_TIMES)].itertuples(index=False, name=None)
    )
    status = harmonized[["esi"]].assign(
        original_any_missing=harmonized[list(ABSENCE_COLUMNS)].any(axis=1), interval=categories
    )
    plausible = {
        "at_most_5min",
        "over_5_to_30min",
        "over_30_to_120min",
        "over_120_to_1440min",
        "over_1440min",
    }
    bins: dict[str, dict[str, int]] = {}
    quality: dict[str, bool] = {}
    quality_by_stratum: dict[str, bool] = {}
    for esi, stratum in status.groupby("esi", sort=True):
        key = str(esi)
        quality[key] = bool(stratum["interval"].isin(plausible).mean() >= rules.rooming_min_valid_fraction)
        for missing, group in stratum.groupby("original_any_missing", sort=True):
            split_key = f"esi{esi}_{'missing' if missing else 'complete'}"
            counts = group["interval"].value_counts()
            quality_by_stratum[split_key] = bool(
                group["interval"].isin(plausible).mean() >= rules.rooming_min_valid_fraction
            )
            # On a failed quality check, collapse the plausible bins into one
            # count and keep only failure categories separately for diagnosis.
            if not (quality[key] and quality_by_stratum[split_key]):
                valid = int(counts.reindex(sorted(plausible), fill_value=0).sum())
                counts = counts.drop(labels=list(plausible), errors="ignore")
                counts.loc["plausible_interval"] = valid
            bins[split_key] = {name: int(count) for name, count in counts.items()}
    return {
        "quality_by_esi": quality,
        "quality_by_esi_and_absence": quality_by_stratum,
        "visit_counts_by_esi_and_absence": bins,
    }


def read_stanford(
    visits_path: str | Path,
    *,
    rules: CohortRules | None = None,
    include_rooming: bool = False,
) -> Cohort:
    """Read documented triage data for Stanford adults in monitored beds.

    The source used actual age at inclusion. The released Age field was
    perturbed by up to two years and is intentionally not used to re-screen.
    """
    rules = rules or CohortRules()
    fields = STANFORD_VISITS + STANFORD_TIMES if include_rooming else STANFORD_VISITS
    frame = _projection(visits_path, fields, "stanford_visits")
    _normalize_ids(frame, ("MRN", "CSN"), "CSN", "stanford_visits")
    labels = frame["Triage_acuity"].str.strip()
    esi = labels.map(STANFORD_ESI)
    missing = labels.isin(("", "Unknown"))
    eligible = frame.loc[esi.notna()].rename(
        columns={"MRN": "patient_id", "CSN": "visit_id", **dict(zip(STANFORD_VITALS, VITALS, strict=True))}
    )
    eligible = eligible.assign(esi=esi.loc[eligible.index].astype("int8"))
    harmonized = _clean_vitals(eligible, rules, boston=False)
    diagnostics = {"rooming": _rooming_diagnostic(eligible, harmonized, rules)} if include_rooming else {}
    return Cohort(harmonized, _counts(esi_missing=missing, esi_invalid=~missing & esi.isna()), diagnostics)


def write_synthetic_inputs(
    root: Path, *, seed: int = 20261127, patients: int = 1200
) -> tuple[Path, Path, Path, Path]:
    """Write fabricated Boston triage, ED stays, Hosp patients, and Stanford visits."""
    root.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    triage = root / "synthetic_boston_triage.csv"
    edstays = root / "synthetic_boston_edstays.csv"
    patient_path = root / "synthetic_boston_patients.csv"
    visits = root / "synthetic_stanford_visits.csv"
    labels = dict(zip(STANFORD_ESI.values(), STANFORD_ESI, strict=True))
    healthy = np.array([36.8, 85, 16, 98.5, 120, 74])
    scales = np.array([0.5, 12, 3, 1.2, 13, 8])
    severity_change = np.array([0.08, 3, 0.6, -0.5, 2, 1])
    with (
        triage.open("w", newline="", encoding="utf-8") as triage_file,
        edstays.open("w", newline="", encoding="utf-8") as edstays_file,
        patient_path.open("w", newline="", encoding="utf-8") as patient_file,
        visits.open("w", newline="", encoding="utf-8") as visits_file,
    ):
        bt, bs, bp, st = (
            csv.writer(handle) for handle in (triage_file, edstays_file, patient_file, visits_file)
        )
        bt.writerow((*BOSTON_TRIAGE, "pain", "chiefcomplaint"))
        bs.writerow((*BOSTON_EDSTAYS, "disposition"))
        bp.writerow((*BOSTON_PATIENTS, "gender"))
        st.writerow((*STANFORD_VISITS, *STANFORD_TIMES, "Age", "CC", "Dx_name"))
        for i in range(patients):
            patient = i + 1
            bp.writerow((patient, 45, 2175, "excluded synthetic field"))
            for visit_no in range(1 + (i % 3 == 0)):
                visit = 2 * i + visit_no + 1
                for boston in (True, False):
                    esi = (i + visit_no + (0 if boston else 1)) % 5 + 1
                    values = healthy + (3 - esi) * severity_change + rng.normal(0, scales)
                    if boston:
                        values[0] = values[0] * (9 / 5) + 32
                    mask = rng.random(len(VITALS)) < (0.16 if esi <= 2 else 0.07)
                    if rng.random() < (0.05 if esi <= 2 else 0.02):
                        mask[:] = True
                    observed = [
                        "" if missing else round(float(value), 3)
                        for value, missing in zip(values, mask, strict=True)
                    ]
                    if boston:
                        bt.writerow((patient, visit, esi, *observed, "excluded pain", "excluded complaint"))
                        bs.writerow((patient, visit, "2175-05-01 10:30:00", "excluded disposition"))
                    else:
                        st.writerow(
                            (
                                patient,
                                visit,
                                labels[esi],
                                *observed,
                                "2326-05-01T12:00:00Z",
                                "2326-05-01T12:04:00Z",
                                45,
                                "excluded complaint",
                                "excluded diagnosis",
                            )
                        )
    return triage, edstays, patient_path, visits
