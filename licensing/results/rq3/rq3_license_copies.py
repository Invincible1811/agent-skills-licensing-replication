"""RQ3: files and licenses of copied agent skills.

RQ3. When a skill is copied into other repositories, do its copies keep the same files and the same license, or is
the license lost in copying?

Method
    Copies (Section B). A copy is a skill location with the same SKILL.md content (skill_id) in a different
    repository; within one repository, the location with the lexicographically first path is used. Only the skill's
    own files are compared. The direction of copying is not inferred.
    Population. Skills with copies in at least two repositories, at least one of them licensed (RQ1), whose licensed
    copies each declare exactly one license. The other copied skills are reported separately (Section D).
    Files (Section C). The own files other than the SKILL.md are compared by relative path and Git blob SHA: same
    files, files changed, or files missing in some copies.
    Licenses (Section C). Same license in every copy, license missing in some copies, or different licenses across
    copies; different licenses are compared in both directions with the OSADL matrix and the Creative Commons charts
    (Section A). For every copy without a license, the cause is recorded: license file missing or license statement
    changed.
    Proportions are reported with 95% Wilson confidence intervals. The verification sample is stratified by license
    label (Section E).

Outputs
    OUT/rq3/  rq3_all_copies.csv, rq3_all_copied_skills.csv, tables/ (rq3_table1 to rq3_table8),
              manual_verification/

Usage
    python licensing/results/rq3/rq3_license_copies.py --archive population_archive/population_archive.tar.gz \\
        --population preprocessing/results/target_population.csv --license-files data/license_files.csv \\
        --compatibility data/license_compatibility --out licensing/results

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


OWN_LOCATIONS = ("the skill itself", "skill folder", "inside the skill folder")
LICENSED_LEVELS = ("skill license", "README license")
LICENSE_LABELS = ["same license in every copy", "license missing in some copies", "different licenses across copies"]
FILE_LABELS = ["same files", "files changed", "files missing in some copies"]
PAIR_LABELS = ["compatible in both directions", "compatible in one direction", "conflicting", "compatibility unknown"]
CAUSES = ["license file missing", "license statement changed", "undetermined"]
POPULATION_STEPS = ["no copy carries a license", "a copy has an undetermined license", "a copy has several licenses (AND)",
                    "a copy has a choice of licenses (OR)", "a copy has a further license in its own files", "compared"]
MAX_ALTERNATIVES = 64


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
    return max(0.0, round(100 * (c - h), 2)), min(100.0, round(100 * (c + h), 2))


def safe(text, n=60):
    """File-system-safe version of a name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text or "").strip("-")[:n] or "skill"


def relative_to_skill(file_path, skill_path):
    """Path of a file relative to the skill folder."""
    folder = posixpath.dirname(skill_path)
    return file_path[len(folder) + 1:] if folder and file_path.startswith(folder + "/") else file_path


# Section A. SPDX expressions and license compatibility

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


def structure_of(expression):
    """Structure of a license expression: one license, several licenses (AND), a choice of licenses (OR) or none."""
    alternatives = dnf(expression)
    if not alternatives:
        return "no identifiable license"
    if len(alternatives) > 1:
        return "choice of licenses (OR)"
    return "one license" if len(next(iter(alternatives))) == 1 else "several licenses (AND)"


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

    def both_directions(self, a, b):
        """Compatibility of two licenses assessed in both directions, and the sources used."""
        (ab, s1), (ba, s2) = self.pair(a, b), self.pair(b, a)
        basis = " and ".join(sorted({s for s in (s1, s2) if s}))
        if ab == "yes" and ba == "yes":
            return "compatible in both directions", basis
        if "yes" in (ab, ba) and "no" in (ab, ba):
            return "compatible in one direction", basis
        if ab == "no" and ba == "no":
            return "conflicting", basis
        return "compatibility unknown", basis


# Section B. Copies of each skill and their own files

def load(con, args):
    """Load the skill locations of the skills found in at least two repositories, their RQ1 license, and the own
    files of every location with their Git blob SHA."""
    con.execute(f"""CREATE TABLE loc AS
        SELECT skill_id, repo, skill_path, coverage_level, license, license_found_in, license_file, all_licenses_found
        FROM {csv_src(args.rq1 / 'rq1_all_skill_locations_license_status.csv', 'all_varchar=true')}
        WHERE skill_id IN (SELECT skill_id FROM {csv_src(args.rq1 / 'rq1_all_skill_locations_license_status.csv', 'all_varchar=true')}
                           GROUP BY 1 HAVING count(DISTINCT repo) >= 2)""")
    own = ", ".join(f"'{x}'" for x in OWN_LOCATIONS)
    con.execute(f"""CREATE TABLE own AS
        SELECT f.skill_id, f.repo, f.skill_path, f.file_path, f.file_location, f.file_kind, f.status, f.path_in_archive
        FROM read_parquet('{args.detection / "all_skill_files_with_licenses.parquet"}') f
        SEMI JOIN loc USING (skill_id, repo, skill_path)
        WHERE f.file_location IN ({own})""")
    con.execute(f"""CREATE TABLE blob AS
        SELECT DISTINCT relative_path AS path_in_archive, blob_sha
        FROM {csv_src(args.license_files, 'all_varchar=true')}
        WHERE relative_path IN (SELECT path_in_archive FROM own)""")
    con.execute(f"CREATE TABLE pop AS SELECT skill_id, skill_name FROM {csv_src(args.population, 'all_varchar=true')}")
    n, s, r = con.execute("SELECT count(*), count(DISTINCT skill_id), count(DISTINCT repo) FROM loc").fetchone()
    log(f"skills found in at least two repositories: {s:,} ({n:,} skill locations, {r:,} repositories)")


def copies_of(con):
    """Copies of every skill, one per repository, with their own files (path relative to the skill folder and blob
    SHA, the SKILL.md excluded). Returns the copies per skill and the number of same-repository duplicates."""
    files = {}
    for sid, repo, path, fpath, floc, kind, blob in con.execute("""
            SELECT o.skill_id, o.repo, o.skill_path, o.file_path, o.file_location, o.file_kind, b.blob_sha
            FROM own o LEFT JOIN blob b USING (path_in_archive)
            WHERE o.file_location <> 'the skill itself'""").fetchall():
        files.setdefault((repo, path), {})[relative_to_skill(fpath, path)] = blob
    copies, duplicates = {}, 0
    for sid, group in itertools.groupby(con.execute(
            "SELECT * FROM loc ORDER BY skill_id, repo, skill_path").fetchall(), key=lambda r: r[0]):
        chosen = []
        for repo, rows in itertools.groupby(group, key=lambda r: r[1]):
            rows = list(rows)
            duplicates += len(rows) - 1
            sid_, repo_, path, level, lic, found_in, lfile, every = rows[0]
            chosen.append({"repo": repo_, "skill_path": path, "level": level, "license": lic or "",
                           "found_in": found_in or "", "license_file": lfile or "", "every": every or "",
                           "files": files.get((repo_, path), {})})
        copies[sid] = chosen
    return copies, duplicates


def population_step(copies):
    """Population step of a skill: the reason for its exclusion from the comparison, or compared."""
    licensed = [c for c in copies if c["level"] in LICENSED_LEVELS]
    if not licensed:
        return POPULATION_STEPS[0]
    if any(c["level"] == "undetermined" for c in copies):
        return POPULATION_STEPS[1]
    structures = {structure_of(c["license"]) for c in licensed}
    if "several licenses (AND)" in structures:
        return POPULATION_STEPS[2]
    if "choice of licenses (OR)" in structures or "no identifiable license" in structures:
        return POPULATION_STEPS[3]
    for c in licensed:
        single = next(iter(next(iter(dnf(c["license"])))))
        if licenses_in([e for e in c["every"].split(" ; ") if e]) - {single}:
            return POPULATION_STEPS[4]
    return POPULATION_STEPS[5]


# Section C. Comparison of the copies

def compare_skill(sid, copies, comp):
    """Compare the files and the licenses of the copies of one skill. Returns the skill row and one row per copy."""
    paths = [set(c["files"]) for c in copies]
    union = set().union(*paths)
    if all(p == paths[0] for p in paths):
        changed = {p for p in union if len({c["files"][p] for c in copies}) > 1}
        files_label = "files changed" if changed else "same files"
    else:
        changed = {p for p in union if len({c["files"].get(p) for c in copies if p in c["files"]}) > 1}
        files_label = "files missing in some copies"

    licensed = [c for c in copies if c["level"] in LICENSED_LEVELS]
    for c in licensed:
        c["single"] = next(iter(next(iter(dnf(c["license"])))))
    distinct = sorted({c["single"] for c in licensed})
    missing = [c for c in copies if c["level"] not in LICENSED_LEVELS]
    if len(distinct) > 1:
        license_label = "different licenses across copies"
    elif missing:
        license_label = "license missing in some copies"
    else:
        license_label = "same license in every copy"

    # Files that declare the license in the licensed copies, relative to the skill folder.
    declaring = {}
    for c in licensed:
        for f in (f for f in c["license_file"].split(" ; ") if f):
            rel = relative_to_skill(f, c["skill_path"])
            if rel in c["files"]:
                declaring.setdefault(rel, set()).add(c["files"][rel])
    for c in missing:
        if not declaring:
            c["cause"] = "undetermined"
        elif any(rel not in c["files"] for rel in declaring):
            c["cause"] = "license file missing"
        elif any(c["files"][rel] not in blobs for rel, blobs in declaring.items()):
            c["cause"] = "license statement changed"
        else:
            c["cause"] = "undetermined"

    pairs = [(a, b, *comp.both_directions(a, b)) for a, b in itertools.combinations(distinct, 2)]
    worst = next((lb for lb in reversed(PAIR_LABELS[:3]) if any(p[2] == lb for p in pairs)), None)
    if any(p[2] == "compatibility unknown" for p in pairs) and worst != "conflicting":
        worst = "compatibility unknown"

    copy_rows = []
    for c in copies:
        own = set(c["files"])
        copy_rows.append([sid, c["repo"], c["skill_path"], c["level"], c.get("single", ""), c["found_in"],
                          c["license_file"], len(own), len(union - own),
                          len({p for p in own & changed}), "licensed" if c in licensed else "no license",
                          c.get("cause", "")])
    skill_row = [sid, len(copies), files_label, len(union), " ; ".join(sorted(union - set.intersection(*paths))),
                 " ; ".join(sorted(changed)), license_label, " ; ".join(distinct), len(licensed), len(missing),
                 " ; ".join(f"{cause}: {sum(1 for c in missing if c['cause'] == cause)}" for cause in CAUSES
                            if any(c["cause"] == cause for c in missing)),
                 " ; ".join(sorted({c["found_in"] for c in licensed})),
                 " ; ".join(f"{a} / {b}: {lb}" for a, b, lb, _ in pairs), worst or "",
                 " and ".join(sorted({s for p in pairs for s in p[3].split(" and ") if s}))]
    return skill_row, copy_rows


SKILL_COLUMNS = ["skill_id", "number_of_copies", "files_label", "number_of_distinct_files", "files_missing_in_some_copies",
                 "files_changed", "license_label", "licenses", "copies_with_license", "copies_without_license",
                 "causes_of_missing_license", "license_found_in", "license_pairs", "pair_label", "compatibility_basis"]
COPY_COLUMNS = ["skill_id", "repo", "skill_path", "coverage_level", "license", "license_found_in", "license_file",
                "number_of_files", "files_missing", "files_changed", "license_status", "cause_of_missing_license"]


def build(con, comp):
    """Assign every copied skill to the comparison or to a reason for exclusion, and compare the copies of every
    compared skill."""
    copies, duplicates = copies_of(con)
    steps, skills, rows = [], [], []
    for sid, cs in copies.items():
        step = population_step(cs)
        steps.append((sid, len(cs), step))
        if step == "compared":
            skill_row, copy_rows = compare_skill(sid, cs, comp)
            skills.append(skill_row)
            rows += copy_rows
    log(f"same-repository duplicate locations not compared: {duplicates:,}")
    return skills, rows, steps, duplicates


# Section D. Aggregate tables and descriptive statistics

def share_table(path, header, data, total=None):
    """Write counts with percentages and 95% Wilson intervals; data rows are (key..., n, extra...)."""
    total = total if total is not None else sum(r[1] for r in data)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for key, n, *extra in data:
            w.writerow([*(key if isinstance(key, tuple) else (key,)), n,
                        round(100 * n / total, 2) if total else None, *wilson(n, total), *extra])


def rq3_tables(con, skills, rows, steps, duplicates, args):
    """Write the per-skill and per-copy results and the RQ3 tables."""
    with open(args.out / "rq3_all_copied_skills.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(SKILL_COLUMNS[:1] + ["skill_name"] + SKILL_COLUMNS[1:])
        names = dict(con.execute("SELECT skill_id, skill_name FROM pop").fetchall())
        for r in skills:
            w.writerow([r[0], names.get(r[0], "")] + r[1:])
    with open(args.out / "rq3_all_copies.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(COPY_COLUMNS)
        w.writerows(rows)
    log(f"wrote rq3_all_copied_skills.csv ({len(skills):,} skills) and rq3_all_copies.csv ({len(rows):,} copies)")

    t = args.out / "tables"
    t.mkdir(exist_ok=True)
    for old in t.glob("rq3_table*.csv"):
        old.unlink()
    pct = ["skills_pct", "skills_ci95_low", "skills_ci95_high"]
    copies_of_label = lambda col, lab: sum(r[1] for r in skills if r[col] == lab)

    data = [(lab, sum(1 for r in skills if r[6] == lab), copies_of_label(6, lab)) for lab in LICENSE_LABELS]
    share_table(t / "rq3_table1_license_labels.csv", ["license_label", "skills", *pct, "copies"], data)
    for lab, n, _ in data:
        log(f"  {lab:34s} {n:>6,} skills  {100 * n / max(len(skills), 1):6.2f}%")
    data = [(lab, sum(1 for r in skills if r[2] == lab), copies_of_label(2, lab)) for lab in FILE_LABELS]
    share_table(t / "rq3_table2_file_labels.csv", ["files_label", "skills", *pct, "copies"], data)
    for lab, n, _ in data:
        log(f"  {lab:34s} {n:>6,} skills  {100 * n / max(len(skills), 1):6.2f}%")

    with open(t / "rq3_table3_file_labels_by_license_label.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["license_label", "files_label", "skills", "skills_pct", "skills_ci95_low", "skills_ci95_high"])
        for ll in LICENSE_LABELS:
            total = sum(1 for r in skills if r[6] == ll)
            for fl in FILE_LABELS:
                n = sum(1 for r in skills if r[6] == ll and r[2] == fl)
                if total:
                    w.writerow([ll, fl, n, round(100 * n / total, 2), *wilson(n, total)])

    status = [(s, sum(1 for r in rows if r[10] == s)) for s in ("licensed", "no license")]
    share_table(t / "rq3_table4_copies_by_license_status.csv",
                ["license_status", "copies", "copies_pct", "copies_ci95_low", "copies_ci95_high"], status)
    missing = [r for r in rows if r[10] == "no license"]
    share_table(t / "rq3_table5_causes_of_missing_licenses.csv",
                ["cause_of_missing_license", "copies", "copies_pct", "copies_ci95_low", "copies_ci95_high", "skills"],
                [(c, sum(1 for r in missing if r[11] == c), len({r[0] for r in missing if r[11] == c})) for c in CAUSES])

    with open(t / "rq3_table6_license_source_by_license_label.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["license_label", "license_found_in", "skills", "skills_pct", "skills_ci95_low", "skills_ci95_high"])
        for ll in LICENSE_LABELS:
            group = [r for r in skills if r[6] == ll]
            for src in sorted({r[11] for r in group}):
                n = sum(1 for r in group if r[11] == src)
                w.writerow([ll, src, n, round(100 * n / len(group), 2), *wilson(n, len(group))])

    pairs = {}
    for r in skills:
        for item in (p for p in r[12].split(" ; ") if p):
            pair, label = item.rsplit(": ", 1)
            pairs.setdefault((pair, label), set()).add(r[0])
    with open(t / "rq3_table7_different_licenses.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["license_pair", "pair_label", "skills"])
        for (pair, label), s in sorted(pairs.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:args.top]:
            w.writerow([pair, label, len(s)])

    data = [(s, sum(1 for st in steps if st[2] == s), sum(st[1] for st in steps if st[2] == s)) for s in POPULATION_STEPS]
    with open(t / "rq3_table8_population.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["population_step", "skills", *pct, "copies"])
        total = len(steps)
        for s, n, c in data:
            w.writerow([s, n, round(100 * n / total, 2), *wilson(n, total), c])
            log(f"  {s:46s} {n:>6,} skills")
        w.writerow(["same-repository duplicate locations (not compared)", None, None, None, None, duplicates])
    log(f"wrote the RQ3 tables to {t}")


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

    ws["A1"] = "RQ3 manual comparison of skill copies"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Annotator:"
    ws["A2"].font = Font(bold=True)
    ws["B2"].fill, ws["B2"].border = yellow, border
    ws["C2"] = "Enter your annotator code in the yellow cell."
    ws["C2"].font = grey_note
    ws["A3"] = ("Fill in the yellow columns (F–L) only, following rq3_annotation_guide.pdf. Columns A–E identify the "
                "skill and must not be edited. Row 5 is an example and is not part of the sample.")
    ws["A3"].font = grey_note

    header = ["Sample no.", "Skill folder", "Skill name", "Number of copies", "Repositories of the copies",
              "Same files in every copy?", "Files that differ", "License of each copy – as written",
              "Same license in every copy?", "License missing in some copies?", "Cause of the missing license", "Notes"]
    example = ["Example", "000_example-skill", "example-skill", 2, "owner-a/repo-a ; owner-b/repo-b", "No",
               "LICENSE.txt (missing in owner-b/repo-b)", "owner-a/repo-a: LICENSE.txt, Apache License 2.0 ; "
               "owner-b/repo-b: none", "No", "Yes", "License file missing",
               "The SKILL.md of both copies says 'Complete terms in LICENSE.txt'."]
    ws.append(header)
    ws.append(example)
    for r in rows:
        ws.append(list(r) + [None] * 7)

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
    for col, width in zip("ABCDEFGHIJKL", [9, 34, 26, 10, 44, 14, 36, 48, 14, 14, 22, 48]):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "C5"
    ws.auto_filter.ref = f"A4:L{last}"
    ws.sheet_view.zoomScale = 110
    yes_no = DataValidation(type="list", formula1='"Yes,No,Unclear"', allow_blank=True)
    cause = DataValidation(type="list", formula1='"License file missing,License statement changed,Other,Not applicable"',
                           allow_blank=True)
    ws.add_data_validation(yes_no)
    ws.add_data_validation(cause)
    for col in "FIJ":
        yes_no.add(f"{col}6:{col}{last}")
    cause.add(f"K6:K{last}")
    wb.save(path)


def rq3_verification_sample(con, skills, rows, args):
    """Draw a sample stratified by license label, each stratum sized for the given confidence level and margin of error
    (p = 0.5, finite-population correction), and package the original files for blind manual verification."""
    mv = args.out / "manual_verification"
    mv.mkdir(exist_ok=True)
    for old in mv.glob("rq3_*_sample_*_skills.zip"):
        old.unlink()
    rng = random.Random(args.seed)
    chosen, sizes = [], {}
    for label in LICENSE_LABELS:
        group = sorted(r for r in skills if r[6] == label)
        if not group:
            continue
        sizes[label] = (len(group), stratum_size(len(group), args.confidence, args.margin))
        chosen += rng.sample(group, sizes[label][1])
    rng.shuffle(chosen)
    log(f"verification sample: {len(chosen)} skills, stratified by license label ({args.confidence:.0%} confidence, "
        f"margin of error {args.margin:.0%}, seed {args.seed}): "
        + "; ".join(f"{lb} {n} of {N:,}" for lb, (N, n) in sizes.items()))

    names = dict(con.execute("SELECT skill_id, skill_name FROM pop").fetchall())
    copies = {}
    for r in rows:
        copies.setdefault(r[0], []).append(r)
    folder = {}
    n = len(chosen)
    zname, bname = f"rq3_verification_sample_{n}_skills", f"rq3_annotation_sample_{n}_skills"
    with open(mv / "rq3_verification_checklist_skills.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample_no", "folder_in_zip", "skill_id", "skill_name", "repositories", "detected_files_label",
                    "detected_files_missing_in_some_copies", "detected_files_changed", "detected_license_label",
                    "detected_licenses", "detected_license_of_each_copy", "detected_causes_of_missing_license",
                    "detected_pair_label"])
        sheet = []
        for i, r in enumerate(chosen, start=1):
            sid = r[0]
            folder[sid] = (i, f"{safe(r[6])}/{i:03d}_{safe(names.get(sid, ''))}")
            cs = copies[sid]
            repos = " ; ".join(c[1] for c in cs)
            each = " ; ".join(f"{c[1]}: {c[4] or 'none'}" for c in cs)
            w.writerow([i, folder[sid][1], sid, names.get(sid, ""), repos, r[2], r[4], r[5], r[6], r[7], each, r[10], r[13]])
            sheet.append((i, folder[sid][1].split("/", 1)[1], names.get(sid, ""), len(cs), repos))
    write_annotation_sheet(sheet, mv / "rq3_annotation_sheet.xlsx")

    con.execute("CREATE TABLE s (skill_id VARCHAR, repo VARCHAR, skill_path VARCHAR)")
    con.executemany("INSERT INTO s VALUES (?,?,?)", [(c[0], c[1], c[2]) for sid in folder for c in copies[sid]])
    want = {}
    for sid, repo, fpath, status, arch in con.execute("""
            SELECT o.skill_id, o.repo, o.file_path, o.status, o.path_in_archive
            FROM s JOIN own o USING (skill_id, repo, skill_path)
            ORDER BY o.skill_id, o.repo, o.file_path""").fetchall():
        fname = "/".join(seg for seg in (fpath or "").split("/") if seg not in ("", ".", ".."))
        target = (sid, f"{repo.replace('/', '__')}/{fname}")
        if arch and status != "not available" and target not in want.setdefault(arch, []):
            want[arch].append(target)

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
                for sid, fname in want[member.name]:
                    path = folder[sid][1]
                    z.writestr(f"{zname}/{path}/{fname}", content)
                    zb.writestr(f"{bname}/{path.split('/', 1)[1]}/{fname}", content)
                found += 1
    proc.wait()
    log(f"wrote {zname}.zip (grouped by license label; {found:,} of {len(want):,} files copied), {bname}.zip, "
        f"rq3_annotation_sheet.xlsx and the checklist to {mv}")


# Entry point

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--archive", type=pathlib.Path, help="population_archive.tar.gz")
    ap.add_argument("--population", type=pathlib.Path, required=True, help="preprocessing/results/target_population.csv")
    ap.add_argument("--license-files", type=pathlib.Path, required=True, help="data/license_files.csv")
    ap.add_argument("--compatibility", type=pathlib.Path, required=True, help="data/license_compatibility")
    ap.add_argument("--out", type=pathlib.Path, required=True, help="results folder, e.g. licensing/results")
    ap.add_argument("--confidence", type=float, default=0.90, help="confidence level of each stratum of the verification sample")
    ap.add_argument("--margin", type=float, default=0.10, help="margin of error of each stratum of the verification sample")
    ap.add_argument("--top", type=int, default=20, help="number of rows in table 7")
    ap.add_argument("--seed", type=int, default=2027)
    ap.add_argument("--no-sample", action="store_true")
    args = ap.parse_args()
    if not args.no_sample and args.archive is None:
        ap.error("--archive is required unless --no-sample is given")

    args.detection = args.out / "license_detection"
    args.rq1 = args.out / "rq1"
    args.out = args.out / "rq3"
    args.out.mkdir(parents=True, exist_ok=True)
    log("RQ3: files and licenses of copied skills")
    con = duckdb.connect()
    load(con, args)
    skills, rows, steps, duplicates = build(con, Compatibility(args.compatibility))
    rq3_tables(con, skills, rows, steps, duplicates, args)
    if not args.no_sample:
        rq3_verification_sample(con, skills, rows, args)
    con.close()
    log(f"completed: RQ3 results in {args.out}")


if __name__ == "__main__":
    main()
