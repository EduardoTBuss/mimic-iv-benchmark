"""Produce technical reports for use within the authorized run directory."""

from .analysis import LEVELS


def build_report(root, audit, association, predictions, scope, primary_seed, gated):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    lines = [
        "# Transport of triage documentation patterns",
        "",
        f"Run classification: {scope}.",
        "",
        "The target is recorded ESI. Stanford represents adult visits to monitored beds; "
        "Boston represents eligible BIDMC visits with a conservative adult age proxy. "
        "Comparison is restricted to the observed cohorts. Timing of ESI relative to "
        "vital recording and coverage of resuscitation bays are unresolved.",
        "",
        "## Documentation",
        "",
        "| Cohort | Visits | Patients | ESI | Visits in ESI | Patients in ESI | Any absent | Partial | All absent |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    fig, ax = plt.subplots(figsize=(7, 4), layout="constrained")
    for site in ("boston", "stanford"):
        summary = audit[site]["support"]
        fractions = []
        for level in LEVELS:
            stratum = summary["by_esi"][str(level)]
            n = stratum["visits"]
            fractions.append(stratum["any_missing"] / n if n else float("nan"))
            lines.append(
                f"| {site} | {summary['visits']} | {summary['patients']} | {level} | "
                f"{n} | {stratum['patients']} | {stratum['any_missing']} | "
                f"{stratum['partial_missing']} | {stratum['all_missing']} |"
            )
        ax.plot(LEVELS, fractions, "o-", label=site.capitalize())
    ax.set(
        xlabel="Recorded ESI", ylabel="Visit fraction with any undocumented vital", xticks=LEVELS, ylim=(0, 1)
    )
    ax.legend()
    fig.savefig(root / "missingness-by-esi.png", dpi=150)
    plt.close(fig)
    lines.extend(["", "## Association", ""])
    for name, item in association.items():
        effect = item.get("difference_log_or", item.get("log_or"))
        label = "difference in log OR" if name == "stanford_minus_boston" else "log OR"
        lines.append(
            f"- {name}, {label} {effect}, 95% interval {item['ci95']}, "
            f"invalid bootstrap draws {item['invalid']}/{item['draws']}."
        )
    lines.extend(
        [
            "",
            "No equivalence test was prespecified. An interval measures uncertainty "
            "around the difference and does not establish equivalence.",
            "",
            "## Prediction",
            "",
        ]
    )
    if gated:
        lines.append("Prediction withheld under the frozen gate. Review the local audit and state files.")
    else:
        lines.extend(
            [
                f"The designated prediction split uses seed {primary_seed}. "
                "Other seeds assess split sensitivity. Intervals condition on the frozen fits.",
                "",
                "| Model | Seed | Site | Contrast | Gain in normalized RPS | 95% interval |",
                "| --- | ---: | --- | --- | ---: | --- |",
            ]
        )
        for name, result in predictions.items():
            family, seed = name.rsplit("-", 1)
            for site in ("boston", "stanford"):
                for contrast, item in result[site]["gains"].items():
                    lines.append(
                        f"| {family} | {seed} | {site} | {contrast} | "
                        f"{item['per_stratum']['overall']['gain']:.6f} | {item['ci95']} |"
                    )
            for contrast, item in result["stanford_minus_boston"].items():
                lines.append(
                    f"| {family} | {seed} | Stanford minus Boston | {contrast} | "
                    f"{item['gain_difference']:.6f} | {item['ci95']} |"
                )
    lines.extend(
        [
            "",
            "Stage JSON files contain exclusions, support, timing diagnostics, "
            "stratum-level results, confusion matrices, and denominators. "
            "This report and figure stay within the run directory.",
            "",
        ]
    )
    (root / "technical-report.md").write_text("\n".join(lines), encoding="utf-8")
    return {
        "report": "technical-report.md",
        "figure": "missingness-by-esi.png",
        "prediction_gated": gated,
    }
