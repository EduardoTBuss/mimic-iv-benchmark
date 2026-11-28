"""Train on Boston partitions, freeze, and evaluate on aligned visit arrays."""

import warnings
from dataclasses import dataclass

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.special import softmax
from sklearn.exceptions import ConvergenceWarning
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import confusion_matrix, f1_score
from sklearn.model_selection import GroupShuffleSplit
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from .analysis import LEVELS, interval, undocumented
from .cohorts import VITALS

ARMS = ("mask", "values", "values_mask", "stochastic", "stochastic_mask")
COMPARISONS = {
    "prior_minus_mask": ("prior", "mask"),
    "values_minus_values_mask": ("values", "values_mask"),
    "stochastic_minus_stochastic_mask": ("stochastic", "stochastic_mask"),
}


def partition(frame, seed):
    groups = frame.patient_id.to_numpy()
    if len(np.unique(groups)) < 7:
        raise ValueError("Insufficient patient groups")
    outer = GroupShuffleSplit(n_splits=1, test_size=0.30, random_state=seed)
    train, holdout = next(outer.split(frame, groups=groups))
    inner = GroupShuffleSplit(n_splits=1, test_size=0.50, random_state=seed)
    val_idx, test_idx = next(inner.split(holdout, groups=groups[holdout]))
    if not np.array_equal(np.unique(frame.esi.iloc[train]), LEVELS):
        raise ValueError("Boston train split lacks a registered class")
    return train, holdout[val_idx], holdout[test_idx]


def rps(probability, truth):
    probability = np.asarray(probability)
    truth = np.asarray(truth)
    if (
        truth.ndim != 1
        or probability.shape != (truth.size, 5)
        or not np.isin(truth, LEVELS).all()
        or not np.isfinite(probability).all()
        or (probability < 0).any()
        or not np.allclose(probability.sum(axis=1), 1, atol=1e-8, rtol=0)
    ):
        raise ValueError("Invalid five-class probabilities or targets")
    target = truth[:, None] <= LEVELS[:4]
    return np.square(np.cumsum(probability, axis=1)[:, :4] - target).mean(axis=1)


@dataclass
class Imputation:
    medians: np.ndarray
    observed: tuple

    @classmethod
    def fit(cls, frame):
        values = frame[list(VITALS)].to_numpy(dtype=float)
        observed = tuple(column[np.isfinite(column)] for column in values.T)
        if any(not len(column) for column in observed):
            raise ValueError("A vital has no observed training values")
        return cls(np.array([np.median(column) for column in observed]), observed)

    def transform(self, frame, stream, with_stochastic):
        original = frame[list(VITALS)].to_numpy(dtype=float)
        indicators = undocumented(frame).astype(float)
        median = np.where(np.isfinite(original), original, self.medians)
        result = {
            "mask": indicators,
            "values": median,
            "values_mask": np.column_stack((median, indicators)),
        }
        if with_stochastic:
            sampled = original.copy()
            for column, training in enumerate(self.observed):
                missing = ~np.isfinite(original[:, column])
                sampled[missing, column] = stream.choice(training, size=int(missing.sum()))
            result.update(stochastic=sampled, stochastic_mask=np.column_stack((sampled, indicators)))
        return result

    def signature(self, frame):
        raw = frame[list(VITALS)].to_numpy(dtype=float)
        observed = np.isfinite(raw)
        hits = raw == self.medians
        return {
            vital: {
                "observed": int(observed[:, i].sum()),
                "observed_equal_to_training_median": int(hits[:, i].sum()),
                "imputed_equal_to_training_median": int((~observed[:, i]).sum()),
            }
            for i, vital in enumerate(VITALS)
        }


def _log_probs(probability):
    return np.log(np.maximum(probability, np.finfo(float).tiny))


def _fit_arm(family, grid, train, y_train, validation, y_validation, seed, threads):
    scaler = None
    if family == "logistic":
        scaler = StandardScaler().fit(train)
        train = scaler.transform(train)
        validation = scaler.transform(validation)
    best = None
    for candidate in grid:
        if family == "logistic":
            estimator = LogisticRegression(C=candidate["C"], solver="lbfgs", max_iter=1000)
        elif family == "catboost":
            from catboost import CatBoostClassifier

            estimator = CatBoostClassifier(
                **candidate,
                loss_function="MultiClass",
                random_seed=seed,
                task_type="CPU",
                thread_count=threads,
                allow_writing_files=False,
                verbose=False,
            )
        else:
            raise ValueError("Unknown estimator family")
        with threadpool_limits(limits=threads), warnings.catch_warnings():
            warnings.simplefilter("error", ConvergenceWarning)
            estimator.fit(train, y_train)
            if not np.array_equal(estimator.classes_, LEVELS):
                raise ValueError("Estimator does not support the fixed ESI ordering")
            raw = estimator.predict_proba(validation)
        score = float(rps(raw, y_validation).mean())
        if best is None or score < best[0]:
            best = score, estimator, candidate, raw
    score, estimator, candidate, probability = best
    log_probability = _log_probs(probability)
    result = minimize_scalar(
        lambda t: float(rps(softmax(log_probability / np.exp(t), axis=1), y_validation).mean()),
        method="bounded",
        bounds=(np.log(0.5), np.log(3.0)),
        options={"xatol": 1e-5},
    )
    if not result.success:
        raise ValueError("Calibration optimization failed")
    temperature = float(np.exp(result.x)) if result.fun < score else 1.0
    return (scaler, estimator, temperature), {
        "configuration": candidate,
        "uncalibrated_validation_rps": score,
        "temperature": temperature,
    }


def _evaluate_arm(fitted, x, threads):
    scaler, estimator, temperature = fitted
    if scaler is not None:
        x = scaler.transform(x)
    with threadpool_limits(limits=threads):
        raw = estimator.predict_proba(x)
    return softmax(_log_probs(raw) / temperature, axis=1)


def freeze_boston(family, boston, grid, seed, threads):
    train, val, test = partition(boston, seed)
    training = boston.iloc[train]
    validation = boston.iloc[val]
    y_train = training.esi.to_numpy()
    y_validation = validation.esi.to_numpy()
    imputation = Imputation.fit(training)
    streams = np.random.SeedSequence([seed, 101]).spawn(4)
    x_train = imputation.transform(training, np.random.default_rng(streams[0]), True)
    x_val = imputation.transform(validation, np.random.default_rng(streams[1]), True)
    fitted = {}
    decisions = {}
    for arm in ARMS:
        fitted[arm], decisions[arm] = _fit_arm(
            family,
            grid,
            x_train[arm],
            y_train,
            x_val[arm],
            y_validation,
            seed,
            threads,
        )
    prior = np.bincount(y_train, minlength=6)[1:] / len(y_train)
    return (
        imputation,
        fitted,
        prior,
        boston.iloc[test],
        streams[2:],
        {
            "arms": decisions,
            "partition_visits": [len(train), len(val), len(test)],
            "partition_patients": [
                int(boston.patient_id.iloc[part].nunique()) for part in (train, val, test)
            ],
            "train_and_validation_class_counts": [
                np.bincount(values, minlength=6)[1:].tolist() for values in (y_train, y_validation)
            ],
        },
    )


def score_frozen(frame, imputation, fitted, prior, stream, threads, with_stochastic):
    inputs = imputation.transform(frame, np.random.default_rng(stream), with_stochastic)
    output = {"prior": np.tile(prior, (len(frame), 1))}
    for arm, x in inputs.items():
        output[arm] = _evaluate_arm(fitted[arm], x, threads)
    return output


def _strata(frame):
    y = frame.esi.to_numpy(dtype=int)
    missing = undocumented(frame).sum(axis=1)
    return {
        "overall": np.ones(len(frame), dtype=bool),
        **{f"esi_{level}": y == level for level in LEVELS},
        "complete": missing == 0,
        "any_missing": missing > 0,
        "partial_missing": (missing > 0) & (missing < 6),
        "all_missing": missing == 6,
    }


def _paired_bootstrap(frame, differences, draws, seed):
    _, clusters = np.unique(frame.patient_id.to_numpy(), return_inverse=True)
    n_clusters = int(clusters.max() + 1)
    totals = np.zeros((n_clusters, differences.shape[1] + 1))
    np.add.at(totals[:, 0], clusters, 1)
    np.add.at(totals[:, 1:], clusters, differences)
    rng = np.random.default_rng(seed)
    output = np.empty((draws, differences.shape[1]))
    for i in range(draws):
        weights = np.bincount(rng.integers(n_clusters, size=n_clusters), minlength=n_clusters)
        summed = weights @ totals
        output[i] = summed[1:] / summed[0]
    return output


def measure(frame, probability, draws, seed, max_invalid):
    y = frame.esi.to_numpy(dtype=int)
    strata = _strata(frame)
    losses = {arm: rps(p, y) for arm, p in probability.items()}
    models = {}
    for arm, p in probability.items():
        guess = LEVELS[np.argmax(p, axis=1)]
        error_low = (y <= 2) & (guess > 2)
        error_high = (y > 2) & (guess <= 2)
        models[arm] = {
            "rps": float(losses[arm].mean()),
            "macro_f1": float(f1_score(y, guess, labels=LEVELS, average="macro", zero_division=0)),
            "confusion_rows_true": confusion_matrix(y, guess, labels=LEVELS).tolist(),
            "predicts_3_5_when_true_1_2": {"count": int(error_low.sum()), "denominator": int((y <= 2).sum())},
            "predicts_1_2_when_true_3_5": {"count": int(error_high.sum()), "denominator": int((y > 2).sum())},
        }
    gains = {}
    for contrast, (reference, challenger) in COMPARISONS.items():
        if challenger in losses:
            gains[contrast] = losses[reference] - losses[challenger]
    samples = dict(
        zip(
            gains,
            _paired_bootstrap(
                frame,
                np.column_stack(list(gains.values())),
                draws,
                seed,
            ).T,
            strict=True,
        )
    )
    contrasts = {
        name: {
            "per_stratum": {
                key: {
                    "visits": int(mask.sum()),
                    "patients": int(frame.loc[mask, "patient_id"].nunique()),
                    "gain": float(delta[mask].mean()) if mask.any() else None,
                }
                for key, mask in strata.items()
            },
            **interval(samples[name], max_invalid),
        }
        for name, delta in gains.items()
    }
    return {"arms": models, "gains": contrasts}, samples


def run_prediction(family, boston, stanford, grid, seed, threads, draws, max_invalid, on_frozen=None):
    imputation, fitted, prior, test, streams, decisions = freeze_boston(family, boston, grid, seed, threads)
    if on_frozen is not None:
        on_frozen(decisions)
    result = {"frozen_boston": decisions, "boston_median_signature": imputation.signature(test)}
    bootstrap = np.random.SeedSequence([seed, 102]).spawn(2)
    samples_by_site = {}
    with threadpool_limits(limits=threads):
        for i, (site, frame) in enumerate((("boston", test), ("stanford", stanford))):
            probabilities = score_frozen(frame, imputation, fitted, prior, streams[i], threads, i == 0)
            result[site], samples_by_site[site] = measure(
                frame,
                probabilities,
                draws,
                bootstrap[i],
                max_invalid,
            )
    result["stanford_minus_boston"] = {
        contrast: {
            "gain_difference": result["stanford"]["gains"][contrast]["per_stratum"]["overall"]["gain"]
            - result["boston"]["gains"][contrast]["per_stratum"]["overall"]["gain"],
            **interval(external - samples_by_site["boston"][contrast], max_invalid),
        }
        for contrast, external in samples_by_site["stanford"].items()
    }
    return result
