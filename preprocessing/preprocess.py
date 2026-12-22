"""Preprocessing of the GitSkills license-evidence view: construction of the study population.

Method
    A. Target population. Every SKILL.md is read once, and its word count, front-matter header and language
       (fastText lid.176) are measured. Skill filters: readable file, valid header with at least MIN_WORDS words,
       unique text (file_sha), English with confidence of at least MIN_LANG_CONF. Repository filters, following
       Gao et al. (2026): no fork, at least MIN_STARS stars, not archived, not a skill collection (a collection
       keyword together with an agent term in the repository name or description), and no more skills than
       Tukey's upper fence (Q3 + 1.5 IQR of the skills per repository). A skill is retained while at least one of
       its locations is retained.
    B. Associated files. Every skill location is associated with the license, README, manifest, notice and REUSE
       files of its skill folder, subfolders, the folders above it and the repository root; the license stated in
       each file is detected, and a validation sample stratified by license situation is drawn.
    C. Population archive. Every population SKILL.md and associated file is copied into population_archive.tar.gz.

Inputs
    --data             files.tar.gz, skills.csv, repo_metadata.csv, license_files.csv
    --archived-status  repo_archived_status.csv (fetch_archived_status.py)

Outputs
    --out          skill_features.csv, target_population.csv, skill_locations.csv, filtering_funnel.csv,
                   repositories_for_archived_check.csv, language_summary.csv, skill_files.csv,
                   validation_sample_384.zip, validation_checklist.csv
    --archive-out  population_archive.tar.gz, population_index.csv

Usage
    python preprocessing/preprocess.py --data DATA_DIR --model lid.176.bin --out preprocessing/results \\
        --archive-out population_archive --archived-status data/repo_archived_status.csv

    Without --archived-status, Section A stops after writing repositories_for_archived_check.csv.
    --start-at {A,B,C} resumes at the given section.
"""
import argparse
import csv
import io
import json
import pathlib
import random
import re
import subprocess
import sys
import tarfile
import time
import zipfile

import duckdb

MIN_WORDS = 20
MIN_LANG_CONF = 0.50
MIN_STARS = 10
COLLECTION_KEYWORDS = ("awesome", "collection")
AGENT_TERMS = ("skill", "agent", "subagent", "prompt", "plugin", "MCP", "command", "rules",
               "Claude", "Copilot", "Codex", "Cursor")
COLLECTION_RE = r"(^|[^a-z0-9])(awesome|collections?)([^a-z0-9]|$)"
AGENT_RE = (r"(^|[^a-z0-9])(skills?|agents?|subagents?|prompts?|plugins?|mcps?|commands?|rules|"
            r"claude|copilot|codex|cursor)([^a-z0-9]|$)")
MAX_READ = 300_000

FRONTMATTER_RE = re.compile(r"\A﻿?\s*---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(\r?\n|\Z)", re.S)
NAME_RE = re.compile(r"^name\s*:\s*\S", re.M | re.I)
DESC_RE = re.compile(r"^description\s*:\s*\S", re.M | re.I)
NAME_VALUE_RE = re.compile(r"^name\s*:\s*(.+)$", re.M | re.I)
CODE_BLOCK_RE = re.compile(r"```.*?(```|\Z)|~~~.*?(~~~|\Z)", re.S)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
URL_RE = re.compile(r"https?://\S+")
WORD_RE = re.compile(r"\w+", re.U)

LANGUAGE_NAMES = {
    "ar": "Arabic", "az": "Azerbaijani", "bg": "Bulgarian", "bn": "Bengali", "ca": "Catalan", "ceb": "Cebuano",
    "cs": "Czech", "da": "Danish", "de": "German", "el": "Greek", "en": "English", "es": "Spanish", "et": "Estonian",
    "eu": "Basque", "fa": "Persian", "fi": "Finnish", "fr": "French", "gl": "Galician", "he": "Hebrew", "hi": "Hindi",
    "hr": "Croatian", "hu": "Hungarian", "id": "Indonesian", "it": "Italian", "ja": "Japanese", "kk": "Kazakh",
    "km": "Khmer", "kn": "Kannada", "ko": "Korean", "la": "Latin", "lt": "Lithuanian", "mk": "Macedonian",
    "ml": "Malayalam", "mr": "Marathi", "ms": "Malay", "my": "Burmese", "ne": "Nepali", "nl": "Dutch",
    "nn": "Norwegian Nynorsk", "no": "Norwegian", "pa": "Punjabi", "pl": "Polish", "pt": "Portuguese",
    "ro": "Romanian", "ru": "Russian", "sk": "Slovak", "sl": "Slovenian", "sr": "Serbian", "sv": "Swedish",
    "sw": "Swahili", "ta": "Tamil", "te": "Telugu", "tg": "Tajik", "th": "Thai", "tl": "Tagalog", "tr": "Turkish",
    "uk": "Ukrainian", "unknown": "Not detected", "ur": "Urdu", "uz": "Uzbek", "vi": "Vietnamese", "zh": "Chinese",
}

TEXT_RULES = [
    ("AGPL-3.0", r"GNU AFFERO GENERAL PUBLIC LICENSE"),
    ("LGPL-3.0", r"GNU LESSER GENERAL PUBLIC LICENSE\s+Version 3"),
    ("LGPL-2.1", r"GNU LESSER GENERAL PUBLIC LICENSE\s+Version 2\.1|GNU LIBRARY GENERAL PUBLIC LICENSE"),
    ("GPL-3.0", r"GNU GENERAL PUBLIC LICENSE\s+Version 3"),
    ("GPL-2.0", r"GNU GENERAL PUBLIC LICENSE\s+Version 2"),
    ("Apache-2.0", r"Apache License,?\s+Version 2\.0|www\.apache\.org/licenses/LICENSE-2\.0"),
    ("MPL-2.0", r"Mozilla Public License,?\s+(Version|v\.?)\s*2\.0"),
    ("EPL-2.0", r"Eclipse Public License\s*-?\s*v?\s*2\.0"),
    ("EUPL-1.2", r"EUROPEAN UNION PUBLIC LICEN[CS]E v\.?\s*1\.2"),
    ("BSL-1.1", r"Business Source License 1\.1"),
    ("Elastic-2.0", r"Elastic License 2\.0"),
    ("PolyForm", r"PolyForm"),
    ("CC-BY-NC", r"Attribution-NonCommercial|creativecommons\.org/licenses/by-nc"),
    ("CC-BY-SA-4.0", r"Attribution-ShareAlike 4\.0|creativecommons\.org/licenses/by-sa/4\.0"),
    ("CC-BY-4.0", r"Attribution 4\.0 International|creativecommons\.org/licenses/by/4\.0"),
    ("CC0-1.0", r"CC0 1\.0|Creative Commons Zero|creativecommons\.org/publicdomain/zero"),
    ("Unlicense", r"This is free and unencumbered software released into the public domain"),
    ("MIT-0", r"MIT No Attribution"),
    ("MIT", r"Permission is hereby granted, free of charge, to any person obtaining a copy"),
    ("BSD-3-Clause", r"Neither the name of .{0,200}? nor the names of its\s+contributors"),
    ("BSD-2-Clause", r"Redistribution and use in source and binary forms, with or without\s+modification"),
    ("ISC", r"Permission to use, copy, modify, and(/or)? distribute this software for any"),
    ("WTFPL", r"DO WHAT THE FUCK YOU WANT TO"),
    ("Zlib", r"This software is provided 'as-is', without any express or implied"),
    ("Proprietary", r"All rights reserved\.?(?![\s\S]{0,400}Redistribution and use)|\bproprietary\b|"
                    r"may not be (copied|used|distributed)|\bconfidential\b"),
]
TEXT_RULES = [(sid, re.compile(rx, re.I | re.S)) for sid, rx in TEXT_RULES]

NAME_RULES = [
    ("AGPL-3.0", r"\bAGPL|Affero"), ("LGPL-3.0", r"\bLGPL[- v]*3"), ("LGPL-2.1", r"\bLGPL"),
    ("GPL-2.0", r"\bGPL[- v]*2|GNU General Public License,? v(ersion)?\s*2"), ("GPL-3.0", r"\bGPL|GNU General Public"),
    ("Apache-2.0", r"\bApache"), ("MIT-0", r"\bMIT-0\b|MIT No Attribution"), ("MIT", r"\bMIT\b"),
    ("BSD-3-Clause", r"\bBSD[- ]?3|\bBSD\b(?![- ]?2)"), ("BSD-2-Clause", r"\bBSD[- ]?2"), ("ISC", r"\bISC\b"),
    ("MPL-2.0", r"\bMPL|Mozilla Public"), ("EPL-2.0", r"\bEPL\b|Eclipse Public"), ("EUPL-1.2", r"\bEUPL"),
    ("Unlicense", r"\bUnlicense\b"), ("CC0-1.0", r"\bCC0\b|CC-?0|public domain"),
    ("CC-BY-NC", r"\bBY-NC\b|NonCommercial"), ("CC-BY-SA-4.0", r"\bBY-SA\b|ShareAlike"), ("CC-BY-4.0", r"\bCC[- ]BY\b"),
    ("WTFPL", r"\bWTFPL\b"), ("BSL-1.1", r"Business Source"), ("Elastic-2.0", r"Elastic License"),
    ("Proprietary", r"\bproprietary\b|all rights reserved|\bUNLICENSED\b|commercial license"),
]
NAME_RULES = [(sid, re.compile(rx, re.I)) for sid, rx in NAME_RULES]

FAMILY = {
    "MIT": "permissive", "MIT-0": "permissive", "Apache-2.0": "permissive", "BSD-2-Clause": "permissive",
    "BSD-3-Clause": "permissive", "ISC": "permissive", "Zlib": "permissive", "CC-BY-4.0": "permissive",
    "Unlicense": "public-domain", "CC0-1.0": "public-domain", "WTFPL": "public-domain",
    "MPL-2.0": "weak-copyleft", "LGPL-2.1": "weak-copyleft", "LGPL-3.0": "weak-copyleft", "EPL-2.0": "weak-copyleft",
    "GPL-2.0": "strong-copyleft", "GPL-3.0": "strong-copyleft", "AGPL-3.0": "strong-copyleft",
    "EUPL-1.2": "strong-copyleft", "CC-BY-SA-4.0": "strong-copyleft",
    "CC-BY-NC": "restrictive", "BSL-1.1": "restrictive", "Elastic-2.0": "restrictive", "PolyForm": "restrictive",
    "Proprietary": "restrictive",
}

SPDX_TAG_RE = re.compile(r"SPDX-License-Identifier:\s*([A-Za-z0-9.+\-]+)", re.I)
FM_LICENSE_RE = re.compile(r"^license\s*:\s*(.*)$", re.I | re.M)
README_LIC_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6}\s*|\*\*)\s*(📄|📜|⚖️)?\s*(licen[cs]e|licensing)\b.*$", re.I | re.M)
README_SETEXT_RE = re.compile(r"^\s*(licen[cs]e|licensing)\s*\r?\n\s*[=-]{3,}\s*$", re.I | re.M)
README_BADGE_RE = re.compile(r"img\.shields\.io/badge/licen[cs]e-([A-Za-z0-9.%_\-]+?)-", re.I)


# Utilities
def log(msg):
    """Write a time-stamped progress message to standard output."""
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def csv_src(path, extra=""):
    """Return a DuckDB CSV source with an explicit dialect, as quoted fields may contain delimiters."""
    return (f"read_csv('{path}', header=true, delim=',', quote='\"', escape='\"', "
            f"sample_size=-1{', ' + extra if extra else ''})")


def open_archive(archive):
    """Open a gzip-compressed tar archive as a sequential stream (pigz when available)."""
    tool = ["pigz", "-dc"] if subprocess.run(["which", "pigz"], capture_output=True).returncode == 0 else ["gzip", "-dc"]
    proc = subprocess.Popen(tool + [str(archive)], stdout=subprocess.PIPE, bufsize=1 << 20)
    return proc, tarfile.open(fileobj=proc.stdout, mode="r|")


def read_member(tar, member, limit=MAX_READ):
    """Read at most `limit` bytes of an archive member as UTF-8 text."""
    return tar.extractfile(member).read(limit).decode("utf-8", "replace")


# Section A
def load_language_detector(model_path):
    """A.2: Load the fastText language identification model; return a function text -> (language, confidence)."""
    import fasttext
    fasttext.FastText.eprint = lambda *a, **k: None
    model = fasttext.load_model(str(model_path))

    def detect(text):
        # model.f.predict is used because model.predict is incompatible with numpy >= 2 in fastText 0.9.3.
        result = model.f.predict(text, 1, 0.0, "replace")
        if not result:
            return "unknown", 0.0
        prob, label = result[0]
        return label.replace("__label__", ""), float(prob)

    return detect


def text_for_language(text, frontmatter_match):
    """A.2: Return the natural-language content of a SKILL.md (description and body without code or URLs)."""
    body = text[frontmatter_match.end():] if frontmatter_match else text
    header = frontmatter_match.group(1) if frontmatter_match else ""
    desc = re.findall(r"^description\s*:\s*(.+)$", header, re.M | re.I)
    t = " ".join(desc) + "\n" + body
    t = CODE_BLOCK_RE.sub(" ", t)
    t = INLINE_CODE_RE.sub(" ", t)
    t = URL_RE.sub(" ", t)
    t = re.sub(r"[#>*_|\-=]{2,}", " ", t)
    return " ".join(t.split())[:4000]


def skill_paths(data):
    """A.2: Return {archive path: file_sha} for every usable skill file in skills.csv."""
    con = duckdb.connect()
    path_to_sha = dict(con.execute(
        f"SELECT relative_path, file_sha FROM {csv_src(data / 'skills.csv')} "
        "WHERE status = 'OK' AND relative_path IS NOT NULL").fetchall())
    con.close()
    log(f"A.2: {len(path_to_sha):,} skill paths to locate in the archive")
    return path_to_sha


def a2_list_skill_paths(data, paths_csv):
    """A.2: Record which skill paths are present in files.tar.gz, without reading their content."""
    path_to_sha = skill_paths(data)
    proc, tar = open_archive(data / "files.tar.gz")
    n_found = 0
    with open(paths_csv, "w", newline="", encoding="utf-8") as fp:
        wp = csv.writer(fp)
        wp.writerow(["relative_path"])
        for member in tar:
            if member.isfile() and member.name in path_to_sha:
                wp.writerow([member.name])
                n_found += 1
    if proc.wait() != 0:
        sys.exit("error: decompression of files.tar.gz failed")
    log(f"A.2 completed: {n_found:,} of {len(path_to_sha):,} skill paths present in the archive")


def a2_measure_skills(data, features_csv, paths_csv, detect):
    """A.2: Measure the features of every unique SKILL.md in one sequential pass over files.tar.gz
    and record which skill paths are present in the archive."""
    path_to_sha = skill_paths(data)
    proc, tar = open_archive(data / "files.tar.gz")
    seen = set()
    n_files = 0
    with open(features_csv, "w", newline="", encoding="utf-8") as fh, \
         open(paths_csv, "w", newline="", encoding="utf-8") as fp:
        w, wp = csv.writer(fh), csv.writer(fp)
        wp.writerow(["relative_path"])
        w.writerow(["file_sha", "word_count", "has_header", "has_name", "has_description",
                    "skill_name", "language", "language_confidence"])
        for member in tar:
            if not member.isfile():
                continue
            sha = path_to_sha.get(member.name)
            if sha is None:
                continue
            n_files += 1
            wp.writerow([member.name])
            if sha in seen:
                continue
            seen.add(sha)
            text = tar.extractfile(member).read().decode("utf-8", "replace")
            fm = FRONTMATTER_RE.match(text)
            header = fm.group(1) if fm else ""
            name_m = NAME_VALUE_RE.search(header)
            lang_text = text_for_language(text, fm)
            lang, conf = detect(lang_text) if lang_text else ("unknown", 0.0)
            w.writerow([sha, len(WORD_RE.findall(text)), int(bool(fm)), int(bool(NAME_RE.search(header))),
                        int(bool(DESC_RE.search(header))),
                        name_m.group(1).strip().strip("'\"")[:200] if name_m else "",
                        lang, round(conf, 4)])
            if len(seen) % 100000 == 0:
                log(f"A.2: {n_files:,} skill files read, {len(seen):,} unique skills measured")
    rc = proc.wait()
    if rc != 0:
        sys.exit(f"error: decompression of files.tar.gz failed with exit code {rc}")
    log(f"A.2 completed: {n_files:,} skill files read, {len(seen):,} unique skills measured")


def write_language_summary(rows, path):
    """A.4: Write the language summary with full language names and a total row."""
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["language", "language_name", "unique_skills", "percent", "unique_skills_confident"])
        for code, n, pct, n_conf in rows:
            w.writerow([code, LANGUAGE_NAMES.get(code, code), n, pct, n_conf])
        w.writerow(["total", "All languages", sum(int(r[1]) for r in rows), 100.0, sum(int(r[3]) for r in rows)])


def a3_a4_population(data, features_csv, paths_csv, out, work, archived_status):
    """A.3-A.4: Apply the population filters and write the population outputs.
    Returns False when the archived status of the repositories is required but not yet available."""
    con = duckdb.connect(str(work / "population.duckdb"))
    con.execute("SET TimeZone = 'UTC'")
    con.execute(f"CREATE OR REPLACE TABLE skills AS SELECT * FROM {csv_src(data / 'skills.csv')}")
    con.execute(f"CREATE OR REPLACE TABLE repo_metadata AS SELECT * FROM {csv_src(data / 'repo_metadata.csv')}")
    con.execute(f"CREATE OR REPLACE TABLE features AS SELECT * FROM {csv_src(features_csv)}")
    con.execute(f"CREATE OR REPLACE TABLE present AS SELECT DISTINCT relative_path FROM {csv_src(paths_csv, 'all_varchar=true')}")

    funnel = []

    def count(step, description, where_sql):
        files, uniq, repos = con.execute(
            f"SELECT count(*), count(DISTINCT file_sha), count(DISTINCT s.repo) "
            f"FROM skills s LEFT JOIN features f USING (file_sha) WHERE {where_sql}"
        ).fetchone()
        funnel.append((step, description, files, uniq, repos))
        log(f"A.3 {step}: {files:,} skill files, {uniq:,} unique skills, {repos:,} repositories ({description})")

    def repository_filter(step, description, keep_sql):
        con.execute(f"CREATE OR REPLACE TABLE loc AS SELECT * FROM loc WHERE {keep_sql}")
        uniq, repos = con.execute("SELECT count(DISTINCT skill_id), count(DISTINCT repo) FROM loc").fetchone()
        funnel.append((step, description, uniq, uniq, repos))
        log(f"A.3 {step}: {uniq:,} unique skills, {repos:,} repositories ({description})")

    ok = "s.status = 'OK'"
    readable = ok + " AND f.file_sha IS NOT NULL AND s.relative_path IN (SELECT relative_path FROM present)"
    valid = readable + f" AND f.has_name = 1 AND f.has_description = 1 AND f.word_count >= {MIN_WORDS}"
    english = valid + f" AND f.language = 'en' AND f.language_confidence >= {MIN_LANG_CONF}"

    count("1_all", "all skill files in skills.csv", "TRUE")
    count("2_usable", "status OK (not missing or quarantined)", ok)
    count("3_readable", "SKILL.md found and read in the archive", readable)
    count("4_valid", f"valid header (name + description) and at least {MIN_WORDS} words", valid)
    con.execute(f"CREATE OR REPLACE TABLE valid_unique AS SELECT DISTINCT file_sha FROM skills s JOIN features f USING (file_sha) WHERE {valid}")
    n_unique, n_repos = con.execute(
        f"SELECT count(DISTINCT file_sha), count(DISTINCT s.repo) FROM skills s JOIN features f USING (file_sha) WHERE {valid}"
    ).fetchone()
    funnel.append(("5_deduplicated", "one row per unique skill text", n_unique, n_unique, n_repos))
    log(f"A.3 5_deduplicated: {n_unique:,} unique skills")
    count("6_english", f"English with confidence >= {MIN_LANG_CONF}", english)
    funnel[-1] = (funnel[-1][0], funnel[-1][1], funnel[-1][3], funnel[-1][3], funnel[-1][4])

    # Repository filters (A.3, steps 7-11). A skill remains in the population while at least one of its
    # locations remains; locations in excluded repositories are removed.
    con.execute(f"""
    CREATE OR REPLACE TABLE loc AS
    SELECT s.file_sha AS skill_id, s.repo, s.skill_path, s.paired_commit_sha AS commit_sha,
           m.created_at AS repo_created_at, m.license AS repo_github_license, m.is_fork AS repo_is_fork,
           TRY_CAST(m.stars AS BIGINT) AS repo_stars, m.description AS repo_description
    FROM skills s JOIN features f USING (file_sha) LEFT JOIN repo_metadata m ON m.full_name = s.repo
    WHERE {english}
    """)
    repository_filter("7_not_fork", "repository is not a fork",
                      "coalesce(lower(CAST(repo_is_fork AS VARCHAR)), '') NOT IN ('1', 'true')")
    repository_filter("8_min_stars", f"repository has at least {MIN_STARS} stars",
                      f"coalesce(repo_stars, 0) >= {MIN_STARS}")

    if archived_status is None or not archived_status.exists():
        to_check = out / "repositories_for_archived_check.csv"
        con.execute(f"COPY (SELECT DISTINCT repo FROM loc ORDER BY repo) TO '{to_check}' (HEADER, DELIMITER ',')")
        n = con.execute("SELECT count(DISTINCT repo) FROM loc").fetchone()[0]
        log(f"A.3: the archived status of {n:,} repositories is required; list written to {to_check}")
        con.close()
        return False
    con.execute(f"CREATE OR REPLACE TABLE archived AS SELECT repo, lower(archived) AS archived "
                f"FROM {csv_src(archived_status, 'all_varchar=true')}")
    n_unavailable = con.execute("SELECT count(DISTINCT l.repo) FROM loc l LEFT JOIN archived a USING (repo) "
                                "WHERE coalesce(a.archived, 'unavailable') NOT IN ('true', 'false')").fetchone()[0]
    log(f"A.3: archived status unavailable for {n_unavailable:,} repositories; these repositories are retained")
    repository_filter("9_not_archived", "repository is not archived (status unavailable: retained)",
                      "repo NOT IN (SELECT repo FROM archived WHERE archived = 'true')")
    repo_text = "lower(split_part(repo, '/', 2) || ' ' || coalesce(repo_description, ''))"
    repository_filter("10_not_collection", "repository is not a skill collection (name or description contains "
                      f"{' or '.join(COLLECTION_KEYWORDS)} together with an agent term)",
                      f"NOT (regexp_matches({repo_text}, '{COLLECTION_RE}') AND regexp_matches({repo_text}, '{AGENT_RE}'))")

    q1, q3 = con.execute("SELECT quantile_cont(n, 0.25), quantile_cont(n, 0.75) "
                         "FROM (SELECT count(*) AS n FROM loc GROUP BY repo)").fetchone()
    fence = q3 + 1.5 * (q3 - q1)
    log(f"A.3: skill locations per repository: Q1 = {q1:g}, Q3 = {q3:g}, Tukey upper fence = {fence:g}")
    repository_filter("11_not_outlier", f"repository has at most {fence:g} skills "
                      f"(Tukey upper fence Q3 + 1.5 IQR; Q1 = {q1:g}, Q3 = {q3:g})",
                      f"repo IN (SELECT repo FROM loc GROUP BY repo HAVING count(*) <= {fence})")

    con.execute("""
    CREATE OR REPLACE TABLE skill_locations AS
    SELECT skill_id, repo, skill_path, commit_sha, repo_created_at, repo_github_license, repo_is_fork FROM loc
    """)

    # The representative location of a skill is its copy in the oldest repository.
    con.execute("""
    CREATE OR REPLACE TABLE target_population AS
    WITH ranked AS (
      SELECT *, row_number() OVER (PARTITION BY skill_id ORDER BY repo_created_at NULLS LAST, repo, skill_path) AS rk,
             count(*) OVER (PARTITION BY skill_id) AS number_of_locations,
             count(DISTINCT repo) OVER (PARTITION BY skill_id) AS number_of_repositories
      FROM skill_locations)
    SELECT r.skill_id, f.skill_name, r.repo AS example_repo, r.skill_path AS example_path,
           r.number_of_locations, r.number_of_repositories, f.word_count
    FROM ranked r JOIN features f ON f.file_sha = r.skill_id
    WHERE r.rk = 1
    """)

    con.execute(f"""
    CREATE OR REPLACE TABLE language_summary AS
    SELECT f.language, count(*) AS unique_skills,
           round(100.0 * count(*) / sum(count(*)) OVER (), 2) AS percent,
           count(*) FILTER (WHERE f.language_confidence >= {MIN_LANG_CONF}) AS unique_skills_confident
    FROM features f JOIN valid_unique v USING (file_sha)
    GROUP BY 1 ORDER BY unique_skills DESC
    """)

    for table in ["target_population", "skill_locations"]:
        con.execute(f"COPY (SELECT * FROM {table} ORDER BY ALL) TO '{out / (table + '.csv')}' (HEADER, DELIMITER ',')")
        log(f"A.4: wrote {table}.csv ({con.execute(f'SELECT count(*) FROM {table}').fetchone()[0]:,} rows)")
    languages = con.execute("SELECT language, unique_skills, percent, unique_skills_confident "
                            "FROM language_summary ORDER BY language").fetchall()
    write_language_summary(languages, out / "language_summary.csv")
    log(f"A.4: wrote language_summary.csv ({len(languages)} languages and a total row)")
    with open(out / "filtering_funnel.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["step", "description", "skill_files", "unique_skills", "repositories"])
        w.writerows(funnel)
    log("A.4: wrote filtering_funnel.csv")
    con.close()
    return True


def section_a(args, work):
    """Section A: construct the target population; returns False if the archived status is still required."""
    log("Section A: target population")
    features_csv = args.out / "skill_features.csv"
    paths_csv = work / "skill_paths_present.csv"
    if features_csv.exists() and features_csv.stat().st_size > 0:
        log(f"A.2: reusing {features_csv}")
        if not paths_csv.exists():
            a2_list_skill_paths(args.data, paths_csv)
    else:
        partial = features_csv.with_suffix(".partial.csv")
        a2_measure_skills(args.data, partial, paths_csv, load_language_detector(args.model))
        partial.rename(features_csv)
    return a3_a4_population(args.data, features_csv, paths_csv, args.out, work, args.archived_status)


# Section B
def name_to_license(text):
    """B.2: Map a short license name or phrase to a license identifier ('' if empty, 'other' if unrecognised)."""
    t = (text or "").strip().strip("'\"[]()")
    if not t:
        return ""
    for sid, rx in NAME_RULES:
        if rx.search(t):
            return sid
    return "other"


def detect_full_text(text):
    """B.2: Identify a full license text by its SPDX tag or by distinctive phrases."""
    m = SPDX_TAG_RE.search(text)
    if m:
        return name_to_license(m.group(1))
    head = text[:20000]
    for sid, rx in TEXT_RULES:
        if rx.search(head):
            return sid
    return "unknown"


def detect_manifest(fname, text):
    """B.2: Return (license, statement) declared in a package manifest."""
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
            value = str(lic)
        except Exception:
            m = re.search(r'"license"\s*:\s*"([^"]+)"', text)
            value = m.group(1) if m else ""
    elif fname.endswith(".toml"):
        m = re.search(r'^\s*license\s*=\s*(\{[^}]*?(text|file)\s*=\s*)?["\']([^"\']+)["\']', text, re.M | re.I)
        value = m.group(3) if m else ""
        if m and m.group(2) and m.group(2).lower() == "file":
            value = "see " + value
    elif fname == "setup.py":
        m = re.search(r'license\s*=\s*["\']([^"\']+)["\']', text)
        value = m.group(1) if m else ""
    elif fname == "pom.xml":
        m = re.search(r"<license>\s*<name>([^<]+)</name>", text, re.I)
        value = m.group(1) if m else ""
    else:
        m = re.search(r'^\s*"?license"?\s*[:=]\s*["\']?([^"\'\n,]+)', text, re.M | re.I)
        value = m.group(1) if m else ""
    value = value.strip()
    if not value:
        return "none", ""
    if value.lower().startswith("see "):
        return "refers to a file", value[:200]
    return name_to_license(value), value[:200]


def detect_readme(text):
    """B.2: Return (license, statement) named in the License section or license badge of a README."""
    m = README_LIC_HEADING_RE.search(text) or README_SETEXT_RE.search(text)
    if m:
        section = text[m.end():m.end() + 1500]
        nxt = re.search(r"^\s{0,3}#{1,6}\s", section, re.M)
        if nxt:
            section = section[:nxt.start()]
        statement = " ".join(section.split())[:300]
        lic = name_to_license(section)
        if lic in ("", "other"):
            lic = "refers to a file" if re.search(r"\blicen[cs]e(\.md|\.txt)?\b.*file|see .*licen[cs]e", section, re.I) else "unknown"
        return lic, statement
    b = README_BADGE_RE.search(text)
    if b:
        return name_to_license(b.group(1).replace("%20", " ").replace("_", " ")), "badge: " + b.group(1)
    return "no license section", ""


def detect_file(kind, fname, text):
    """B.2: Return (detected_license, statement) for one associated file according to its kind."""
    if kind == "MANIFEST":
        return detect_manifest(fname, text)
    if kind == "README":
        return detect_readme(text)
    if kind == "REUSE_LICENSE":
        stem = re.sub(r"\.(txt|md)$", "", fname, flags=re.I)
        lic = name_to_license(stem)
        if lic in ("", "other"):
            lic = detect_full_text(text)
        return lic, ""
    if kind == "REUSE_METADATA":
        ids = SPDX_TAG_RE.findall(text) or re.findall(r"SPDX-License-Identifier\s*=\s*\"([^\"]+)\"", text)
        return (name_to_license(ids[0]) if ids else "unknown"), ", ".join(ids[:5])
    return detect_full_text(text), ""


def detect_frontmatter(text):
    """B.2: Return (license, statement) from the license field of a SKILL.md front matter."""
    fm = FRONTMATTER_RE.match(text)
    if not fm:
        return "none", ""
    m = FM_LICENSE_RE.search(fm.group(1))
    if not m or not m.group(1).strip():
        return "none", ""
    raw = m.group(1).strip().strip("'\"")
    if re.search(r"licen[cs]e(\.md|\.txt)?$|see ", raw, re.I) and not re.search(r"\b(MIT|Apache|GPL|BSD)\b", raw, re.I):
        return "refers to a file", raw[:200]
    return name_to_license(raw), raw[:200]


def b1_associate(con, data, population):
    """B.1: Associate every population skill location with its license-relevant files."""
    con.execute("SET TimeZone = 'UTC'")
    con.execute(f"CREATE OR REPLACE TABLE skills AS SELECT * FROM {csv_src(data / 'skills.csv')}")
    con.execute(f"CREATE OR REPLACE TABLE license_files AS SELECT * FROM {csv_src(data / 'license_files.csv')}")
    con.execute(f"CREATE OR REPLACE TABLE repo_metadata AS SELECT * FROM {csv_src(data / 'repo_metadata.csv')}")
    con.execute(f"""
    CREATE OR REPLACE TABLE locations AS
    SELECT l.skill_id, l.repo, l.skill_path, l.commit_sha, s.relative_path AS skill_relative_path,
           CASE WHEN contains(l.skill_path, '/') THEN regexp_extract(l.skill_path, '^(.*)/[^/]+$', 1) ELSE '' END AS skill_dir
    FROM {csv_src(population / 'skill_locations.csv')} l
    JOIN skills s ON s.repo = l.repo AND s.skill_path = l.skill_path AND s.paired_commit_sha = l.commit_sha
    """)
    n_loc, n_skills = con.execute("SELECT count(*), count(DISTINCT skill_id) FROM locations").fetchone()
    log(f"B.1: {n_loc:,} skill locations ({n_skills:,} unique skills)")

    con.execute("""
    CREATE OR REPLACE TABLE candidates AS
    SELECT repo, commit_sha, path, kind, status, relative_path,
           CASE WHEN contains(path, '/') THEN regexp_extract(path, '^(.*)/[^/]+$', 1) ELSE '' END AS file_dir
    FROM license_files WHERE scope <> 'ELSEWHERE'
    """)
    con.execute("""
    CREATE OR REPLACE TABLE associated AS
    SELECT l.skill_id, l.repo, l.skill_path, l.commit_sha, c.path AS file_path, c.kind AS file_kind,
           c.status AS file_status, c.relative_path AS file_relative_path,
           CASE WHEN c.file_dir = l.skill_dir THEN 'skill folder'
                WHEN l.skill_dir <> '' AND starts_with(c.file_dir, l.skill_dir || '/') THEN 'inside the skill folder'
                WHEN c.file_dir = '' THEN 'repository root'
                ELSE 'folder above' END AS file_location
    FROM locations l JOIN candidates c
      ON c.repo = l.repo AND c.commit_sha = l.commit_sha
     AND (c.file_dir = '' OR c.file_dir = l.skill_dir
          OR starts_with(l.skill_dir, c.file_dir || '/')
          OR (l.skill_dir <> '' AND starts_with(c.file_dir, l.skill_dir || '/')))
    """)
    log(f"B.1: {con.execute('SELECT count(*) FROM associated').fetchone()[0]:,} (skill location, file) pairs")


def b2_detect(con, data, work):
    """B.2: Detect the license stated in every associated file and every population SKILL.md."""
    files = dict(con.execute("SELECT DISTINCT file_relative_path, file_kind FROM associated "
                             "WHERE file_status = 'OK' AND file_relative_path IS NOT NULL").fetchall())
    skill_md = dict(con.execute("SELECT DISTINCT skill_relative_path, skill_id FROM locations").fetchall())
    log(f"B.2: {len(files):,} associated files and {len(skill_md):,} SKILL.md paths to read")

    proc, tar = open_archive(data / "files.tar.gz")
    done_skills = set()
    n_files = 0
    with open(work / "file_labels.csv", "w", newline="", encoding="utf-8") as fl, \
         open(work / "skill_md_labels.csv", "w", newline="", encoding="utf-8") as sl:
        wf, ws = csv.writer(fl), csv.writer(sl)
        wf.writerow(["file_relative_path", "detected_license", "license_statement"])
        ws.writerow(["skill_id", "detected_license", "license_statement"])
        for member in tar:
            if not member.isfile():
                continue
            name = member.name
            kind = files.get(name)
            sid = skill_md.get(name)
            if kind is None and (sid is None or sid in done_skills):
                continue
            text = read_member(tar, member)
            if kind is not None:
                lic, stmt = detect_file(kind, name.rsplit("/", 1)[-1], text)
                wf.writerow([name, lic, stmt])
                n_files += 1
            if sid is not None and sid not in done_skills:
                lic, stmt = detect_frontmatter(text)
                ws.writerow([sid, lic, stmt])
                done_skills.add(sid)
            if (n_files + len(done_skills)) % 200000 == 0:
                log(f"B.2: {n_files:,} files and {len(done_skills):,} SKILL.md files labelled")
    if proc.wait() != 0:
        sys.exit("error: decompression of files.tar.gz failed")
    log(f"B.2 completed: {n_files:,} files and {len(done_skills):,} SKILL.md files labelled")


def b3_skill_files(con, work, out):
    """B.3: Write skill_files.csv, one row per skill location and associated file."""
    con.execute(f"CREATE OR REPLACE TABLE file_labels AS SELECT * FROM {csv_src(work / 'file_labels.csv', 'all_varchar=true')}")
    con.execute(f"CREATE OR REPLACE TABLE skill_md_labels AS SELECT * FROM {csv_src(work / 'skill_md_labels.csv', 'all_varchar=true')}")
    fam = "CASE " + " ".join(f"WHEN detected_license = '{k}' THEN '{v}'" for k, v in FAMILY.items()) + \
          " WHEN detected_license IN ('none','not available','no license section') THEN 'no license' ELSE 'unclear' END"
    con.execute(f"""
    CREATE OR REPLACE TABLE skill_files AS
    WITH rows AS (
      SELECT l.skill_id, l.repo, l.skill_path, l.commit_sha, l.skill_path AS file_path,
             'the skill itself' AS file_location, 'SKILL.md license field' AS file_kind,
             coalesce(m.detected_license, 'none') AS detected_license, coalesce(m.license_statement, '') AS license_statement,
             l.skill_relative_path AS file_relative_path
      FROM locations l LEFT JOIN skill_md_labels m USING (skill_id)
      UNION ALL
      SELECT a.skill_id, a.repo, a.skill_path, a.commit_sha, a.file_path, a.file_location,
             CASE a.file_kind WHEN 'LICENSE_TEXT' THEN 'LICENSE file' WHEN 'README' THEN 'README'
                  WHEN 'MANIFEST' THEN 'package manifest' WHEN 'THIRD_PARTY_NOTICE' THEN 'third-party notice'
                  WHEN 'REUSE_LICENSE' THEN 'REUSE license file' WHEN 'REUSE_METADATA' THEN 'REUSE metadata'
                  ELSE a.file_kind END,
             CASE WHEN a.file_status <> 'OK' THEN 'not available' ELSE coalesce(f.detected_license, 'not available') END,
             coalesce(f.license_statement, ''), a.file_relative_path
      FROM associated a LEFT JOIN file_labels f ON f.file_relative_path = a.file_relative_path)
    SELECT r.skill_id, r.repo, r.skill_path, r.commit_sha, r.file_path, r.file_location, r.file_kind,
           r.detected_license, {fam.replace('detected_license', 'r.detected_license')} AS license_family,
           r.license_statement, m.license AS github_repo_license, r.file_relative_path
    FROM rows r LEFT JOIN repo_metadata m ON m.full_name = r.repo
    """)
    con.execute(f"COPY (SELECT * EXCLUDE (file_relative_path) FROM skill_files ORDER BY skill_id, repo, skill_path, file_location, file_path) "
                f"TO '{out / 'skill_files.csv'}' (HEADER, DELIMITER ',')")
    n = con.execute("SELECT count(*), count(DISTINCT skill_id) FROM skill_files").fetchone()
    log(f"B.3: wrote skill_files.csv ({n[0]:,} rows, {n[1]:,} unique skills)")


def b4_sample(con, size, seed):
    """B.4: Draw one location per sampled skill, stratified by license situation with equal allocation."""
    none_list = "('none','not available','no license section')"
    con.execute(f"""
    CREATE OR REPLACE TABLE location_profile AS
    WITH f AS (SELECT *, detected_license NOT IN {none_list} AS has_lic FROM skill_files),
    p AS (
      SELECT skill_id, repo, skill_path,
        bool_or(has_lic AND file_location = 'the skill itself') AS lic_in_skill_md,
        bool_or(has_lic AND file_kind IN ('LICENSE file','REUSE license file') AND file_location IN ('skill folder','inside the skill folder')) AS lic_in_skill_folder,
        bool_or(has_lic AND file_kind IN ('LICENSE file','REUSE license file') AND file_location = 'folder above') AS lic_above,
        bool_or(has_lic AND file_kind IN ('LICENSE file','REUSE license file') AND file_location = 'repository root') AS lic_root,
        bool_or(has_lic AND file_kind IN ('README','package manifest')) AS lic_readme_manifest,
        bool_or(has_lic) AS any_lic,
        -- nearest stated license: skill itself, skill folder, sub-folder, folder above, repository root
        arg_min(detected_license, CASE file_location WHEN 'the skill itself' THEN 1 WHEN 'skill folder' THEN 2
                  WHEN 'inside the skill folder' THEN 3 WHEN 'folder above' THEN 4 ELSE 5 END) FILTER (WHERE has_lic) AS nearest_license,
        arg_min(detected_license, file_path) FILTER (WHERE has_lic AND file_location = 'repository root'
                  AND file_kind = 'LICENSE file') AS root_license
      FROM f GROUP BY 1, 2, 3)
    SELECT *, count(DISTINCT coalesce(nearest_license, 'none')) OVER (PARTITION BY skill_id) AS copies_license_variants
    FROM p
    """)
    con.execute("""
    CREATE OR REPLACE TABLE location_stratum AS
    SELECT *, CASE
      WHEN (lic_in_skill_md OR lic_in_skill_folder) AND lic_root AND nearest_license <> root_license THEN 'skill and repository licenses differ'
      WHEN copies_license_variants > 1 THEN 'copies carry different licenses'
      WHEN lic_in_skill_md THEN 'license in SKILL.md'
      WHEN lic_in_skill_folder THEN 'LICENSE file in skill folder'
      WHEN lic_above THEN 'LICENSE file in folder above'
      WHEN lic_root THEN 'LICENSE file at repository root only'
      WHEN lic_readme_manifest THEN 'README or manifest only'
      ELSE 'no license found' END AS stratum
    FROM location_profile
    """)
    strata = con.execute("SELECT stratum, count(DISTINCT skill_id) FROM location_stratum GROUP BY 1 ORDER BY 1").fetchall()
    log("B.4: strata (unique skills): " + "; ".join(f"{s}={n:,}" for s, n in strata))

    rng = random.Random(seed)
    # Equal allocation; places a stratum cannot fill are redistributed to the remaining strata.
    quota = {s: 0 for s, _ in strata}
    avail = dict(strata)
    remaining = size
    while remaining > 0 and any(avail[s] > quota[s] for s in quota):
        open_strata = [s for s in quota if avail[s] > quota[s]]
        share = max(1, remaining // len(open_strata))
        for s in open_strata:
            take = min(share, avail[s] - quota[s], remaining)
            quota[s] += take
            remaining -= take
            if remaining == 0:
                break
    # Strata are drawn from the smallest to the largest, so that a skill eligible for several strata
    # is not consumed by a large stratum; each skill is sampled at most once.
    chosen, used, pools = [], set(), {}
    for s in sorted(quota, key=lambda s: avail[s]):
        rows = con.execute("SELECT skill_id, repo, skill_path FROM location_stratum WHERE stratum = ? ORDER BY skill_id, repo, skill_path",
                           [s]).fetchall()
        rng.shuffle(rows)
        pools[s] = rows
        k = 0
        for skill_id, repo, path in rows:
            if k >= quota[s]:
                break
            if skill_id in used:
                continue
            used.add(skill_id)
            chosen.append((s, skill_id, repo, path))
            k += 1
    for s in sorted(pools, key=lambda s: -len(pools[s])):
        for skill_id, repo, path in pools[s]:
            if len(chosen) >= size:
                break
            if skill_id not in used:
                used.add(skill_id)
                chosen.append((s, skill_id, repo, path))
    chosen.sort()
    quota = {s: sum(1 for c in chosen if c[0] == s) for s in quota}
    con.execute("CREATE OR REPLACE TABLE sample (sample_no INTEGER, stratum VARCHAR, skill_id VARCHAR, repo VARCHAR, skill_path VARCHAR)")
    con.executemany("INSERT INTO sample VALUES (?,?,?,?,?)", [(i + 1, *c) for i, c in enumerate(chosen)])
    log(f"B.4: sampled {len(chosen)} skills: " + "; ".join(f"{s}={q}" for s, q in quota.items()))


def safe_name(path):
    """B.5: Convert a repository path into a single file name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", path.replace("/", "__"))[:150]


def b5_package(con, data, out):
    """B.5: Copy the files of the sampled skills into the validation zip and write the validation checklist."""
    rows = con.execute("""
    SELECT s.sample_no, s.stratum, f.skill_id, f.repo, f.skill_path, f.file_path, f.file_location, f.file_kind,
           f.detected_license, f.license_statement, f.github_repo_license, f.file_relative_path
    FROM sample s JOIN skill_files f USING (skill_id, repo, skill_path)
    ORDER BY s.sample_no, f.file_location, f.file_path
    """).fetchall()
    folder = {}
    want = {}
    checklist = []
    for (no, stratum, skill_id, repo, skill_path, file_path, loc, kind, lic, stmt, gh, rel) in rows:
        d = f"validation_sample_384/{no:03d}_{skill_id[:10]}"
        folder[no] = (d, stratum, skill_id, repo, skill_path, gh)
        in_zip = f"{d}/SKILL.md" if loc == "the skill itself" else f"{d}/{loc.replace(' ', '_')}__{safe_name(file_path)}"
        if rel and lic != "not available":
            want.setdefault(rel, set()).add(in_zip)
        checklist.append([no, stratum, d.split("/")[-1], in_zip.split("/")[-1], repo, skill_path, file_path, loc, kind,
                          lic, stmt])

    log(f"B.5: copying {len(want):,} files of the validation sample")
    proc, tar = open_archive(data / "files.tar.gz")
    found = set()
    with zipfile.ZipFile(out / "validation_sample_384.zip", "w", zipfile.ZIP_DEFLATED) as z:
        for member in tar:
            if member.isfile() and member.name in want:
                content = tar.extractfile(member).read()
                for target in want[member.name]:
                    z.writestr(target, content)
                found.add(member.name)
        for no, (d, stratum, skill_id, repo, skill_path, gh) in sorted(folder.items()):
            z.writestr(f"{d}/info.txt",
                       f"sample number: {no}\nstratum: {stratum}\nskill id (file_sha): {skill_id}\n"
                       f"repository: https://github.com/{repo}\nskill path: {skill_path}\n"
                       f"GitHub's license for the repository: {gh or 'none detected'}\n\n"
                       f"File names: <where the file sits>__<its path in the repository>.\n"
                       f"Check each file against validation_checklist.csv.\n")
    proc.wait()
    log(f"B.5: {len(found):,} of {len(want):,} files copied into validation_sample_384.zip")

    with open(out / "validation_checklist.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sample_no", "stratum", "folder_in_zip", "file_in_folder", "repo", "skill_path", "file_path",
                    "file_location", "file_kind", "detected_license", "license_statement"])
        w.writerows(checklist)
    log(f"B.5: wrote validation_checklist.csv ({len(checklist):,} files of {len(folder)} skills)")


# Section C
def compressor(out_path):
    """C.1: Open a gzip compressor (pigz when available) writing to out_path."""
    if subprocess.run(["which", "pigz"], capture_output=True).returncode == 0:
        cmd = ["pigz", "-6", "-p", "4"]
    else:
        cmd = ["gzip", "-6"]
    fh = open(out_path, "wb")
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=fh), fh


def section_c(con, data, archive_out):
    """Section C: build the population archive and its index from the associations of B.1."""
    log("Section C: population archive")
    wanted = {r[0] for r in con.execute("SELECT DISTINCT skill_relative_path FROM locations WHERE skill_relative_path IS NOT NULL").fetchall()}
    n_skill_md = len(wanted)
    wanted |= {r[0] for r in con.execute("SELECT DISTINCT file_relative_path FROM associated "
                                         "WHERE file_status = 'OK' AND file_relative_path IS NOT NULL").fetchall()}
    log(f"C.1: {n_skill_md:,} SKILL.md files and {len(wanted) - n_skill_md:,} associated files to archive")
    index_rows = con.execute("""
        SELECT skill_id, repo, skill_path, commit_sha, skill_relative_path AS path_in_archive
        FROM locations ORDER BY skill_id, repo, skill_path""").fetchall()

    out_path = archive_out / "population_archive.tar.gz"
    gz, fh = compressor(out_path)
    out_tar = tarfile.open(fileobj=gz.stdin, mode="w|", format=tarfile.PAX_FORMAT)
    proc, src = open_archive(data / "files.tar.gz")
    copied = 0
    for member in src:
        if member.isfile() and member.name in wanted:
            out_tar.addfile(member, src.extractfile(member))
            copied += 1
            if copied % 250000 == 0:
                log(f"C.1: {copied:,} files copied")
    if proc.wait() != 0:
        sys.exit("error: decompression of files.tar.gz failed")

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["skill_id", "repo", "skill_path", "commit_sha", "path_in_archive"])
    w.writerows(index_rows)
    index = buf.getvalue().encode("utf-8")
    info = tarfile.TarInfo("population_index.csv")
    info.size = len(index)
    info.mtime = int(time.time())
    out_tar.addfile(info, io.BytesIO(index))
    (archive_out / "population_index.csv").write_bytes(index)

    out_tar.close()
    gz.stdin.close()
    if gz.wait() != 0:
        sys.exit("error: compression of population_archive.tar.gz failed")
    fh.close()
    log(f"C.1: {copied:,} of {len(wanted):,} files written to {out_path.name} "
        f"({out_path.stat().st_size / 1e9:.2f} GB); index of {len(index_rows):,} skill locations")


# Main
def main():
    """Run Sections A, B and C in order, beginning at --start-at."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, type=pathlib.Path,
                    help="directory with files.tar.gz, skills.csv, repo_metadata.csv and license_files.csv")
    ap.add_argument("--model", type=pathlib.Path, help="fastText lid.176.bin language identification model (Section A)")
    ap.add_argument("--out", required=True, type=pathlib.Path, help="directory for the preprocessing results")
    ap.add_argument("--archive-out", type=pathlib.Path, default=None,
                    help="directory for the population archive (default: population_archive next to the parent of --out)")
    ap.add_argument("--work", type=pathlib.Path, default=None, help="directory for intermediate files (default: --out)")
    ap.add_argument("--archived-status", type=pathlib.Path, default=None,
                    help="CSV with the archived status of the repositories (columns repo, archived), "
                         "produced by fetch_archived_status.py")
    ap.add_argument("--start-at", choices=["A", "B", "C"], default="A",
                    help="first section to run; the outputs of earlier sections are read from --out")
    ap.add_argument("--sample-size", type=int, default=384, help="number of skills in the validation sample")
    ap.add_argument("--seed", type=int, default=2027, help="random seed of the validation sample")
    args = ap.parse_args()

    archive_out = args.archive_out or args.out.resolve().parent.parent / "population_archive"
    work = args.work or args.out
    for d in (args.out, work, archive_out):
        d.mkdir(parents=True, exist_ok=True)

    if args.start_at == "A":
        if args.model is None and not (args.out / "skill_features.csv").exists():
            ap.error("--model is required to run Section A")
        if not section_a(args, work):
            log("Section A paused: run fetch_archived_status.py on the list above, then rerun with --archived-status")
            return
    elif not (args.out / "skill_locations.csv").exists():
        sys.exit(f"error: {args.out / 'skill_locations.csv'} not found; run Section A first")

    con = duckdb.connect(str(work / "associated_files.duckdb"))
    if args.start_at in ("A", "B"):
        log("Section B: associated files and license statements")
    b1_associate(con, args.data, args.out)
    if args.start_at in ("A", "B"):
        b2_detect(con, args.data, work)
        b3_skill_files(con, work, args.out)
        b4_sample(con, args.sample_size, args.seed)
        b5_package(con, args.data, args.out)
    section_c(con, args.data, archive_out)
    con.close()
    log(f"completed: results in {args.out}; population archive in {archive_out}")


if __name__ == "__main__":
    main()
