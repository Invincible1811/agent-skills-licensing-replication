"""Rebuild the population archive from GitHub and verify every file against its Git blob hash.

The population archive (population_archive.tar.gz) holds the SKILL.md and the license-bearing files (LICENSE, README,
package manifests, REUSE files) of every skill location of the target population, at the commit recorded in the
GitSkills license-evidence view. This script downloads each file from GitHub at that commit, verifies it against the
recorded Git blob hash, and writes an archive with the same member names as the original. A file whose content does
not match its hash is not included.

Method
    Input. data/input/archive_manifest.csv lists every file of the archive: its name in the archive, repository,
    commit, path in the repository, Git blob hash and kind. data/input/population_index.csv is added to the archive
    unchanged.
    Download. Each file is read from https://raw.githubusercontent.com/<repository>/<commit>/<path>. Downloaded files
    are kept in OUT/_download/, so an interrupted run resumes where it stopped.
    Verification. The Git blob hash, SHA-1 of "blob <size>\\0" followed by the content, must equal the recorded hash.
    Archive. Verified files are written in the order of the manifest, with a fixed modification time.

Outputs
    OUT/population_archive.tar.gz, OUT/population_index.csv, OUT/rebuild_report.csv (status of every file)

Usage
    python preprocessing/rebuild_population_archive.py --manifest data/input/archive_manifest.csv \\
        --index data/input/population_index.csv --out population_archive

    --limit N processes the first N files only (for a test run).
"""
import argparse
import concurrent.futures
import csv
import hashlib
import io
import pathlib
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

RAW_URL = "https://raw.githubusercontent.com/{repo}/{commit}/{path}"
USER_AGENT = "skill-license-replication"


def git_blob_sha(content):
    """Git blob hash of a file content."""
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def download(row, folder, retries, timeout):
    """Download one file, verify it and keep it in the download folder. Returns (path_in_archive, status)."""
    target = folder / row["path_in_archive"]
    if target.exists() and git_blob_sha(target.read_bytes()) == row["blob_sha"]:
        return row["path_in_archive"], "ok"
    url = RAW_URL.format(repo=row["repo"], commit=row["commit_sha"], path=urllib.parse.quote(row["path"], safe="/"))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                content = response.read()
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return row["path_in_archive"], "not available"
            if attempt == retries:
                return row["path_in_archive"], f"error: HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == retries:
                return row["path_in_archive"], f"error: {type(e).__name__}"
        time.sleep(2 ** attempt)
    if git_blob_sha(content) != row["blob_sha"]:
        return row["path_in_archive"], "hash mismatch"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return row["path_in_archive"], "ok"


def write_archive(rows, status, folder, index, out):
    """Write the verified files and the population index into the archive."""
    path = out / "population_archive.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for row in rows:
            if status.get(row["path_in_archive"]) != "ok":
                continue
            content = (folder / row["path_in_archive"]).read_bytes()
            info = tarfile.TarInfo(row["path_in_archive"])
            info.size, info.mtime, info.mode = len(content), 0, 0o644
            tar.addfile(info, io.BytesIO(content))
        content = index.read_bytes()
        info = tarfile.TarInfo("population_index.csv")
        info.size, info.mtime, info.mode = len(content), 0, 0o644
        tar.addfile(info, io.BytesIO(content))
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--manifest", type=pathlib.Path, required=True, help="data/input/archive_manifest.csv")
    ap.add_argument("--index", type=pathlib.Path, required=True, help="data/input/population_index.csv")
    ap.add_argument("--out", type=pathlib.Path, required=True, help="output folder, e.g. population_archive")
    ap.add_argument("--workers", type=int, default=8, help="parallel downloads")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=60.0, help="seconds per request")
    ap.add_argument("--limit", type=int, default=None, help="process the first N files only")
    args = ap.parse_args()

    with open(args.manifest, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if args.limit:
        rows = rows[:args.limit]
    args.out.mkdir(parents=True, exist_ok=True)
    folder = args.out / "_download"
    print(f"{len(rows):,} files to rebuild with {args.workers} parallel downloads", flush=True)

    status, start = {}, time.time()
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        jobs = [pool.submit(download, row, folder, args.retries, args.timeout) for row in rows]
        for n, job in enumerate(concurrent.futures.as_completed(jobs), 1):
            name, result = job.result()
            status[name] = result
            if n % 5000 == 0 or n == len(rows):
                print(f"{n:,}/{len(rows):,} files processed ({time.time() - start:.0f} s)", flush=True)

    with open(args.out / "rebuild_report.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["path_in_archive", "repo", "commit_sha", "path", "blob_sha", "status"])
        for row in rows:
            w.writerow([row["path_in_archive"], row["repo"], row["commit_sha"], row["path"], row["blob_sha"],
                        status[row["path_in_archive"]]])
    path = write_archive(rows, status, folder, args.index, args.out)
    shutil.copyfile(args.index, args.out / "population_index.csv")

    counts = {}
    for s in status.values():
        counts[s] = counts.get(s, 0) + 1
    print("status of the files: " + ", ".join(f"{k} {v:,}" for k, v in sorted(counts.items())))
    print(f"wrote {path}; files that are not 'ok' are listed in {args.out / 'rebuild_report.csv'}")
    if counts.get("ok", 0) < len(rows):
        print("note: results computed on an incomplete archive can differ from the published results; the published "
              "license detection (licensing/results/license_detection/) covers every file", file=sys.stderr)


if __name__ == "__main__":
    main()
