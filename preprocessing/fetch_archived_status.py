"""Archived status of GitHub repositories, retrieved from the GitHub GraphQL API (field isArchived).

The status is retrieved at the time of execution. A repository that no longer exists or is not public is recorded
as unavailable. Repositories already present in --out are skipped, so that an interrupted run can be resumed.
Authentication uses the token of the GitHub CLI (gh auth login).

Output
    repo_archived_status.csv   columns repo, archived (true, false or unavailable), fetched_at_utc

Usage
    python preprocessing/fetch_archived_status.py \\
        --repos preprocessing/results/repositories_for_archived_check.csv --out data/repo_archived_status.csv
"""
import argparse
import csv
import datetime
import json
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request

API_URL = "https://api.github.com/graphql"
BATCH_SIZE = 100
MAX_ATTEMPTS = 6


def log(msg):
    """Write a time-stamped progress message to standard output."""
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def github_token():
    """Return the access token of the authenticated GitHub CLI."""
    result = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        sys.exit("error: no GitHub CLI token available; run 'gh auth login' first")
    return result.stdout.strip()


def build_query(repos):
    """Return a GraphQL query requesting the archived status of each repository under an alias r<i>."""
    parts = []
    for i, repo in enumerate(repos):
        owner, name = repo.split("/", 1)
        parts.append(f"r{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ isArchived }}")
    return "query { " + " ".join(parts) + " rateLimit { remaining resetAt } }"


def post(query, token):
    """Send one GraphQL request, retrying with exponential back-off on transient failures."""
    body = json.dumps({"query": query}).encode("utf-8")
    for attempt in range(MAX_ATTEMPTS):
        request = urllib.request.Request(API_URL, data=body, method="POST", headers={
            "Authorization": f"bearer {token}", "Content-Type": "application/json",
            "User-Agent": "archived-status-retrieval"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError) as exc:
            code = getattr(exc, "code", None)
            if code == 401:
                sys.exit("error: GitHub API authentication failed (HTTP 401); run 'gh auth login' again")
            wait = 2 ** attempt * 5
            log(f"request failed ({code or exc}); retrying in {wait} s")
            time.sleep(wait)
    sys.exit("error: GitHub API unreachable after repeated attempts")


def fetch_batch(repos, token):
    """Return {repo: status} for one batch; a batch with an invalid name is queried repository by repository."""
    payload = post(build_query(repos), token)
    data = payload.get("data")
    if data is None:
        if len(repos) == 1:
            return {repos[0]: "unavailable"}
        status = {}
        for repo in repos:
            status.update(fetch_batch([repo], token))
        return status
    rate = data.get("rateLimit") or {}
    if rate.get("remaining", 1) < 50:
        reset = datetime.datetime.fromisoformat(rate["resetAt"].replace("Z", "+00:00"))
        wait = max(0, (reset - datetime.datetime.now(datetime.timezone.utc)).total_seconds()) + 5
        log(f"rate limit nearly exhausted; waiting {wait:.0f} s")
        time.sleep(wait)
    return {repo: ("unavailable" if data.get(f"r{i}") is None else str(data[f"r{i}"]["isArchived"]).lower())
            for i, repo in enumerate(repos)}


def main():
    """Retrieve the archived status of every listed repository and append it to --out."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repos", required=True, type=pathlib.Path, help="CSV with a column repo (owner/name)")
    ap.add_argument("--out", required=True, type=pathlib.Path, help="output CSV (appended when it exists)")
    args = ap.parse_args()

    with open(args.repos, newline="", encoding="utf-8") as fh:
        repos = list(dict.fromkeys(row["repo"] for row in csv.DictReader(fh) if "/" in (row.get("repo") or "")))
    done = set()
    if args.out.exists():
        with open(args.out, newline="", encoding="utf-8") as fh:
            done = {row["repo"] for row in csv.DictReader(fh)}
    todo = [r for r in repos if r not in done]
    log(f"{len(repos):,} repositories listed; {len(done):,} already retrieved; {len(todo):,} to query")

    token = github_token()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    new_file = not args.out.exists()
    counts = {"true": 0, "false": 0, "unavailable": 0}
    with open(args.out, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new_file:
            w.writerow(["repo", "archived", "fetched_at_utc"])
        for start in range(0, len(todo), BATCH_SIZE):
            batch = todo[start:start + BATCH_SIZE]
            status = fetch_batch(batch, token)
            stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
            for repo in batch:
                w.writerow([repo, status[repo], stamp])
                counts[status[repo]] += 1
            fh.flush()
            if (start // BATCH_SIZE + 1) % 20 == 0:
                log(f"{start + len(batch):,} of {len(todo):,} repositories queried")
    log(f"completed: {counts['true']:,} archived, {counts['false']:,} not archived, "
        f"{counts['unavailable']:,} unavailable; results in {args.out}")


if __name__ == "__main__":
    main()
