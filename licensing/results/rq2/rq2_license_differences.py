"""RQ2: license differences between agent skills and their repositories.

RQ2. How often does a skill's license differ from the licenses of the repository that hosts it, and are such
differences in conflict?

Method
    Population (Sections A and B). Skill locations whose own files declare exactly one license (RQ1 coverage level
    skill license or README license). Skills at the repository root and skills with several (AND), alternative (OR),
    further or unidentifiable licenses are excluded and reported separately (Section D). The RQ1 detection is reused.
    Repository licenses. Every license that the repository declares outside the skill's own files: license files at
    the root and in the folders between the root and the skill, and the README, package manifest and REUSE metadata
    at the root. NOTICE files, third-party listings, warranty disclaimers and contributor agreements are disregarded.
    Comparison (Section C). The repository license is the including license and the skill license the included one.
    Compatibility is taken from the OSADL matrix and, for Creative Commons licenses, from the Creative Commons
    adapter's license chart and the one-way compatibility of CC BY-SA 4.0 with GPL-3.0. Labels: conflicting,
    compatibility unknown, identical, different but compatible, only one side licensed. Where a repository offers a
    choice of licenses (OR), the most favourable choice applies. A GNU license named without a version ("GPL",
    "AGPL", "LGPL") is disregarded where the repository states a version of the same license elsewhere, and
    otherwise compared as a license of unknown version. The comparison is repeated with the GitHub
    repository license as a secondary check.
    Proportions are reported with 95% Wilson confidence intervals. The verification sample is stratified by label
    (Section E).

Outputs
    OUT/rq2/  rq2_all_skill_locations_comparison.csv, tables/ (rq2_table1 to rq2_table9), manual_verification/

Usage
    python licensing/results/rq2/rq2_license_differences.py --archive population_archive/population_archive.tar.gz \\
        --population preprocessing/results/target_population.csv --compatibility data/license_compatibility \\
        --out licensing/results

    --no-sample omits the verification sample; the archive is then not required.
"""
import argparse
import csv
import itertools
import math
import pathlib
import posixpath
import random
import re
import statistics
import subprocess
import tarfile
import time
import zipfile

import duckdb


OWN_LEVELS = ("skill license", "README license")
LABELS = ["identical", "different but compatible", "conflicting", "compatibility unknown", "only one side licensed"]
POPULATION_STEPS = ["skill folder is the repository root", "several licenses (AND)", "choice of licenses (OR)",
                    "no identifiable license", "further license in the skill's own files", "compared"]
REPO_LICENSE_COUNTS = ["none", "one license", "several licenses"]
KIND_OF = {"LICENSE file": "license file", "REUSE license file": "license file", "README": "README",
           "package manifest": "package manifest", "REUSE metadata": "REUSE metadata"}
MAIN_ORDER = ["license file", "README", "package manifest", "REUSE metadata"]
GITHUB_TO_SPDX = {"GPL-2.0": "GPL-2.0-only", "GPL-3.0": "GPL-3.0-only", "AGPL-3.0": "AGPL-3.0-only",
                  "LGPL-2.0": "LGPL-2.0-only", "LGPL-2.1": "LGPL-2.1-only", "LGPL-3.0": "LGPL-3.0-only",
                  "GFDL-1.3": "GFDL-1.3-only"}
MAX_ALTERNATIVES = 64
UNVERSIONED_GNU_RE = re.compile(r"^\s*(the\s+)?(gnu\s+)?(affero\s+|lesser\s+|library\s+)?(a|l)?gpl(\s+licen[cs]e)?\s*$",
                                re.I)
GNU_FAMILY_RE = re.compile(r"^(AGPL|LGPL|GPL)-")
PRIMARY_LICENSE_RE = re.compile(r"(LICEN[CS]E|COPYING|UNLICENSE)([-_.][^/]*)?", re.I)
NOT_A_LICENSE_FILE_RE = re.compile(r"notice|third|compliance|policy|audit|recommend|faq|guide", re.I)


def log(msg):
    """Print a progress message with a UTC timestamp."""
    print(time.strftime("%H:%M:%S UTC", time.gmtime()), msg, flush=True)


def csv_src(path, extra=""):
    """DuckDB source for a CSV file with an explicit dialect (file paths may contain quoted commas)."""
    return (f"read_csv('{path}', header=true, delim=',', quote='\"', escape='\"', sample_size=-1"
            f"{', ' + extra if extra else ''})")


def wilson(k, n, z=1.959964):
    """95% Wilson score interval for a proportion, in percent."""
    if not n:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round(100 * (c - h), 2), round(100 * (c + h), 2)


def safe(text, n=60):
    """File-system-safe version of a name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text or "").strip("-")[:n] or "skill"


def is_repository_license_file(path):
    """Whether a file states a license of the repository: a LICENSE, LICENCE, COPYING or UNLICENSE file or a file in a
    REUSE LICENSES/ folder; NOTICE files, third-party listings and documents about licensing are excluded."""
    name = posixpath.basename(path)
    return (re.search(r"(^|/)LICENSES/[^/]+$", path) is not None or PRIMARY_LICENSE_RE.fullmatch(name) is not None) \
        and NOT_A_LICENSE_FILE_RE.search(name) is None


def combine(licenses):
    """Combine the distinct licenses declared in several files of one source into one SPDX expression."""
    distinct = sorted(set(licenses))
    if len(distinct) == 1:
        return distinct[0]
    return " AND ".join(f"({x})" if " " in x else x for x in distinct)


def names_a_license(expression):
    """Whether an SPDX expression names at least one license, as opposed to only identifiers that do not denote a
    license (warranty disclaimers, contributor license agreements, export-compliance notices)."""
    tokens = [t for t in TOKEN_RE.findall(expression or "") if t not in ("(", ")") and t.upper() not in ("AND", "OR", "WITH")]
    return any(not NON_LICENSE_RE.fullmatch(t) for t in tokens)


def licenses_in(expressions):
    """Distinct licenses named in a list of SPDX expressions; an expression that cannot be parsed counts as one, and an
    expression that names no license is disregarded."""
    names = set()
    for e in expressions:
        if not names_a_license(e):
            continue
        alternatives = dnf(e)
        names |= frozenset().union(*alternatives) if alternatives else {e}
    return names


# Section A. Population and declared licenses

def load(con, args):
    """Load the skill locations with their own license (RQ1) and the license declarations of the repository files
    above the skill folder."""
    levels = ", ".join(f"'{x}'" for x in OWN_LEVELS)
    con.execute(f"""CREATE TABLE loc AS SELECT skill_id, repo, skill_path, coverage_level, license, license_found_in,
                    license_file, all_licenses_found, skill_at_repository_root, github_repo_license
                    FROM {csv_src(args.rq1 / 'rq1_all_skill_locations_license_status.csv', 'all_varchar=true')}
                    WHERE coverage_level IN ({levels})""")
    kinds = ", ".join(f"'{x}'" for x in KIND_OF)
    con.execute(f"""CREATE TABLE repo_decl AS SELECT f.repo, f.skill_path, f.file_path, f.file_location, f.file_kind,
                           f.status, f.license_spdx, f.declared_value
                    FROM read_parquet('{args.detection / "all_skill_files_with_licenses.parquet"}') f
                    JOIN loc USING (skill_id, repo, skill_path)
                    WHERE f.file_location IN ('folder above', 'repository root') AND f.file_kind IN ({kinds})
                      AND ((f.status = 'identified' AND f.license_spdx <> '') OR f.status = 'unknown')""")
    con.execute(f"CREATE TABLE pop AS SELECT skill_id, skill_name FROM {csv_src(args.population, 'all_varchar=true')}")
    n, s, r = con.execute("SELECT count(*), count(DISTINCT skill_id), count(DISTINCT repo) FROM loc").fetchone()
    log(f"skill locations with their own license: {n:,} ({s:,} unique skills, {r:,} repositories)")


# Section B. Skill license and repository licenses of each skill location

def structure_of(expression):
    """Structure of a license expression: one license, several licenses (AND), a choice of licenses (OR) or none."""
    alternatives = dnf(expression)
    if not alternatives:
        return "no identifiable license"
    if len(alternatives) > 1:
        return "choice of licenses (OR)"
    return "one license" if len(next(iter(alternatives))) == 1 else "several licenses (AND)"


def unversioned_gnu(declarations):
    """Resolve GNU licenses that a README or manifest names without a version (to which ScanCode assigns the earliest
    version "or later"): such a declaration is dropped if another declaration of the repository states a version of
    the same license, and otherwise replaced by a license of unknown version."""
    stated = {t.split("-")[0] for lic, _, _, _, bare in declarations if not bare for t in licenses_in([lic])
              if GNU_FAMILY_RE.match(t)}
    resolved = []
    for d in declarations:
        if d[4]:
            family = GNU_FAMILY_RE.match(d[0]).group(1)
            if family in stated:
                continue
            d = (f"LicenseRef-{family}-version-not-stated",) + d[1:]
        resolved.append(d)
    return [d[:4] for d in resolved]


def repository_licenses(files):
    """License declarations of the repository outside the skill's own files. Returns the identified declarations
    (license, source, location, file) and the unidentified license files."""
    declarations, unidentified = [], []
    for fpath, floc, kind, status, lic, declared in files:
        source = KIND_OF[kind]
        if source == "license file":
            if not is_repository_license_file(fpath):
                continue
        elif floc != "repository root":
            continue
        if status == "identified":
            if names_a_license(lic):
                bare = bool(UNVERSIONED_GNU_RE.fullmatch(declared or "")) and GNU_FAMILY_RE.match(lic) is not None
                declarations.append((lic, source, floc, fpath, bare))
        elif source == "license file":
            unidentified.append(fpath)
    return unversioned_gnu(declarations), sorted(set(unidentified))


def main_license(declarations):
    """Main license of the repository: its root license file, else its root README, package manifest or REUSE
    metadata, else the nearest license file in a folder above the skill. Returns (license, source, files)."""
    for floc in ("repository root", "folder above"):
        for source in (MAIN_ORDER if floc == "repository root" else ["license file"]):
            chosen = [d for d in declarations if d[1] == source and d[2] == floc]
            if floc == "folder above" and chosen:
                deepest = max(d[3].count("/") for d in chosen)
                chosen = [d for d in chosen if d[3].count("/") == deepest]
            if chosen:
                return combine(d[0] for d in chosen), f"{source} ({floc})", sorted({d[3] for d in chosen})
    return None, None, []


def build_pairs(con, comp):
    """Assign every licensed skill location to the comparison or to a reason for exclusion, and compare the compared
    locations. Returns the compared locations, the population step of every location and the repository root licenses."""
    files = {}
    for repo, path, fpath, floc, kind, status, lic, declared in con.execute("SELECT * FROM repo_decl").fetchall():
        files.setdefault((repo, path), []).append((fpath, floc, kind, status, lic, declared))
    rows, steps, repo_root = [], [], {}
    for sid, repo, path, level, lic, found_in, lfile, every, at_root, gh in con.execute(
            "SELECT * FROM loc ORDER BY skill_id, repo, skill_path").fetchall():
        if at_root == "yes":
            steps.append((sid, repo, level, lic, POPULATION_STEPS[0]))
            continue
        structure = structure_of(lic)
        if structure != "one license":
            steps.append((sid, repo, level, lic, structure))
            continue
        skill = next(iter(next(iter(dnf(lic)))))
        if licenses_in([e for e in (every or "").split(" ; ") if e]) - {skill}:
            steps.append((sid, repo, level, lic, POPULATION_STEPS[4]))
            continue
        steps.append((sid, repo, level, lic, POPULATION_STEPS[5]))

        declarations, unidentified = repository_licenses(files.get((repo, path), []))
        main, main_source, main_files = main_license(declarations)
        expressions = sorted({d[0] for d in declarations})
        label, conflicting, basis = comp.compare(skill, expressions, unidentified)
        repo_root.setdefault(repo, set()).update(
            licenses_in([d[0] for d in declarations if d[2] == "repository root"]))

        gh_spdx = None if gh in (None, "", "NONE") else GITHUB_TO_SPDX.get(gh, gh)
        if gh_spdx == "NOASSERTION":
            gh_label = "compatibility unknown"
        else:
            gh_label = comp.compare(skill, [gh_spdx] if gh_spdx else [], [])[0]
        rows.append([sid, repo, path, level, skill, found_in, lfile or "", main or "", main_source or "",
                     " ; ".join(main_files), " ; ".join(expressions),
                     " ; ".join(f"{d[0]} [{d[1]}, {d[2]}: {d[3]}]" for d in sorted(declarations)),
                     len(licenses_in(expressions)), " ; ".join(unidentified), label, " ; ".join(conflicting), basis,
                     gh or "", gh_label])
    return rows, steps, repo_root


COLUMNS = ["skill_id", "repo", "skill_path", "coverage_level", "skill_license", "skill_license_found_in",
           "skill_license_file", "repo_main_license", "repo_main_license_source", "repo_main_license_file",
           "repo_all_licenses", "repo_licenses_by_source", "repo_number_of_licenses", "repo_unidentified_license_files",
           "comparison_label", "conflicting_repo_licenses", "compatibility_basis", "github_repo_license",
           "comparison_label_github"]


# Section C. Comparison

# C.1 SPDX expressions and license compatibility
TOKEN_RE = re.compile(r"\(|\)|[^\s()]+")
NON_LICENSE_RE = re.compile(r"LicenseRef-scancode-(warranty-disclaimer|generic-export-compliance|[a-z0-9-]*-cla)", re.I)


def dnf(expression):
    """Disjunctive normal form of an SPDX expression (a set of frozensets of licenses), without identifiers that do not
    denote a license; None if the expression cannot be parsed or names no license."""
    tokens = TOKEN_RE.findall(expression or "")
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def factor():
        nonlocal pos
        tok = peek()
        if tok is None or tok == ")" or tok.upper() in ("AND", "OR", "WITH"):
            raise ValueError(expression)
        pos += 1
        if tok == "(":
            inner = disjunction()
            if peek() != ")":
                raise ValueError(expression)
            pos += 1
            return inner
        if peek() is not None and peek().upper() == "WITH":
            pos += 2
            tok = f"{tok} WITH {tokens[pos - 1]}"
        return {frozenset()} if NON_LICENSE_RE.fullmatch(tok) else {frozenset([tok])}

    def conjunction():
        nonlocal pos
        result = factor()
        while peek() is not None and peek().upper() == "AND":
            pos += 1
            right = factor()
            result = {a | b for a in result for b in right}
            if len(result) > MAX_ALTERNATIVES:
                raise ValueError(expression)
        return result

    def disjunction():
        nonlocal pos
        result = conjunction()
        while peek() is not None and peek().upper() == "OR":
            pos += 1
            result |= conjunction()
        return result

    try:
        result = {alt for alt in disjunction() if alt}
        return result if pos == len(tokens) and result else None
    except (ValueError, IndexError):
        return None


class Compatibility:
    """License compatibility from the OSADL matrix and the Creative Commons adapter's license chart."""

    CC_RE = re.compile(r"^CC-(BY(?:-NC)?(?:-ND|-SA)?)-\d\.\d(?:-[A-Z]{2,3})?$")
    PUBLIC_DOMAIN = {"CC0-1.0", "CC-PDDC", "LicenseRef-scancode-public-domain"}

    def __init__(self, folder):
        with open(folder / "osadl_matrix.csv", newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        self.osadl = {r[0]: dict(zip(rows[0][1:], r[1:])) for r in rows[1:]}
        with open(folder / "cc_adapters_license_chart.csv", newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        heads = [h.split(" (")[0] for h in rows[0][1:]]
        self.cc = {r[0]: dict(zip(heads, r[1:])) for r in rows[1:]}

    def cc_key(self, lic):
        """Creative Commons chart key of a license (BY, BY-SA, ..., PD), or None."""
        if lic in self.PUBLIC_DOMAIN:
            return "PD"
        m = self.CC_RE.match(lic)
        return m.group(1) if m else None

    def pair(self, leading, included):
        """Compatibility of an included license with a leading license: ('yes' | 'no' | 'unknown', source)."""
        if leading == included:
            return "yes", "identical license"
        if leading in self.osadl and included in self.osadl[leading]:
            v = self.osadl[leading][included]
            return {"Same": "yes", "Yes": "yes", "No": "no"}.get(v, "unknown"), "OSADL"
        lk, ik = self.cc_key(leading), self.cc_key(included)
        if lk and ik:
            v = self.cc.get(ik, {}).get(lk, "")
            return ("yes" if v.startswith("Yes") else "no" if v == "No" else "unknown"), "Creative Commons"
        if ik == "BY-SA" and included.startswith("CC-BY-SA-4.0") and leading in ("GPL-3.0-only", "GPL-3.0-or-later"):
            return "yes", "Creative Commons"
        return "unknown", None

    def label(self, repo_expr, skill_expr):
        """Comparison label and the sources used for a repository license and a skill license."""
        if not repo_expr:
            return "only one side licensed", ""
        r, s = dnf(repo_expr), dnf(skill_expr)
        if r is None or s is None:
            return "compatibility unknown", ""
        if r == s:
            return "identical", ""
        # Every license that the repository declares (AND) must permit the inclusion of the skill's license; a single
        # incompatible license of the repository makes the pair conflicting.
        sources, outcomes = set(), []
        for lead_alt, incl_alt in itertools.product(r, s):
            verdicts = []
            for lead, incl in itertools.product(lead_alt, incl_alt):
                v, src = self.pair(lead, incl)
                verdicts.append(v)
                if src and src != "identical license":
                    sources.add(src)
            outcomes.append("no" if "no" in verdicts else "yes" if all(v == "yes" for v in verdicts) else "unknown")
        basis = " and ".join(sorted(sources))
        if "yes" in outcomes:
            return "different but compatible", basis
        if all(o == "no" for o in outcomes):
            return "conflicting", basis
        return "compatibility unknown", basis

    def compare(self, skill, expressions, unidentified):
        """Comparison label of a skill license against every repository license, with the conflicting repository
        licenses and the compatibility sources."""
        if not expressions and not unidentified:
            return "only one side licensed", [], ""
        labels, conflicting, sources = [], [], set()
        for expression in expressions:
            label, basis = self.label(expression, skill)
            labels.append(label)
            sources.update(b for b in basis.split(" and ") if b)
            if label == "conflicting":
                conflicting.append(expression)
        if unidentified:
            labels.append("compatibility unknown")
        if conflicting:
            label = "conflicting"
        elif "compatibility unknown" in labels:
            label = "compatibility unknown"
        elif all(lb == "identical" for lb in labels):
            label = "identical"
        else:
            label = "different but compatible"
        return label, conflicting, " and ".join(sorted(sources))


# C.2 Aggregate tables

def label_table(con, path, column="comparison_label", group=None, order=OWN_LEVELS):
    """Write the frequency of each label for skill locations, with 95% Wilson intervals, unique skills and
    repositories; with group, proportions are computed within each group."""
    g = f"{group}, " if group else ""
    data = con.execute(f"""SELECT {g}{column}, count(*), count(DISTINCT skill_id), count(DISTINCT repo)
                           FROM cmp GROUP BY ALL""").fetchall()
    groups = {}
    for r in data:
        key = r[0] if group else None
        groups.setdefault(key, []).append(r[1:] if group else r)
    out = []
    for key in (sorted(groups, key=lambda k: list(order).index(k)) if group else [None]):
        rows = sorted(groups[key], key=lambda r: LABELS.index(r[0]))
        total = sum(r[1] for r in rows)
        for lab, n, ns, nr in rows:
            out.append(([key] if group else []) + [lab, n, round(100 * n / total, 2), *wilson(n, total), ns, nr])
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(([group] if group else []) + [column, "skill_locations", "skill_locations_pct",
                    "skill_locations_ci95_low", "skill_locations_ci95_high", "unique_skills", "repositories"])
        w.writerows(out)
    return out


def rq2_tables(con, rows, steps, repo_root, args):
    """Write the skill-location comparison and the RQ2 tables."""
    big = args.out / "rq2_all_skill_locations_comparison.csv"
    with open(big, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(COLUMNS)
        w.writerows(rows)
    con.execute(f"CREATE TABLE cmp AS SELECT * FROM {csv_src(big, 'all_varchar=true')}")
    log(f"wrote {big.name}: {len(rows):,} skill locations")

    t = args.out / "tables"
    t.mkdir(exist_ok=True)
    for old in t.glob("rq2_table*.csv"):
        old.unlink()
    for r in label_table(con, t / "rq2_table1_comparison_labels.csv"):
        log(f"  {r[0]:26s} {r[1]:>7,} skill locations  {r[2]:6.2f}%")
    label_table(con, t / "rq2_table2_comparison_labels_by_coverage_level.csv", group="coverage_level")
    con.execute(f"""COPY (
        SELECT comparison_label, skill_license, repo_all_licenses, conflicting_repo_licenses, compatibility_basis,
               skill_locations, unique_skills, repositories
        FROM (SELECT *, row_number() OVER (PARTITION BY comparison_label
                                           ORDER BY skill_locations DESC, skill_license, repo_all_licenses) AS rk
              FROM (SELECT comparison_label, skill_license, repo_all_licenses, conflicting_repo_licenses,
                           compatibility_basis, count(*) AS skill_locations, count(DISTINCT skill_id) AS unique_skills,
                           count(DISTINCT repo) AS repositories
                    FROM cmp WHERE comparison_label IN ('different but compatible', 'conflicting', 'compatibility unknown')
                    GROUP BY comparison_label, skill_license, repo_all_licenses, conflicting_repo_licenses,
                             compatibility_basis))
        WHERE rk <= {args.top}
        ORDER BY CASE comparison_label WHEN 'conflicting' THEN 0 WHEN 'different but compatible' THEN 1 ELSE 2 END,
                 skill_locations DESC) TO '{t / 'rq2_table3_license_pairs.csv'}' (HEADER)""")
    label_table(con, t / "rq2_table4_comparison_labels_github_license.csv", column="comparison_label_github")
    con.execute("""ALTER TABLE cmp ADD COLUMN repository_licenses VARCHAR;
                   UPDATE cmp SET repository_licenses = CASE repo_number_of_licenses WHEN '0' THEN 'none'
                       WHEN '1' THEN 'one license' ELSE 'several licenses' END""")
    label_table(con, t / "rq2_table5_comparison_labels_by_number_of_repository_licenses.csv",
                group="repository_licenses", order=REPO_LICENSE_COUNTS)
    population_tables(steps, t, args.top)
    repository_tables(repo_root, t, args.top)
    log(f"wrote the RQ2 tables to {t}")


# Section D. Descriptive statistics: population, skills with several licenses, repositories with several licenses

def population_tables(steps, folder, top):
    """Write the skill locations with their own license by reason for exclusion from the comparison, and the most
    frequent license expressions of the skills that declare several licenses."""
    cells = {}
    for sid, repo, level, lic, step in steps:
        for key in (level, "all"):
            cell = cells.setdefault((key, step), [0, set(), set()])
            cell[0] += 1
            cell[1].add(sid)
            cell[2].add(repo)
    with open(folder / "rq2_table6_population.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["coverage_level", "population_step", "skill_locations", "skill_locations_pct",
                    "skill_locations_ci95_low", "skill_locations_ci95_high", "unique_skills", "repositories"])
        for key in OWN_LEVELS + ("all",):
            total = sum(cells[(key, s)][0] for s in POPULATION_STEPS if (key, s) in cells)
            for s in POPULATION_STEPS:
                if (key, s) in cells:
                    n, skills, repos = cells[(key, s)]
                    w.writerow([key, s, n, round(100 * n / total, 2), *wilson(n, total), len(skills), len(repos)])
                    if key == "all":
                        log(f"  {s:42s} {n:>7,} skill locations  {100 * n / total:6.2f}%")

    expressions = {}
    for sid, repo, level, lic, step in steps:
        if step in ("several licenses (AND)", "choice of licenses (OR)"):
            cell = expressions.setdefault((step, lic), [0, set(), set()])
            cell[0] += 1
            cell[1].add(sid)
            cell[2].add(repo)
    with open(folder / "rq2_table7_skills_with_several_licenses.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["skill_license_structure", "skill_license", "number_of_licenses", "skill_locations",
                    "unique_skills", "repositories"])
        for structure in ("several licenses (AND)", "choice of licenses (OR)"):
            ranked = sorted(((k[1], v) for k, v in expressions.items() if k[0] == structure),
                            key=lambda kv: (-kv[1][0], kv[0]))[:top]
            for lic, (n, skills, repos) in ranked:
                w.writerow([structure, lic, len(licenses_in([lic])), n, len(skills), len(repos)])


def repository_tables(repo_root, folder, top):
    """Write the repositories of the compared skills by the number of licenses declared at the repository root, and the
    most frequent combinations of licenses of the repositories that declare several."""
    counts = {c: 0 for c in REPO_LICENSE_COUNTS}
    combos = {}
    for names in repo_root.values():
        c = "none" if not names else "one license" if len(names) == 1 else "several licenses"
        counts[c] += 1
        if len(names) > 1:
            key = " + ".join(sorted(names))
            combos[key] = combos.get(key, 0) + 1
    total = sum(counts.values())
    with open(folder / "rq2_table8_repositories_by_number_of_licenses.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["root_licenses", "repositories", "repositories_pct", "repositories_ci95_low",
                    "repositories_ci95_high"])
        for c in REPO_LICENSE_COUNTS:
            w.writerow([c, counts[c], round(100 * counts[c] / total, 2) if total else None, *wilson(counts[c], total)])
    with open(folder / "rq2_table9_repository_license_combinations.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["root_licenses", "number_of_licenses", "repositories"])
        for key, n in sorted(combos.items(), key=lambda kv: (-kv[1], kv[0]))[:top]:
            w.writerow([key, key.count(" + ") + 1, n])


# Section E. Manual verification sample

def stratum_size(population, confidence, margin):
    """Sample size of one stratum for a proportion (p = 0.5) with finite-population correction."""
    z = statistics.NormalDist().inv_cdf(0.5 + confidence / 2)
    n0 = z * z * 0.25 / (margin * margin)
    return min(population, math.ceil(n0 / (1 + (n0 - 1) / population)))


def write_annotation_sheet(rows, path):
    """Write the annotation sheet: identification columns and the columns completed by each annotator."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = "Annotation"
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    yellow = PatternFill("solid", start_color="FFF2CC")
    grey_note = Font(italic=True, color="595959")

    ws["A1"] = "RQ2 manual license comparison"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Annotator:"
    ws["A2"].font = Font(bold=True)
    ws["B2"].fill, ws["B2"].border = yellow, border
    ws["C2"] = "Enter your annotator code in the yellow cell."
    ws["C2"].font = grey_note
    ws["A3"] = ("Fill in the yellow columns (F–L) only, following rq2_annotation_guide.pdf. Columns A–E identify the "
                "skill and must not be edited. Row 5 is an example and is not part of the sample.")
    ws["A3"].font = grey_note

    header = ["Sample no.", "Skill folder", "Skill name", "Repository", "SKILL.md path",
              "Skill license – as written", "Skill license – file", "Repository license – as written",
              "Repository license – file", "Same license?", "Compatible?", "Notes"]
    example = ["Example", "000_example-skill", "example-skill", "example-owner/example-repo",
               "skills/example-skill/SKILL.md", "license: GPL-3.0", "SKILL.md", "MIT License",
               "LICENSE (repository root)", "No", "No",
               "GPL-3.0 skill inside an MIT repository; the repository cannot be distributed under MIT alone."]
    ws.append(header)
    ws.append(example)
    for no, folder, name, repo, path_ in rows:
        ws.append([no, folder, name, repo, path_] + [None] * 7)

    for cell in ws[4]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", start_color="34496E")
        cell.alignment = Alignment(wrap_text=True, horizontal="center", vertical="center")
        cell.border = border
    for cell in ws[5]:
        cell.font = Font(italic=True, color="7F7F7F")
        cell.fill = PatternFill("solid", start_color="D9D9D9")
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        cell.border = border
    last = 5 + len(rows)
    for row in ws.iter_rows(min_row=6, max_row=last, max_col=12):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = border
            if cell.column >= 6:
                cell.fill = yellow
    ws.row_dimensions[1].height = 18
    ws.row_dimensions[4].height = 32
    ws.row_dimensions[5].height = 45
    for col, width in zip("ABCDEFGHIJKL", [9, 34, 26, 30, 44, 34, 26, 34, 26, 12, 14, 48]):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "C5"
    ws.auto_filter.ref = f"A4:L{last}"
    ws.sheet_view.zoomScale = 110
    same = DataValidation(type="list", formula1='"Yes,No,Unclear"', allow_blank=True)
    compatible = DataValidation(type="list", formula1='"Yes,No,Unknown,Not applicable"', allow_blank=True)
    ws.add_data_validation(same)
    ws.add_data_validation(compatible)
    same.add(f"J6:J{last}")
    compatible.add(f"K6:K{last}")
    wb.save(path)


def rq2_verification_sample(con, args):
    """Draw a sample stratified by comparison label, each stratum sized for the given confidence level and margin of error
    (p = 0.5, finite-population correction), and package the original files for blind manual verification."""
    mv = args.out / "manual_verification"
    mv.mkdir(exist_ok=True)
    for old in mv.glob("rq2_*_sample_*_locations.zip"):
        old.unlink()
    rng = random.Random(args.seed)
    chosen, sizes = [], {}
    for label in LABELS:
        keys = con.execute("SELECT repo, skill_path FROM cmp WHERE comparison_label = ? ORDER BY repo, skill_path",
                           [label]).fetchall()
        if not keys:
            continue
        sizes[label] = (len(keys), stratum_size(len(keys), args.confidence, args.margin))
        chosen += [(label, *k) for k in rng.sample(keys, sizes[label][1])]
    rng.shuffle(chosen)
    con.execute("CREATE TABLE s (sample_no INT, repo VARCHAR, skill_path VARCHAR)")
    con.executemany("INSERT INTO s VALUES (?,?,?)", [(i + 1, r, p) for i, (_, r, p) in enumerate(chosen)])
    log(f"verification sample: {len(chosen)} skill locations, stratified by comparison label ({args.confidence:.0%} "
        f"confidence, margin of error {args.margin:.0%}, seed {args.seed}): "
        + "; ".join(f"{lb} {n} of {N:,}" for lb, (N, n) in sizes.items()))

    sample = con.execute("""
        SELECT s.sample_no, c.skill_id, p.skill_name, c.repo, c.skill_path, c.skill_license, c.skill_license_found_in,
               c.skill_license_file, c.repo_main_license, c.repo_main_license_file, c.repo_licenses_by_source,
               c.repo_unidentified_license_files, c.comparison_label, c.conflicting_repo_licenses, c.compatibility_basis
        FROM s JOIN cmp c USING (repo, skill_path) LEFT JOIN pop p USING (skill_id) ORDER BY s.sample_no""").fetchall()
    folder = {r[0]: f"{safe(r[12])}/{r[0]:03d}_{safe(r[2])}" for r in sample}
    n = len(sample)
    zname, bname = f"rq2_verification_sample_{n}_locations", f"rq2_annotation_sample_{n}_locations"

    with open(mv / "rq2_verification_checklist_locations.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample_no", "folder_in_zip", "skill_id", "skill_name", "repo", "skill_path", "detected_skill_license",
                    "detected_skill_license_found_in", "detected_skill_license_file", "detected_repo_main_license",
                    "detected_repo_main_license_file", "detected_repo_licenses_by_source",
                    "detected_repo_unidentified_license_files", "detected_comparison_label",
                    "detected_conflicting_repo_licenses", "detected_compatibility_basis"])
        for r in sample:
            w.writerow([r[0], folder[r[0]], *r[1:]])
    write_annotation_sheet([(r[0], folder[r[0]].split("/", 1)[1], r[2], r[3], r[4]) for r in sample],
                           mv / "rq2_annotation_sheet.xlsx")

    files = con.execute(f"""
        SELECT s.sample_no, f.file_path, f.status, f.path_in_archive
        FROM s JOIN read_parquet('{args.detection / "all_skill_files_with_licenses.parquet"}') f USING (repo, skill_path)
        ORDER BY s.sample_no, f.file_location, f.file_path""").fetchall()
    want = {}
    for no, fpath, status, arch in files:
        fname = "/".join(seg for seg in (fpath or "").split("/") if seg not in ("", ".", ".."))
        if arch and status != "not available" and (no, fname) not in want.setdefault(arch, []):
            want[arch].append((no, fname))

    log(f"verification sample: extracting {len(want):,} files from the archive")
    decompressor = ["pigz", "-dc"] if subprocess.run(["which", "pigz"], capture_output=True).returncode == 0 else ["gzip", "-dc"]
    proc = subprocess.Popen(decompressor + [str(args.archive)], stdout=subprocess.PIPE, bufsize=1 << 20)
    found = 0
    with zipfile.ZipFile(mv / f"{zname}.zip", "w", zipfile.ZIP_DEFLATED) as z, \
         zipfile.ZipFile(mv / f"{bname}.zip", "w", zipfile.ZIP_DEFLATED) as zb:
        tar = tarfile.open(fileobj=proc.stdout, mode="r|")
        for member in tar:
            if member.isfile() and member.name in want:
                content = tar.extractfile(member).read()
                for no, fname in want[member.name]:
                    z.writestr(f"{zname}/{folder[no]}/{fname}", content)
                    zb.writestr(f"{bname}/{folder[no].split('/', 1)[1]}/{fname}", content)
                found += 1
    proc.wait()
    log(f"wrote {zname}.zip (grouped by comparison label; {found:,} of {len(want):,} files copied), {bname}.zip, "
        f"rq2_annotation_sheet.xlsx and the checklist to {mv}")


# Entry point

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--archive", type=pathlib.Path, help="population_archive.tar.gz")
    ap.add_argument("--population", type=pathlib.Path, required=True, help="preprocessing/results/target_population.csv")
    ap.add_argument("--compatibility", type=pathlib.Path, required=True, help="data/license_compatibility")
    ap.add_argument("--out", type=pathlib.Path, required=True, help="results folder, e.g. licensing/results")
    ap.add_argument("--confidence", type=float, default=0.90, help="confidence level of each stratum of the verification sample")
    ap.add_argument("--margin", type=float, default=0.10, help="margin of error of each stratum of the verification sample")
    ap.add_argument("--top", type=int, default=20, help="number of rows per label in table 3 and of rows in tables 7 and 9")
    ap.add_argument("--seed", type=int, default=2027)
    ap.add_argument("--no-sample", action="store_true")
    args = ap.parse_args()
    if not args.no_sample and args.archive is None:
        ap.error("--archive is required unless --no-sample is given")

    args.detection = args.out / "license_detection"
    args.rq1 = args.out / "rq1"
    args.out = args.out / "rq2"
    args.out.mkdir(parents=True, exist_ok=True)
    log("RQ2: license differences between skills and their repositories")
    con = duckdb.connect()
    load(con, args)
    rows, steps, repo_root = build_pairs(con, Compatibility(args.compatibility))
    rq2_tables(con, rows, steps, repo_root, args)
    if not args.no_sample:
        rq2_verification_sample(con, args)
    con.close()
    log(f"completed: RQ2 results in {args.out}")


if __name__ == "__main__":
    main()
