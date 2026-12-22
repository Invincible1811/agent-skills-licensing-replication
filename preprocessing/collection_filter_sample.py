"""Validation sample of the skill-collection repository filter of preprocess.py.

Rules
    original  keywords of Gao et al. (2026): awesome, collection, tutorial, course or registry in the repository
              name or description
    refined   the rule of preprocess.py: a collection keyword (COLLECTION_KEYWORDS) together with an agent term
              (AGENT_TERMS)

Method
    The repositories evaluated by the filter (those passing the fork, star and archived filters) are reconstructed,
    the repositories excluded under the selected rule are identified, and a simple random sample (fixed seed) is
    written to an annotation sheet. Repositories labelled in earlier samples (--exclude) are left out.

Definition used for labelling
    A skill collection is a repository whose primary purpose is to gather or distribute agent skills or related
    agent assets (prompts, agents, MCP servers) for reuse by others, such as a curated list, a marketplace, a
    registry or a skill library. A repository whose primary purpose is a software project, a product or teaching
    material, and which contains skills in support of that purpose, is not a skill collection.

Output
    collection_filter_sample_<rule>_<N>.xlsx   sheet Sample (columns is_skill_collection and notes) and sheet
                                               Definition

Usage
    python preprocessing/collection_filter_sample.py --data data --results preprocessing/results \\
        --archived-status data/repo_archived_status.csv \\
        --out preprocessing/results/collection_filter_validation --rule refined
"""
import argparse
import pathlib
import random
import re
import sys

import duckdb
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from preprocess import AGENT_RE, COLLECTION_RE, MIN_LANG_CONF, MIN_WORDS, csv_src, log

ORIGINAL_RE = r"(^|[^a-z0-9])(awesome|collections?|tutorials?|courses?|registry|registries)([^a-z0-9]|$)"

DEFINITION = [
    "A skill collection is a repository whose primary purpose is to gather or distribute agent skills or related "
    "agent assets (prompts, agents, MCP servers) for reuse by others, such as a curated list, a marketplace, "
    "a registry or a skill library.",
    "A repository whose primary purpose is a software project, a product or teaching material, and which contains "
    "skills in support of that purpose, is not a skill collection.",
    "Label each repository from its GitHub page (README, description and folder structure): "
    "is_skill_collection = yes or no.",
]


def excluded_repositories(data, results, archived_status, rule):
    """Return the repositories excluded under the given rule, with keyword, field, stars and skill count."""
    con = duckdb.connect()
    con.execute(f"CREATE TABLE evaluated AS SELECT repo FROM {csv_src(results / 'repositories_for_archived_check.csv')}")
    con.execute(f"CREATE TABLE archived AS SELECT repo, lower(archived) AS archived "
                f"FROM {csv_src(archived_status, 'all_varchar=true')}")
    con.execute(f"CREATE TABLE meta AS SELECT full_name AS repo, stars, description FROM {csv_src(data / 'repo_metadata.csv')}")
    con.execute(f"CREATE TABLE features AS SELECT * FROM {csv_src(results / 'skill_features.csv')}")
    con.execute(f"""
    CREATE TABLE skill_count AS
    SELECT s.repo, count(*) AS skills
    FROM {csv_src(data / 'skills.csv')} s JOIN features f USING (file_sha)
    WHERE s.status = 'OK' AND f.has_name = 1 AND f.has_description = 1 AND f.word_count >= {MIN_WORDS}
      AND f.language = 'en' AND f.language_confidence >= {MIN_LANG_CONF}
      AND s.repo IN (SELECT repo FROM evaluated)
    GROUP BY 1
    """)
    rows = con.execute("""
    SELECT e.repo, m.stars, coalesce(m.description, ''), coalesce(c.skills, 0)
    FROM evaluated e LEFT JOIN archived a USING (repo) LEFT JOIN meta m USING (repo) LEFT JOIN skill_count c USING (repo)
    WHERE coalesce(a.archived, '') <> 'true'
    ORDER BY e.repo
    """).fetchall()
    con.close()

    pattern = re.compile(ORIGINAL_RE if rule == "original" else COLLECTION_RE)
    agent = re.compile(AGENT_RE)
    excluded = []
    for repo, stars, description, skills in rows:
        name, desc = repo.split("/", 1)[1].lower(), description.lower()
        name_match, desc_match = pattern.search(name), pattern.search(desc)
        match = name_match or desc_match
        if rule == "refined" and not agent.search(name + " " + desc):
            match = None
        if match:
            excluded.append((repo, stars, skills, match.group(2), "name" if name_match else "description", description))
    log(f"{len(rows):,} repositories evaluated by the collection filter; {len(excluded):,} excluded ({rule} rule)")
    return excluded


def labelled_repositories(paths):
    """Return the repositories listed in earlier annotation sheets (column repo of sheet Sample)."""
    repos = set()
    for path in paths:
        rows = list(load_workbook(path, read_only=True)["Sample"].iter_rows(values_only=True))
        col = rows[0].index("repo")
        repos |= {r[col] for r in rows[1:] if r[col]}
    return repos


def write_sheet(sample, path):
    """Write the annotation sheet with the sampled repositories and the labelling definition."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sample"
    header = ["sample_no", "repo", "github_url", "stars", "skills", "matched_keyword", "matched_in", "description",
              "is_skill_collection (yes/no)", "notes"]
    ws.append(header)
    for i, (repo, stars, skills, keyword, field, description) in enumerate(sample, start=1):
        ws.append([i, repo, f"https://github.com/{repo}", stars, skills, keyword, field, description, "", ""])
        ws.cell(row=i + 1, column=3).hyperlink = f"https://github.com/{repo}"

    bold = Font(bold=True)
    fill = PatternFill("solid", start_color="FFF2CC")
    for cell in ws[1]:
        cell.font = bold
    for row in ws.iter_rows(min_row=2, min_col=9, max_col=10):
        for cell in row:
            cell.fill = fill
    for row in ws.iter_rows(min_row=2, min_col=8, max_col=8):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    widths = {"A": 10, "B": 40, "C": 50, "D": 8, "E": 8, "F": 16, "G": 12, "H": 70, "I": 26, "J": 40}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "C2"
    validation = DataValidation(type="list", formula1='"yes,no"', allow_blank=True)
    ws.add_data_validation(validation)
    validation.add(f"I2:I{len(sample) + 1}")

    wd = wb.create_sheet("Definition")
    for line in DEFINITION:
        wd.append([line])
    wd.column_dimensions["A"].width = 140
    for row in wd.iter_rows():
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    wb.save(path)


def main():
    """Draw the validation sample of the collection filter and write the annotation sheet."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, type=pathlib.Path, help="directory with skills.csv and repo_metadata.csv")
    ap.add_argument("--results", required=True, type=pathlib.Path,
                    help="preprocessing results (repositories_for_archived_check.csv, skill_features.csv)")
    ap.add_argument("--archived-status", required=True, type=pathlib.Path, help="repo_archived_status.csv")
    ap.add_argument("--out", required=True, type=pathlib.Path, help="directory for the annotation sheet")
    ap.add_argument("--rule", choices=["original", "refined"], default="refined", help="rule whose exclusions are sampled")
    ap.add_argument("--exclude", type=pathlib.Path, nargs="*", default=[],
                    help="annotation sheets whose repositories are left out of the sample")
    ap.add_argument("--sample-size", type=int, default=100, help="number of repositories in the sample")
    ap.add_argument("--seed", type=int, default=2027, help="random seed of the sample")
    args = ap.parse_args()

    excluded = excluded_repositories(args.data, args.results, args.archived_status, args.rule)
    labelled = labelled_repositories(args.exclude)
    candidates = [r for r in excluded if r[0] not in labelled]
    log(f"{len(excluded) - len(candidates):,} excluded repositories already labelled; {len(candidates):,} eligible")
    sample = sorted(random.Random(args.seed).sample(candidates, min(args.sample_size, len(candidates))))
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"collection_filter_sample_{args.rule}_{len(sample)}.xlsx"
    write_sheet(sample, path)
    log(f"completed: {len(sample)} of {len(candidates):,} eligible repositories sampled (seed {args.seed}); sheet written to {path}")


if __name__ == "__main__":
    main()
