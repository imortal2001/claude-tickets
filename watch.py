"""The hourly feedback watch and the ticket-table sync, in plain Python (owner request 2026-11-17).

Before this, both were full `claude -p` runs: about 20 turns and 20k output tokens each, mostly spent loading the
runbook and reading Slack. Everything here is mechanical: Jira's REST API, Slack's Web API, the Slack List API and
`gh`. Claude is called only to judge a reviewer message that matches none of the known patterns, with one short
prompt, no tools and no runbook.

RUNBOOK.md "⭐ MODE: hourly FEEDBACK WATCH" (steps 1–8, 6b) is the spec this follows.
Entry points (called by bridge.py): feedback_watch() and table_sync(). Both take dry=True to change nothing.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import workflow as WF
import workspace as W

b = None   # the running bridge module (bind() sets it; bridge.py runs as __main__, so never `import bridge` here)
d = None   # the dashboard module, for its Slack / thread / List helpers

HOME = Path.home()
AUTO = HOME / ".claude/jira-automation"
STATE_FILE = AUTO / "state.json"
ACTIVITY = AUTO / "activity.log"
LOCK = AUTO / "runner.lock"
VERDICTS = AUTO / "slack-bridge" / "watch-verdicts.json"   # Claude's YES/NO per message ts, so no message is asked twice
REVIEW = W.REVIEW_CHANNEL                      # the review channel
LIST_ID = W.LIST_ID
COLS: dict = {}


def bind(bridge_module, dashboard_module) -> None:
    global b, d, COLS
    b, d = bridge_module, dashboard_module
    COLS = d.COLS
WATCH_STATUSES = WF.ACTIVE

# What counts as feedback (runbook step 3): "Please review the feedback…", an attached <KEY>.html report,
# a PR-comment or artifact link, "please fix conflict". "I merged the PR into main" and the like are not.
# "Fix the / this / these (merge) conflict(s)" counts even when short or followed by "then I'll merge" (owner
# 2026-11-24): this list is read before the approval / short-message rules.
FEEDBACK_RE = re.compile(
    r"review the feedback|please (?:fix|change|update|check (?:the|my) (?:comment|review))"
    r"|\bfix (?:the |this |these |that |those |all (?:the )?)?(?:merge )?conflicts?"
    r"|could you (?:please )?(?:change|fix|update|revise)|pull/\d+#(?:discussion|pullrequestreview|issuecomment)"
    r"|/artifact/|修正|指摘", re.I)
# A conflict ask (owner 2026-11-25): the reviewer only asks to fix a merge conflict ("please check the conflict again").
# It is not feedback: the card goes to "Conflict to fix" with a Resolve Now button, never Fix Now. A message that
# also asks for other changes, or comes with a review report, stays feedback.
# Also a plain "merge the latest main into this branch" (owner 2027-01-01: NJ-103417's 09:24 ask named no conflict
# and was read as "no new feedback").
CONFLICT_ASK_RE = re.compile(
    r"conflict|コンフリクト|競合|\bmerge (?:the )?(?:latest |newest |current )?(?:origin/)?main\b"
    r"|\b(?:origin/)?main (?:branch )?into (?:this|the|your) (?:PR|branch)\b|\b(?:pull|take) (?:in )?(?:the )?(?:latest |newest )?main\b"
    r"|最新の\s*main|mainを(?:\s*)?(?:マージ|取り込)", re.I)
# ...and asks for something: "please", "could you", "fix / resolve the conflict", "take / merge main". Without one,
# "Thanks for fixing the conflict, merged" is a closing note, not a conflict to fix (code review 2026-11-25).
ASK_MARKER_RE = re.compile(
    r"\b(?:please|could you|can you|would you|kindly)\b|お願い|ください"
    r"|\b(?:fix|resolve) (?:the |this |these |that |those |all (?:the )?)?(?:merge )?conflicts?"
    r"|\btake (?:the )?main\b|\bmerge main\b|\bmain into (?:this|the|your) branch", re.I)
OTHER_ASK_RE = re.compile(
    r"review the feedback|please (?:fix(?! (?:the |this |these |that |those |all (?:the )?)?(?:merge )?conflicts?)|change|update"
    r"|check (?:the|my) (?:comment|review))|could you (?:please )?(?:change|update|revise)"
    r"|could you (?:please )?fix(?! (?:the |this |these |that |those |all (?:the )?)?(?:merge )?conflicts?)"
    r"|\b(?:also|and|then) (?:please )?(?:change|fix|update|rename|remove|add|replace)\b"
    r"(?! (?:the |this |these |that |those |all (?:the )?)?(?:merge )?conflicts?)"
    r"|pull/\d+#(?:discussion|pullrequestreview|issuecomment)|/artifact/|修正|指摘", re.I)
# The bare word "feedback" decides nothing on its own: "Thanks for fixing the feedback, LGTM" is an approval
# (code review 2026-11-20). Such messages go through NOT_FEEDBACK_RE, then the short Claude check.
NOT_FEEDBACK_RE = re.compile(
    r"\bmerged?\b|\blgtm\b|\bapproved?\b|looks good|no (?:more )?(?:issues|problems|findings)|^\W*(?:thanks?|thank you|ok|okay|noted)\W*$"
    r"|マージしました|問題ありません|承認", re.I)


# ---------- small helpers ----------

def take_lock() -> bool:
    """runner.lock, created atomically so the watch and the table sync never run together (code review 11-20).
    A lock older than an hour is left over from a crashed run and is replaced."""
    try:
        if LOCK.exists() and time.time() - LOCK.stat().st_mtime >= 3600:
            LOCK.unlink(missing_ok=True)
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False


def release_lock() -> None:
    LOCK.unlink(missing_ok=True)

def _bot_token() -> str:
    return (b.SECRETS / "slack-bot-token").read_text(encoding="utf-8").strip()


READ_METHODS = ("slackLists.items.list",)


def slack_post(method: str, body: dict) -> dict:
    """A Slack Web API POST. A read (READ_METHODS) that comes back cut off or fails is retried twice, after 1 s and
    3 s, like dashboard.slack_get: the ~90 KB List read was cut off at 66 KB on 2026-12-09 11:15 and failed the
    feedback watch. Writes are never retried: one may have landed even though its answer was lost."""
    import http.client
    tries = 3 if method in READ_METHODS else 1
    for attempt in range(tries):
        req = urllib.request.Request(f"https://slack.com/api/{method}", data=json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {_bot_token()}",
                                              "Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except (http.client.IncompleteRead, urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError):
            if attempt == tries - 1:
                raise
            b.log.warning("%s: read cut off or failed, retrying (%d of %d)", method, attempt + 1, tries - 1)
            time.sleep(1 + attempt * 2)


def load_state() -> dict:
    return d.read_json(STATE_FILE, {"tickets": {}})


def save_ticket(key: str, **fields) -> None:
    """Merge fields into state.json tickets.<KEY>, keeping everything else."""
    with b._state_lock:
        st = d.read_json(STATE_FILE, {"tickets": {}})
        st.setdefault("tickets", {}).setdefault(key, {}).update(fields)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)


def activity(line: str) -> None:
    with ACTIVITY.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {line}\n")


def thread_link(ts: str, reply_ts: str | None = None) -> str:
    if reply_ts and reply_ts != ts:
        return f"{W.SLACK_URL}/archives/{REVIEW}/p{reply_ts.replace('.', '')}?thread_ts={ts}&cid={REVIEW}"
    return f"{W.SLACK_URL}/archives/{REVIEW}/p{ts.replace('.', '')}"


def _rt(text: str, url: str | None = None) -> list:
    el = {"type": "link", "url": url, "text": text} if url else {"type": "text", "text": text}
    return [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [el]}]}]


# ---------- Jira ----------

def jira_tickets() -> dict[str, dict]:
    """The owner's open tickets (runbook 6b query) with status, issue type and the v2 PR field."""
    auth = b.jira_auth_header()
    if not auth:
        raise RuntimeError("no Jira token")
    out, token = {}, None
    for _ in range(10):
        body = {"jql": b.JIRA_JQL, "fields": ["summary", "status", "issuetype", W.JIRA_V2_PR_FIELD, "duedate"], "maxResults": 100}
        if token:
            body["nextPageToken"] = token
        req = urllib.request.Request(f"{b.JIRA_SITE}/rest/api/3/search/jql", data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": auth, "Content-Type": "application/json", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        for it in data.get("issues") or []:
            f = it.get("fields") or {}
            out[it["key"]] = {"summary": f.get("summary") or "",
                              "status": WF.jira_status((f.get("status") or {}).get("name") or ""),
                              "type": (f.get("issuetype") or {}).get("name") or "",
                              "v2pr": f.get(W.JIRA_V2_PR_FIELD) or "", "due": f.get("duedate") or ""}
        token = data.get("nextPageToken")
        if not token or data.get("isLast"):
            break
    return out


# ---------- the Slack List ----------

def list_rows() -> tuple[dict[str, dict], dict[str, str]]:
    """{KEY: {"id", "fields": {colkey: field}}} and {colkey: column_id}."""
    res = slack_post("slackLists.items.list", {"list_id": LIST_ID, "limit": 200})
    if not res.get("ok"):
        raise RuntimeError(f"slackLists.items.list: {res.get('error')}")
    rows, colids = {}, {}
    for it in res.get("items") or []:
        f = {x.get("key"): x for x in it.get("fields") or []}
        for x in it.get("fields") or []:
            if x.get("column_id"):
                colids.setdefault(x["key"], x["column_id"])
        text, url = d._rich(f.get(COLS["ticket"]) or {})
        m = re.search(r"NJ-\d+", text) or re.search(r"NJ-\d+", url or "")
        if m:
            rows[m.group(0)] = {"id": it["id"], "fields": f}
    return rows, colids


def _cell(colids: dict, col: str, row_id: str | None = None, *, select: str | None = None,
          text: str | None = None, url: str | None = None, date: str | None = None) -> dict:
    c = {"column_id": colids.get(COLS[col], COLS[col])}
    if row_id:
        c["row_id"] = row_id
    if date is not None:
        c["date"] = [date]
    elif select is not None:
        c["select"] = [select]
    else:
        c["rich_text"] = _rt(text or "", url)
    return c


def list_update(cells: list, dry: bool) -> bool:
    if not cells or dry:
        return True
    r = slack_post("slackLists.items.update", {"list_id": LIST_ID, "cells": cells})
    d._cache.pop("table", None)
    if not r.get("ok"):
        b.log.warning("list update failed: %s", r.get("error"))
    return bool(r.get("ok"))


# ---------- PRs and threads ----------

PR_NUM_RE = re.compile(r"/pull/(\d+)")


def pr_state(number: str) -> str:
    """mergeable | conflicts | checking (the List's PR state options)."""
    try:
        out = subprocess.run(["gh", "pr", "view", number, "--repo", W.GH_REPO, "--json", "mergeable"],
                             capture_output=True, text=True, timeout=30,
                             env={**os.environ, "PATH": f"/opt/homebrew/bin:/usr/local/bin:{os.environ.get('PATH', '')}"})
        m = (json.loads(out.stdout or "{}").get("mergeable") or "").upper()
    except Exception:
        return "checking"
    return {"MERGEABLE": "mergeable", "CONFLICTING": "conflicts"}.get(m, "checking")


_index: dict = {"at": 0.0, "map": {}, "shared": set()}
_index_lock = threading.Lock()   # one history scan at a time; the others wait for its result


def thread_index() -> dict[str, str]:
    """{KEY: parent ts} for every ticket whose Jira link starts a thread in the channel's recent history (~1,600
    messages). Built once per run (reused for 5 minutes): looking each ticket up separately re-read the history up to
    8 pages per ticket, ~45 s a run, and one cut-off response failed the 15:44 run on 2026-11-17."""
    if time.time() - _index["at"] < 300:
        return _index["map"]
    with _index_lock:
        if time.time() - _index["at"] < 300:   # built by another caller while this one waited
            return _index["map"]
        return _build_thread_index()


def _build_thread_index() -> dict[str, str]:
    token = d.token_for(REVIEW)
    found, shared, cursor = {}, set(), None
    for _ in range(8):
        params = {"channel": REVIEW, "limit": 200}
        if cursor:
            params["cursor"] = cursor
        r = d.slack_get(token, "conversations.history", **params)
        for m in r.get("messages") or []:
            k = d.review_parent_key(m)   # one ticket's review request; never an announcement linking several
            if k:
                found.setdefault(k, m["ts"])          # newest first, as find_review_thread picks
            elif m.get("thread_ts", m["ts"]) == m["ts"] and "browse/NJ-" in (m.get("text") or ""):
                shared.add(m["ts"])                   # links several tickets: no ticket's thread
        cursor = (r.get("response_metadata") or {}).get("next_cursor")
        if not r.get("ok") or not cursor:
            break
    _index.update(at=time.time(), map=found, shared=shared)
    return found


def thread_owners(ts: str) -> list[str]:
    """The tickets whose Jira link starts this thread (from the channel index); [] when the thread is older than the
    index and its owner cannot be told."""
    try:
        return sorted(k for k, t in thread_index().items() if t == ts)
    except Exception:
        return []


def is_shared_post(ts: str) -> bool:
    """A top-level post that links several tickets (an announcement): no ticket's review thread (owner 2026-12-14)."""
    try:
        thread_index()
    except Exception:
        return False
    return ts in _index["shared"]


def owns_thread(key: str, ts: str) -> bool:
    """A thread is a ticket's review thread only if that ticket's link starts it (owner 2026-11-20: NJ-102761 had been
    given NJ-102617's thread, so it showed and was checked against NJ-102617's review)."""
    if is_shared_post(ts):   # a post linking several tickets (the lead's announcement, 2026-12-14)
        return False
    owners = thread_owners(ts)
    return not owners or key in owners


def review_thread(key: str, row: dict | None = None) -> str | None:
    """The ticket's thread in the review channel: state.json, the List's Thread cell, or the channel —
    never another ticket's thread (see owns_thread)."""
    rec = d.recorded_thread(key)   # only a thread in the current review channel
    if rec and owns_thread(key, rec["ts"]):
        return rec["ts"]
    if row:
        _, url = d._rich(row["fields"].get(COLS["thread"]) or {})
        m = re.search(r"archives/(C[A-Z0-9]+)/p(\d{10})(\d{6})", url or "")
        if m and m.group(1) == REVIEW and owns_thread(key, f"{m.group(2)}.{m.group(3)}"):
            ts = f"{m.group(2)}.{m.group(3)}"
            d.remember_review_thread(key, ts)   # a second record, so a failed List read never hides the thread
            return ts
    try:
        ts = thread_index().get(key)
    except Exception:   # history unreadable this run: no thread link now, the next run tries again
        b.log.warning("thread index unavailable this run", exc_info=True)
        ts = None
    if ts:
        d.remember_review_thread(key, ts)
    return ts


def kind_of(key: str, info: dict) -> str:
    """The List's Kind option for a ticket: workflow.json's kinds rules ("" = leave the cell empty)."""
    return WF.kind_of(info["summary"], info["type"])


# ---------- Waiting on: the owner has answered (owner request 2026-11-18) ----------
# A finished run sets Waiting on = You ("merge + deploy, then reply in the thread"), and so does new feedback. Once the
# owner's reply is the newest message in the ticket's review thread, with the ticket In Review and no open feedback,
# the ball is with the reviewer: Waiting on = the reviewer, Next step = "Sent for review <time> — waiting for <reviewer>-san".

# The Next step a move to In Review writes before the owner has replied in the thread.
IN_REVIEW_NEXT = f"{WF.REVIEW} — waiting for {W.REVIEWER_CALLED}"


def stale_next(nxt: str) -> bool:
    """Next steps that sending the ticket for review makes out of date: a fix's "… reply in the thread", the plan
    report's "Migrating (Claude Tickets) — …", and the In Review placeholder (NJ-102794 / NJ-102805, 2026-11-20)."""
    return "reply in the thread" in nxt or nxt.startswith(d.MIGRATING_NEXT) or nxt == IN_REVIEW_NEXT


def sent_for_review(key: str, row: dict, colids: dict, jira_status: str, fresh: bool = False) -> list:
    """List cells that move a row from You to the reviewer, or [] when it should stay."""
    f = row["fields"]
    waiting = d._select(f.get(COLS["waiting"]) or {})
    nxt = d._rich(f.get(COLS["next"]) or {})[0]
    if jira_status != WF.REVIEW or not (waiting == d.LABELS["you"] or stale_next(nxt)):
        return []
    # No feedback_open check: when the owner's message is the newest in the thread, any earlier feedback has been
    # answered (NJ-101597 stayed on You on 2026-11-19 because the flag from the 10:09 feedback was still set).
    ts = review_thread(key, row)
    if not ts:
        return []
    th = d.read_thread(REVIEW, ts) if fresh else d.thread_cached({"channel": REVIEW, "ts": ts}, 300)
    msgs = th.get("messages") or []
    if len(msgs) < 2 or not msgs[-1].get("mine"):
        return []
    return [_cell(colids, "waiting", row["id"], select=W.REVIEWER_OPTION),
            _cell(colids, "next", row["id"], text=f"Sent for review {msgs[-1].get('time', '')} — waiting for {W.REVIEWER_CALLED}")]


def reply_sent(thread_ts: str) -> str:
    """The owner just posted in a review thread (Slack event): update that ticket's row at once."""
    tickets = load_state().get("tickets", {})
    key = next((k for k, v in tickets.items() if (v.get("review_thread") or {}).get("ts") == thread_ts
                or v.get("thread_ts") == thread_ts), None)
    if not key:
        key = next((k for k, ts in thread_index().items() if ts == thread_ts), None)
    if not key:
        return "no ticket for this thread"
    rows, colids = list_rows()
    row = rows.get(key)
    if not row:
        return f"{key}: no row"
    cells = sent_for_review(key, row, colids, d._select(row["fields"].get(COLS["status"]) or {}), fresh=True)
    if not cells:
        return f"{key}: stays"
    list_update(cells, False)
    activity(f"table: {key} Waiting on → {W.REVIEWER} (owner replied in the review thread)")
    return f"{key}: Waiting on → {W.REVIEWER}"


def gone_reason(key: str) -> str | None:
    """Why a ticket missing from the search really left the owner's list ("Done (<status>)" / "unassigned"),
    or None when Jira says it is still open and assigned to the owner (or cannot be read)."""
    try:
        me = d.cached("jira-me", 86400, lambda: d.jira_call("GET", "myself")).get("accountId")
        f = d.jira_call("GET", f"issue/{key}?fields=status,assignee").get("fields") or {}
    except Exception:
        b.log.warning("could not confirm %s left the list; row kept", key, exc_info=True)
        return None
    st = f.get("status") or {}
    if ((st.get("statusCategory") or {}).get("key")) == "done":
        return f"Done ({st.get('name', '')})"
    if (f.get("assignee") or {}).get("accountId") != me:
        return "unassigned"
    return None


# ---------- step 6b: table sync ----------

def table_sync(dry: bool = False, tickets: dict | None = None) -> dict:
    """Bring the Slack List in line with Jira. Returns {"added", "changed", "removed", "pr", "threads", "notes"}."""
    tickets = tickets if tickets is not None else jira_tickets()
    if not tickets:   # an empty answer would read as "every ticket is gone" and delete every row
        raise RuntimeError("Jira returned no tickets; table left as it is")
    rows, colids = list_rows()
    out = {"added": [], "changed": [], "removed": [], "pr": [], "threads": [], "deadlines": [], "waiting": [], "notes": []}
    today = datetime.now().strftime("%m-%d")

    # Newly assigned: a row for every ticket in Jira that has none.
    for key, info in sorted(tickets.items()):
        if key in rows:
            continue
        kind = kind_of(key, info)
        skip = kind in WF.KIND_SKIP
        pr_url = info["v2pr"] if PR_NUM_RE.search(info["v2pr"] or "") else ""
        num = PR_NUM_RE.search(pr_url).group(1) if pr_url else None
        ts = review_thread(key)
        status = WF.list_status_option(info["status"], WF.LIST_STATUS["open"])
        fields = [
            _cell(colids, "ticket", text=key, url=f"{b.JIRA_SITE}/browse/{key}"),
            _cell(colids, "summary", text=info["summary"][:180]),
            _cell(colids, "status", select=status),
            *([_cell(colids, "kind", select=kind)] if kind else []),
            _cell(colids, "pr_state", select=pr_state(num) if num else "no_pr"),
            _cell(colids, "waiting", select=WF.LIST_WAITING["skip"] if skip else (W.REVIEWER_OPTION if status == WF.LIST_STATUS["review"]
                                                            else WF.LIST_WAITING["not_started"])),
            _cell(colids, "next", text="Out of scope" if skip else "Not started — Migrate → in Claude Tickets"),
            _cell(colids, "thread", text=f"{key} thread" if ts else "No thread yet", url=thread_link(ts) if ts else None),
        ]
        if num:
            fields.append(_cell(colids, "pr", text=f"#{num}", url=pr_url))
        if info.get("due"):
            fields.append(_cell(colids, "deadline", date=info["due"]))
        if not dry:
            r = slack_post("slackLists.items.create", {"list_id": LIST_ID, "initial_fields": fields})
            if not r.get("ok"):
                out["notes"].append(f"could not add {key}: {r.get('error')}")
                continue
        out["added"].append(key)

    cells = []
    for key, row in sorted(rows.items()):
        f, rid = row["fields"], row["id"]
        info = tickets.get(key)
        cur_status = d._select(f.get(COLS["status"]) or {})
        nxt = d._rich(f.get(COLS["next"]) or {})[0]
        if info is None:
            # Gone from the query: Done / For Release / Closed, or unassigned. Delete the row (owner decision 11-12) —
            # but only once Jira confirms it for this ticket, so a partial search answer never deletes live rows.
            if "delete this row" in nxt:
                continue
            why = gone_reason(key)
            if not why:
                out["notes"].append(f"{key} missing from the search but still yours — row kept")
                continue
            if not dry:
                r = slack_post("slackLists.items.delete", {"list_id": LIST_ID, "id": rid})
                if not r.get("ok"):   # fall back to marking it
                    cells += [_cell(colids, "next", rid, text=f"Done or unassigned {today} — delete this row"),
                              _cell(colids, "waiting", rid, select=WF.LIST_WAITING["skip"])]
            out["removed"].append(key)
            continue
        to_review = False
        if info["status"] and cur_status != info["status"]:
            sel = WF.list_status_option(info["status"])
            if sel:
                cells.append(_cell(colids, "status", rid, select=sel))
                to_review = sel == WF.LIST_STATUS["review"]
                out["changed"].append(f"{key} → {info['status']}")
        # PR: fill from Jira's v2 PR field when the row has none, and refresh its state.
        pr_text, pr_url = d._rich(f.get(COLS["pr"]) or {})
        url = pr_url or (info["v2pr"] if PR_NUM_RE.search(info["v2pr"] or "") else "")
        m = PR_NUM_RE.search(url or "") or re.search(r"#(\d+)", pr_text or "")
        if m:
            if not pr_text:
                cells.append(_cell(colids, "pr", rid, text=f"#{m.group(1)}", url=url))
            new_state = pr_state(m.group(1))
            old_state = (f.get(COLS["pr_state"]) or {}).get("select") or [""]
            if new_state != old_state[0] and new_state != "checking":
                cells.append(_cell(colids, "pr_state", rid, select=new_state))
                out["pr"].append(f"{key} {new_state}")
        # Deadline: fill an EMPTY cell from Jira's due date (owner request 2026-11-17). Never overwrite one that is
        # there: those come from the tracking sheet's DL, which Python cannot read (it needs the owner's Chrome).
        dl = f.get(COLS["deadline"]) or {}
        has_dl = bool((dl.get("date") or [None])[0] if isinstance(dl.get("date"), list) else dl.get("value"))
        if not has_dl and info.get("due"):
            cells.append(_cell(colids, "deadline", rid, date=info["due"]))
            out.setdefault("deadlines", []).append(f"{key} {info['due']}")
        # Waiting on: the owner has answered in the thread → the reviewer.
        try:
            moved = sent_for_review(key, row, colids, info["status"])
        except Exception:
            b.log.warning("waiting-on check failed for %s", key, exc_info=True)
            moved = []
        if moved:
            cells += moved
            out.setdefault("waiting", []).append(key)
        elif to_review:   # In Review before the owner's reply: the reviewer's turn, and Next says so
            cells.append(_cell(colids, "waiting", rid, select=W.REVIEWER_OPTION))
            if stale_next(d._rich(f.get(COLS["next"]) or {})[0]):
                cells.append(_cell(colids, "next", rid, text=IN_REVIEW_NEXT))
        # Thread: fill "No thread yet" once the thread exists.
        t_text, t_url = d._rich(f.get(COLS["thread"]) or {})
        t_m = re.search(r"archives/(C[A-Z0-9]+)/p(\d{10})(\d{6})", t_url or "")
        wrong = bool(t_m) and t_m.group(1) == REVIEW and not owns_thread(key, f"{t_m.group(2)}.{t_m.group(3)}")
        if not t_url or f"/archives/{REVIEW}/" not in t_url or wrong:   # none yet, an earlier channel, or not its thread
            ts = review_thread(key, row)
            if ts:
                cells.append(_cell(colids, "thread", rid, text=f"{key} thread", url=thread_link(ts)))
                out["threads"].append(key)
            elif wrong:
                cells.append(_cell(colids, "thread", rid, text="No thread yet"))
    if cells and not list_update(cells, dry):
        out["notes"].append("some List updates failed (see bridge.log)")
    return out


def table_line(t: dict) -> str:
    parts = [f"+{len(t['added'])} new", f"{len(t['changed'])} status changes", f"{len(t['removed'])} removed"]
    extra = [x for x in (t["changed"] + [f"{k} added" for k in t["added"]] + [f"{k} removed" for k in t["removed"]]
                         + [f"{x} deadline" for x in t.get("deadlines", [])]
                         + [f"{k} waiting on {W.REVIEWER}" for k in t.get("waiting", [])])]
    return "Table: " + ", ".join(parts) + (f" ({'; '.join(extra[:6])})" if extra else "")


# ---------- feedback ----------

def ask_claude(text: str, ts: str = "") -> bool:
    """A reviewer message no pattern decides: one short Claude call, no tools, no runbook, no MCP. Cached by ts."""
    verdicts = d.read_json(VERDICTS, {})
    if ts and ts in verdicts:
        return verdicts[ts]
    s = b.run_settings().get("watch") or {"model": "claude-sonnet-5-5", "effort": "low"}
    # prompts/feedback_check.md (or prompts.local/): it must ask for a bare YES or NO, which is all this reads.
    prompt = WF.prompt("feedback_check").format(text=text[:3000])
    try:
        out = subprocess.run([str(b.CLAUDE), "-p", prompt, "--model", s["model"], "--effort", "low", "--tools", "",
                              "--strict-mcp-config", "--no-session-persistence", "--output-format", "json"],
                             cwd=str(AUTO), capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL,
                             env={**os.environ, "PATH": f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin"})
        ans = json.loads(out.stdout.strip().splitlines()[-1]).get("result", "")
    except Exception:
        b.log.exception("feedback watch: Claude check failed; counting the message as feedback")
        return True
    yes = ans.strip().upper().startswith("YES")
    if ts:
        verdicts[ts] = yes
        VERDICTS.write_text(json.dumps(verdicts), encoding="utf-8")
    b.log.info("feedback watch: asked Claude about message %s -> %s", ts, "feedback" if yes else "not feedback")
    return yes


def _has_report(m: dict) -> bool:
    return any((f.get("name") or "").lower().endswith(".html") for f in m.get("files") or [])


def is_conflict_ask(m: dict) -> bool:
    """The reviewer asks only to fix a merge conflict: it names the conflict, has no report and no other change request."""
    text = m.get("text") or ""
    return (not _has_report(m) and bool(CONFLICT_ASK_RE.search(text)) and bool(ASK_MARKER_RE.search(text))
            and not OTHER_ASK_RE.search(text))


def is_feedback(m: dict) -> bool:
    text = m.get("text") or ""
    if _has_report(m):
        return True
    if is_conflict_ask(m):                    # its own to-do: "Conflict to fix"
        return False
    if FEEDBACK_RE.search(text):              # an explicit request for changes
        return True
    plain = re.sub(r"<[^>]+>|:[a-z0-9_+-]+:", " ", text)
    if NOT_FEEDBACK_RE.search(plain) or len(plain.strip()) < 25:
        return False                          # an approval / merge / thanks, even if it mentions "feedback"
    return ask_claude(text, m.get("ts", ""))  # anything else, including a bare mention of feedback


def count_items(m: dict) -> int | None:
    """"Fix required" items in an attached <KEY>.html review report (runbook step 4), without Claude."""
    for f in m.get("files") or []:
        if not (f.get("name") or "").lower().endswith(".html"):
            continue
        try:
            status, body, _, _ = d.fetch_file(f["id"])
        except Exception:
            return None
        if status != 200:
            return None
        html = body.decode("utf-8", "replace")
        html = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
        text = re.sub(r"<[^>]+>", " ", html)
        n = len(re.findall(r"Fix required", text))
        return n or len(re.findall(r'class="entry-no"', html)) or None
    return None


def _check_ticket(key: str, rows: dict, colids: dict, dry: bool, found: list) -> bool:
    """One ticket of the feedback watch (runbook steps 3–6). Appends (key, items) to found when it reports."""
    rec = load_state().get("tickets", {}).get(key) or {}
    ts = review_thread(key, rows.get(key))
    if not ts:
        if not dry and rec.get("feedback_open"):
            save_ticket(key, feedback_open=False)
        return False
    th = d.read_thread(REVIEW, ts)
    if th.get("error"):
        raise RuntimeError(th["error"])
    msgs = th.get("messages") or []
    owner_last = max([d.tsnum(x["ts"]) for x in msgs if x.get("mine")] or [0.0])
    waiting = [x for x in msgs[1:] if not x.get("mine") and not x.get("bot") and d.tsnum(x["ts"]) > owner_last]
    fb = [x for x in waiting if is_feedback(x)]
    new = [x for x in fb if d.tsnum(x["ts"]) > d.tsnum(rec.get("feedback_ts") or "0")]
    asks = [x for x in waiting if is_conflict_ask(x)]
    new_asks = [x for x in asks if d.tsnum(x["ts"]) > d.tsnum(rec.get("conflict_ts") or "0")]
    if not dry:
        save_ticket(key, feedback_open=bool(fb), conflict_open=bool(asks))
    if new_asks and not new:   # feedback in the same round covers it (Fix Now merges main too)
        _report_conflict_ask(key, ts, new_asks[-1], rows, colids, dry, found)
    if not new:
        return bool(new_asks)
    main = next((x for x in reversed(new) if _has_report(x)), new[-1])
    n = count_items(main)
    link = thread_link(ts, main["ts"])
    found.append((key, n))
    if dry:
        return False
    r = slack_post("chat.postMessage", {
        "channel": b.CHANNEL, "unfurl_links": False, "text": f"There's a feedback on {key}",
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": f"There's a feedback on *{key}*\n<{link}|{link}>"}},
                   {"type": "context", "elements": [{"type": "mrkdwn", "text": "Click Fix Now → in Claude Tickets."}]}]})
    if not r.get("ok"):
        b.log.warning("feedback watch: notice for %s not posted: %s", key, r.get("error"))
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    save_ticket(key, feedback_ts=main["ts"], feedback_open=True, feedback_reported_at=now, updated=now,
                state="feedback_for_owner", thread_ts=ts)
    row = rows.get(key)
    if row:
        rid = row["id"]
        list_update([_cell(colids, "waiting", rid, select=WF.LIST_WAITING["you"]),
                     _cell(colids, "next", rid, text=f"Feedback {datetime.now():%Y-%m-%d}"
                                                     f"{f' ({n} items)' if n else ''} — Fix Now → in Claude Tickets"),
                     _cell(colids, "thread", rid, text=f"{key} thread", url=thread_link(ts))], dry)
    return True


def _report_conflict_ask(key: str, ts: str, ask: dict, rows: dict, colids: dict, dry: bool, found: list) -> None:
    """A new conflict ask: a notice in the report channel, the List row, and state.json's conflict_ts (owner 2026-11-25)."""
    found.append((key, "conflict"))
    if dry:
        return
    link = thread_link(ts, ask["ts"])
    r = slack_post("chat.postMessage", {
        "channel": b.CHANNEL, "unfurl_links": False, "text": f"A merge conflict to fix on {key}",
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": f"A merge conflict to fix on *{key}*\n<{link}|{link}>"}},
                   {"type": "context", "elements": [{"type": "mrkdwn", "text": "Click Resolve Now → in Claude Tickets."}]}]})
    if not r.get("ok"):
        b.log.warning("feedback watch: conflict notice for %s not posted: %s", key, r.get("error"))
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    save_ticket(key, conflict_ts=ask["ts"], conflict_reported_at=now, updated=now, thread_ts=ts)
    row = rows.get(key)
    if row:
        list_update([_cell(colids, "waiting", row["id"], select=WF.LIST_WAITING["you"]),
                     _cell(colids, "next", row["id"], text=f"Conflict to fix {datetime.now():%Y-%m-%d} — Resolve Now → in Claude Tickets"),
                     _cell(colids, "thread", row["id"], text=f"{key} thread", url=thread_link(ts))], dry)


BUSY = "Another check is running."   # feedback_watch's answer when it did not run: the caller keeps its stamp back


def feedback_watch(dry: bool = False) -> tuple[bool, str]:
    """Runbook "MODE: hourly FEEDBACK WATCH": report new reviewer feedback once, keep feedback_open current,
    then sync the table. Returns (ok, summary line)."""
    if not dry and not take_lock():
        return True, BUSY
    try:
        # A fresh look at the channel: a thread posted since the cached index was built (up to 5 minutes ago) would
        # otherwise go unread, and its reply would then count as checked (owner 2026-11-24, NJ-102235).
        try:
            with _index_lock:
                _build_thread_index()
        except Exception:   # review_thread() falls back to the cache and says so
            b.log.warning("thread index not rebuilt for this watch", exc_info=True)
        tickets = jira_tickets()
        rows, colids = list_rows()
        found, errors = [], []
        for key, info in sorted(tickets.items()):
            if info["status"] not in WATCH_STATUSES or (WF.WATCH_TYPES and info["type"] not in WF.WATCH_TYPES):
                continue
            try:
                _check_ticket(key, rows, colids, dry, found)
            except Exception as exc:   # one ticket's bad read never stops the others (or the table sync)
                b.log.exception("feedback watch: %s failed", key)
                errors.append(f"{key}: {type(exc).__name__}")
        table = table_sync(dry=dry, tickets=tickets)
        changed = table["added"] or table["changed"] or table["removed"]
        if found:
            line = "; ".join(f"A merge conflict to fix on {k}" if n == "conflict" else
                             f"There's a feedback on {k}{f' ({n} items)' if n else ''}" for k, n in found)
            line += f" — notice posted to {W.REPORT_NAME}" + ("" if not dry else " (dry run: not posted)")
        else:
            line = "No new feedback."
        if changed or found:
            line += ". " + table_line(table)
        if errors:
            line += f" · could not read: {', '.join(errors[:4])}"
        if not dry:
            activity(f"feedback-watch: {line}")
        return True, line
    except Exception as exc:
        b.log.exception("feedback watch failed")
        return False, f"{type(exc).__name__}: {exc}"[:300]
    finally:
        if not dry:
            release_lock()


def sync_now() -> tuple[bool, str]:
    """The Jira poller's table sync after a new / removed / status-changed ticket."""
    if not take_lock():
        return False, "skipped: a check is running"
    try:
        t = table_sync()
        line = table_line(t) if (t["added"] or t["changed"] or t["removed"] or t["threads"] or t["deadlines"] or t["waiting"]) else "no changes"
        activity(f"table-sync: {line}")
        return True, line
    except Exception as exc:
        b.log.exception("table sync failed")
        return False, f"{type(exc).__name__}: {exc}"[:300]
    finally:
        release_lock()
