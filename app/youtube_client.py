from google.oauth2.credentials import Credentials
from datetime import datetime
from zoneinfo import ZoneInfo

from googleapiclient.discovery import Resource, build

from app import config, db

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
TOKEN_URI = "https://oauth2.googleapis.com/token"


def _quota_name(page_key: str) -> str:
    """Each YouTube channel has its own separate Google Cloud project and
    its own separate 10,000-unit daily quota -- track them under distinct
    names (matching the existing "platform:page_key" convention already
    used for multi-page Facebook/Instagram) instead of lumping every
    channel's usage into one shared "youtube" counter."""
    return "youtube" if page_key == config.DEFAULT_PAGE_KEY else f"youtube:{page_key}"


def execute(
    request, *, units: int = 1, quota_conn=None, page_key: str = config.DEFAULT_PAGE_KEY
):
    """Execute a YouTube request and record quota consumed by this bot."""
    try:
        return request.execute()
    finally:
        period = datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
        db.add_quota_usage(
            _quota_name(page_key),
            period,
            units,
            config.YOUTUBE_DAILY_QUOTA_LIMIT,
            conn=quota_conn,
        )


# comments.insert errors that will fail identically on every retry. Each
# retry still costs the full 50 units (YouTube charges a rejected write like
# a successful one), so one such row left in 'failed' burned ~2.4k units a
# day at 30-minute polling -- the single largest consumer of this project's
# 10k daily quota until it was found on 2026-10-07, when two rows (a deleted
# comment, and a thread with canReply=false) had been retried every cycle
# since 2026-09-24 and 2026-10-05.
PERMANENT_REPLY_FAILURE_REASONS = frozenset({
    "parentCommentNotFound",  # the comment was deleted
    "commentNotFound",
    "operationNotSupported",  # canReply=false: replies are off for this thread
    "commentsDisabled",
    "videoNotFound",
    "forbidden",
})


def _error_reasons(error: Exception) -> set[str]:
    reasons: set[str] = set()
    for detail in getattr(error, "error_details", []) or []:
        if isinstance(detail, dict) and detail.get("reason"):
            reasons.add(str(detail["reason"]))
    if not reasons:
        content = getattr(error, "content", b"")
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        reasons.update(
            reason
            for reason in PERMANENT_REPLY_FAILURE_REASONS | {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"}
            if reason in str(content)
        )
    return reasons


def is_permanent_reply_failure(error: Exception) -> bool:
    """Return whether a YouTube reply error can never succeed on retry."""
    return bool(_error_reasons(error) & PERMANENT_REPLY_FAILURE_REASONS)


def is_quota_exceeded(error: Exception) -> bool:
    """Return whether a YouTube API error reports exhausted daily quota."""
    quota_reasons = {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"}
    for detail in getattr(error, "error_details", []) or []:
        if isinstance(detail, dict) and detail.get("reason") in quota_reasons:
            return True
    content = getattr(error, "content", b"")
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    return any(reason in str(content) for reason in quota_reasons)


def get_client(page_key: str = config.DEFAULT_PAGE_KEY) -> Resource:
    """Build an authenticated client for one configured YouTube channel.

    The default page reads the live top-level YOUTUBE_* constants (not
    config.PAGES[...], which is frozen at import time and wouldn't see a
    test's patch.object(config, "YOUTUBE_REFRESH_TOKEN", ...)); any other
    configured channel reads its own config.PAGES entry.
    """
    if page_key == config.DEFAULT_PAGE_KEY:
        config.require(
            "YOUTUBE_OAUTH_CLIENT_ID", "YOUTUBE_OAUTH_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"
        )
        client_id = config.YOUTUBE_OAUTH_CLIENT_ID
        client_secret = config.YOUTUBE_OAUTH_CLIENT_SECRET
        refresh_token = config.YOUTUBE_REFRESH_TOKEN
    else:
        page = config.PAGES[page_key]
        if not (page.youtube_oauth_client_id and page.youtube_oauth_client_secret and page.youtube_refresh_token):
            raise RuntimeError(
                f"Missing YouTube OAuth config for page '{page_key}': set "
                "YOUTUBE_OAUTH_CLIENT_ID/YOUTUBE_OAUTH_CLIENT_SECRET/"
                f"YOUTUBE_REFRESH_TOKEN with this page's suffix in .env."
            )
        client_id = page.youtube_oauth_client_id
        client_secret = page.youtube_oauth_client_secret
        refresh_token = page.youtube_refresh_token
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
        scopes=SCOPES,
    )
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


_channel_id_cache: dict[str, str] = {}
_uploads_playlist_id_cache: dict[str, str] = {}


def update_reply(
    client: Resource, reply_id: str, text: str, *, page_key: str = config.DEFAULT_PAGE_KEY
) -> None:
    """Edit our own reply in place (comments.update, 50 quota units)."""
    execute(
        client.comments().update(
            part="snippet",
            body={"id": reply_id, "snippet": {"textOriginal": text}},
        ),
        units=50,
        page_key=page_key,
    )


def delete_reply(
    client: Resource, reply_id: str, *, page_key: str = config.DEFAULT_PAGE_KEY
) -> None:
    """Delete our own reply (comments.delete, 50 quota units)."""
    execute(client.comments().delete(id=reply_id), units=50, page_key=page_key)


def set_comment_hidden(
    client: Resource,
    comment_id: str,
    hidden: bool,
    *,
    page_key: str = config.DEFAULT_PAGE_KEY,
) -> None:
    """Hide a viewer's comment (moderation status 'rejected') or restore it.

    Rejected comments disappear from the public thread; the commenter is not
    notified. 50 quota units per call.
    """
    execute(
        client.comments().setModerationStatus(
            id=comment_id,
            moderationStatus="rejected" if hidden else "published",
        ),
        units=50,
        page_key=page_key,
    )


def get_my_channel_id(
    youtube: Resource, *, page_key: str = config.DEFAULT_PAGE_KEY
) -> str:
    """Return this channel's ID, cached for the process lifetime.

    A channel's own ID never changes for the life of its OAuth credential,
    so re-fetching it via the API every poll cycle forever (24x/day,
    indefinitely) was pure recurring quota waste.
    """
    if page_key in _channel_id_cache:
        return _channel_id_cache[page_key]
    resp = execute(youtube.channels().list(part="id", mine=True), page_key=page_key)
    items = resp.get("items", [])
    if not items:
        raise RuntimeError("No channel found for the authenticated account.")
    channel_id = items[0]["id"]
    _channel_id_cache[page_key] = channel_id
    return channel_id


def get_channel_statistics(
    youtube: Resource, *, quota_conn=None, page_key: str = config.DEFAULT_PAGE_KEY
) -> dict:
    """Subscriber, upload and lifetime view counts for the authenticated
    channel (channels.list part=statistics, 1 quota unit).

    YouTube publishes subscriber counts rounded to three significant figures
    once a channel passes 1,000, so day-to-day deltas on a small channel step
    rather than climb. A channel that hides its count returns followers=None.
    """
    resp = execute(
        youtube.channels().list(part="statistics", mine=True),
        quota_conn=quota_conn, page_key=page_key,
    )
    items = resp.get("items") or []
    if not items:
        raise RuntimeError("No channel found for the authenticated account.")
    stats = items[0].get("statistics") or {}
    hidden = str(stats.get("hiddenSubscriberCount", "")).lower() == "true"

    def count(name):
        value = stats.get(name)
        return int(value) if value not in (None, "") else None

    return {
        "followers": None if hidden else count("subscriberCount"),
        "content_count": count("videoCount"),
        "view_count": count("viewCount"),
    }


def get_video_channel_ids(
    youtube: Resource, video_ids, *, page_key: str = config.DEFAULT_PAGE_KEY
) -> dict[str, str]:
    """Return each video's owner channel ID, batching lookups to save quota."""
    unique_ids = list(dict.fromkeys(video_id for video_id in video_ids if video_id))
    owners = {}
    for start in range(0, len(unique_ids), 50):
        response = execute(
            youtube.videos().list(
                part="snippet", id=",".join(unique_ids[start:start + 50])
            ),
            page_key=page_key,
        )
        for item in response.get("items", []):
            owners[item["id"]] = item.get("snippet", {}).get("channelId", "")
    return owners


def get_video_stats(
    youtube: Resource, video_ids, *, quota_conn=None, page_key: str = config.DEFAULT_PAGE_KEY
) -> dict[str, dict]:
    """Return each video's view/like/comment counts, batching lookups to save quota.

    YouTube's Data API has no share-count field. A metric hidden by its owner
    is omitted by the API and comes through here as None.
    """
    unique_ids = list(dict.fromkeys(video_id for video_id in video_ids if video_id))
    stats: dict[str, dict] = {}
    for start in range(0, len(unique_ids), 50):
        response = execute(
            youtube.videos().list(
                part="statistics", id=",".join(unique_ids[start:start + 50])
            ),
            quota_conn=quota_conn,
            page_key=page_key,
        )
        for item in response.get("items", []):
            counts = item.get("statistics", {})
            stats[item["id"]] = {
                "view_count": int(counts["viewCount"]) if "viewCount" in counts else None,
                "like_count": int(counts["likeCount"]) if "likeCount" in counts else None,
                "comment_count": int(counts["commentCount"]) if "commentCount" in counts else None,
            }
    return stats


def find_own_reply(
    youtube: Resource,
    comment_id: str,
    channel_ids: str | set[str],
    *,
    page_key: str = config.DEFAULT_PAGE_KEY,
) -> str | None:
    """Search every reply page for a reply from any known channel identity."""
    own_ids = {channel_ids} if isinstance(channel_ids, str) else set(channel_ids)
    own_ids.discard("")
    request = youtube.comments().list(
        part="snippet", parentId=comment_id, maxResults=100, textFormat="plainText"
    )
    while request is not None:
        response = execute(request, page_key=page_key)
        for reply in response["items"]:
            author_channel = reply.get("snippet", {}).get("authorChannelId", {})
            author_channel_id = (
                author_channel.get("value")
                if isinstance(author_channel, dict)
                else author_channel
            )
            if author_channel_id in own_ids:
                return reply["id"]
        request = youtube.comments().list_next(request, response)
    return None


def get_uploads_playlist_id(
    youtube: Resource, *, page_key: str = config.DEFAULT_PAGE_KEY
) -> str:
    """Return this channel's uploads playlist ID, cached for the process
    lifetime -- like the channel ID, it never changes for the life of the
    OAuth credential, so re-fetching it every poll cycle forever is waste."""
    if page_key in _uploads_playlist_id_cache:
        return _uploads_playlist_id_cache[page_key]
    resp = execute(
        youtube.channels().list(part="contentDetails", mine=True), page_key=page_key
    )
    items = resp.get("items", [])
    if not items:
        raise RuntimeError("No channel found for the authenticated account.")
    playlist_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    _uploads_playlist_id_cache[page_key] = playlist_id
    return playlist_id


def iter_uploaded_video_ids(
    youtube: Resource, playlist_id: str, *, page_key: str = config.DEFAULT_PAGE_KEY
):
    request = youtube.playlistItems().list(
        part="contentDetails", playlistId=playlist_id, maxResults=50
    )
    while request is not None:
        response = execute(request, page_key=page_key)
        for item in response.get("items", []):
            yield item["contentDetails"]["videoId"]
        request = youtube.playlistItems().list_next(request, response)
