"""Results figure for the paper: (a) RQ1 coverage levels, (b) RQ2 comparison labels, (c) RQ3 flow of copied skills.

All values are read from the RQ result tables, so the figure always matches the reported results.

Usage:
    python make_results_figure.py --results ../../../licensing/results --out results_figure.pdf
"""

import argparse
import csv
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

BLUE = "#257de0"
BLUE_LIGHT = "#cce3fd"
GREY = "#9c9c9c"
TEXT = "#000000"
TEXT_SECONDARY = "#000000"
MIN_VISIBLE = 0.6

plt.rcParams.update({
    "font.family": "serif",
    "font.serif": ["STIXGeneral"],
    "mathtext.fontset": "stix",
    "font.size": 7.5,
    "axes.edgecolor": TEXT_SECONDARY,
    "axes.labelcolor": TEXT,
    "xtick.color": TEXT_SECONDARY,
    "ytick.color": TEXT,
    "pdf.fonttype": 42,
})


def read_rows(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def load(results):
    rq1 = {r["coverage_level"]: (int(r["unique_skills"]), float(r["unique_skills_pct"]))
           for r in read_rows(results / "rq1/tables/rq1_table1_coverage_levels.csv")}
    rq2 = {r["comparison_label"]: (int(r["skill_locations"]), float(r["skill_locations_pct"]))
           for r in read_rows(results / "rq2/tables/rq2_table1_comparison_labels.csv")}
    population = {r["population_step"]: int(r["skills"] or 0)
                  for r in read_rows(results / "rq3/tables/rq3_table8_population.csv")}
    licences = {r["license_label"]: int(r["skills"])
                for r in read_rows(results / "rq3/tables/rq3_table1_license_labels.csv")}
    files = {(r["license_label"], r["files_label"]): int(r["skills"])
             for r in read_rows(results / "rq3/tables/rq3_table3_file_labels_by_license_label.csv")}
    copies = {r["license_status"]: int(r["copies"])
              for r in read_rows(results / "rq3/tables/rq3_table4_copies_by_license_status.csv")}
    return rq1, rq2, population, licences, files, copies


def bar_panel(ax, title, labels, values, highlight=None):
    """Draw one bar panel; bars below MIN_VISIBLE percentage points are drawn at that width so they stay visible."""
    counts = [v[0] for v in values]
    shares = [v[1] for v in values]
    y = list(range(len(labels)))[::-1]
    colours = [BLUE if (highlight is None or i in highlight) else BLUE_LIGHT for i in range(len(labels))]
    ax.barh(y, [max(v, MIN_VISIBLE) for v in shares], height=0.62, color=colours, edgecolor="white", linewidth=0.6)
    for yi, share, count in zip(y, shares, counts):
        ax.text(max(share, MIN_VISIBLE) + 1.5, yi, f"{share:.1f}% ({count:,})", va="center", ha="left", color=TEXT, fontsize=7.5)
    ax.set_yticks(y)
    ax.set_yticklabels(labels)
    ax.set_xlim(0, 100)
    ax.set_xticks([0, 25, 50, 75, 100])
    ax.set_xticklabels(["0", "25", "50", "75", "100%"])
    ax.tick_params(axis="y", length=0)
    ax.tick_params(axis="x", length=2, labelsize=7)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_linewidth(0.5)
    ax.xaxis.grid(True, color="#e6e6e6", linewidth=0.4)
    ax.set_axisbelow(True)
    ax.set_title(title, loc="left", fontsize=8, color=TEXT, pad=2, x=-0.36)


def node(ax, x, y, w, h, text, filled):
    face = BLUE_LIGHT if filled else "white"
    ink = TEXT
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=0.012",
                                linewidth=0.6, edgecolor=BLUE if filled else GREY, facecolor=face))
    ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", color=ink, fontsize=7, linespacing=1.1)


def arrow(ax, start, end):
    ax.add_patch(FancyArrowPatch(start, end, arrowstyle="-|>", mutation_scale=6,
                                 linewidth=0.6, color=TEXT_SECONDARY, shrinkA=0, shrinkB=0))


def flow_panel(ax, population, licences, files, copies):
    total = sum(v for k, v in population.items() if k != "same-repository duplicate locations (not compared)")
    none = population["no copy carries a license"]
    compared = population["compared"]
    excluded = total - none - compared
    same = licences["same license in every copy"]
    missing = licences["license missing in some copies"]
    s_same = files[("same license in every copy", "same files")]
    s_changed = files[("same license in every copy", "files changed")]
    s_missing = files[("same license in every copy", "files missing in some copies")]
    all_copies = sum(copies.values())
    lost_copies = copies["no license"]

    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")
    ax.set_title("(c)", loc="left", fontsize=8, color=TEXT, pad=2)

    node(ax, 0.00, 0.36, 0.17, 0.28, f"Copied skills\n{total:,}", filled=False)
    node(ax, 0.22, 0.70, 0.29, 0.28, f"No license\nin any copy\n{none:,} ({100 * none / total:.1f}%)", filled=False)
    node(ax, 0.22, 0.36, 0.29, 0.28, f"Compared\n{compared:,} skills", filled=False)
    node(ax, 0.22, 0.02, 0.29, 0.28, f"Excluded\n{excluded} skills", filled=False)
    node(ax, 0.57, 0.52, 0.43, 0.46,
         f"Same license\nin every copy\n{same} ({100 * same / compared:.1f}%)\n"
         f"files: {s_same} same,\n{s_changed} changed, {s_missing} missing", filled=False)
    node(ax, 0.57, 0.02, 0.43, 0.46,
         f"License missing\nin some copies\n{missing} ({100 * missing / compared:.1f}%)\n"
         f"{lost_copies} of {all_copies:,} copies\nwithout a license", filled=True)

    arrow(ax, (0.17, 0.50), (0.22, 0.84))
    arrow(ax, (0.17, 0.50), (0.22, 0.50))
    arrow(ax, (0.17, 0.50), (0.22, 0.16))
    arrow(ax, (0.51, 0.50), (0.57, 0.75))
    arrow(ax, (0.51, 0.50), (0.57, 0.25))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    rq1, rq2, population, licences, files, copies = load(args.results)

    fig = plt.figure(figsize=(3.5, 3.6))
    grid = fig.add_gridspec(3, 1, height_ratios=[0.95, 1.15, 1.35], hspace=0.45)

    rq1_labels = ["skill license", "README license", "undetermined", "no license"]
    bar_panel(fig.add_subplot(grid[0]), "(a)",
              ["Skill license", "README license", "Undetermined", "No license"],
              [rq1[k] for k in rq1_labels], highlight={0, 1})

    rq2_labels = ["identical", "different but compatible", "conflicting", "compatibility unknown",
                  "only one side licensed"]
    bar_panel(fig.add_subplot(grid[1]), "(b)",
              ["Identical", "Different, compatible", "Conflicting", "Compatibility unknown",
               "Repository unlicensed"],
              [rq2[k] for k in rq2_labels], highlight={0, 1})

    fig.subplots_adjust(left=0.27, right=0.97, top=0.96, bottom=0.02)
    flow = fig.add_subplot(grid[2])
    box = flow.get_position()
    flow.set_position([0.02, box.y0 - 0.02, 0.95, box.height + 0.03])
    flow_panel(flow, population, licences, files, copies)
    fig.savefig(args.out, bbox_inches="tight", pad_inches=0.02)
    fig.savefig(args.out.with_suffix(".png"), dpi=300, bbox_inches="tight", pad_inches=0.02)


if __name__ == "__main__":
    main()
