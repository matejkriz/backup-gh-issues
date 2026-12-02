#!/usr/bin/env python3
"""Back up GitHub issues and pull requests of a repository into compact, restorable JSON.

Usage:
  GH_TOKEN=... python3 backup-issues.py [--repo owner/name] [--kind all|issues|pulls]
                                        [--state OPEN|CLOSED|ALL] [--out DIR] [--no-patches]
  python3 backup-issues.py --compact-only SNAPSHOT_DIR   # convert an older raw issue snapshot in place

Writes DIR/<timestamp>/ with:
  issues.json    - JSON array, one issue per line, with body, comments, labels, assignees, milestone,
                   issue type, parent/sub-issues, reactions, linked PRs, timeline events and
                   Project v2 field values
  pulls.json     - JSON array, one pull request per line, with the same common data plus branches,
                   merge base, commits, reviews, review threads with code comments, requested
                   reviewers, closing issues, check status and a pointer to its patch file
  patches/N.patch - `git format-patch` mbox of pull request N (apply with `git am` on its mergeBase)
  meta.json      - repository labels, milestones, issue types and Project v2 field definitions
                   (needed to recreate labels/milestones/project fields on restore) and format notes
  errors.json    - partial errors (e.g. projects the token cannot read, patches GitHub refuses), if any

Compact format conventions (also stored in meta.json under "format"):
  - Keys whose value is null, false, "", [] or {} are omitted; a missing key means that default.
  - Users are login strings, teams are "org/team-slug"; labels, issue type and milestone are names
    (details in meta.json).
  - "reactions" maps reaction content to count and lists only non-zero counts.
  - References to issues/PRs are "#123" in the same repository, "owner/repo#123" elsewhere.
  - Issue URL is https://github.com/<repository>/issues/<number>, pull request URL
    https://github.com/<repository>/pull/<number>; a comment URL adds #issuecomment-<comment id>,
    a review #pullrequestreview-<review id>, a review thread comment #discussion_r<comment id>.
  - Comment "updatedAt" is omitted when equal to "createdAt".
  - "projects" maps project title to its field values; built-in fields that mirror the issue
    (Title, Labels, Assignees, Milestone, Repository, linked PRs, ...) are left out.
    "inaccessibleProjectItems" counts project items the token could not read.
  - Review thread comments are in reply order; "diffHunk" is stored once per thread; a comment's
    "review" is the id of the review it was submitted with.
  - Commits are listed oldest first with oid, headline, author and date; full messages and code
    are in the patch file. Patches made by GitHub do not contain binary file contents.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API = "https://api.github.com"
TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
ERRORS = []

REACTIONS = "reactionGroups { content reactors { totalCount } }"
ACTOR = "{ login }"
REF = "url title state"  # url is turned into a "#123" / "owner/repo#123" reference
REVIEWER = "{ ... on User { login } ... on Bot { login } ... on Mannequin { login } ... on Team { combinedSlug } }"
ASSIGNEE = "{ ... on User { login } ... on Bot { login } ... on Mannequin { login } }"
REF_TARGET = "{ ... on Issue { url } ... on PullRequest { url } }"

COMMENT_FIELDS = f"""
  databaseId author {ACTOR} authorAssociation body createdAt updatedAt lastEditedAt
  editor {ACTOR} isMinimized minimizedReason {REACTIONS}
"""

FIELD_NAME = "field { ... on ProjectV2FieldCommon { name dataType } }"
# Only value types that carry project-specific data; label/user/milestone/repository/PR values
# mirror the issue itself.
PROJECT_ITEM_FIELDS = f"""
  isArchived
  project {{ id title }}
  fieldValues(first: 30) {{ totalCount nodes {{
    ... on ProjectV2ItemFieldTextValue {{ text {FIELD_NAME} }}
    ... on ProjectV2ItemFieldNumberValue {{ number {FIELD_NAME} }}
    ... on ProjectV2ItemFieldDateValue {{ date {FIELD_NAME} }}
    ... on ProjectV2ItemFieldSingleSelectValue {{ name {FIELD_NAME} }}
    ... on ProjectV2ItemFieldIterationValue {{ title {FIELD_NAME} }}
  }} }}
"""
# Built-in project fields that duplicate issue data.
MIRRORED_FIELD_TYPES = {
    "TITLE", "LABELS", "ASSIGNEES", "MILESTONE", "REPOSITORY", "LINKED_PULL_REQUESTS",
    "REVIEWERS", "TRACKS", "TRACKED_BY", "PARENT_ISSUE", "SUB_ISSUES_PROGRESS", "ISSUE_TYPE",
}

# Timeline events shared by issues and pull requests: (enum value, fragment).
COMMON_EVENTS = [
    ("CROSS_REFERENCED_EVENT", f"""CrossReferencedEvent {{ createdAt actor {ACTOR} willCloseTarget
        source {{ __typename ... on Issue {{ url title }} ... on PullRequest {{ url title }} }} }}"""),
    ("REFERENCED_EVENT", f"ReferencedEvent {{ createdAt actor {ACTOR} commit {{ oid }} commitRepository {{ nameWithOwner }} }}"),
    ("CONNECTED_EVENT", f"ConnectedEvent {{ createdAt actor {ACTOR} subject {REF_TARGET} }}"),
    ("DISCONNECTED_EVENT", f"DisconnectedEvent {{ createdAt actor {ACTOR} subject {REF_TARGET} }}"),
    ("LABELED_EVENT", f"LabeledEvent {{ createdAt actor {ACTOR} label {{ name }} }}"),
    ("UNLABELED_EVENT", f"UnlabeledEvent {{ createdAt actor {ACTOR} label {{ name }} }}"),
    ("ASSIGNED_EVENT", f"AssignedEvent {{ createdAt actor {ACTOR} assignee {ASSIGNEE} }}"),
    ("UNASSIGNED_EVENT", f"UnassignedEvent {{ createdAt actor {ACTOR} assignee {ASSIGNEE} }}"),
    ("MILESTONED_EVENT", f"MilestonedEvent {{ createdAt actor {ACTOR} milestoneTitle }}"),
    ("DEMILESTONED_EVENT", f"DemilestonedEvent {{ createdAt actor {ACTOR} milestoneTitle }}"),
    ("RENAMED_TITLE_EVENT", f"RenamedTitleEvent {{ createdAt actor {ACTOR} previousTitle currentTitle }}"),
    ("CLOSED_EVENT", f"ClosedEvent {{ createdAt actor {ACTOR} stateReason }}"),
    ("REOPENED_EVENT", f"ReopenedEvent {{ createdAt actor {ACTOR} }}"),
    ("MARKED_AS_DUPLICATE_EVENT", f"MarkedAsDuplicateEvent {{ createdAt actor {ACTOR} canonical {REF_TARGET} }}"),
    ("LOCKED_EVENT", f"LockedEvent {{ createdAt actor {ACTOR} lockReason }}"),
]
ISSUE_EVENTS = COMMON_EVENTS + [
    ("TRANSFERRED_EVENT", f"TransferredEvent {{ createdAt actor {ACTOR} fromRepository {{ nameWithOwner }} }}"),
    ("PINNED_EVENT", f"PinnedEvent {{ createdAt actor {ACTOR} }}"),
    ("SUB_ISSUE_ADDED_EVENT", f"SubIssueAddedEvent {{ createdAt actor {ACTOR} subIssue {{ url }} }}"),
    ("SUB_ISSUE_REMOVED_EVENT", f"SubIssueRemovedEvent {{ createdAt actor {ACTOR} subIssue {{ url }} }}"),
    ("PARENT_ISSUE_ADDED_EVENT", f"ParentIssueAddedEvent {{ createdAt actor {ACTOR} parent {{ url }} }}"),
    ("PARENT_ISSUE_REMOVED_EVENT", f"ParentIssueRemovedEvent {{ createdAt actor {ACTOR} parent {{ url }} }}"),
    ("ISSUE_TYPE_ADDED_EVENT", f"IssueTypeAddedEvent {{ createdAt actor {ACTOR} issueType {{ name }} }}"),
    ("ISSUE_TYPE_CHANGED_EVENT", f"IssueTypeChangedEvent {{ createdAt actor {ACTOR} issueType {{ name }} prevIssueType {{ name }} }}"),
    ("ISSUE_TYPE_REMOVED_EVENT", f"IssueTypeRemovedEvent {{ createdAt actor {ACTOR} issueType {{ name }} }}"),
]
PULL_EVENTS = COMMON_EVENTS + [
    ("READY_FOR_REVIEW_EVENT", f"ReadyForReviewEvent {{ createdAt actor {ACTOR} }}"),
    ("CONVERT_TO_DRAFT_EVENT", f"ConvertToDraftEvent {{ createdAt actor {ACTOR} }}"),
    ("REVIEW_REQUESTED_EVENT", f"ReviewRequestedEvent {{ createdAt actor {ACTOR} requestedReviewer {REVIEWER} }}"),
    ("REVIEW_REQUEST_REMOVED_EVENT", f"ReviewRequestRemovedEvent {{ createdAt actor {ACTOR} requestedReviewer {REVIEWER} }}"),
    ("REVIEW_DISMISSED_EVENT", f"ReviewDismissedEvent {{ createdAt actor {ACTOR} dismissalMessage previousReviewState review {{ databaseId }} }}"),
    ("HEAD_REF_FORCE_PUSHED_EVENT", f"HeadRefForcePushedEvent {{ createdAt actor {ACTOR} beforeCommit {{ oid }} afterCommit {{ oid }} }}"),
    ("BASE_REF_CHANGED_EVENT", f"BaseRefChangedEvent {{ createdAt actor {ACTOR} previousRefName currentRefName }}"),
    ("BASE_REF_FORCE_PUSHED_EVENT", f"BaseRefForcePushedEvent {{ createdAt actor {ACTOR} beforeCommit {{ oid }} afterCommit {{ oid }} }}"),
    ("AUTO_MERGE_ENABLED_EVENT", f"AutoMergeEnabledEvent {{ createdAt actor {ACTOR} }}"),
    ("AUTO_MERGE_DISABLED_EVENT", f"AutoMergeDisabledEvent {{ createdAt actor {ACTOR} reason }}"),
    ("HEAD_REF_DELETED_EVENT", f"HeadRefDeletedEvent {{ createdAt actor {ACTOR} headRefName }}"),
    ("HEAD_REF_RESTORED_EVENT", f"HeadRefRestoredEvent {{ createdAt actor {ACTOR} }}"),
]


def timeline(events):
    types = ", ".join(e for e, _ in events)
    fields = "__typename " + " ".join(f"... on {f}" for _, f in events)
    return (f"first: 40, itemTypes: [{types}]", fields)


PAGE_INFO = "pageInfo { hasNextPage endCursor } totalCount"

# Nested connections that may need extra pages: name -> (connection args, node fields).
# Page sizes are kept small because GraphQL cost grows with the requested `first` values;
# rarely needed extra pages are fetched per node.
COMMON_NESTED = {
    "comments": ("first: 40", COMMENT_FIELDS),
    "labels": ("first: 30", "name"),
    "assignees": ("first: 10", "login"),
    "projectItems": ("first: 5, includeArchived: true", PROJECT_ITEM_FIELDS),
}
ISSUE_NESTED = {
    **COMMON_NESTED,
    "subIssues": ("first: 30", REF),
    "timelineItems": timeline(ISSUE_EVENTS),
    "closedByPullRequestsReferences": ("first: 10, includeClosedPrs: true", REF),
}
THREAD_COMMENT_FIELDS = f"""
  databaseId author {ACTOR} authorAssociation body createdAt updatedAt lastEditedAt editor {ACTOR}
  isMinimized minimizedReason {REACTIONS} diffHunk commit {{ oid }} originalCommit {{ oid }}
  pullRequestReview {{ databaseId }}
"""
THREAD_NESTED = {"comments": ("first: 10", THREAD_COMMENT_FIELDS)}
PULL_NESTED = {
    **COMMON_NESTED,
    "timelineItems": timeline(PULL_EVENTS),
    "closingIssuesReferences": ("first: 10", REF),
    "reviewRequests": ("first: 10", f"requestedReviewer {REVIEWER}"),
    "reviews": ("first: 20", f"""databaseId author {ACTOR} authorAssociation state body submittedAt
        commit {{ oid }} {REACTIONS}"""),
    "reviewThreads": ("first: 20", f"""id isResolved isOutdated path line startLine originalLine
        originalStartLine diffSide startDiffSide subjectType resolvedBy {ACTOR}
        {{THREAD_COMMENTS}}"""),
    "commits": ("first: 30", "commit { oid messageHeadline authoredDate parents { totalCount } author { name user { login } } }"),
}


def connection(name, args, fields, after=None):
    if after:
        args = f'{args}, after: "{after}"'
    return f"{name}({args}) {{ {PAGE_INFO} nodes {{ {fields} }} }}"


# Review threads embed a paginated comments connection.
PULL_NESTED["reviewThreads"] = (
    PULL_NESTED["reviewThreads"][0],
    PULL_NESTED["reviewThreads"][1].replace("{THREAD_COMMENTS}", connection("comments", *THREAD_NESTED["comments"])),
)

COMMON_FIELDS = f"""
  id number title body state createdAt updatedAt closedAt
  locked activeLockReason author {ACTOR} authorAssociation editor {ACTOR} lastEditedAt
  milestone {{ title }}
  {REACTIONS}
"""
ISSUE_FIELDS = f"""{COMMON_FIELDS}
  stateReason issueType {{ name }} parent {{ {REF} }}
  {" ".join(connection(n, a, f) for n, (a, f) in ISSUE_NESTED.items())}
"""
PULL_FIELDS = f"""{COMMON_FIELDS}
  isDraft mergedAt baseRefName baseRefOid headRefName headRefOid isCrossRepository
  headRepository {{ nameWithOwner }} maintainerCanModify mergeable reviewDecision
  additions deletions changedFiles
  autoMergeRequest {{ mergeMethod enabledAt enabledBy {ACTOR} }}
  firstCommit: commits(first: 1) {{ nodes {{ commit {{ parents(first: 2) {{ nodes {{ oid }} }} }} }} }}
  lastCommit: commits(last: 1) {{ nodes {{ commit {{ statusCheckRollup {{ state }} }} }} }}
  {" ".join(connection(n, a, f) for n, (a, f) in PULL_NESTED.items())}
"""


def request(url, data=None, accept="application/json", retries=20):
    """Authenticated request with retries on rate limits and transient errors. Returns bytes."""
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers={
            "Authorization": f"bearer {TOKEN}",
            "Content-Type": "application/json",
            "Accept": accept,
            "User-Agent": "issue-backup-script",
            # sub-issues and issue types are behind preview headers on some API versions
            "GraphQL-Features": "sub_issues,issue_types",
        })
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code in (403, 429) and "rate limit" in body.lower():
                reset = int(e.headers.get("x-ratelimit-reset", time.time() + 60))
                wait = max(reset - time.time(), 10)
                print(f"rate limited, sleeping {wait:.0f}s", file=sys.stderr)
                time.sleep(wait)
                continue
            if e.code >= 500 and attempt < retries - 1:
                time.sleep(min(2 ** attempt, 60))
                continue
            raise urllib.error.HTTPError(e.url, e.code, body[:500], e.headers, None)
        except (urllib.error.URLError, TimeoutError):
            if attempt < retries - 1:
                time.sleep(min(2 ** attempt, 60))
                continue
            raise
    raise SystemExit("too many retries")


def gql(query, variables=None, retries=20):
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()
    for attempt in range(retries):
        try:
            data = json.loads(request(f"{API}/graphql", payload))
        except urllib.error.HTTPError as e:
            raise SystemExit(f"HTTP {e.code}: {e.msg}")
        if data.get("errors"):
            if any(x.get("type") == "RATE_LIMITED" for x in data["errors"]):
                print("GraphQL rate limit hit, sleeping 5 min", file=sys.stderr)
                time.sleep(300)
                continue
            if data.get("data") is None:
                # whole query failed; retry transient errors, otherwise abort
                transient = ("timeout", "something went wrong")
                if attempt < retries - 1 and any(t in str(x).lower() for x in data["errors"] for t in transient):
                    time.sleep(min(2 ** attempt, 60))
                    continue
                raise SystemExit(json.dumps(data["errors"], indent=2))
            ERRORS.extend(data["errors"])
        return data["data"]
    raise SystemExit("too many retries")


def complete_nested(node, nested, typename, label):
    """Fetch remaining pages of nested connections of `node` and flatten them to plain lists."""
    for name, (args, fields) in nested.items():
        conn = node.get(name)
        if conn is None:
            continue
        nodes = list(conn["nodes"])
        page = conn["pageInfo"]
        while page["hasNextPage"]:
            q = f'query($id: ID!) {{ node(id: $id) {{ ... on {typename} {{ {connection(name, args, fields, page["endCursor"])} }} }} }}'
            more = gql(q, {"id": node["id"]})["node"][name]
            nodes.extend(more["nodes"])
            page = more["pageInfo"]
        node[name] = nodes
    for item in node.get("projectItems") or []:
        fv = item and item.get("fieldValues")
        if isinstance(fv, dict):
            if fv["totalCount"] > len(fv["nodes"]):
                ERRORS.append({"message": f"{label}: project item has more than 30 field values"})
            item["fieldValues"] = fv["nodes"]
    for thread in node.get("reviewThreads") or []:
        complete_nested(thread, THREAD_NESTED, "PullRequestReviewThread", label)
    return node


# ---------------------------------------------------------------------------
# Compaction: turns raw GraphQL nodes into the compact format described above.
# It also accepts snapshots written by the first (raw) version of this script.
# ---------------------------------------------------------------------------

URL_RE = re.compile(r"https://github\.com/([^/]+/[^/]+)/(?:issues|pull)/(\d+)")


def prune(value):
    """Recursively drop null, false, "", [] and {} values.

    Children of "projects" are kept even when empty: {"Firmware": {}} records project membership.
    """
    if isinstance(value, dict):
        out = {k: ({pk: prune(pv) for pk, pv in v.items()} if k == "projects" and isinstance(v, dict) else prune(v))
               for k, v in value.items()}
        return {k: v for k, v in out.items() if v not in (None, False, "", [], {})}
    if isinstance(value, list):
        return [prune(v) for v in value]
    return value


class Compactor:
    def __init__(self, repo):
        self.repo = repo

    def ref(self, node):
        """Issue/PR reference as "#123" or "owner/repo#123"."""
        if not node:
            return None
        m = URL_RE.match(node.get("url") or "")
        if m:
            repo, number = m.group(1), m.group(2)
        else:
            repo = (node.get("repository") or {}).get("nameWithOwner", self.repo)
            number = node.get("number")
        return f"#{number}" if repo == self.repo else f"{repo}#{number}"

    def ref_obj(self, node):
        if not node:
            return None
        return {"ref": self.ref(node), "title": node.get("title"), "state": node.get("state")}

    @staticmethod
    def login(node):
        node = node or {}
        return node.get("login") or node.get("combinedSlug")

    @staticmethod
    def oid(node):
        return (node or {}).get("oid")

    @staticmethod
    def reactions(groups):
        return {g["content"]: g["reactors"]["totalCount"] for g in groups or [] if g["reactors"]["totalCount"]}

    def comment(self, c):
        return {
            "id": c.get("databaseId"),
            "author": self.login(c.get("author")),
            "authorAssociation": c.get("authorAssociation"),
            "createdAt": c.get("createdAt"),
            "updatedAt": c.get("updatedAt") if c.get("updatedAt") != c.get("createdAt") else None,
            "lastEditedAt": c.get("lastEditedAt"),
            "editor": self.login(c.get("editor")),
            "minimized": (c.get("minimizedReason") or "true") if c.get("isMinimized") else None,
            "reactions": self.reactions(c.get("reactionGroups")),
            "body": c.get("body"),
        }

    def event(self, e):
        out = {"type": e["__typename"].removesuffix("Event"), "createdAt": e.get("createdAt"),
               "actor": self.login(e.get("actor"))}
        for k, v in e.items():
            if k in ("__typename", "createdAt", "actor"):
                continue
            if k == "source":
                v = {"ref": self.ref(v), "kind": v.get("__typename"), "title": v.get("title")} if v else None
            elif isinstance(v, dict) and "url" in v:
                v = self.ref(v)
            elif isinstance(v, dict) and len(v) == 1:
                # {login}, {name}, {oid}, {databaseId}, {nameWithOwner}, {combinedSlug}
                v = next(iter(v.values()))
                if k == "commitRepository" and v == self.repo:
                    v = None
            out[k] = v
        return out

    def projects(self, items):
        projects, archived, inaccessible = {}, [], 0
        for item in items or []:
            if not item or not item.get("project"):
                inaccessible += 1
                continue
            fields = {}
            for fv in item.get("fieldValues") or []:
                field = fv.get("field") or {}
                if not field.get("name") or field.get("dataType") in MIRRORED_FIELD_TYPES:
                    continue
                for key in ("text", "number", "date", "name", "title"):
                    if key in fv:
                        fields[field["name"]] = fv[key]
                        break
            title = item["project"]["title"]
            projects[title] = fields
            if item.get("isArchived"):
                archived.append(title)
        return projects, archived, inaccessible

    def common(self, i):
        projects, archived, inaccessible = self.projects(i.get("projectItems"))
        head = {
            "number": i["number"],
            "title": i["title"],
            "state": i.get("state"),
            "createdAt": i.get("createdAt"),
            "updatedAt": i.get("updatedAt"),
            "closedAt": i.get("closedAt"),
            "author": self.login(i.get("author")),
            "authorAssociation": i.get("authorAssociation"),
            "editor": self.login(i.get("editor")),
            "lastEditedAt": i.get("lastEditedAt"),
            "locked": i.get("locked"),
            "activeLockReason": i.get("activeLockReason"),
            "milestone": (i.get("milestone") or {}).get("title"),
            "labels": [x["name"] for x in i.get("labels") or []],
            "assignees": [x["login"] for x in i.get("assignees") or []],
        }
        tail = {
            "reactions": self.reactions(i.get("reactionGroups")),
            "projects": projects,
            "archivedInProjects": archived,
            "inaccessibleProjectItems": inaccessible,
            "body": i.get("body"),
            "comments": [self.comment(c) for c in i.get("comments") or []],
        }
        return head, tail

    def issue(self, i):
        head, tail = self.common(i)
        return prune({
            **head,
            "stateReason": i.get("stateReason"),
            "issueType": (i.get("issueType") or {}).get("name"),
            "parent": self.ref_obj(i.get("parent")),
            "subIssues": [self.ref_obj(x) for x in i.get("subIssues") or []],
            "linkedPullRequests": [self.ref_obj(x) for x in i.get("closedByPullRequestsReferences") or []],
            **tail,
            "timeline": [self.event(e) for e in i.get("timelineItems") or []],
        })

    def thread(self, t):
        comments = []
        for c in t.get("comments") or []:
            out = self.comment(c)
            out["review"] = (c.get("pullRequestReview") or {}).get("databaseId")
            out["commit"] = self.oid(c.get("commit"))
            original = self.oid(c.get("originalCommit"))
            out["originalCommit"] = original if original != out["commit"] else None
            body = out.pop("body")
            out["body"] = body
            comments.append(out)
        first = (t.get("comments") or [{}])[0]
        return {
            "path": t.get("path"),
            "subjectType": t.get("subjectType") if t.get("subjectType") != "LINE" else None,
            "line": t.get("line"),
            "startLine": t.get("startLine"),
            "originalLine": t.get("originalLine") if t.get("originalLine") != t.get("line") else None,
            "originalStartLine": t.get("originalStartLine") if t.get("originalStartLine") != t.get("startLine") else None,
            "diffSide": t.get("diffSide"),
            "startDiffSide": t.get("startDiffSide") if t.get("startLine") else None,
            "resolved": t.get("isResolved"),
            "resolvedBy": self.login(t.get("resolvedBy")),
            "outdated": t.get("isOutdated"),
            "diffHunk": first.get("diffHunk"),
            "comments": comments,
        }

    def pull(self, p, patch=None, patch_error=None):
        head, tail = self.common(p)
        first = ((p.get("firstCommit") or {}).get("nodes") or [{}])[0].get("commit") or {}
        last = ((p.get("lastCommit") or {}).get("nodes") or [{}])[0].get("commit") or {}
        auto = p.get("autoMergeRequest")
        commits = []
        for n in p.get("commits") or []:
            c = n["commit"]
            author = c.get("author") or {}
            commits.append({
                "oid": c["oid"],
                "headline": c.get("messageHeadline"),
                "author": self.login(author.get("user")) or author.get("name"),
                "authoredDate": c.get("authoredDate"),
                "merge": (c.get("parents") or {}).get("totalCount", 1) > 1,
            })
        return prune({
            **head,
            "draft": p.get("isDraft"),
            "mergedAt": p.get("mergedAt"),
            "base": p.get("baseRefName"),
            "baseOid": p.get("baseRefOid"),
            "mergeBase": [x["oid"] for x in (first.get("parents") or {}).get("nodes") or []],
            "head": p.get("headRefName"),
            "headOid": p.get("headRefOid"),
            "headRepository": (p.get("headRepository") or {}).get("nameWithOwner") if p.get("isCrossRepository") else None,
            "maintainerCanModify": p.get("maintainerCanModify") if p.get("isCrossRepository") else None,
            "mergeable": p.get("mergeable"),
            "reviewDecision": p.get("reviewDecision"),
            "checks": (last.get("statusCheckRollup") or {}).get("state"),
            "autoMerge": auto and {"method": auto.get("mergeMethod"), "enabledAt": auto.get("enabledAt"),
                                   "enabledBy": self.login(auto.get("enabledBy"))},
            "additions": p.get("additions"),
            "deletions": p.get("deletions"),
            "changedFiles": p.get("changedFiles"),
            # Teams the token cannot read (needs read:org) come back as null and are counted instead.
            "reviewRequests": [r for r in (self.login(x.get("requestedReviewer")) for x in p.get("reviewRequests") or []) if r],
            "inaccessibleReviewRequests": sum(not self.login(x.get("requestedReviewer")) for x in p.get("reviewRequests") or []),
            "closingIssues": [self.ref_obj(x) for x in p.get("closingIssuesReferences") or []],
            "patch": patch,
            "patchNote" if patch else "patchError": patch_error,
            **tail,
            "reviews": [{
                "id": r.get("databaseId"),
                "author": self.login(r.get("author")),
                "authorAssociation": r.get("authorAssociation"),
                "state": r.get("state"),
                "submittedAt": r.get("submittedAt"),
                "commit": self.oid(r.get("commit")),
                "reactions": self.reactions(r.get("reactionGroups")),
                "body": r.get("body"),
            } for r in p.get("reviews") or []],
            "reviewThreads": [self.thread(t) for t in p.get("reviewThreads") or []],
            "commits": commits,
            "timeline": [self.event(e) for e in p.get("timelineItems") or []],
        })


def compact_meta(meta):
    for p in meta.get("projects", []):
        p.pop("id", None)
        p["owner"] = (p.get("owner") or {}).get("login")
        for f in p.get("fields", []):
            f.pop("__typename", None)
    for key in ("labels", "milestones", "issueTypes"):
        for x in meta.get(key, []):
            x.pop("id", None)
    notes = __doc__.split("Compact format conventions (also stored in meta.json under \"format\"):\n", 1)[1]
    meta["format"] = []
    for line in notes.strip().splitlines():
        line = line.strip()
        if line.startswith("- "):
            meta["format"].append(line[2:])
        elif meta["format"]:
            meta["format"][-1] += " " + line
    return prune(meta)


def write_lines(path, items):
    with open(path, "w") as f:
        f.write("[\n")
        f.write(",\n".join(json.dumps(i, ensure_ascii=False, separators=(",", ":")) for i in items))
        f.write("\n]\n")


def write_snapshot(out, meta, issues=None, pulls=None):
    os.makedirs(out, exist_ok=True)
    if issues is not None:
        write_lines(os.path.join(out, "issues.json"), issues)
    if pulls is not None:
        write_lines(os.path.join(out, "pulls.json"), pulls)
    with open(os.path.join(out, "meta.json"), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    if ERRORS:
        write_lines(os.path.join(out, "errors.json"), ERRORS)


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

def fetch_nodes(owner, name, states, page_size, kind):
    connection_name, fields, nested, typename = {
        "issues": ("issues", ISSUE_FIELDS, ISSUE_NESTED, "Issue"),
        "pulls": ("pullRequests", PULL_FIELDS, PULL_NESTED, "PullRequest"),
    }[kind]
    state_type = "IssueState" if kind == "issues" else "PullRequestState"
    nodes, after = [], None
    q = f"""query($owner: String!, $name: String!, $after: String, $states: [{state_type}!]) {{
      repository(owner: $owner, name: $name) {{
        {connection_name}(first: {page_size}, after: $after, states: $states, orderBy: {{field: CREATED_AT, direction: ASC}}) {{
          {PAGE_INFO} nodes {{ {fields} }}
        }}
      }}
      rateLimit {{ remaining resetAt }}
    }}"""
    while True:
        data = gql(q, {"owner": owner, "name": name, "after": after, "states": states})
        conn = data["repository"][connection_name]
        for node in conn["nodes"]:
            nodes.append(complete_nested(node, nested, typename, f"{kind} #{node['number']}"))
        print(f"  {len(nodes)}/{conn['totalCount']} {kind} (rate limit remaining {data['rateLimit']['remaining']})", file=sys.stderr)
        if not conn["pageInfo"]["hasNextPage"]:
            return nodes
        after = conn["pageInfo"]["endCursor"]


def fetch_patch(repo, number, out, commits):
    """Save the pull request as a format-patch mbox. Returns (relative path, error).

    GitHub refuses whole-PR patches over its diff limit (HTTP 406); then the mbox is assembled
    from per-commit patches, skipping merge commits, which `git am` cannot apply anyway.
    """
    rel = f"patches/{number}.patch"
    error = None
    try:
        data = request(f"{API}/repos/{repo}/pulls/{number}", accept="application/vnd.github.patch")
    except urllib.error.HTTPError as e:
        if e.code != 406:
            ERRORS.append({"message": f"pulls #{number}: patch HTTP {e.code}: {e.msg[:200]}"})
            return None, f"HTTP {e.code}"
        parts, skipped = [], 0
        for n in commits:
            c = n["commit"]
            if (c.get("parents") or {}).get("totalCount", 1) > 1:
                skipped += 1
                continue
            try:
                parts.append(request(f"{API}/repos/{repo}/commits/{c['oid']}", accept="application/vnd.github.patch"))
            except urllib.error.HTTPError as e2:
                ERRORS.append({"message": f"pulls #{number}: commit {c['oid']} patch HTTP {e2.code}: {e2.msg[:200]}"})
                return None, f"HTTP {e.code}, commit {c['oid']} HTTP {e2.code}"
        data = b"".join(p if p.endswith(b"\n") else p + b"\n" for p in parts)
        error = "assembled from per-commit patches" + (f", {skipped} merge commits skipped" if skipped else "")
    os.makedirs(os.path.join(out, "patches"), exist_ok=True)
    with open(os.path.join(out, rel), "wb") as f:
        f.write(data)
    return rel, error


def fetch_all(q_builder, path, variables):
    """Paginate a simple top-level connection reached via `path` (list of keys)."""
    nodes, after = [], None
    while True:
        data = gql(q_builder(after), variables)
        conn = data
        for key in path:
            conn = conn[key]
        nodes.extend(conn["nodes"])
        if not conn["pageInfo"]["hasNextPage"]:
            return nodes
        after = conn["pageInfo"]["endCursor"]


def fetch_meta(owner, name, project_ids):
    v = {"owner": owner, "name": name}
    labels = fetch_all(lambda a: f"""query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{
        {connection("labels", "first: 100", "name color description isDefault createdAt", a)} }} }}""",
        ["repository", "labels"], v)
    milestones = fetch_all(lambda a: f"""query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{
        {connection("milestones", "first: 100", "number title description state dueOn createdAt closedAt", a)} }} }}""",
        ["repository", "milestones"], v)
    issue_types = []
    try:
        issue_types = fetch_all(lambda a: f"""query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{
            {connection("issueTypes", "first: 50", "name description color isEnabled", a)} }} }}""",
            ["repository", "issueTypes"], v)
    except SystemExit as e:
        ERRORS.append({"message": f"issueTypes: {e}"})
    projects = []
    for pid in sorted(project_ids):
        q = """query($id: ID!) { node(id: $id) { ... on ProjectV2 {
            number title url shortDescription readme closed public
            owner { ... on Organization { login } ... on User { login } }
            fields(first: 100) { nodes {
              ... on ProjectV2FieldCommon { name dataType }
              ... on ProjectV2SingleSelectField { options { name color description } }
              ... on ProjectV2IterationField { configuration { duration startDay
                    iterations { title startDate duration }
                    completedIterations { title startDate duration } } }
            } } } } }"""
        node = gql(q, {"id": pid})["node"]
        if node:
            node["fields"] = node["fields"]["nodes"]
            projects.append(node)
    return {"labels": labels, "milestones": milestones, "issueTypes": issue_types, "projects": projects}


def compact_existing(snapshot):
    """Convert an issue snapshot written by the raw version of this script in place."""
    with open(os.path.join(snapshot, "meta.json")) as f:
        meta = json.load(f)
    with open(os.path.join(snapshot, "issues.json")) as f:
        issues = json.load(f)
    if issues and "projectItems" not in issues[0] and "timelineItems" not in issues[0]:
        raise SystemExit("snapshot already compact")
    meta.pop("schemaNote", None)
    comp = Compactor(meta["repository"])
    issues = [comp.issue(i) for i in issues]
    errors_path = os.path.join(snapshot, "errors.json")
    if os.path.exists(errors_path):
        with open(errors_path) as f:
            ERRORS.extend(json.load(f))
    write_snapshot(snapshot, compact_meta(meta), issues=issues)
    print(f"Compacted {len(issues)} issues in {snapshot}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="trezor/trezor-suite")
    ap.add_argument("--kind", default="all", choices=["all", "issues", "pulls"])
    ap.add_argument("--state", default="OPEN", choices=["OPEN", "CLOSED", "ALL"],
                    help="CLOSED also includes MERGED pull requests")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapshots"))
    ap.add_argument("--page-size", type=int, default=25)
    ap.add_argument("--no-patches", action="store_true", help="skip downloading pull request patches")
    ap.add_argument("--compact-only", metavar="SNAPSHOT_DIR")
    args = ap.parse_args()
    if args.compact_only:
        return compact_existing(args.compact_only)
    if not TOKEN:
        raise SystemExit("Set GH_TOKEN (needs repo read and read:project for project fields).")
    owner, name = args.repo.split("/")
    started = dt.datetime.now(dt.timezone.utc)
    out = os.path.join(args.out, started.strftime("%Y-%m-%dT%H%M%SZ"))
    comp = Compactor(args.repo)
    raw_all, issues, pulls = [], None, None

    if args.kind in ("all", "issues"):
        print(f"Fetching {args.state} issues of {args.repo}", file=sys.stderr)
        states = None if args.state == "ALL" else [args.state]
        raw = fetch_nodes(owner, name, states, args.page_size, "issues")
        raw_all += raw
        issues = [comp.issue(i) for i in raw]

    if args.kind in ("all", "pulls"):
        print(f"Fetching {args.state} pull requests of {args.repo}", file=sys.stderr)
        states = {"OPEN": ["OPEN"], "CLOSED": ["CLOSED", "MERGED"], "ALL": None}[args.state]
        # Pull requests carry far more nested data, so fetch fewer per page.
        raw = fetch_nodes(owner, name, states, max(args.page_size // 3, 1), "pulls")
        raw_all += raw
        pulls = []
        for n, p in enumerate(raw, 1):
            patch, error = (None, None) if args.no_patches else fetch_patch(args.repo, p["number"], out, p.get("commits") or [])
            pulls.append(comp.pull(p, patch, error))
            if not args.no_patches and n % 50 == 0:
                print(f"  {n}/{len(raw)} patches", file=sys.stderr)

    project_ids = {i["project"]["id"] for x in raw_all for i in x["projectItems"] if i and i.get("project")}
    print(f"Fetching repository metadata and {len(project_ids)} project definitions", file=sys.stderr)
    meta = fetch_meta(owner, name, project_ids)
    meta.update({
        "repository": args.repo,
        "kind": args.kind,
        "state": args.state,
        "startedAt": started.isoformat(),
        "finishedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
    })
    if issues is not None:
        meta["issueCount"] = len(issues)
        meta["issueCommentCount"] = sum(len(i.get("comments", [])) for i in issues)
    if pulls is not None:
        meta["pullCount"] = len(pulls)
        meta["pullCommentCount"] = sum(len(p.get("comments", [])) for p in pulls)
        meta["pullReviewCount"] = sum(len(p.get("reviews", [])) for p in pulls)
        meta["pullReviewThreadCount"] = sum(len(p.get("reviewThreads", [])) for p in pulls)
        meta["patchCount"] = sum(bool(p.get("patch")) for p in pulls)
    write_snapshot(out, compact_meta(meta), issues=issues, pulls=pulls)
    summary = ", ".join(f"{k}={v}" for k, v in meta.items() if k.endswith("Count"))
    print(f"Done: {summary}, {len(ERRORS)} partial errors -> {out}", file=sys.stderr)


if __name__ == "__main__":
    main()
