"""Compact, high-signal LLM-native transcript formatting (5x fewer tokens than raw JSON)."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import re
from typing import Any


def ts_to_iso(ts: str | None) -> str | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        epoch = float(ts)
        return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (ValueError, OSError, OverflowError):
        return None


def extract_block_text(blocks: list[Any]) -> str:
    """Fallback plain-text extractor when Slack puts content only inside blocks."""
    parts: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            ntype = node.get("type")
            if ntype in ("plain_text", "mrkdwn", "text") and isinstance(
                node.get("text"), str
            ):
                parts.append(node["text"])
                return
            if ntype == "user" and isinstance(node.get("user_id"), str):
                parts.append(f"<@{node['user_id']}>")
                return
            for key in ("text", "title", "elements", "fields", "accessory"):
                if key in node:
                    _walk(node[key])
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(blocks)
    return " ".join(p.strip() for p in parts if p and p.strip())


_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]{1,32})(?:\|([^>]+))?>")
_SPECIAL_MENTION_RE = re.compile(r"<!(channel|here|everyone)(?:\|[^>]+)?>")
_SUBTEAM_RE = re.compile(r"<!subteam\^[A-Z0-9]+\|(@?[^>]+)>")
_CHAN_LINK_RE = re.compile(r"<#([CDG][A-Z0-9]{1,32})\|([^>]+)>")


def resolve_mentions(text: str, user_names: dict[str, str]) -> str:
    if not text or "<" not in text:
        return text

    def _sub(match: re.Match[str]) -> str:
        uid = match.group(1)
        label = match.group(2)
        name = user_names.get(uid) or label
        return f"@{name}" if name else match.group(0)

    out = _MENTION_RE.sub(_sub, text)
    out = _SPECIAL_MENTION_RE.sub(lambda m: f"@{m.group(1)}", out)
    out = _SUBTEAM_RE.sub(
        lambda m: m.group(1) if m.group(1).startswith("@") else f"@{m.group(1)}", out
    )
    out = _CHAN_LINK_RE.sub(lambda m: f"#{m.group(2)}", out)
    return out


def _fmt_size(size: int | None) -> str:
    if not isinstance(size, int) or size < 0:
        return ""
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f}MB"
    if size >= 1024:
        return f"{round(size / 1024)}KB"
    return f"{size}B"


def _permalink_suffix(permalink: str | None, include_channel: bool = False) -> str:
    if not permalink:
        return ""
    if include_channel and "/archives/" in permalink:
        return permalink[permalink.find("/archives/") + len("/archives/") :]
    idx = permalink.rfind("/p")
    return permalink[idx + 1 :] if idx != -1 else permalink


def _format_message_line(
    msg: dict[str, Any], include_channel: bool = False, indent: str = ""
) -> str:
    iso = msg.get("iso") or ts_to_iso(msg.get("ts")) or msg.get("ts", "")
    author = msg.get("author") or msg.get("user") or msg.get("bot_id") or "unknown"
    p_ref = _permalink_suffix(msg.get("permalink"), include_channel=include_channel)
    ch_tag = ""
    if include_channel:
        cname = msg.get("channel_name")
        cid = msg.get("channel_id", "")
        ch_tag = f" #{cname}" if cname else (f" {cid}" if cid else "")
    replies_tag = f" [{msg['reply_count']} replies]" if msg.get("reply_count") else ""
    trunc_tag = " [EXCERPT]" if msg.get("content_truncated") else ""
    head = f"{indent}[{iso}{ch_tag} | {p_ref}] {author}{replies_tag}{trunc_tag}:"
    body = html.unescape(str(msg.get("text", "")).strip())
    if body and "\n" in body:
        indented_body = "\n".join(f"{indent}{ln}" for ln in body.splitlines())
        lines = [f"{head}\n{indented_body}"]
    elif body:
        lines = [f"{head} {body}"]
    else:
        lines = [head]

    extras: list[str] = []
    for att in msg.get("attachments", ()):
        title = att.get("title") or att.get("fallback") or ""
        atext = att.get("text") or ""
        snippet = f"{title}: {atext}" if (title and atext) else (title or atext)
        if snippet:
            extras.append(f"att: {snippet[:140]}")
    for f in msg.get("files", ()):
        ftitle = f.get("title") or f.get("id") or "file"
        fsize = _fmt_size(f.get("size"))
        extras.append(f"file: {ftitle}" + (f" ({fsize})" if fsize else ""))
    if msg.get("reactions"):
        reacts = ", ".join(
            f"{r.get('name', '?')}×{r.get('count', 1)}" for r in msg["reactions"]
        )
        extras.append(f"react: {reacts}")
    if extras:
        lines.append(f"{indent}  [" + " | ".join(extras) + "]")

    for rep in msg.get("replies", ()):
        lines.append(
            _format_message_line(rep, include_channel=False, indent=indent + "  ↳ ")
        )
    return "\n".join(lines)


def format_messages_compact(page: dict[str, Any]) -> str:
    ws = page.get("workspace_id", "")
    scope = page.get("scope", {})
    items = page.get("items", [])
    order = page.get("order", "")
    complete = "true" if page.get("complete") else "false"
    method = scope.get("method", "")
    include_channel = method == "search.messages"

    ch_label = ""
    base_url = ""
    if items:
        first_link = items[0].get("permalink", "")
        if not include_channel and "/p" in first_link:
            base_url = first_link[: first_link.rfind("/p") + 1]
        elif include_channel and "/archives/" in first_link:
            base_url = first_link[: first_link.find("/archives/") + len("/archives/")]
    if page.get("channel_name"):
        cname = str(page["channel_name"])
        prefix = "" if cname.startswith("DM:") else "#"
        ch_label = f"{prefix}{cname} ({scope.get('channel', '')}) | "
    elif scope.get("channel"):
        ch_label = f"{scope['channel']} | "
    elif scope.get("query"):
        ch_label = f'search:"{scope["query"]}" | '

    total_part = f"/{page['total']}" if page.get("total") is not None else ""
    header_parts = [
        f"{ch_label}ws={ws}",
        f"{len(items)}{total_part} msgs",
        order,
        f"complete={complete}",
    ]
    if page.get("truncated"):
        header_parts.append("truncated=true")
    if page.get("warning"):
        header_parts.append(f"warning={page['warning']}")
    if base_url:
        header_parts.append(f"base={base_url}")

    out = ["# " + " | ".join(p for p in header_parts if p)]
    for item in items:
        out.append(_format_message_line(item, include_channel=include_channel))
    if page.get("next_cursor"):
        out.append(f"next_cursor={page['next_cursor']}")
    return "\n".join(out)


def format_channels_compact(page: dict[str, Any]) -> str:
    ws = page.get("workspace_id", "")
    items = page.get("items", [])
    complete = "true" if page.get("complete") else "false"
    order = page.get("order", "")
    header = f"# Conversations | ws={ws} | {len(items)} items | {order} | complete={complete}"
    if page.get("warning"):
        header += f" | warning={page['warning']}"
    out = [header]
    for c in items:
        if "conversation_id" in c and "person" in c:
            p = c["person"]
            name = (
                p.get("real_name")
                or p.get("display_name")
                or p.get("name")
                or p.get("id", "")
            )
            handle = f"@{p['name']}" if p.get("name") else ""
            latest = (
                c.get("latest_iso")
                or ts_to_iso(c.get("latest_ts"))
                or c.get("latest_ts")
                or "none"
            )
            unread = f" | unread={c['unread_count']}" if c.get("unread_count") else ""
            out.append(
                f"- {c['conversation_id']} | {name} ({handle} {p.get('id', '')}) | latest={latest}{unread}"
            )
        else:
            cid = c.get("id", "")
            if c.get("is_im"):
                pname = c.get("person_name") or c.get("user") or ""
                out.append(f"- {cid} | DM: {pname} ({c.get('user', '')})")
            else:
                kind = (
                    "mpim"
                    if c.get("is_mpim")
                    else ("private" if c.get("is_private") else "public")
                )
                n_mem = c.get("num_members")
                members = (
                    f" | {n_mem} {'member' if n_mem == 1 else 'members'}"
                    if n_mem
                    else ""
                )
                topic = f" | {html.unescape(c['topic'])[:80]}" if c.get("topic") else ""
                out.append(f"- {cid} | #{c.get('name', '')} ({kind}{members}){topic}")
    if page.get("next_cursor"):
        out.append(f"next_cursor={page['next_cursor']}")
    return "\n".join(out)


def format_people_compact(page: dict[str, Any]) -> str:
    ws = page.get("workspace_id", "")
    items = page.get("items", [])
    complete = "true" if page.get("complete") else "false"
    res = f" | resolution={page['resolution']}" if page.get("resolution") else ""
    header = f"# People | ws={ws} | {len(items)} items{res} | complete={complete}"
    if page.get("warning"):
        header += f" | warning={page['warning']}"
    out = [header]
    for item in items:
        if "person" in item:
            p = item["person"]
            dm = f" | dm={item['conversation_id']}"
        else:
            p = item
            dm = f" | dm={p['dm_id']}" if p.get("dm_id") else ""
        name = p.get("real_name") or p.get("display_name") or p.get("name") or ""
        parts = [f"{name} (@{p.get('name', '')})", p.get("id", "")]
        if p.get("email"):
            parts.append(p["email"])
        if p.get("title"):
            parts.append(p["title"])
        out.append("- " + " | ".join(x for x in parts if x) + dm)
    if page.get("next_cursor"):
        out.append(f"next_cursor={page['next_cursor']}")
    return "\n".join(out)
