"""Visit-weighted estimation using patient-cluster resampling."""

from collections.abc import Iterable

import numpy as np

from .cohorts import VITALS

LEVELS = np.arange(1, 6)
CELL_LABELS = ("high_present", "high_missing", "low_present", "low_missing")


def undocumented(frame):
    return frame[[f"{vital}_missing" for vital in VITALS]].to_numpy(dtype=bool)


def patterns(frame):
    absent = undocumented(frame)
    return absent @ (1 << np.arange(len(VITALS)))


def patient_cells(frame, group, columns):
    _, index = np.unique(frame.patient_id.to_numpy(), return_inverse=True)
    output = np.zeros((index.size and index.max() + 1, columns), dtype=np.int64)
    np.add.at(output, (index, group), 1)
    return output


def support(frame, minimum_effective, minimum_esi_patients):
    """Full support is an authorized-host artifact."""
    yes = undocumented(frame)
    count = yes.sum(axis=1)
    esi = frame.esi.to_numpy(dtype=int)
    primary = patient_cells(frame, 2 * (esi > 2) + (count > 0), 4)
    cell_totals = primary.sum(axis=0)
    cell_patients = (primary > 0).sum(axis=0)
    squares = np.square(primary, dtype=float).sum(axis=0)
    effective = np.divide(cell_totals.astype(float) ** 2, squares, out=np.zeros(4), where=squares > 0)
    categories = patterns(frame)
    pattern_counts = np.zeros((5, 64), dtype=int)
    np.add.at(pattern_counts, (esi - 1, categories), 1)
    rows = {}
    invalid = frame[[f"{vital}_invalid" for vital in VITALS]].to_numpy(dtype=bool)
    for level in LEVELS:
        mask = esi == level
        by_count = np.bincount(count[mask], minlength=7)
        rows[str(level)] = {
            "visits": int(mask.sum()),
            "patients": int(frame.loc[mask, "patient_id"].nunique()),
            "any_missing": int(by_count[1:].sum()),
            "partial_missing": int(by_count[1:-1].sum()),
            "all_missing": int(by_count[-1]),
            "by_number": by_count.tolist(),
            "missing_by_vital": dict(zip(VITALS, yes[mask].sum(axis=0).tolist(), strict=True)),
            "invalid_by_vital": dict(zip(VITALS, invalid[mask].sum(axis=0).tolist(), strict=True)),
        }
    return {
        "visits": len(frame),
        "patients": int(frame.patient_id.nunique()),
        "by_esi": rows,
        "primary_cells": {
            key: {"visits": int(n), "patients": int(p), "effective_patients": float(e)}
            for key, n, p, e in zip(CELL_LABELS, cell_totals, cell_patients, effective, strict=True)
        },
        "vital_order": list(VITALS),
        "pattern_counts": pattern_counts.tolist(),
        "association_support": bool(np.all(effective >= minimum_effective)),
        "prediction_support": all(row["patients"] >= minimum_esi_patients for row in rows.values()),
    }, primary


def log_or(counts):
    matrix = np.asarray(counts, dtype=float)
    logs = np.log(matrix, out=np.full(matrix.shape, np.nan), where=matrix > 0)
    return logs @ np.array([-1, 1, 1, -1])


def _resampled_tables(patient_counts, draws, rng):
    # Resampling equivalent clusters can be collapsed to a multinomial over types.
    if not len(patient_counts):
        return np.zeros((draws, 4))
    types, frequencies = np.unique(patient_counts, axis=0, return_counts=True)
    result = np.empty((draws, 4), dtype=np.int64)
    for begin in range(0, draws, 128):
        stop = min(begin + 128, draws)
        multiplicity = rng.multinomial(len(patient_counts), frequencies / len(patient_counts), stop - begin)
        result[begin:stop] = multiplicity @ types
    return result


def interval(draws: Iterable[float], max_invalid=0.01):
    values = np.asarray(draws, dtype=float)
    mask = np.isfinite(values)
    invalid = int((~mask).sum())
    acceptable = bool(mask.any() and invalid / len(values) < max_invalid) if len(values) else False
    return {
        "ci95": np.quantile(values[mask], [0.025, 0.975]).tolist() if acceptable else None,
        "invalid": invalid,
        "draws": len(values),
    }


def association(boston, stanford, draws, seed, supported, max_invalid=0.01, *, comparable):
    point_boston, point_stanford = [float(log_or(cells.sum(axis=0))) for cells in (boston, stanford)]
    comparison_point = point_stanford - point_boston if comparable else np.nan
    points = (point_boston, point_stanford, comparison_point)
    streams = [np.random.default_rng(child) for child in np.random.SeedSequence(seed).spawn(2)]
    first, second = [
        log_or(_resampled_tables(cells, draws, stream)) if enough and np.isfinite(point) else np.empty(0)
        for cells, enough, stream, point in zip(
            (boston, stanford), supported, streams, points[:2], strict=True
        )
    ]
    joint = second - first if comparable and first.size and second.size else np.empty(0)
    samples = (first, second, joint)
    result = {}
    for key, point, values in zip(
        ("boston", "stanford", "stanford_minus_boston"), points, samples, strict=True
    ):
        result[key] = {
            "log_or" if key != "stanford_minus_boston" else "difference_log_or": point
            if np.isfinite(point)
            else None,
            "or" if key != "stanford_minus_boston" else "ratio_of_ors": float(np.exp(point))
            if np.isfinite(point)
            else None,
            **interval(values, max_invalid),
        }
    return result


def protected_table(matrix, threshold=11):
    """One disjoint count table per site, using primary and complementary suppression.

    Omit all margins. In affected rows hide another positive cell, where possible,
    so even a previously published row total cannot recover a single small cell.
    Withhold zero-only complements and degenerate rows entirely, since a known
    total below the threshold would disclose the only contributing cell.
    """
    counts = np.asarray(matrix, dtype=int)
    if counts.ndim != 2 or (counts < 0).any():
        raise ValueError("Invalid count table")
    # Suppress apparent zeros in affected rows as well. This avoids disclosing
    # which labels were the only observed patterns in a sparse row.
    result = []
    for row in counts:
        small = (row > 0) & (row < threshold)
        if not small.any():
            result.append(row.tolist())
            continue
        # Never publish a numeric cell or remaining margin in an affected row.
        # Give every pattern the same placeholder so the primary cell is hidden.
        result.append(["suppressed"] * len(row))
    return result
