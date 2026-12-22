#!/usr/bin/env python3
"""Generate a compact SVG snapshot of human participation across Tau Ceti.

A participant is a human GitHub account that has opened a pull request or issue,
participated in one of those conversations (including reviews), or authored a
default-branch commit in any of the four project repositories.

The PR/issue participant connections avoid downloading every individual comment, but
the largest repository has too many conversations to scan in one build. With --state,
a scan that is stopped goes on from its last page in the next run, and once it has reached
the end, later runs read only the conversations updated since. Pure stdlib; `gh` supplies
authenticated GitHub access. Cross-repository queries rely on all four repositories
remaining public.
"""

import argparse
import datetime as dt
import html
import json
import os
import subprocess
import sys
import time

from chart_style import BAR_BG, MUTED, PALETTE, TEXT, base_css, card_rect, css_px

REPOSITORIES = [
    ("TauCetiProject/TauCeti", "TauCeti", PALETTE[1]),
    ("TauCetiProject/TauCetiRoadmap", "TauCetiRoadmap", PALETTE[0]),
    ("TauCetiProject/TauCetiWorker", "TauCetiWorker", PALETTE[2]),
    ("TauCetiProject/TauCetiReview", "TauCetiReview", PALETTE[4]),
]

# Some GitHub Apps surface through GraphQL as User nodes or without their REST
# `[bot]` suffix. Keep the project-specific aliases explicit; the generic suffix
# check below handles conventional bot accounts.
AUTOMATION_LOGINS = {
    "claude",
    "copilot",
    "copilot-pull-request-reviewer",
    "dependabot",
    "github-actions",
    "tau-ceti-claim-bot",
    "tau-ceti-roadmap-sync",
    "tauceti-review-bot",
    "web-flow",
}


def canonical_human(login: str | None) -> str | None:
    """Return a case-insensitive identity, or None for known automation."""
    if not login:
        return None
    actor = login.casefold()
    unsuffixed = actor.removesuffix("[bot]")
    if actor.endswith("[bot]") or unsuffixed in AUTOMATION_LOGINS:
        return None
    return actor


def gh_json(*args: str):
    """Run one read-only gh query, retrying transient API/transport failures."""
    for attempt in range(3):
        try:
            out = subprocess.run(
                ["gh", *args],
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                timeout=120,
            ).stdout
            return json.loads(out)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
            if attempt == 2:
                raise
            delay = 2 ** attempt
            print(f"GitHub query failed; retrying in {delay}s", file=sys.stderr)
            time.sleep(delay)


# Conversations per GraphQL page, largest first; a page that keeps failing is retried smaller.
PAGE_SIZES = (100, 50, 25, 10)
# After this many good pages, try the next larger size again: one heavy page should not slow the rest.
GOOD_PAGES_TO_GROW = 20
# Read again this far behind the start of the last scan, for an update GitHub indexed late.
OVERLAP = dt.timedelta(hours=1)


def connection_query(field: str, updated: bool = False) -> str:
    if field == "pullRequests":
        states = "[OPEN, CLOSED, MERGED]"
    elif field == "issues":
        states = "[OPEN, CLOSED]"
    else:
        raise ValueError(f"unsupported connection: {field}")
    order = "UPDATED_AT, direction: DESC" if updated else "CREATED_AT, direction: ASC"
    return f"""
query($owner: String!, $name: String!, $cursor: String, $first: Int!) {{
  repository(owner: $owner, name: $name) {{
    {field}(
      first: $first,
      after: $cursor,
      states: {states},
      orderBy: {{field: {order}}}
    ) {{
      nodes {{
        number
        updatedAt
        author {{ login }}
        participants(first: 100) {{
          nodes {{ login }}
          pageInfo {{ hasNextPage }}
        }}
      }}
      pageInfo {{ hasNextPage endCursor }}
    }}
  }}
}}
"""


def actors_from_page(page: dict, field: str, repo: str) -> tuple[set[str], bool, str | None]:
    """Extract human actors and outer pagination state from one GraphQL page."""
    connection = page["data"]["repository"][field]
    people: set[str] = set()
    for item in connection["nodes"]:
        participants = item["participants"]
        if participants["pageInfo"]["hasNextPage"]:
            raise RuntimeError(
                f"{repo} {field} #{item['number']} has more than 100 participants; "
                "refusing to undercount"
            )
        logins = [item.get("author", {}).get("login") if item.get("author") else None]
        logins.extend(actor.get("login") for actor in participants["nodes"])
        people.update(actor for login in logins if (actor := canonical_human(login)))
    info = connection["pageInfo"]
    return people, info["hasNextPage"], info.get("endCursor")


def scan(repo: str, field: str, cursor: str | None = None, updated: bool = False):
    """Yield (page, people, next cursor) from `cursor` on; the last page's next cursor is None."""
    owner, name = repo.split("/", 1)
    query = connection_query(field, updated)
    size, good = PAGE_SIZES[0], 0
    while True:
        args = [
            "api", "graphql",
            "-f", f"query={query}",
            "-f", f"owner={owner}",
            "-f", f"name={name}",
            "-F", f"first={size}",
        ]
        if cursor is not None:
            args.extend(["-f", f"cursor={cursor}"])
        try:
            page = gh_json(*args)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
            # A page of 100 conversations with up to 100 participants each is heavy enough for
            # GitHub to answer HTTP 502 repeatedly; every retry of the same page then fails the
            # whole scan. Ask for fewer conversations from the same cursor instead.
            smaller = [s for s in PAGE_SIZES if s < size]
            if not smaller:
                raise
            size, good = smaller[0], 0
            print(f"{repo} {field}: retrying from the same cursor with pages of {size}",
                  file=sys.stderr)
            continue
        good += 1
        if good >= GOOD_PAGES_TO_GROW and size < PAGE_SIZES[0]:
            size, good = min(s for s in PAGE_SIZES if s > size), 0
        found, has_next, cursor = actors_from_page(page, field, repo)
        if has_next and not cursor:
            raise RuntimeError(f"{repo} {field} pagination had no end cursor")
        yield page, found, cursor if has_next else None
        if not has_next:
            return


def fetch_connection(repo: str, field: str, state: dict | None = None, save=lambda: None) -> set[str]:
    """Everyone in the repository's conversations of one kind.

    `state` holds what earlier runs found, and is brought up to date: "people"; "cursor" and
    "started" while the first scan is unfinished, saved after each page; and then "since", the
    start of the last finished scan. Someone who once took part stays counted.
    """
    state = {} if state is None else state
    people = set(state.get("people", []))
    now = dt.datetime.now(dt.timezone.utc)
    if state.get("since"):
        oldest = dt.datetime.fromisoformat(state["since"]) - OVERLAP
        for page, found, _ in scan(repo, field, updated=True):
            people |= found
            times = [item["updatedAt"] for item in page["data"]["repository"][field]["nodes"]]
            if times and dt.datetime.fromisoformat(min(times).replace("Z", "+00:00")) < oldest:
                break
        state.update(people=sorted(people), since=now.isoformat())
    else:
        state.setdefault("started", now.isoformat())
        for _, found, cursor in scan(repo, field, state.get("cursor")):
            people |= found
            state["people"] = sorted(people)
            if cursor:
                state["cursor"] = cursor
                save()
        state["since"] = state.pop("started")
        state.pop("cursor", None)
    save()
    return people


def fetch_contributors(repo: str) -> set[str]:
    """Fetch linked default-branch commit authors.

    Anonymous email identities cannot be deduplicated against linked accounts or
    across repositories, so counting them would make the headline less accurate.
    """
    pages = gh_json(
        "api", "--paginate", "--slurp",
        f"repos/{repo}/contributors?per_page=100",
    )
    people: set[str] = set()
    for page in pages:
        for contributor in page:
            actor = canonical_human(contributor.get("login"))
            if actor is not None:
                people.add(actor)
    return people


def load_state(path: str | None) -> dict:
    """What earlier runs found, or nothing if there is no such file or it cannot be read."""
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as state_file:
            state = json.load(state_file)
        if not isinstance(state, dict):
            raise ValueError("not an object")
        return state
    except (OSError, ValueError) as exc:
        print(f"ignoring unreadable state {path}: {exc}", file=sys.stderr)
        return {}


def fetch_all(state_path: str | None = None) -> dict[str, set[str]]:
    state = load_state(state_path)

    def save() -> None:
        if state_path:  # a run can be stopped at any point, so never leave half a file
            with open(state_path + ".tmp", "w", encoding="utf-8") as out:
                json.dump(state, out)
            os.replace(state_path + ".tmp", state_path)

    result = {}
    for repo, _, _ in REPOSITORIES:
        kept = state.setdefault(repo, {})
        result[repo] = (
            fetch_connection(repo, "pullRequests", kept.setdefault("pullRequests", {}), save)
            | fetch_connection(repo, "issues", kept.setdefault("issues", {}), save)
            | fetch_contributors(repo)
        )
    return result


def load_data(path: str) -> tuple[dict[str, set[str]], str | None]:
    with open(path, encoding="utf-8") as data_file:
        raw = json.load(data_file)
    if "repositories" in raw:
        generated = raw.get("generatedAt")
        raw = raw["repositories"]
    else:
        generated = None
    expected = {repo for repo, _, _ in REPOSITORIES}
    if set(raw) != expected:
        raise ValueError(f"data repositories must be exactly: {', '.join(sorted(expected))}")
    return {
        repo: {actor for login in logins if (actor := canonical_human(login))}
        for repo, logins in raw.items()
    }, generated


def dump_data(path: str, people: dict[str, set[str]], generated: str) -> None:
    with open(path, "w", encoding="utf-8") as out:
        json.dump({
            "generatedAt": generated,
            "repositories": {
                repo: sorted(people[repo])
                for repo, _, _ in REPOSITORIES
            },
        }, out, indent=2)
        out.write("\n")


def render(people: dict[str, set[str]], title: str, out: str, as_of: str) -> int:
    total_people = set().union(*people.values())
    total = len(total_people)
    counts = {repo: len(people[repo]) for repo, _, _ in REPOSITORIES}
    scale = max(total, 1)

    W, H = 980, 430
    L, R, T = 245, 70, 132
    pw = W - L - R
    bar_h, gap = 42, 18

    bars = []
    for i, (repo, label, color) in enumerate(REPOSITORIES):
        count = counts[repo]
        y = T + i * (bar_h + gap)
        width = pw * count / scale
        bars.extend([
            f'<text class="label" x="{L-18}" y="{y+27}">{html.escape(label)}</text>',
            f'<rect x="{L}" y="{y}" width="{pw}" height="{bar_h}" rx="8" fill="{BAR_BG}"/>',
            f'<rect x="{L}" y="{y}" width="{width:.1f}" height="{bar_h}" rx="8" fill="{color}"/>',
            f'<text class="count" x="{L+width+12:.1f}" y="{y+27}">{count}</text>',
        ])

    safe_as_of = html.escape(as_of)
    subtitle = f"{total} people across {len(REPOSITORIES)} repositories as of {as_of}"
    breakdown = ", ".join(
        f"{label}: {counts[repo]}"
        for repo, label, _ in REPOSITORIES
    )
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}"
     role="img" aria-labelledby="participation-title participation-description">
  <title id="participation-title">{html.escape(title)}: {html.escape(subtitle)}</title>
  <desc id="participation-description">{html.escape(breakdown)}. People active in several repositories are counted in each bar.</desc>
  <style>
    {base_css(W)}
    .total{{fill:{TEXT};font-size:{css_px(W, 42)};font-weight:700}}
    .label{{fill:{TEXT};font-size:{css_px(W, 15)};text-anchor:end}}
    .count{{fill:{TEXT};font-size:{css_px(W, 16)};font-weight:650}}
    .note{{fill:{MUTED};font-size:{css_px(W, 12.5)}}}
  </style>
  {card_rect(W, H)}
  <text class="title" x="50" y="36">{html.escape(title)}</text>
  <text class="total" x="50" y="91">{total}</text>
  <text class="subtitle" x="112" y="86">unique people · {safe_as_of}</text>
  {''.join(bars)}
  <text class="note" x="50" y="{H-30}">
    Opened a PR/issue, commented or reviewed, or authored a default-branch commit. Multi-repo participants appear in each bar.
  </text>
</svg>
'''
    with open(out, "w", encoding="utf-8") as svg_file:
        svg_file.write(svg)
    return total


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", help="offline JSON snapshot; otherwise query GitHub with gh")
    ap.add_argument("--dump-data", help="write the fetched, filtered actor snapshot as JSON")
    ap.add_argument("--state", help="keep what was found in this file, and read only what is new since")
    ap.add_argument("--title", default="Tau Ceti — human participation")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    try:
        if args.data:
            people, generated = load_data(args.data)
            as_of = generated or today
        else:
            people = fetch_all(args.state)
            as_of = today
        if args.dump_data:
            dump_data(args.dump_data, people, as_of)
        total = render(people, args.title, args.out, as_of)
    except (RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"participant graph generation failed: {exc}")

    detail = ", ".join(
        f"{label}={len(people[repo])}"
        for repo, label, _ in REPOSITORIES
    )
    print(f"wrote {args.out}: {total} unique people ({detail})")
