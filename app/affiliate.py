"""Comment an affiliate link on the Page's own new Facebook posts and reels.

Rules live in data/affiliate_links.json (see config/affiliate_links.example.json),
re-read for every post so links can be edited without a restart. A post gets at
most one comment, from the first rule whose hashtag appears in its caption.
AFFILIATE_COMMENTS_MODE is "off" (default), "dry_run" or "live".
"""

import json
import re

from app import config, db, meta_client

_HASHTAG = re.compile(r"#[^\s#.,!?;:()\[\]{}'\"|।]+")
# Feed items that are a post by itself (comments, reactions etc. are not).
_POST_ITEMS = ("status", "photo", "video", "reel", "share", "post")


def load_rules(page_key: str) -> list[dict]:
    """Return page_key's valid rules as [{"tags": set, "comment": str}]."""
    try:
        data = json.loads(config.AFFILIATE_LINKS_PATH.read_text(encoding="utf-8"))
        page = data.get(page_key) or {}
        disclosure = page.get("disclosure", "").strip()
        rules = []
        for rule in page.get("rules", []):
            tags = {"#" + tag.lstrip("#").casefold() for tag in rule["tags"]}
            comment = rule["comment"].strip()
            if tags and comment:
                if disclosure:
                    comment = f"{comment}\n\n{disclosure}"
                rules.append({"tags": tags, "comment": comment})
        return rules
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"Ignoring invalid {config.AFFILIATE_LINKS_PATH}: {exc!r}", flush=True)
        return []


def match_comment(caption: str, rules: list[dict]) -> str | None:
    found = {tag.casefold() for tag in _HASHTAG.findall(caption)}
    return next((rule["comment"] for rule in rules if rule["tags"] & found), None)


def extract_post_events(payload: dict) -> list[dict]:
    """New published posts written by a configured Page itself."""
    if config.AFFILIATE_COMMENTS_MODE == "off" or payload.get("object") != "page":
        return []
    events = []
    for entry in payload.get("entry", []):
        page_key = config.resolve_page_key("facebook", entry.get("id", ""))
        if page_key is None or not load_rules(page_key):
            continue
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            if (
                change.get("field") == "feed"
                and value.get("item") in _POST_ITEMS
                and value.get("verb") == "add"
                and value.get("published", 1) != 0
                and value.get("post_id")
                # Visitor posts on the Page must never get a link.
                and (value.get("from") or {}).get("id")
                == config.PAGES[page_key].facebook_page_id
            ):
                events.append({
                    "kind": "affiliate_post",
                    "platform": "facebook",
                    "page_key": page_key,
                    "post_id": value["post_id"],
                    "text": value.get("message", ""),
                    "published_at": str(value.get("created_time", "")),
                })
    return events


def process_post(event: dict) -> None:
    mode = config.AFFILIATE_COMMENTS_MODE
    if mode == "off":
        return
    page_key, post_id = event["page_key"], event["post_id"]
    rules = load_rules(page_key)
    if not rules:
        return
    caption = event.get("text") or meta_client.get_facebook_post_message(
        post_id, page_key=page_key
    )
    comment = match_comment(caption, rules)
    if comment is None:
        return
    # Claimed and committed before the write: a post that was claimed is never
    # commented again, even if Meta's answer to the write was lost.
    with db.connect() as conn:
        if not db.claim_affiliate_post(conn, post_id, page_key=page_key, message=comment):
            return
    if mode != "live":
        with db.connect() as conn:
            db.finish_affiliate_post(conn, post_id, status="dry_run")
        print(f"Dry run: would comment on post {post_id}:\n{comment}", flush=True)
        return
    try:
        comment_id = meta_client.comment_on_facebook_post(
            post_id, comment, page_key=page_key
        )
    except Exception:
        with db.connect() as conn:
            db.finish_affiliate_post(conn, post_id, status="failed")
        raise
    with db.connect() as conn:
        db.finish_affiliate_post(conn, post_id, status="posted", comment_id=comment_id)
    print(f"Posted affiliate comment on post {post_id}.", flush=True)
