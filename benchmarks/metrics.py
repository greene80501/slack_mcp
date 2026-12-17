"""Shared metrics, token estimation, and synthetic Slack data generators."""

from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import dataclass
from typing import Any

# Regex approximating BPE cl100k_base / o200k_base tokenization for English + JSON.
# JSON payloads (quotes, colons, braces, Slack IDs, float timestamps) are significantly
# denser in tokens per character than plain prose (~2.6-3.3 chars/token vs ~4.0).
_TOKEN_RE = re.compile(
    r"""'s|'t|'re|'ve|'m|'ll|'d"""
    r"""|\s?[A-Za-z]{1,12}"""
    r"""|\d{1,3}"""
    r"""|[^\sA-Za-z0-9]"""
    r"""|\s+"""
)


def estimate_tokens(text: str) -> int:
    """Estimate LLM BPE tokens (calibrated for JSON + Slack text payloads)."""
    if not text:
        return 0
    return len(_TOKEN_RE.findall(text))


def estimate_json_tokens(obj: Any) -> dict[str, int]:
    """Return exact bytes, chars, BPE-approx tokens, and naive chars/4 tokens."""
    serialized = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    n_bytes = len(serialized.encode("utf-8"))
    n_chars = len(serialized)
    return {
        "bytes": n_bytes,
        "chars": n_chars,
        "est_tokens": estimate_tokens(serialized),
        "naive_tokens_div4": math.ceil(n_chars / 4),
    }


def summarize_samples(samples: list[float]) -> dict[str, float]:
    if not samples:
        return {
            "min": 0.0,
            "p50": 0.0,
            "mean": 0.0,
            "p95": 0.0,
            "max": 0.0,
            "stdev": 0.0,
        }
    ordered = sorted(samples)
    p95_idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "min": round(ordered[0], 3),
        "p50": round(statistics.median(ordered), 3),
        "mean": round(statistics.mean(ordered), 3),
        "p95": round(ordered[p95_idx], 3),
        "max": round(ordered[-1], 3),
        "stdev": round(statistics.stdev(ordered), 3) if len(ordered) > 1 else 0.0,
    }


FIRST_NAMES = [
    "Alex",
    "Maria",
    "Jordan",
    "Priya",
    "Marcus",
    "Elena",
    "David",
    "Mei",
    "Sam",
    "Hannah",
    "Carlos",
    "Nadia",
    "Liam",
    "Aisha",
    "Noah",
    "Chloe",
    "Omar",
    "Grace",
    "Ethan",
    "Sofia",
    "Lucas",
    "Zara",
    "Ryan",
    "Maya",
]
LAST_NAMES = [
    "Chen",
    "Rivera",
    "Patel",
    "Kim",
    "Lopez",
    "Smith",
    "Johnson",
    "Nguyen",
    "Garcia",
    "Brown",
    "Miller",
    "Davis",
    "Wilson",
    "Taylor",
    "Anderson",
    "Thomas",
    "Jackson",
    "White",
    "Harris",
    "Martin",
    "Thompson",
    "Moore",
]
TITLES = [
    "Staff Software Engineer",
    "Principal Security Architect",
    "Engineering Manager",
    "Senior SRE",
    "Product Manager",
    "Distinguished Engineer",
    "Data Platform Lead",
    "Frontend Tech Lead",
]
SAMPLE_TOPICS = [
    "Quick update on the Kubernetes ingress rollout: we saw elevated 502s in us-east-1 around 14:20 UTC after bumping envoy-proxy to 1.31.2. Rolling back the canary now and watching p99 latency.",
    "Hey <@{mention}>, can you take a look at PR #1842 before standup? The auth token rotation race condition should be fixed, and I added unit coverage for the timeout path.",
    "Confirmed with security review: we can keep the read-only token scope for phase 1 and revisit write scopes in Q3 once audit logging lands in Splunk.",
    "Heads up everyone — the staging database migration took 11 minutes instead of 2 because of a missing composite index on `(workspace_id, created_at)`. Patching the migration script now.",
    "Thanks <@{mention}>! That fixed the flaky integration test. Re-running the full CI pipeline and will merge once green.",
    "Deployment outage postmortem draft is up: root cause was an expired TLS leaf certificate on the internal webhook relay. Action items assigned to <@{mention}> and <@{mention2}>.",
    "Does anyone have bandwidth to review the RFC for bounded streaming pagination? Specifically curious about whether 200 KiB per page is too large for agent context windows.",
    "Following up on yesterday's incident: customer impact was limited to 4 minutes of delayed webhook deliveries, zero data loss confirmed.",
]


def make_rich_blocks(text: str, mention_uid: str | None = None) -> list[dict[str, Any]]:
    """Build realistic Slack Block Kit rich_text structure mirroring real Slack API payloads."""
    elements: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if mention_uid:
        elements.append({"type": "user", "user_id": mention_uid})
        elements.append({"type": "text", "text": " please confirm when ready."})
    return [
        {
            "type": "rich_text",
            "block_id": "blk_" + str(abs(hash(text)) % 100000),
            "elements": [
                {
                    "type": "rich_text_section",
                    "elements": elements,
                }
            ],
        }
    ]


@dataclass
class SyntheticWorkspace:
    workspace_id: str
    workspace_name: str
    workspace_url: str
    me_user_id: str
    users: list[dict[str, Any]]
    users_by_id: dict[str, dict[str, Any]]
    channels: list[dict[str, Any]]
    dms: list[dict[str, Any]]
    messages_by_channel: dict[str, list[dict[str, Any]]]
    threads_by_key: dict[tuple[str, str], list[dict[str, Any]]]

    @classmethod
    def generate(
        cls,
        *,
        n_users: int = 120,
        n_channels: int = 40,
        n_dms: int = 50,
        messages_per_channel: int = 80,
        include_blocks: bool = True,
        dm_has_latest_ratio: float = 0.3,
    ) -> SyntheticWorkspace:
        ws_id = "T99BENCH01"
        ws_name = "Acme Enterprise"
        ws_url = "https://acme-enterprise.slack.com/"
        me_uid = "U00000000"

        users: list[dict[str, Any]] = []
        # Guarantee duplicate "Alex" names for realistic ambiguity testing
        fixed_people = [
            ("U00000001", "alex.chen", "Alex Chen", "Alex C", "alex.chen@acme.com"),
            (
                "U00000002",
                "alex.rivera",
                "Alex Rivera",
                "Alex R",
                "alex.rivera@acme.com",
            ),
            ("U00000003", "alex.kim", "Alex Kim", "Alex K", "alex.kim@acme.com"),
        ]
        for uid, uname, real, disp, email in fixed_people:
            users.append(
                {
                    "id": uid,
                    "name": uname,
                    "real_name": real,
                    "tz": "America/Denver",
                    "is_bot": False,
                    "deleted": False,
                    "profile": {
                        "display_name": disp,
                        "email": email,
                        "title": "Staff Software Engineer",
                    },
                }
            )
        for i in range(4, n_users + 1):
            fn = FIRST_NAMES[i % len(FIRST_NAMES)]
            ln = LAST_NAMES[(i * 7) % len(LAST_NAMES)]
            uid = f"U{i:08d}"
            uname = f"{fn.lower()}.{ln.lower()}{i}"
            users.append(
                {
                    "id": uid,
                    "name": uname,
                    "real_name": f"{fn} {ln}",
                    "tz": "America/New_York" if i % 2 == 0 else "America/Los_Angeles",
                    "is_bot": (i % 25 == 0),
                    "deleted": (i % 40 == 0),
                    "profile": {
                        "display_name": f"{fn} {ln[0]}",
                        "email": f"{uname}@acme.com",
                        "title": TITLES[i % len(TITLES)],
                    },
                }
            )
        users_by_id = {u["id"]: u for u in users}
        users_by_id[me_uid] = {
            "id": me_uid,
            "name": "wyatt.greene",
            "real_name": "Wyatt Greene",
            "tz": "America/Denver",
            "is_bot": False,
            "deleted": False,
            "profile": {
                "display_name": "Wyatt",
                "email": "wyatt@acme.com",
                "title": "Engineer",
            },
        }

        channel_names = [
            "engineering",
            "incidents",
            "security-ops",
            "platform-infra",
            "deployments",
            "architecture",
            "general",
            "random",
            "ai-agents",
            "backend",
            "frontend",
            "sre-oncall",
        ]
        channels: list[dict[str, Any]] = []
        for i in range(n_channels):
            cid = f"C{i + 1:08d}"
            cname = (
                channel_names[i] if i < len(channel_names) else f"team-project-{i:02d}"
            )
            channels.append(
                {
                    "id": cid,
                    "name": cname,
                    "is_im": False,
                    "is_mpim": False,
                    "is_private": (i % 4 == 0),
                    "is_archived": False,
                    "num_members": 15 + (i * 7) % 120,
                    "created": 1650000000 + i * 86400,
                    "topic": {"value": f"Discussion & coordination for #{cname}"},
                    "purpose": {"value": f"Primary team channel for {cname} workflows"},
                }
            )

        base_ts = 1765900000
        dms: list[dict[str, Any]] = []
        messages_by_channel: dict[str, list[dict[str, Any]]] = {}
        threads_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}

        for i in range(n_dms):
            did = f"D{i + 1:08d}"
            uid = users[i % len(users)]["id"]
            latest_ts = f"{base_ts - i * 3600}.000100"
            dm_entry: dict[str, Any] = {
                "id": did,
                "user": uid,
                "is_im": True,
                "is_open": True,
            }
            if (i / max(1, n_dms)) < dm_has_latest_ratio:
                dm_entry["latest"] = {"ts": latest_ts}
                dm_entry["unread_count"] = i % 3
                dm_entry["last_read"] = f"{base_ts - i * 3600 - 600}.000100"
            dms.append(dm_entry)

            # Generate DM messages (newest first like Slack conversations.history)
            dm_msgs: list[dict[str, Any]] = []
            for m in range(15):
                ts = f"{base_ts - i * 3600 - m * 900}.{m:06d}"
                author = uid if m % 2 == 0 else me_uid
                other = me_uid if author == uid else uid
                text = SAMPLE_TOPICS[(i + m) % len(SAMPLE_TOPICS)].format(
                    mention=other, mention2=users[(i + 5) % len(users)]["id"]
                )
                msg: dict[str, Any] = {"ts": ts, "user": author, "text": text}
                if include_blocks:
                    msg["blocks"] = make_rich_blocks(text, other)
                if m == 2:
                    msg["thread_ts"] = ts
                    msg["reply_count"] = 4
                    replies = [msg]
                    for r in range(1, 5):
                        r_ts = f"{base_ts - i * 3600 - m * 900 + r * 60}.000{r:03d}"
                        r_text = (
                            f"Thread follow-up #{r}: confirmed details with <@{other}>."
                        )
                        r_msg: dict[str, Any] = {
                            "ts": r_ts,
                            "user": me_uid if r % 2 else uid,
                            "text": r_text,
                            "thread_ts": ts,
                        }
                        if include_blocks:
                            r_msg["blocks"] = make_rich_blocks(r_text, other)
                        replies.append(r_msg)
                    threads_by_key[(did, ts)] = replies
                dm_msgs.append(msg)
            messages_by_channel[did] = dm_msgs

        # Generate rich messages for primary channels (especially C00000001 #engineering)
        for c_idx in range(min(5, n_channels)):
            cid = channels[c_idx]["id"]
            c_msgs: list[dict[str, Any]] = []
            for m in range(messages_per_channel):
                ts = f"{base_ts - m * 300}.{m:06d}"
                author = users[(m * 3 + c_idx) % min(18, len(users))]["id"]
                mention = users[(m * 5 + 1) % min(18, len(users))]["id"]
                mention2 = users[(m * 7 + 2) % min(18, len(users))]["id"]
                text = SAMPLE_TOPICS[(m + c_idx) % len(SAMPLE_TOPICS)].format(
                    mention=mention, mention2=mention2
                )
                msg = {"ts": ts, "user": author, "text": text}
                if include_blocks:
                    msg["blocks"] = make_rich_blocks(text, mention)
                if m % 5 == 0:
                    msg["attachments"] = [
                        {
                            "title": f"Incident Alert #{1000 + m}",
                            "text": "Service latency exceeded SLO threshold (p99 > 450ms for 5m).",
                            "fallback": f"Alert #{1000 + m}: latency SLO breach",
                        }
                    ]
                if m % 7 == 0:
                    msg["files"] = [
                        {
                            "id": f"F{m:08d}",
                            "title": f"trace-dump-{m}.json",
                            "mimetype": "application/json",
                            "size": 48120,
                            "permalink": f"{ws_url}files/{author}/F{m:08d}/trace-dump-{m}.json",
                        }
                    ]
                if m % 3 == 0:
                    msg["reactions"] = [
                        {"name": "eyes", "count": 3},
                        {"name": "white_check_mark", "count": 2},
                    ]
                if m % 10 == 0:
                    msg["thread_ts"] = ts
                    msg["reply_count"] = 6
                    replies = [msg]
                    for r in range(1, 7):
                        r_ts = f"{base_ts - m * 300 + r * 45}.000{r:03d}"
                        r_author = users[(m + r) % min(18, len(users))]["id"]
                        r_text = f"Reply #{r} on thread: checked logs and confirmed with <@{mention}>."
                        r_msg = {
                            "ts": r_ts,
                            "user": r_author,
                            "text": r_text,
                            "thread_ts": ts,
                        }
                        if include_blocks:
                            r_msg["blocks"] = make_rich_blocks(r_text, mention)
                        replies.append(r_msg)
                    threads_by_key[(cid, ts)] = replies
                c_msgs.append(msg)
            messages_by_channel[cid] = c_msgs

        return cls(
            workspace_id=ws_id,
            workspace_name=ws_name,
            workspace_url=ws_url,
            me_user_id=me_uid,
            users=users,
            users_by_id=users_by_id,
            channels=channels,
            dms=dms,
            messages_by_channel=messages_by_channel,
            threads_by_key=threads_by_key,
        )
