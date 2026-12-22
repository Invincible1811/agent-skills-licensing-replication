"""RQ1: license coverage and license types of agent skills.

RQ1. To what extent are agent skills covered by a license, and which licenses do they use?

Method
    Stage 1, license detection. For every skill location, the SKILL.md and its associated license-bearing files are
    read from the population archive. Source-specific rules extract the license statement of each file (Section A),
    and ScanCode Toolkit identifies its SPDX license expression, category and match score (Section B). A declared
    value, and a README license section that opens with an SPDX identifier, is resolved directly to that identifier.
    Two kinds of spurious ScanCode matches are disregarded: matches whose words are largely matched by a better match,
    and references to a GNU license without a version where a version of that license is identified. Identical
    statements are scanned once. The results are written to OUT/license_detection/ and reused by RQ2 and RQ3
    (Section C). Stage 1 is resumable.
    Stage 2, analysis (Section D). The license of a skill location is determined from the skill's own files only, in
    this order: the SKILL.md license field; a license file in the skill folder (LICENSE, LICENCE, COPYING, UNLICENSE
    or a REUSE LICENSES/ folder; NOTICE files and third-party listings are excluded); a README or package manifest
    in the skill folder. Coverage levels: skill license, README license, undetermined, no license. A unique skill
    takes the highest coverage level among its locations. Proportions are reported with 95% Wilson confidence
    intervals. The verification sample is stratified by coverage level; each stratum is sized for a 90% confidence
    level and a 10% margin of error, following Gao et al. (2026).

Outputs
    OUT/license_detection/  all_skill_locations_with_licenses.csv, all_skill_files_with_licenses.parquet,
                            distinct_license_statements_scanned.csv, run_info.json
    OUT/rq1/                rq1_all_skill_locations_license_status.csv, rq1_all_skills_license_status.csv,
                            tables/ (rq1_table1 to rq1_table9), manual_verification/

Usage
    python licensing/results/rq1/rq1_licenses.py --self-test
    python licensing/results/rq1/rq1_licenses.py --archive population_archive/population_archive.tar.gz \\
        --skill-files preprocessing/results/skill_files.csv --license-files data/license_files.csv \\
        --population preprocessing/results/target_population.csv --out licensing/results

    --skip-detection reuses OUT/license_detection/ and runs Stage 2 only; --no-sample omits the verification sample.
"""
import argparse
import csv
import datetime
import hashlib
import itertools
import json
import math
import multiprocessing as mp
import pathlib
import platform
import random
import re
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile

import duckdb


# Section A. Source-specific extraction rules: the text of each file that constitutes a license statement

# A.1 SKILL.md front matter
FRONTMATTER_RE = re.compile(r"\A﻿?\s*---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(\r?\n|\Z)", re.S)
# The license key is matched at any indentation level, which includes nested keys such as metadata.license.
FM_LICENSE_RE = re.compile(r"^[ \t]*[\"']?license[\"']?[ \t]*:[ \t]*(.*)$", re.I | re.M)


def frontmatter_license(text):
    """Return the value of the license field in the YAML front matter, or an empty string."""
    fm = FRONTMATTER_RE.match(text or "")
    if not fm:
        return ""
    block = fm.group(1)
    m = FM_LICENSE_RE.search(block)
    if not m:
        return ""
    value = m.group(1).strip()
    if value in ("|", ">", "|-", ">-", ""):
        # YAML block scalar or block sequence on the subsequent indented lines
        rest = block[m.end():].splitlines()
        lines = []
        for line in rest:
            if line.strip() == "" or not line[:1].isspace():
                break
            lines.append(line.strip().lstrip("- ").strip())
        value = " ".join(lines)
    return clean_value(value)


def clean_value(value):
    """Normalise a declared license value: flow sequences become OR expressions; quotes and comments are removed."""
    value = (value or "").strip()
    if value.startswith("[") and value.endswith("]"):
        value = " OR ".join(v.strip().strip("'\"") for v in value[1:-1].split(",") if v.strip())
    value = value.strip().strip("'\"").strip()
    value = re.sub(r"\s+#.*$", "", value)
    return value[:500]


REFERS_TO_FILE_RE = re.compile(r"(licen[cs]e|copying)(\.md|\.txt)?\b.*$|^see\b|\bsee (the )?(licen[cs]e|file)|"
                               r"complete terms|full terms|in the licen[cs]e file", re.I)
KNOWN_NAME_RE = re.compile(r"\b(MIT|Apache|GPL|LGPL|AGPL|BSD|MPL|ISC|CC|Creative Commons|Unlicense|EPL|EUPL|UPL|Zlib|"
                           r"WTFPL|Artistic|OFL|BSL|Boost|CDDL|0BSD|PolyForm|Elastic|BUSL)\b|"
                           r"\blicen[cs]e\b[^.;]{0,40}\bversion\s*\d", re.I)


def refers_to_file(value):
    """Return True if a declared value refers to a separate file (e.g. "Complete terms in LICENSE.txt")
    rather than naming a license."""
    return bool(REFERS_TO_FILE_RE.search(value or "")) and not KNOWN_NAME_RE.search(value or "")


# A.2 Package manifests
def manifest_license(fname, text):
    """Return the value of the license field of a package manifest, or an empty string."""
    fname = fname.lower()
    value = ""
    if fname.endswith(".json"):
        try:
            data = json.loads(text)
            lic = data.get("license", "") if isinstance(data, dict) else ""
            if not lic and isinstance(data, dict) and isinstance(data.get("licenses"), list) and data["licenses"]:
                lic = data["licenses"][0]
            if isinstance(lic, dict):
                lic = lic.get("type", "") or lic.get("name", "")
            if isinstance(lic, list):
                lic = " OR ".join(str(x) for x in lic)
            value = str(lic)
        except Exception:
            m = re.search(r'"license"\s*:\s*"([^"]+)"', text)
            value = m.group(1) if m else ""
    elif fname.endswith(".toml"):
        m = re.search(r'^\s*license(-expression)?\s*=\s*(\{[^}]*?(text|file)\s*=\s*)?["\']([^"\']+)["\']', text, re.M | re.I)
        if m:
            value = ("see " + m.group(4)) if (m.group(3) or "").lower() == "file" else m.group(4)
    elif fname == "setup.py":
        m = re.search(r'license\s*=\s*["\']([^"\']+)["\']', text)
        value = m.group(1) if m else ""
    elif fname == "pom.xml":
        m = re.search(r"<license>\s*<name>([^<]+)</name>", text, re.I)
        value = m.group(1) if m else ""
    else:  # YAML and key-value manifests (e.g. pubspec.yaml, Chart.yaml, *.gemspec, DESCRIPTION)
        m = re.search(r'^\s*\.?"?licen[cs]es?"?\s*[:=]\s*\[?["\']?([^"\'\n\]]+)', text, re.M | re.I)
        value = m.group(1) if m else ""
    return clean_value(value)


# A.3 READMEs
README_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6}\s*|\*\*)\s*(\S{1,3}\s*)?(licen[cs]e|licensing|copyright and licen[cs]e)\b.*$",
                               re.I | re.M)
README_SETEXT_RE = re.compile(r"^\s*(licen[cs]e|licensing)\s*\r?\n\s*[=-]{3,}\s*$", re.I | re.M)
README_BADGE_RE = re.compile(r"img\.shields\.io/badge/licen[cs]e-([A-Za-z0-9.%_\-]+?)-", re.I)
NEXT_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s", re.M)
LICENSE_WORDS_RE = re.compile(r"licen[cs]|copyright|creativecommons\.org|public domain|spdx|released under|"
                              r"distributed under|\bGPL|\bLGPL|\bAGPL", re.I)


def readme_license_part(text):
    """Select the part of a README that constitutes its license statement.

    Returns (part, text), where part is one of:
        'license section'    the text under a License or Licensing heading, up to the next heading
        'badge'              the license name in a shields.io license badge (used when there is no section)
        'license sentences'  the lines that mention licensing, with one line of context (used when there is
                             neither a section nor a badge)
        'none'               no licensing content
    """
    text = text or ""
    m = README_HEADING_RE.search(text) or README_SETEXT_RE.search(text)
    if m:
        section = text[m.end():m.end() + 4000]
        nxt = NEXT_HEADING_RE.search(section)
        if nxt:
            section = section[:nxt.start()]
        section = section.strip()
        if section:
            return "license section", section
    b = README_BADGE_RE.search(text)
    if b:
        return "badge", b.group(1).replace("%20", " ").replace("_", " ").replace("--", "-")
    lines = text.splitlines()
    keep = set()
    for i, line in enumerate(lines):
        if LICENSE_WORDS_RE.search(line):
            keep.update((i - 1, i, i + 1))
    if not keep:
        return "none", ""
    picked = "\n".join(lines[i] for i in sorted(keep) if 0 <= i < len(lines))
    return "license sentences", picked[:5000]


LEADING_NAME_CUT_RE = re.compile(r"\s+[\u2014\u2013]\s*|\s+-{1,2}\s+|[.;,:(]\s|[.;:]$|\s+see\b", re.I)


def leading_license_name(section):
    """First phrase of the first line of a README license section, with Markdown emphasis, code and links removed
    (e.g. "MIT" in "MIT — see [LICENSE](LICENSE)."), or an empty string if the phrase is longer than 60 characters."""
    line = next((l.strip() for l in (section or "").splitlines() if l.strip()), "")
    line = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", line)
    line = re.sub(r"[*_`]+", "", line).lstrip("-+>#|: ").strip()
    cut = LEADING_NAME_CUT_RE.search(line)
    phrase = (line[:cut.start()] if cut else line).strip().rstrip(".")
    return phrase if 0 < len(phrase) <= 60 else ""


# A.4 Identification of identical statements
COPYRIGHT_LINE_RE = re.compile(r"^\s*(copyright|\(c\)|©|all rights reserved).*$", re.I | re.M)


def normalize_for_key(text, drop_copyright):
    """Normalised text used to identify identical license statements. For full license texts, copyright lines are
    disregarded, so that texts differing only in the copyright holder or year are scanned once."""
    full = " ".join(text.lower().split())
    if drop_copyright:
        rest = " ".join(COPYRIGHT_LINE_RE.sub("", text).lower().split())
        if len(rest) >= 200:  # files that consist mainly of a copyright notice are kept whole
            return rest
    return full

# Section B. License identification with ScanCode Toolkit
# Each statement is scanned in one of four modes, which determine the ScanCode matches that are accepted:
#   declared          a declared value: SKILL.md license field, package-manifest license field, README badge
#   full_text         a complete license file: LICENSE, COPYING, NOTICE, REUSE license file, third-party notice
#   readme_section    the License section of a README
#   readme_sentences  README lines that mention licensing; only license texts and license notices are accepted,
#                     whereas bare license references, which frequently concern third-party components, are not
# ScanCode classifies each matched rule as a license text, notice, reference, tag, introduction or clue.
# Introductions and clues are not accepted in any mode.

EXPR_TOKEN_RE = re.compile(r"[A-Za-z0-9.+\-_:]+")
OPERATORS = {"and", "or", "with"}


def _empty(status, method="scancode match"):
    return {"status": status, "spdx": "", "scancode": "", "category": "", "min_score": "", "match_kinds": "",
            "rules": "", "method": method}


def _combine(expressions):
    """Combine distinct license expressions with AND, preserving their order and parenthesising compound terms."""
    seen = []
    for e in expressions:
        if e not in seen:
            seen.append(e)
    if len(seen) == 1:
        return seen[0]
    return " AND ".join(f"({e})" if re.search(r"\s(OR|AND|WITH)\s", e, re.I) else e for e in seen)


_LICENSING = None


def simplify_expression(expression: str) -> str:
    """Flatten nested conjunctions and remove repeated terms, e.g. "(CC-BY-4.0 AND MIT) AND MIT" -> "CC-BY-4.0 AND MIT".
    Disjunctions (dual licenses) are preserved. Expressions that cannot be parsed are returned unchanged."""
    global _LICENSING
    try:
        if _LICENSING is None:
            from license_expression import Licensing
            _LICENSING = Licensing()
        node = _LICENSING.parse(expression)
        if node is None:
            return expression

        def conjuncts(n):
            if isinstance(n, _LICENSING.AND):
                for a in n.args:
                    yield from conjuncts(a)
            else:
                yield n

        terms = []
        for t in conjuncts(node):
            if t not in terms:
                terms.append(t)
        return str(terms[0] if len(terms) == 1 else _LICENSING.AND(*terms))
    except Exception:
        return expression


GNU_KEY_RE = re.compile(r"((?:a|l)?gpl)-\d\.\d(-plus)?", re.I)


def _keys_in(expression):
    return [t for t in EXPR_TOKEN_RE.findall(expression) if t.lower() not in OPERATORS]


class ScanCodeScanner:
    """License identification with the ScanCode Toolkit license index (the index used by `scancode --license`)."""

    def __init__(self, min_confident_score=90.0, timeout=60):
        try:
            from licensedcode.cache import get_index
        except ImportError:
            sys.exit("ScanCode Toolkit is not available in this Python environment (pip install scancode-toolkit).")
        try:
            from licensedcode.cache import get_licenses_db
        except ImportError:  # module layout of earlier ScanCode versions
            from licensedcode.models import get_licenses_db
        self.idx = get_index()  # the index cache is built on first use
        self.db = get_licenses_db()
        self.timeout = timeout
        self.min_confident_score = min_confident_score
        # Mapping between SPDX identifiers and ScanCode license keys.
        self.spdx_to_key, self.key_to_spdx = {}, {}
        for key, lic in self.db.items():
            spdx = getattr(lic, "spdx_license_key", None) or f"LicenseRef-scancode-{key}"
            self.key_to_spdx[key] = spdx
            self.spdx_to_key.setdefault(spdx.lower(), key)
            for other in getattr(lic, "other_spdx_license_keys", None) or []:
                self.spdx_to_key.setdefault(other.lower(), key)
            self.spdx_to_key.setdefault(key.lower(), key)

    @staticmethod
    def version():
        try:
            from importlib.metadata import version
            return version("scancode-toolkit")
        except Exception:
            try:
                from importlib.metadata import version
                return version("scancode-toolkit-mini")
            except Exception:
                return "unknown"

    def to_spdx(self, expression):
        return EXPR_TOKEN_RE.sub(lambda m: m.group(0) if m.group(0).lower() in OPERATORS
                                 else self.key_to_spdx.get(m.group(0), m.group(0)), expression)

    def category(self, expression):
        cats = []
        for k in _keys_in(expression):
            lic = self.db.get(k)
            c = getattr(lic, "category", None) if lic else None
            c = c or "Unknown"
            if c not in cats:
                cats.append(c)
        return "|".join(sorted(cats))

    @staticmethod
    def rule_kind(rule):
        for attr, kind in (("is_license_text", "text"), ("is_license_notice", "notice"),
                           ("is_license_reference", "reference"), ("is_license_tag", "tag"),
                           ("is_license_intro", "intro"), ("is_license_clue", "clue")):
            if getattr(rule, attr, False):
                return kind
        ident = getattr(rule, "identifier", "") or ""
        return "text" if ident.endswith(".LICENSE") else "notice"

    def _match(self, text):
        try:
            return self.idx.match(query_string=text, min_score=0, deadline=time.time() + self.timeout)
        except TypeError:  # ScanCode versions without a deadline parameter
            return self.idx.match(query_string=text, min_score=0)

    def spdx_direct(self, value):
        """Return the ScanCode expression of a declared value that is a valid SPDX identifier or expression
        (e.g. "MIT", "MIT OR Apache-2.0"), or an empty string otherwise."""
        v = value.strip()
        v = re.sub(r"\s*/\s*", " OR ", v) if re.fullmatch(r"[A-Za-z0-9.+\-]+(\s*/\s*[A-Za-z0-9.+\-]+)+", v) else v
        tokens = _keys_in(v)
        if not tokens or len(tokens) > 6:
            return ""
        keys = {}
        for t in tokens:
            k = self.spdx_to_key.get(t.lower())
            if not k:
                return ""
            keys[t] = k
        return EXPR_TOKEN_RE.sub(lambda m: m.group(0).upper() if m.group(0).lower() in OPERATORS
                                 else keys.get(m.group(0), m.group(0)), v)

    @staticmethod
    def disregard_spurious(known):
        """Disregard two kinds of spurious matches: (1) a match of which at least half of the words are also matched by
        a match with a higher score (a partial match of another rule on the same words, e.g. an MIT notice rule
        matched on an AGPL notice); (2) a
        reference to a GNU license without a version (e.g. "GPL", "AGPL", "LICENSE-AGPL", to which ScanCode assigns
        the earliest version "or later") where the statement also identifies a version of the same license."""
        def covered(a, b):
            shared = min(a.qend, b.qend) - max(a.qstart, b.qstart) + 1
            return shared >= 0.5 * (a.qend - a.qstart + 1)

        def better(a, b):
            return (float(b.score()), b.len()) > (float(a.score()), a.len())

        kept = [(m, k) for m, k in known if not any(o is not m and covered(m, o) and better(m, o) for o, _ in known)]

        def gnu_family(m):
            f = GNU_KEY_RE.fullmatch(m.rule.license_expression)
            return f.group(1).lower() if f else None

        def unversioned(m, k):
            return k in ("reference", "tag") and gnu_family(m) is not None \
                and not re.search(r"\d", m.matched_text(whole_lines=False, highlight=False) or "")

        versioned = {gnu_family(m) for m, k in kept if gnu_family(m) and not unversioned(m, k)}
        return [(m, k) for m, k in kept if not (unversioned(m, k) and gnu_family(m) in versioned)]

    def scan(self, text, mode):
        """Identify the license stated in `text`, scanned in the given mode."""
        text = (text or "").strip()
        if not text:
            return _empty("none")
        if mode == "readme_section":
            # A section that opens with an SPDX identifier (e.g. "MIT", "MIT OR Apache-2.0") declares that license;
            # ScanCode does not match a bare identifier without context.
            expr = self.spdx_direct(leading_license_name(text))
            if expr:
                return {"status": "identified", "spdx": self.to_spdx(expr), "scancode": expr,
                        "category": self.category(expr), "min_score": 100.0, "match_kinds": "tag",
                        "rules": "", "method": "spdx id in README section"}
        if mode == "declared":
            expr = self.spdx_direct(text)
            if expr:
                return {"status": "identified", "spdx": self.to_spdx(expr), "scancode": expr,
                        "category": self.category(expr), "min_score": 100.0, "match_kinds": "tag",
                        "rules": "", "method": "spdx id"}
            text = "License: " + text  # a license-tag context for declared names such as "MIT License"

        accepted = []
        for m in self._match(text):
            kind = self.rule_kind(m.rule)
            if kind in ("intro", "clue"):
                continue
            if mode == "readme_sentences" and kind not in ("text", "notice"):
                continue
            accepted.append((m, kind))
        if not accepted:
            return _empty("unknown" if mode in ("full_text", "declared") else "none")

        known = [(m, k) for m, k in accepted if not m.rule.license_expression.startswith("unknown")]
        known = self.disregard_spurious(known)
        if not known:
            return _empty("unknown")
        expr = simplify_expression(_combine([m.rule.license_expression for m, _ in known]))
        scores = [float(m.score()) for m, _ in known]
        kinds = []
        for _, k in known:
            if k not in kinds:
                kinds.append(k)
        return {"status": "identified", "spdx": self.to_spdx(expr), "scancode": expr, "category": self.category(expr),
                "min_score": round(min(scores), 2), "match_kinds": "|".join(kinds),
                "rules": "|".join(getattr(m.rule, "identifier", "") for m, _ in known[:5]), "method": "scancode match"}


def make_scanner(min_confident_score=90.0, timeout=60):
    return ScanCodeScanner(min_confident_score, timeout)


SELF_TEST = [
    ("full_text", "MIT License\n\nCopyright (c) 2025 Jane Doe\n\nPermission is hereby granted, free of charge, to any "
     "person obtaining a copy of this software and associated documentation files (the \"Software\"), to deal in the "
     "Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, "
     "distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is "
     "furnished to do so, subject to the following conditions:\n\nThe above copyright notice and this permission notice "
     "shall be included in all copies or substantial portions of the Software.\n\nTHE SOFTWARE IS PROVIDED \"AS IS\", "
     "WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF "
     "MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.", "MIT"),
    ("declared", "MIT", "MIT"),
    ("declared", "Apache-2.0", "Apache-2.0"),
    ("declared", "MIT OR Apache-2.0", "MIT OR Apache-2.0"),
    ("declared", "Apache License 2.0", "Apache-2.0"),
    ("declared", "CC-BY-4.0", "CC-BY-4.0"),
    ("declared", "CC BY-NC-SA 4.0", "CC-BY-NC-SA-4.0"),
    ("readme_section", "This project is licensed under the MIT License - see the LICENSE file for details.", "MIT"),
    ("readme_sentences", "This project is licensed under the Apache License, Version 2.0.", "Apache-2.0"),
    ("readme_sentences", "The video step needs FFmpeg (GPL).", ""),
    ("readme_section", "MIT", "MIT"),
    ("readme_section", "MIT — see [LICENSE](LICENSE).", "MIT"),
    ("readme_section", "**ISC**", "ISC"),
    ("readme_section", "This project is licensed under the GNU Affero General Public License v3.0 - see the LICENSE file "
                       "for details.", "AGPL-3.0-only"),
    ("readme_section", "Open source under [AGPL-3.0](LICENSE). AGPL applies only if you bundle the engine.", "AGPL-3.0-only"),
    ("full_text", "This program is released under the GNU GPL. See https://www.gnu.org/licenses/gpl-3.0.html for the "
                  "GNU General Public License v3.", "GPL-3.0-only"),
    ("full_text", "The documentation is made available under the Creative Commons Attribution-ShareAlike 4.0 "
                  "International License. See the LICENSE file.", "CC-BY-SA-4.0"),
]


def self_test():
    """Scan reference texts with known licenses and report the results."""
    s = make_scanner()
    print(f"ScanCode Toolkit version: {s.version()}")
    ok = 0
    for mode, text, expected in SELF_TEST:
        r = s.scan(text, mode)
        good = (r["spdx"] == expected) if expected else (r["status"] != "identified")
        ok += good
        print(f"[{'PASS' if good else 'CHECK'}] {mode:17s} {text[:45]!r:50s} -> {r['spdx'] or r['status']:22s} "
              f"category={r['category'] or '-'} score={r['min_score']} kinds={r['match_kinds']}")
    print(f"{ok} of {len(SELF_TEST)} reference texts produced the expected result. Lines marked CHECK require "
          f"inspection of the reported result.")

# Section C. Stage 1: license detection

MAX_READ = 300_000                                       # bytes read per file
MAX_FULL_TEXT = 60_000                                   # characters of a license file passed to ScanCode
LICENSE_FILE_KINDS = ("LICENSE_TEXT", "REUSE_LICENSE")   # files that license the directory that contains them
FILE_KIND_LABELS = {"LICENSE_TEXT": "LICENSE file", "README": "README", "MANIFEST": "package manifest",
                 "THIRD_PARTY_NOTICE": "third-party notice", "REUSE_LICENSE": "REUSE license file",
                 "REUSE_METADATA": "REUSE metadata"}


def log(msg):
    """Print a progress message with a UTC timestamp."""
    print(time.strftime("%H:%M:%S UTC", time.gmtime()), msg, flush=True)


def csv_src(path, extra=""):
    """DuckDB source for a CSV file with an explicit dialect (file paths may contain quoted commas)."""
    return (f"read_csv('{path}', header=true, delim=',', quote='\"', escape='\"', sample_size=-1"
            f"{', ' + extra if extra else ''})")


def qkey(mode, text):
    """Key of a license statement: hash of the scanning mode and the normalised text."""
    norm = normalize_for_key(text, drop_copyright=(mode == "full_text"))
    return hashlib.sha1(f"{mode}\0{norm}".encode("utf-8", "replace")).hexdigest()


# C.1 Skill locations and their associated files
def step1_load(con, args):
    """Load the skill locations and their associated license-bearing files."""
    con.execute("SET TimeZone = 'UTC'")
    index = args.index or args.archive.parent / "population_index.csv"
    con.execute(f"CREATE OR REPLACE TABLE locs AS SELECT * FROM {csv_src(index, 'all_varchar=true')}")
    if args.locations:
        con.execute(f"""CREATE OR REPLACE TABLE locs AS SELECT l.* FROM locs l
                        SEMI JOIN {csv_src(args.locations, 'all_varchar=true')} s USING (skill_id, repo, skill_path)""")
    con.execute(f"CREATE OR REPLACE TABLE lf AS SELECT repo, commit_sha, path, kind, status, relative_path, blob_sha "
                f"FROM {csv_src(args.license_files, 'all_varchar=true')}")
    con.execute(f"""
    CREATE OR REPLACE TABLE assoc AS
    SELECT f.skill_id, f.repo, f.skill_path, f.commit_sha, f.file_path, f.file_location,
           lf.kind AS raw_kind, lf.status, lf.relative_path, lf.blob_sha, f.github_repo_license,
           CASE WHEN contains(f.file_path, '/') THEN length(regexp_extract(f.file_path, '^(.*)/[^/]+$', 1))
                     - length(replace(regexp_extract(f.file_path, '^(.*)/[^/]+$', 1), '/', '')) + 1 ELSE 0 END AS file_depth
    FROM {csv_src(args.skill_files, 'all_varchar=true')} f
    SEMI JOIN locs l ON l.skill_id = f.skill_id AND l.repo = f.repo AND l.skill_path = f.skill_path
    JOIN lf ON lf.repo = f.repo AND lf.commit_sha = f.commit_sha AND lf.path = f.file_path
    WHERE f.file_kind <> 'SKILL.md license field'
    """)
    n_loc, n_skill = con.execute("SELECT count(*), count(DISTINCT skill_id) FROM locs").fetchone()
    n_pairs, n_files = con.execute("SELECT count(*), count(DISTINCT relative_path) FROM assoc").fetchone()
    log(f"step 1: {n_loc:,} skill locations ({n_skill:,} unique skills); {n_pairs:,} skill-file pairs; "
        f"{n_files:,} distinct files")
    return {"skill_locations": n_loc, "unique_skills": n_skill, "skill_file_pairs": n_pairs, "distinct_files": n_files}


# C.2 Extraction of license statements from the archive
def open_archive(archive):
    """Open the compressed archive as a sequential stream."""
    decompressor = ["pigz", "-dc"] if subprocess.run(["which", "pigz"], capture_output=True).returncode == 0 else ["gzip", "-dc"]
    proc = subprocess.Popen(decompressor + [str(archive)], stdout=subprocess.PIPE, bufsize=1 << 20)
    return proc, tarfile.open(fileobj=proc.stdout, mode="r|")


def statement_for(raw_kind, fname, text):
    """Return (part, mode, statement, declared_value) for an associated file of the given kind."""
    if raw_kind in ("LICENSE_TEXT", "THIRD_PARTY_NOTICE", "REUSE_LICENSE"):
        if raw_kind == "REUSE_LICENSE":  # REUSE convention: the file name is the SPDX identifier
            stem = fname.rsplit(".", 1)[0] if fname.lower().endswith((".txt", ".md")) else fname
            return "full text", "full_text", f"SPDX-License-Identifier: {stem}\n{text[:MAX_FULL_TEXT]}", stem
        return "full text", "full_text", text[:MAX_FULL_TEXT], ""
    if raw_kind == "MANIFEST":
        value = manifest_license(fname, text)
        if not value:
            return "no license field", "", "", ""
        if value.lower().startswith("see ") or refers_to_file(value):
            return "refers to a file", "", "", value
        return "manifest license field", "declared", value, value
    if raw_kind == "README":
        part, q = readme_license_part(text)
        mode = {"license section": "readme_section", "badge": "declared", "license sentences": "readme_sentences"}.get(part, "")
        return part, mode, q, (q if part == "badge" else "")
    if raw_kind == "REUSE_METADATA":
        ids = re.findall(r"SPDX-License-Identifier\s*[:=]\s*\"?([A-Za-z0-9.+\- ()]+)", text)
        if not ids:
            return "no license field", "", "", ""
        value = " AND ".join(dict.fromkeys(i.strip() for i in ids[:5]))
        return "REUSE metadata", "declared", value, value
    return "unsupported", "", "", ""


def step2_read_archive(con, args, work, db):
    """Read each associated file and each SKILL.md once and store the distinct license statements."""
    done_marker = work / "step2.done"
    if done_marker.exists():
        log("step 2: completed in a previous run")
        return
    files = {r[0]: r[1] for r in con.execute(
        "SELECT DISTINCT relative_path, raw_kind FROM assoc WHERE status = 'OK' AND relative_path IS NOT NULL").fetchall()}
    skill_md = {r[0]: r[1] for r in con.execute("SELECT path_in_archive, min(skill_id) FROM locs GROUP BY 1").fetchall()}
    log(f"step 2: reading {len(files):,} associated files and the SKILL.md of "
        f"{len(set(skill_md.values())):,} unique skills from {args.archive.name}")

    db.execute("DELETE FROM queries")
    seen_q, seen_skill = set(), set()
    proc, tar = open_archive(args.archive)
    n = 0
    with open(work / "file_statements.csv", "w", newline="", encoding="utf-8") as ff, \
         open(work / "skill_statements.csv", "w", newline="", encoding="utf-8") as fs:
        wf, ws = csv.writer(ff), csv.writer(fs)
        wf.writerow(["relative_path", "part", "mode", "qkey", "declared_value"])
        ws.writerow(["skill_id", "part", "mode", "qkey", "declared_value"])
        batch = []
        for member in tar:
            if not member.isfile():
                continue
            name = member.name
            kind = files.get(name)
            sid = skill_md.get(name)
            if kind is None and (sid is None or sid in seen_skill):
                continue
            text = tar.extractfile(member).read(MAX_READ).decode("utf-8", "replace")
            rows = []
            if kind is not None:
                part, mode, q, value = statement_for(kind, name.rsplit("/", 1)[-1], text)
                rows.append((wf, [name, part, mode], mode, q, value))
            if sid is not None and sid not in seen_skill:
                seen_skill.add(sid)
                value = frontmatter_license(text)
                if not value:
                    rows.append((ws, [sid, "no license field", ""], "", "", ""))
                elif refers_to_file(value):
                    rows.append((ws, [sid, "refers to a file", ""], "", "", value))
                else:
                    rows.append((ws, [sid, "SKILL.md license field", "declared"], "declared", value, value))
            for writer, head, mode, q, value in rows:
                k = qkey(mode, q) if mode else ""
                writer.writerow(head + [k, value])
                if k and k not in seen_q:
                    seen_q.add(k)
                    batch.append((k, mode, q))
            if len(batch) >= 5000:
                db.executemany("INSERT OR IGNORE INTO queries VALUES (?,?,?)", batch)
                db.commit()
                batch = []
            n += 1
            if n % 250_000 == 0:
                log(f"step 2: {n:,} files read, {len(seen_q):,} distinct statements so far")
        db.executemany("INSERT OR IGNORE INTO queries VALUES (?,?,?)", batch)
        db.commit()
    if proc.wait() != 0:
        sys.exit("error: the archive could not be read completely")
    missing_skills = len(set(skill_md.values()) - seen_skill)
    log(f"step 2 done: {n:,} files read; {len(seen_q):,} distinct statements to scan"
        + (f"; WARNING: {missing_skills:,} SKILL.md not found in the archive" if missing_skills else ""))
    done_marker.write_text("ok")


# C.3 License identification (parallel, resumable)
_SCANNER = None


def _init_worker(min_score, timeout):
    """Initialise one ScanCode scanner per worker process."""
    global _SCANNER
    _SCANNER = make_scanner(min_score, timeout)


def _scan_one(item):
    """Scan one statement; an exception is recorded as a result instead of interrupting the run."""
    k, mode, text = item
    try:
        r = _SCANNER.scan(text, mode)
    except Exception as e:
        r = {"status": "error", "spdx": "", "scancode": "", "category": "", "min_score": "", "match_kinds": "",
             "rules": "", "method": f"error: {type(e).__name__}: {str(e)[:150]}"}
    return k, mode, r


RESULT_COLS = ["status", "spdx", "scancode", "category", "min_score", "match_kinds", "rules", "method"]


def step3_scan(args, db):
    """Scan every statement that has no result yet."""
    todo = db.execute("SELECT count(*) FROM queries WHERE qkey NOT IN (SELECT qkey FROM results)").fetchone()[0]
    total = db.execute("SELECT count(*) FROM queries").fetchone()[0]
    log(f"step 3: {total:,} distinct statements, {total - todo:,} already scanned, {todo:,} to scan "
        f"with {args.workers} worker(s)")
    if not todo:
        return
    log("step 3: loading the ScanCode license index")
    make_scanner(args.min_score, args.timeout)  # builds the index cache, if absent, before the workers start

    start, done = time.time(), 0
    insert = f"INSERT OR REPLACE INTO results VALUES ({','.join('?' * 10)})"
    ctx = mp.get_context("spawn")
    with ctx.Pool(args.workers, initializer=_init_worker, initargs=(args.min_score, args.timeout)) as pool:
        while True:  # results are committed after each chunk, so that an interrupted run can be resumed
            chunk = db.execute("SELECT qkey, mode, text FROM queries WHERE qkey NOT IN (SELECT qkey FROM results) "
                               "LIMIT 5000").fetchall()
            if not chunk:
                break
            batch = [(k, mode, *[r[c] for c in RESULT_COLS])
                     for k, mode, r in pool.imap_unordered(_scan_one, chunk, chunksize=10)]
            db.executemany(insert, batch)
            db.commit()
            done += len(batch)
            rate = done / max(time.time() - start, 1e-9)
            log(f"step 3: {done:,}/{todo:,} scanned ({rate:.1f} per second; estimated {(todo - done) / max(rate, 1e-9) / 60:.0f} min remaining)")
    log("step 3 done")


# C.4 File-level and location-level licenses
def step4_write(con, args, work, out, db):
    """Write the file-level and location-level license tables."""
    with open(work / "scan_results.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["qkey", "mode"] + RESULT_COLS)
        w.writerows(db.execute("SELECT * FROM results"))
    con.execute(f"CREATE OR REPLACE TABLE res AS SELECT * FROM {csv_src(work / 'scan_results.csv', 'all_varchar=true')}")
    con.execute(f"COPY (SELECT * FROM res ORDER BY mode, qkey) TO '{out / 'distinct_license_statements_scanned.csv'}' (HEADER)")
    con.execute(f"CREATE OR REPLACE TABLE fstmt AS SELECT * FROM {csv_src(work / 'file_statements.csv', 'all_varchar=true')}")
    con.execute(f"CREATE OR REPLACE TABLE sstmt AS SELECT * FROM {csv_src(work / 'skill_statements.csv', 'all_varchar=true')}")

    label = lambda a: f"""
        CASE WHEN {a}.part IN ('no license field', 'none') THEN 'none'
             WHEN {a}.part = 'refers to a file' THEN 'refers to a file'
             WHEN {a}.part = 'unsupported' THEN 'none'
             ELSE coalesce(r.status, 'not scanned') END"""
    conf = f"CASE WHEN r.status = 'identified' THEN (TRY_CAST(r.min_score AS DOUBLE) >= {args.min_score}) END"

    # File level: one row per skill location and associated file, plus one row for the SKILL.md license field.
    con.execute(f"""
    CREATE OR REPLACE TABLE sfl AS
    SELECT a.skill_id, a.repo, a.skill_path, a.file_path, a.file_location,
           {{}} AS file_kind, a.raw_kind, a.file_depth,
           CASE WHEN a.status <> 'OK' THEN 'not available' ELSE coalesce(s.part, 'not read') END AS source_part,
           coalesce(s.declared_value, '') AS declared_value,
           CASE WHEN a.status <> 'OK' THEN 'not available' WHEN s.part IS NULL THEN 'not read' ELSE {label('s')} END AS status,
           CASE WHEN r.status = 'identified' THEN r.spdx ELSE '' END AS license_spdx,
           CASE WHEN r.status = 'identified' THEN r.category ELSE '' END AS license_category,
           r.min_score AS scancode_score, {conf} AS confident, r.match_kinds, a.github_repo_license,
           a.relative_path AS path_in_archive
    FROM assoc a LEFT JOIN fstmt s ON s.relative_path = a.relative_path LEFT JOIN res r ON r.qkey = s.qkey
    UNION ALL
    SELECT l.skill_id, l.repo, l.skill_path, l.skill_path, 'the skill itself', 'SKILL.md license field', 'SKILL_MD', -1,
           coalesce(s.part, 'not read'), coalesce(s.declared_value, ''),
           CASE WHEN s.part IS NULL THEN 'not read' ELSE {label('s')} END,
           CASE WHEN r.status = 'identified' THEN r.spdx ELSE '' END,
           CASE WHEN r.status = 'identified' THEN r.category ELSE '' END,
           r.min_score, {conf}, r.match_kinds, NULL, l.path_in_archive
    FROM locs l LEFT JOIN sstmt s ON s.skill_id = l.skill_id LEFT JOIN res r ON r.qkey = s.qkey
    """.replace("{}", "CASE a.raw_kind " + " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in FILE_KIND_LABELS.items())
                + " ELSE a.raw_kind END"))
    con.execute(f"COPY (SELECT * EXCLUDE (raw_kind, file_depth) FROM sfl ORDER BY skill_id, repo, skill_path, file_location, file_path) "
                f"TO '{out / 'all_skill_files_with_licenses.parquet'}' (FORMAT PARQUET, COMPRESSION ZSTD)")

    # Location level: one row per skill location.
    def combine(where, pick_nearest=False):
        """License of each location from the files that satisfy `where`. With pick_nearest, only the files in the
        deepest directory (nearest to the skill) are used. Distinct licenses at the same level are combined with AND."""
        return f"""
        WITH c AS (SELECT *, max(file_depth) OVER (PARTITION BY skill_id, repo, skill_path) AS nearest_depth
                   FROM sfl WHERE status = 'identified' AND {where})
        SELECT skill_id, repo, skill_path,
               CASE WHEN count(DISTINCT license_spdx) = 1 THEN any_value(license_spdx)
                    ELSE simplify_expression(array_to_string(list_sort(list_distinct(list(
                         CASE WHEN contains(license_spdx, ' ') THEN '(' || license_spdx || ')' ELSE license_spdx END))),
                         ' AND ')) END AS lic,
               array_to_string(list_sort(list_distinct(flatten(list(string_split(license_category, '|'))))), '|') AS cat,
               bool_and(coalesce(confident, false)) AS conf,
               array_to_string(list_sort(list_distinct(list(file_path))), ' ; ') AS src
        FROM c {"WHERE file_depth = nearest_depth" if pick_nearest else ""}
        GROUP BY 1, 2, 3"""

    lic_files = f"raw_kind IN {LICENSE_FILE_KINDS}"
    # A REUSE license file in the skill's LICENSES/ subdirectory is treated as a license file of the skill folder.
    skill_folder = ("(file_location = 'skill folder' OR (raw_kind = 'REUSE_LICENSE' AND file_location = 'inside the skill folder'"
                    " AND regexp_matches(file_path, '(^|/)LICENSES/[^/]+$')))")
    con.execute(f"""
    CREATE OR REPLACE TABLE loc_lic AS
    WITH fm AS ({combine("raw_kind = 'SKILL_MD'")}),
         sf AS ({combine(f"{lic_files} AND {skill_folder}")}),
         ab AS ({combine(f"{lic_files} AND file_location = 'folder above'", pick_nearest=True)}),
         rt AS ({combine(f"{lic_files} AND file_location = 'repository root'")}),
         rm AS ({combine("raw_kind IN ('README', 'MANIFEST', 'REUSE_METADATA') AND file_location <> 'inside the skill folder'", pick_nearest=True)}),
         every AS (
           -- every license declared for the skill location, across all sources (third-party notices and files
           -- inside the skill folder, other than REUSE license files, concern components and are excluded)
           SELECT skill_id, repo, skill_path,
                  array_to_string(list_sort(list_distinct(list(license_spdx))), ' ; ') AS all_licenses_found,
                  array_to_string(list_sort(list_distinct(list(
                      license_spdx || ' [' || file_kind || ', ' || file_location || ': ' || file_path || ']'))), ' ; ')
                      AS licenses_by_source,
                  len(list_distinct(list_filter(flatten(list(regexp_extract_all(license_spdx, '[A-Za-z0-9.+_:-]+'))),
                      lambda x: lower(x) NOT IN ('and', 'or', 'with') AND NOT contains(lower(x), 'exception'))))
                      AS number_of_distinct_licenses
           FROM sfl
           WHERE status = 'identified' AND (raw_kind = 'SKILL_MD'
                 OR ({lic_files} AND ({skill_folder} OR file_location IN ('folder above', 'repository root')))
                 OR (raw_kind IN ('README', 'MANIFEST', 'REUSE_METADATA') AND file_location <> 'inside the skill folder'))
           GROUP BY 1, 2, 3),
         flags AS (
           SELECT skill_id, repo, skill_path,
                  bool_or(status = 'unknown' AND (raw_kind = 'SKILL_MD' OR ({lic_files} AND file_location <> 'inside the skill folder'))) AS has_undetermined,
                  bool_or(raw_kind = 'SKILL_MD' AND status = 'refers to a file') AS fm_refers_to_file,
                  bool_or({lic_files} AND file_location <> 'inside the skill folder' AND status NOT IN ('not available')) AS has_license_file,
                  array_to_string(list_sort(list_distinct(list(file_path) FILTER (WHERE status = 'unknown' AND (raw_kind = 'SKILL_MD'
                      OR ({lic_files} AND file_location <> 'inside the skill folder'))))), ' ; ') AS undetermined_file,
                  any_value(github_repo_license) FILTER (WHERE github_repo_license IS NOT NULL) AS github_repo_license
           FROM sfl GROUP BY 1, 2, 3)
    , base AS (
    SELECT l.skill_id, l.repo, l.skill_path, l.commit_sha,
           CASE WHEN fm.lic IS NOT NULL OR sf.lic IS NOT NULL THEN 'skill-level license'
                WHEN ab.lic IS NOT NULL OR rt.lic IS NOT NULL THEN 'inherited license'
                WHEN rm.lic IS NOT NULL THEN 'README license'
                WHEN coalesce(f.has_undetermined, false) THEN 'undetermined'
                ELSE 'no license' END AS coverage_level,
           coalesce(fm.lic, sf.lic, ab.lic, rt.lic) AS effective_license,
           coalesce(fm.cat, sf.cat, ab.cat, rt.cat) AS effective_category,
           CASE WHEN fm.lic IS NOT NULL THEN 'SKILL.md license field' WHEN sf.lic IS NOT NULL THEN 'skill folder'
                WHEN ab.lic IS NOT NULL THEN 'folder above' WHEN rt.lic IS NOT NULL THEN 'repository root' END AS effective_source,
           coalesce(fm.src, sf.src, ab.src, rt.src) AS effective_file,
           coalesce(fm.conf, sf.conf, ab.conf, rt.conf) AS effective_confident,
           coalesce(fm.lic, sf.lic) AS skill_level_license,
           coalesce(fm.cat, sf.cat) AS skill_level_category,
           fm.lic AS skill_md_license, sf.lic AS skill_folder_license, ab.lic AS folder_above_license,
           rt.lic AS repo_root_license, rt.cat AS repo_root_category,
           rm.lic AS readme_license, rm.cat AS readme_category, rm.src AS readme_file,
           coalesce(e.number_of_distinct_licenses, 0) AS number_of_distinct_licenses,
           e.all_licenses_found, e.licenses_by_source,
           coalesce(f.has_license_file, false) AS has_license_file,
           coalesce(f.fm_refers_to_file, false) AS skill_md_refers_to_file,
           f.undetermined_file, f.github_repo_license
    FROM locs l
    LEFT JOIN fm USING (skill_id, repo, skill_path) LEFT JOIN sf USING (skill_id, repo, skill_path)
    LEFT JOIN ab USING (skill_id, repo, skill_path) LEFT JOIN rt USING (skill_id, repo, skill_path)
    LEFT JOIN rm USING (skill_id, repo, skill_path) LEFT JOIN flags f USING (skill_id, repo, skill_path)
    LEFT JOIN every e USING (skill_id, repo, skill_path))
    -- summary columns: license status, license, category and source of each skill location
    SELECT skill_id, repo, skill_path, commit_sha,
           CASE coverage_level WHEN 'no license' THEN 'no' ELSE 'yes' END AS has_license,
           coverage_level,
           coalesce(effective_license, readme_license,
                    CASE WHEN coverage_level = 'undetermined' THEN 'license present but not identified' END) AS license,
           coalesce(effective_category, readme_category) AS license_category_scancode,
           coalesce(effective_source, CASE WHEN readme_license IS NOT NULL THEN 'README or package manifest only' END,
                    CASE WHEN coverage_level = 'undetermined' THEN 'license file or field (not identified)' END) AS license_found_in,
           coalesce(effective_file, readme_file, undetermined_file) AS license_file,
           CASE WHEN number_of_distinct_licenses >= 2 THEN 'yes' ELSE 'no' END AS has_multiple_licenses,
           number_of_distinct_licenses, all_licenses_found, licenses_by_source,
           * EXCLUDE (skill_id, repo, skill_path, commit_sha, coverage_level, undetermined_file,
                      number_of_distinct_licenses, all_licenses_found, licenses_by_source)
    FROM base
    """)
    con.execute(f"COPY (SELECT * FROM loc_lic ORDER BY skill_id, repo, skill_path) TO '{out / 'all_skill_locations_with_licenses.csv'}' (HEADER)")

    counts = dict(con.execute("SELECT coverage_level, count(*) FROM loc_lic GROUP BY 1").fetchall())
    statuses = dict(con.execute("SELECT status, count(*) FROM res GROUP BY 1").fetchall())
    log("step 4: coverage of skill locations: " + "; ".join(f"{k}={v:,}" for k, v in sorted(counts.items())))
    log(f"step 4: wrote all_skill_locations_with_licenses.csv, all_skill_files_with_licenses.parquet and "
        f"distinct_license_statements_scanned.csv to {out}")
    return {"coverage_levels_of_locations": counts, "scan_statuses": statuses}


# Section D. Stage 2: RQ1 analysis

LEVELS = ["skill license", "README license", "undetermined", "no license"]
RANK = "CASE {c} " + " ".join(f"WHEN '{lv}' THEN {i}" for i, lv in enumerate(LEVELS)) + " END"
COVERED = "('skill license',)"  # a license field or license file of the skill applies
OWN_LOCATIONS = ("the skill itself", "skill folder", "inside the skill folder")
PRIMARY_LICENSE_RE = re.compile(r"(LICEN[CS]E|COPYING|UNLICENSE)([-_.][^/]*)?", re.I)
NOT_A_LICENSE_FILE_RE = re.compile(r"notice|third|compliance|policy|audit|recommend|faq|guide", re.I)
NON_LICENSE_RE = re.compile(r"LicenseRef-scancode-(warranty-disclaimer|generic-export-compliance|[a-z0-9-]*-cla)", re.I)
LOCATION_COLUMNS = ["skill_id", "repo", "skill_path", "has_license", "coverage_level", "license", "license_category_scancode",
                    "license_found_in", "license_file", "has_multiple_licenses", "number_of_distinct_licenses",
                    "all_licenses_found", "licenses_by_source", "skill_at_repository_root",
                    "refers_to_missing_license_file", "github_repo_license", "effective_confident"]


def wilson(k, n, z=1.959964):
    """95% Wilson score interval for a proportion, in percent."""
    if not n:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round(100 * (c - h), 2), round(100 * (c + h), 2)


def share_table(con, rows, label, path, order=None, top=None):
    """Write counts, percentages and 95% Wilson intervals for rows of (value, unique skills, skill locations)."""
    ts = sum(r[1] for r in rows)
    tl = sum(r[2] for r in rows)
    rows = sorted(rows, key=(lambda r: order.index(r[0]) if r[0] in order else len(order)) if order else (lambda r: -r[1]))
    if top and len(rows) > top:
        rest = rows[top:]
        rows = rows[:top] + [(f"other ({len(rest)} licenses)", sum(r[1] for r in rest), sum(r[2] for r in rest))]
    out = []
    for v, ns, nl in rows:
        out.append([v, ns, round(100 * ns / ts, 2) if ts else None, *wilson(ns, ts),
                    nl, round(100 * nl / tl, 2) if tl else None, *wilson(nl, tl)])
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow([label, "unique_skills", "unique_skills_pct", "unique_skills_ci95_low", "unique_skills_ci95_high",
                    "skill_locations", "skill_locations_pct", "skill_locations_ci95_low", "skill_locations_ci95_high"])
        w.writerows(out)
    return out


def counts(con, col, where="TRUE"):
    """Frequencies of a column for unique skills and for skill locations."""
    return con.execute(f"""
        SELECT v, sum(ns)::BIGINT, sum(nl)::BIGINT FROM (
          SELECT CAST({col} AS VARCHAR) v, count(*) ns, 0 nl FROM skill WHERE {where} GROUP BY 1
          UNION ALL SELECT CAST({col} AS VARCHAR), 0, count(*) FROM loc WHERE {where} GROUP BY 1) GROUP BY 1""").fetchall()


def safe(text, n=60):
    """File-system-safe version of a name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text or "").strip("-")[:n] or "skill"


# D.1 License of each skill location from the skill's own files
def is_skill_license_file(path, kind, location):
    """Whether a file is a license file of the skill folder (LICENSE, LICENCE, COPYING, UNLICENSE or REUSE
    LICENSES/); NOTICE files and third-party listings are excluded."""
    name = path.rsplit("/", 1)[-1]
    if kind == "REUSE license file" and re.search(r"(^|/)LICENSES/[^/]+$", path):
        return location in ("skill folder", "inside the skill folder")
    return (kind == "LICENSE file" and location == "skill folder" and PRIMARY_LICENSE_RE.fullmatch(name) is not None
            and NOT_A_LICENSE_FILE_RE.search(name) is None)


def license_names(expression):
    """Distinct licenses named in an SPDX expression, without operators, exceptions and identifiers that do not
    denote a license."""
    return {t for t in re.findall(r"[A-Za-z0-9.+_:-]+", expression or "")
            if t.lower() not in ("and", "or", "with") and "exception" not in t.lower() and not NON_LICENSE_RE.fullmatch(t)}


def combine_licenses(licenses):
    """Combine the distinct licenses declared in several files of one source into one SPDX expression."""
    distinct = sorted(set(licenses))
    return distinct[0] if len(distinct) == 1 else " AND ".join(f"({x})" if " " in x else x for x in distinct)


def own_file_licenses(con, args):
    """License and coverage level of each skill location, from the skill's own files only (SKILL.md license field,
    then license file, then README or package manifest of the skill folder)."""
    own = ", ".join(f"'{x}'" for x in OWN_LOCATIONS)
    rows = con.execute(f"""
        SELECT skill_id, repo, skill_path, file_path, file_location, file_kind, status, declared_value, license_spdx,
               license_category, confident, github_repo_license
        FROM read_parquet('{args.detection / "all_skill_files_with_licenses.parquet"}')
        WHERE file_location IN ({own})
        ORDER BY skill_id, repo, skill_path, file_location, file_path""").fetchall()
    # The license reported by GitHub is a property of the repository and is taken from any file of the repository.
    github = dict(con.execute(f"""
        SELECT repo, any_value(github_repo_license) FILTER (WHERE github_repo_license IS NOT NULL)
        FROM read_parquet('{args.detection / "all_skill_files_with_licenses.parquet"}') GROUP BY 1""").fetchall())
    out = []
    for (sid, repo, path), files in itertools.groupby(rows, key=lambda r: r[:3]):
        files = list(files)
        main = {1: [], 2: [], 3: []}
        undetermined, has_license_file, field_refers = [], False, False
        for _, _, _, fpath, floc, kind, status, declared, spdx, cat, conf, _ in files:
            if kind == "SKILL.md license field":
                rank = 1
                field_refers = status == "refers to a file"
            elif is_skill_license_file(fpath, kind, floc):
                rank = 2
                has_license_file = has_license_file or status != "not available"
            elif kind in ("README", "package manifest", "REUSE metadata") and floc == "skill folder":
                rank = 3
            else:
                continue
            if status == "identified" and spdx:
                main[rank].append((fpath, spdx, cat, conf))
            elif status == "unknown" and rank in (1, 2):
                undetermined.append(fpath)
        best = next((r for r in (1, 2, 3) if main[r]), None)
        if best in (1, 2):
            level = "skill license"
        elif best == 3:
            level = "README license"
        else:
            level = "undetermined" if undetermined else "no license"
        chosen = main[best] if best else []
        every = sorted({(spdx, kind, floc, fpath) for _, _, _, fpath, floc, kind, status, _, spdx, _, _, _ in files
                        if status == "identified" and spdx})
        names = set().union(*(license_names(e[0]) for e in every)) if every else set()
        gh = github.get(repo)
        out.append({
            "skill_id": sid, "repo": repo, "skill_path": path,
            "has_license": "no" if level == "no license" else "yes",
            "coverage_level": level,
            "license": combine_licenses(c[1] for c in chosen) if chosen else
                       ("license present but not identified" if level == "undetermined" else None),
            "license_category_scancode": "|".join(sorted({x for c in chosen for x in (c[2] or "").split("|") if x})) or None,
            "license_found_in": {1: "SKILL.md license field", 2: "skill folder license file",
                                 3: "skill folder README or package manifest"}.get(best,
                                 "license field or file (not identified)" if level == "undetermined" else None),
            "license_file": " ; ".join(sorted({c[0] for c in chosen} if chosen else set(undetermined))) or None,
            "has_multiple_licenses": "yes" if len(names) >= 2 else "no",
            "number_of_distinct_licenses": len(names),
            "all_licenses_found": " ; ".join(sorted({e[0] for e in every})) or None,
            "licenses_by_source": " ; ".join(f"{e[0]} [{e[1]}, {e[2]}: {e[3]}]" for e in every) or None,
            "skill_at_repository_root": "no" if "/" in path else "yes",
            "refers_to_missing_license_file": "yes" if field_refers and not has_license_file and best is None else "no",
            "github_repo_license": gh,
            "effective_confident": all(bool(c[3]) for c in chosen) if chosen else None,
        })
    path_csv = args.out / "rq1_all_skill_locations_license_status.csv"
    with open(path_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=[c for c in LOCATION_COLUMNS if c != "effective_confident"], extrasaction="ignore")
        w.writeheader()
        w.writerows(out)
    with tempfile.TemporaryDirectory() as tmp:
        staged = pathlib.Path(tmp) / "locations.csv"
        with open(staged, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=LOCATION_COLUMNS)
            w.writeheader()
            w.writerows(out)
        types = ("types={'has_license': 'VARCHAR', 'has_multiple_licenses': 'VARCHAR', 'skill_at_repository_root': 'VARCHAR', "
                 "'refers_to_missing_license_file': 'VARCHAR', 'effective_confident': 'BOOLEAN'}")
        con.execute(f"CREATE TABLE loc AS SELECT * FROM {csv_src(staged, types)}")
    log(f"wrote {path_csv.name}: {len(out):,} skill locations")


# D.2 Skill-level results and aggregate tables
def rq1_tables(con, args):
    """Write the skill-level license status and the RQ1 tables."""
    own_file_licenses(con, args)
    con.execute(f"ALTER TABLE loc ADD COLUMN level_rank INT; UPDATE loc SET level_rank = {RANK.format(c='coverage_level')}")
    con.execute(f"CREATE TABLE pop AS SELECT skill_id, skill_name, number_of_locations, number_of_repositories, word_count "
                f"FROM {csv_src(args.population)}")
    # One row per unique skill, represented by its location with the highest coverage level; ties are resolved by
    # the most frequent license among those locations, then lexicographically.
    con.execute("""
    CREATE TABLE skill AS
    WITH c AS (SELECT *, min(level_rank) OVER (PARTITION BY skill_id) AS best,
                      count(*) OVER (PARTITION BY skill_id, license) AS same FROM loc),
         pick AS (SELECT *, row_number() OVER (PARTITION BY skill_id ORDER BY same DESC, license NULLS LAST, repo, skill_path) AS rn
                  FROM c WHERE level_rank = best)
    SELECT p.skill_id, pop.skill_name, p.has_license, p.license, p.license_category_scancode, p.license_found_in,
           p.license_file, p.has_multiple_licenses, p.number_of_distinct_licenses, p.all_licenses_found,
           p.licenses_by_source, p.coverage_level, p.effective_confident AS scancode_confident,
           p.repo AS repo_of_copy_shown, p.skill_path AS skill_path_of_copy_shown,
           pop.number_of_locations, pop.number_of_repositories, pop.word_count, p.skill_at_repository_root,
           p.refers_to_missing_license_file, p.github_repo_license, p.level_rank
    FROM pick p LEFT JOIN pop USING (skill_id) WHERE rn = 1
    """)
    big = args.out / "rq1_all_skills_license_status.csv"
    con.execute(f"COPY (SELECT * EXCLUDE (level_rank, scancode_confident, repo_of_copy_shown, skill_path_of_copy_shown, "
                f"word_count) FROM skill ORDER BY skill_id) TO '{big}' (HEADER)")
    ns, nl = con.execute("SELECT (SELECT count(*) FROM skill), (SELECT count(*) FROM loc)").fetchone()
    log(f"wrote {big.name}: {ns:,} unique skills ({nl:,} skill locations)")

    t = args.out / "tables"
    t.mkdir(exist_ok=True)
    rows = share_table(con, counts(con, "coverage_level"), "coverage_level", t / "rq1_table1_coverage_levels.csv", LEVELS)
    for r in rows:
        log(f"  {r[0]:24s} unique skills {r[2]:6.2f}%   skill locations {r[6]:6.2f}%")

    # Sensitivity analysis: excluding repositories with at least --large-repo skill locations (registries, mirrors)
    con.execute(f"CREATE TEMP TABLE big AS SELECT repo FROM loc GROUP BY 1 HAVING count(*) >= {args.large_repo}")
    small = con.execute("""
        WITH l AS (SELECT * FROM loc WHERE repo NOT IN (SELECT repo FROM big)),
             s AS (SELECT skill_id, arg_min(coverage_level, level_rank) lv FROM l GROUP BY 1)
        SELECT v, sum(ns)::BIGINT, sum(nl)::BIGINT FROM (
          SELECT lv v, count(*) ns, 0 nl FROM s GROUP BY 1 UNION ALL SELECT coverage_level, 0, count(*) FROM l GROUP BY 1)
        GROUP BY 1""").fetchall()
    share_table(con, small, "coverage_level", t / "rq1_table2_coverage_levels_without_large_repos.csv", LEVELS)
    log(f"table 2 leaves out {con.execute('SELECT count(*) FROM big').fetchone()[0]:,} repositories "
        f"with >= {args.large_repo:,} skill locations")

    con.execute(f"""COPY (
      WITH s AS (SELECT skill_id, count(*) n, bool_or(coverage_level IN {COVERED}) any_cov,
                        bool_and(coverage_level IN {COVERED}) all_cov FROM loc GROUP BY 1)
      SELECT 'all unique skills' AS skills, count(*) AS n,
             round(100.0 * avg(any_cov::INT), 2) AS pct_covered_in_at_least_one_copy,
             round(100.0 * avg(all_cov::INT), 2) AS pct_covered_in_every_copy FROM s
      UNION ALL SELECT 'skills with 2 or more copies', count(*), round(100.0 * avg(any_cov::INT), 2),
             round(100.0 * avg(all_cov::INT), 2) FROM s WHERE n >= 2
    ) TO '{t / 'rq1_table3_covered_in_one_or_all_copies.csv'}' (HEADER)""")

    cov = f"coverage_level IN {COVERED}"
    lic = counts(con, "license", cov)
    share_table(con, lic, "license_spdx", t / "rq1_table4_top_licenses.csv", top=args.top)
    share_table(con, lic, "license_spdx", t / "rq1_table5_all_licenses.csv")
    share_table(con, counts(con, "license_category_scancode", cov), "license_category_scancode",
                t / "rq1_table6_license_categories_scancode.csv")
    share_table(con, counts(con, "license_found_in", cov), "license_found_in", t / "rq1_table7_where_the_license_is_found.csv",
                ["SKILL.md license field", "skill folder license file"])
    hi, lo = f"'score >= {args.min_score:g}'", f"'score < {args.min_score:g}'"
    conf = con.execute(f"""SELECT v, sum(ns)::BIGINT, sum(nl)::BIGINT FROM (
        SELECT CASE WHEN scancode_confident THEN {hi} ELSE {lo} END v, count(*) ns, 0 nl FROM skill WHERE {cov} GROUP BY 1
        UNION ALL
        SELECT CASE WHEN effective_confident THEN {hi} ELSE {lo} END, 0, count(*) FROM loc WHERE {cov} GROUP BY 1)
        GROUP BY 1""").fetchall()
    share_table(con, conf, "scancode_match_score", t / "rq1_table8_scancode_confidence.csv")
    share_table(con, counts(con, "has_multiple_licenses", "has_license = 'yes'"), "has_multiple_licenses",
                t / "rq1_table9_skills_with_multiple_licenses.csv", ["yes", "no"])
    log(f"wrote 9 tables to {t}")


# D.3 Manual verification sample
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

    ws["A1"] = "RQ1 manual license annotation"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = "Annotator:"
    ws["A2"].font = Font(bold=True)
    ws["B2"].fill, ws["B2"].border = yellow, border
    ws["C2"] = "Enter your annotator code in the yellow cell."
    ws["C2"].font = grey_note
    ws["A3"] = ("Fill in the yellow columns (F–K) only, following rq1_annotation_guide.pdf. Columns A–E identify the "
                "skill and must not be edited. Row 5 is an example and is not part of the sample.")
    ws["A3"].font = grey_note

    header = ["Sample no.", "Skill folder", "Skill name", "Repository", "SKILL.md path", "License present?",
              "License 1 – as written", "License 1 – file", "License 2 – as written", "License 2 – file", "Notes"]
    example = ["Example", "000_example-skill", "example-skill", "example-owner/example-repo",
               ".claude/skills/example-skill/SKILL.md", "Yes", "license: MIT", "SKILL.md",
               "Licensed under the Apache License, Version 2.0", "LICENSE (skill folder)",
               "SKILL.md and the skill folder's LICENSE declare different licenses. README.md mentions FFmpeg (GPL), "
               "a dependency."]
    ws.append(header)
    ws.append(example)
    for no, folder, name, repo, path_ in rows:
        ws.append([no, folder, name, repo, path_, None, None, None, None, None, None])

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
    for row in ws.iter_rows(min_row=6, max_row=last, max_col=11):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = border
            if cell.column >= 6:
                cell.fill = yellow
    ws.row_dimensions[1].height = 18
    ws.row_dimensions[4].height = 32
    ws.row_dimensions[5].height = 45
    for col, width in zip("ABCDEFGHIJK", [9, 34, 26, 30, 44, 12, 36, 26, 36, 26, 48]):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "C5"
    ws.auto_filter.ref = f"A4:K{last}"
    ws.sheet_view.zoomScale = 110
    present = DataValidation(type="list", formula1='"Yes,No,Unclear"', allow_blank=True)
    ws.add_data_validation(present)
    present.add(f"F6:F{last}")
    wb.save(path)


def rq1_verification_sample(con, args):
    """Draw a sample stratified by coverage level, each stratum sized for the given confidence level and margin of error
    (p = 0.5, finite-population correction), and package the original files for blind manual verification."""
    mv = args.out / "manual_verification"
    mv.mkdir(exist_ok=True)
    for old in mv.glob("rq1_*_sample_*_skills.zip"):
        old.unlink()
    rng = random.Random(args.seed)
    chosen, sizes = [], {}
    for level in LEVELS:
        ids = [r[0] for r in con.execute("SELECT skill_id FROM skill WHERE coverage_level = ? ORDER BY skill_id", [level]).fetchall()]
        if not ids:
            continue
        sizes[level] = (len(ids), stratum_size(len(ids), args.confidence, args.margin))
        for sid in rng.sample(ids, sizes[level][1]):
            # The location shown is drawn at random among the locations that carry the skill's coverage level.
            locs = con.execute("SELECT repo, skill_path FROM loc WHERE skill_id = ? AND coverage_level = ? "
                               "ORDER BY repo, skill_path", [sid, level]).fetchall()
            chosen.append((level, sid, *rng.choice(locs)))
    rng.shuffle(chosen)
    rows = [(i + 1, sid, repo, path) for i, (level, sid, repo, path) in enumerate(chosen)]
    con.execute("CREATE TABLE s (sample_no INT, skill_id VARCHAR, repo VARCHAR, skill_path VARCHAR)")
    con.executemany("INSERT INTO s VALUES (?,?,?,?)", rows)
    log(f"verification sample: {len(rows)} skills, stratified by coverage level ({args.confidence:.0%} confidence, "
        f"margin of error {args.margin:.0%}, seed {args.seed}): "
        + "; ".join(f"{lv} {n} of {N:,}" for lv, (N, n) in sizes.items()))

    skl = con.execute("""
        SELECT s.sample_no, s.skill_id, p.skill_name, s.repo, s.skill_path, l.has_license, l.license,
               l.license_category_scancode, l.license_found_in, l.license_file, l.coverage_level,
               l.all_licenses_found
        FROM s JOIN loc l USING (skill_id, repo, skill_path) LEFT JOIN pop p USING (skill_id) ORDER BY s.sample_no""").fetchall()
    folder = {}
    for (no, sid, name, repo, path, has, lic, cat, found, lfile, level, *_rest) in skl:
        folder[no] = f"{safe(level)}/{no:03d}_{safe(name)}"
    zname = f"rq1_verification_sample_{len(rows)}_skills"
    bname = f"rq1_annotation_sample_{len(rows)}_skills"  # the same files without the grouping by coverage level

    files = con.execute(f"""
        SELECT s.sample_no, f.file_path, f.status, f.path_in_archive
        FROM s JOIN read_parquet('{args.detection / "all_skill_files_with_licenses.parquet"}') f USING (skill_id, repo, skill_path)
        WHERE f.file_location IN ({", ".join(f"'{x}'" for x in OWN_LOCATIONS)})
        ORDER BY s.sample_no, f.file_location, f.file_path""").fetchall()
    want = {}
    for (no, fpath, status, arch) in files:
        # Each file is placed at its original path within the repository.
        fname = "/".join(seg for seg in (fpath or "").split("/") if seg not in ("", ".", ".."))
        if arch and status != "not available":
            target = (no, fname)
            if target not in want.setdefault(arch, []):
                want[arch].append(target)

    with open(mv / "rq1_verification_checklist_skills.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample_no", "folder_in_zip", "skill_id", "skill_name", "repo", "skill_path", "detected_has_license",
                    "detected_license", "detected_license_category", "detected_license_found_in", "detected_license_file",
                    "detected_coverage_level", "detected_all_licenses"])
        for r in skl:
            w.writerow([r[0], folder[r[0]], *r[1:11], r[11] or ""])
    write_annotation_sheet([(r[0], folder[r[0]].split("/", 1)[1], r[2], r[3], r[4]) for r in skl],
                           mv / "rq1_annotation_sheet.xlsx")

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
    log(f"wrote {zname}.zip (grouped by coverage level; {found:,} of {len(want):,} files copied), "
        f"{bname}.zip and rq1_annotation_sheet.xlsx (the same skills without grouping, for the annotators) "
        f"and the checklist to {mv}")

# Entry point
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true", help="scan reference texts and report the ScanCode results")
    ap.add_argument("--archive", type=pathlib.Path, help="population_archive.tar.gz")
    ap.add_argument("--index", type=pathlib.Path, default=None, help="default: population_index.csv next to the archive")
    ap.add_argument("--skill-files", type=pathlib.Path, help="preprocessing/results/skill_files.csv")
    ap.add_argument("--license-files", type=pathlib.Path, help="data/license_files.csv")
    ap.add_argument("--population", type=pathlib.Path, help="preprocessing/results/target_population.csv")
    ap.add_argument("--out", type=pathlib.Path, help="results folder, e.g. licensing/results")
    ap.add_argument("--work", type=pathlib.Path, default=None, help="directory for intermediate files (default: OUT_work)")
    ap.add_argument("--locations", type=pathlib.Path, default=None, help="restrict the run to the skill locations listed in this CSV file")
    ap.add_argument("--skip-detection", action="store_true", help="reuse OUT/license_detection and run Stage 2 only")
    ap.add_argument("--workers", type=int, default=3, help="number of parallel ScanCode processes (about 1 GB of memory each)")
    ap.add_argument("--min-score", type=float, default=90.0, help="ScanCode match score below which a result is flagged as low confidence")
    ap.add_argument("--timeout", type=int, default=60, help="maximum ScanCode matching time per statement, in seconds")
    ap.add_argument("--confidence", type=float, default=0.90, help="confidence level of each stratum of the verification sample")
    ap.add_argument("--margin", type=float, default=0.10, help="margin of error of each stratum of the verification sample")
    ap.add_argument("--seed", type=int, default=2027)
    ap.add_argument("--no-sample", action="store_true")
    ap.add_argument("--top", type=int, default=20, help="number of licenses listed in rq1_table4_top_licenses.csv")
    ap.add_argument("--large-repo", type=int, default=1000, help="repository size (skill locations) from which repositories are excluded in table 2")
    args = ap.parse_args()

    if args.self_test:
        self_test()
        return
    needed = ["population", "out"] + ([] if args.skip_detection else ["archive", "skill_files", "license_files"])
    needed += [] if args.no_sample else ["archive"]
    for name in dict.fromkeys(needed):
        if getattr(args, name) is None:
            ap.error(f"--{name.replace('_', '-')} is required")

    det = args.out / "license_detection"
    rq1_dir = args.out / "rq1"

    if args.skip_detection:
        if not (det / "all_skill_locations_with_licenses.csv").exists():
            sys.exit(f"error: no Stage 1 results in {det}; run Stage 1 first")
        log(f"Stage 1 skipped; using the results in {det}")
    else:
        log("Stage 1: license detection")
        work = args.work or args.out.parent / (args.out.name + "_work")
        for d in (det, work):
            d.mkdir(parents=True, exist_ok=True)
        started = datetime.datetime.now(datetime.timezone.utc)
        con = duckdb.connect(str(work / "detect.duckdb"))
        # Registered before any query, as DuckDB does not register functions while a query result is pending.
        con.create_function("simplify_expression", simplify_expression)
        db = sqlite3.connect(str(work / "statements.sqlite"))
        db.execute("CREATE TABLE IF NOT EXISTS queries (qkey TEXT PRIMARY KEY, mode TEXT, text TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS results (qkey TEXT PRIMARY KEY, mode TEXT, status TEXT, spdx TEXT, "
                   "scancode TEXT, category TEXT, min_score REAL, match_kinds TEXT, rules TEXT, method TEXT)")
        info = {"started_utc": started.isoformat(timespec="seconds"),
                "settings": {k: str(v) for k, v in vars(args).items() if k != "self_test"}}
        info["counts"] = step1_load(con, args)
        step2_read_archive(con, args, work, db)
        step3_scan(args, db)
        info.update(step4_write(con, args, work, det, db))
        info["versions"] = {"python": platform.python_version(), "duckdb": duckdb.__version__,
                            "scancode_toolkit": ScanCodeScanner.version(), "platform": platform.platform()}
        info["finished_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        (det / "run_info.json").write_text(json.dumps(info, indent=2, default=str))
        con.close()
        db.close()

    log("Stage 2: RQ1 analysis")
    rq = argparse.Namespace(**vars(args))
    rq.detection, rq.out = det, rq1_dir
    rq1_dir.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    rq1_tables(con, rq)
    if not args.no_sample:
        rq1_verification_sample(con, rq)
    con.close()
    log(f"completed: detection results in {det}; RQ1 results in {rq1_dir}")


if __name__ == "__main__":
    main()
