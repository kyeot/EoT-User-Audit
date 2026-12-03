#!/usr/bin/env python3
"""Tabulate commits per user across org repositories pushed to in the past N days."""
import argparse
import csv
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

API = "https://api.github.com"
MAIN_BRANCHES = ("main", "master")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def get(session, url, params=None):
    while True:
        r = session.get(url, params=params, timeout=60)
        if r.status_code in (403, 429):
            if "Retry-After" in r.headers:
                wait = int(r.headers["Retry-After"]) + 1
            elif r.headers.get("X-RateLimit-Remaining") == "0":
                wait = max(int(r.headers["X-RateLimit-Reset"]) - time.time(), 0) + 1
            else:
                return r
            log(f"Rate limited; sleeping {wait:.0f}s")
            time.sleep(wait)
            continue
        return r


def paginate(session, url, params=None):
    params = {"per_page": 100, **(params or {})}
    while url:
        r = get(session, url, params)
        r.raise_for_status()
        yield from r.json()
        url = r.links.get("next", {}).get("url")
        params = None


def recent_repos(session, org, since):
    # Sorted by last push (any branch), so stop at the first repo older than the cutoff.
    url = f"{API}/orgs/{org}/repos"
    for repo in paginate(session, url, {"type": "all", "sort": "pushed", "direction": "desc"}):
        pushed = repo.get("pushed_at")
        if not pushed or datetime.fromisoformat(pushed.replace("Z", "+00:00")) < since:
            return
        yield repo


def branches_to_scan(session, repo, main_only):
    if main_only:
        return list(MAIN_BRANCHES)
    url = f"{API}/repos/{repo['full_name']}/branches"
    return [b["name"] for b in paginate(session, url)]


def branch_commits(session, repo, branch, since):
    url = f"{API}/repos/{repo['full_name']}/commits"
    try:
        yield from paginate(session, url, {"sha": branch, "since": since.isoformat()})
    except requests.HTTPError as e:
        # 404: branch does not exist; 409: empty repository.
        if e.response.status_code not in (404, 409):
            raise


def commit_user(commit):
    login = (commit.get("author") or {}).get("login")
    if login:
        return login.lower()
    return (commit["commit"]["author"].get("email") or "unknown").lower()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--org", default=os.environ.get("GITHUB_ORG"), help="Organization name (or GITHUB_ORG)")
    p.add_argument("--days", type=int, default=365, help="Look-back window in days (default: 365)")
    p.add_argument("--main-only", action="store_true", help="Only count commits on main or master")
    p.add_argument("--output", default="user-commits.csv", help="CSV output path")
    args = p.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token or not args.org:
        p.error("An organization (--org) and a GITHUB_TOKEN or GH_TOKEN environment variable are required")

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })

    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    stats = {}

    members = {m["login"].lower() for m in paginate(session, f"{API}/orgs/{args.org}/members")}
    for m in members:
        stats[m] = {"commits": 0, "repos": set(), "last_commit": ""}

    for repo in recent_repos(session, args.org, since):
        seen = set()  # a commit reachable from several branches counts once
        for branch in branches_to_scan(session, repo, args.main_only):
            for c in branch_commits(session, repo, branch, since):
                if c["sha"] in seen:
                    continue
                seen.add(c["sha"])
                user = commit_user(c)
                s = stats.setdefault(user, {"commits": 0, "repos": set(), "last_commit": ""})
                s["commits"] += 1
                s["repos"].add(repo["name"])
                s["last_commit"] = max(s["last_commit"], c["commit"]["author"]["date"])
        log(f"{repo['full_name']}: {len(seen)} commits")

    rows = sorted(stats.items(), key=lambda kv: (-kv[1]["commits"], kv[0]))
    with open(args.output, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["user", "commits", "repos", "last_commit", "org_member"])
        for user, s in rows:
            w.writerow([user, s["commits"], len(s["repos"]), s["last_commit"], user in members])

    scope = "main/master" if args.main_only else "all branches"
    print(f"{args.org}: commits since {since:%Y-%m-%d} ({scope})")
    print(f"{'user':<40}{'commits':>8}{'repos':>7}  last_commit")
    for user, s in rows:
        print(f"{user:<40}{s['commits']:>8}{len(s['repos']):>7}  {s['last_commit']}")
    log(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
