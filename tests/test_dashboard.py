import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from werkzeug.security import generate_password_hash

from app import analytics, config, db, dashboard


def _seed_two_snapshots(
    conn,
    *,
    video_id: str,
    video_title: str,
    first: tuple[int, int, int],
    second: tuple[int, int, int],
    platform: str = "youtube",
):
    """Write the two history rows video_stats_growth needs to measure a delta.

    Since the Insights page lost its lifetime view (YouTube Developer Policy
    III.E.4 caps displayed statistics at 30 days), every window is a
    first-to-last delta and video_stats_growth skips any video with fewer
    than two snapshots inside it -- so a single upsert now renders nothing.
    """
    for views, likes, comments in (first, second):
        db.upsert_video_stats(
            conn, platform=platform, video_id=video_id,
            page_key=config.DEFAULT_PAGE_KEY, video_title=video_title,
            view_count=views, like_count=likes,
            share_count=None, comment_count=comments,
        )


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(db, "DB_PATH", Path(self.temp.name) / "comments.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        data_dir = patch.object(config, "DATA_DIR", Path(self.temp.name))
        data_dir.start()
        self.addCleanup(data_dir.stop)
        username = patch.object(config, "DASHBOARD_USERNAME", "admin")
        password = patch.object(
            config, "DASHBOARD_PASSWORD_HASH", generate_password_hash("secret")
        )
        username.start()
        password.start()
        self.addCleanup(username.stop)
        self.addCleanup(password.stop)
        dashboard._login_failures.clear()
        db.init_db()
        self.app = dashboard.create_app()
        self.client = self.app.test_client()
        with self.client.session_transaction() as auth_session:
            auth_session["dashboard_authenticated"] = True
            auth_session["dashboard_auth_version"] = 1
            auth_session["dashboard_username"] = "admin"
        with db.connect() as conn:
            db.insert_comment(
                conn,
                comment_id="c1",
                platform="youtube",
                video_id="vid",
                video_title="Aarti",
                author="viewer",
                text="What time is aarti?",
                published_at="",
                draft_reply="Aarti time is in the description.",
            )

    def test_pending_review_tab_is_shown(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'<header class="site-header workspace-header">', page.data)
        self.assertIn(b'<div class="topbar">', page.data)
        self.assertIn(b'class="topbar-title" href="/">Social Comment Bot</a>', page.data)
        self.assertNotIn(b'class="service-nav"', page.data)
        self.assertIn(b"Social Comment Bot", page.data)
        self.assertNotIn(b"Gateway operational", page.data)
        self.assertIn(b'<footer class="site-footer">', page.data)
        self.assertIn(b"Capture. Curate. Publish.", page.data)
        self.assertIn(b"Gateway health", page.data)
        self.assertIn(b'id="auto-refresh"', page.data)
        self.assertIn(b'aria-label="Enable auto refresh"', page.data)
        self.assertIn(b"comment-dashboard-auto-refresh", page.data)
        self.assertNotIn(b">Auto refresh</button>", page.data)
        self.assertNotIn(b"All timestamps shown in IST", page.data)
        self.assertIn(b"Community workspace", page.data)
        # .stat-label renders what the status_label filter returns (no
        # title-casing) -- visual capitalization comes from CSS text-transform.
        # Unlabelled statuses keep the bare underscores -> spaces form;
        # already_replied has a STATUS_LABELS entry because "already replied"
        # read as a count of replies the bot had sent.
        self.assertIn(b"pending review", page.data)
        self.assertIn(b"posting", page.data)
        self.assertIn(b"Answered by you", page.data)
        self.assertNotIn(b"already replied", page.data)
        self.assertIn(b"rejected", page.data)
        # Moved to the dedicated /faq page -- no longer on the main dashboard.
        self.assertNotIn(b'class="overview-grid"', page.data)
        self.assertNotIn(b"How to read these numbers", page.data)
        self.assertNotIn(b"Why are these two numbers different?", page.data)
        self.assertNotIn(b"API quota usage", page.data)
        self.assertNotIn(
            b"Review conversations and monitor automated replies", page.data
        )
        self.assertIn(b"status=pending_review", page.data)
        self.assertIn(b"status=posted", page.data)
        self.assertNotIn(b"status=approved", page.data)
        pending = self.client.get("/?status=pending_review")
        self.assertIn(b"What time is aarti?", pending.data)
        self.assertIn(b"pending review", pending.data)

    def test_authenticated_page_reuses_one_encrypted_connection(self):
        with patch.object(db, "open_connection", wraps=db.open_connection) as open_db:
            page = self.client.get("/")

        self.assertEqual(page.status_code, 200)
        self.assertEqual(open_db.call_count, 1)

    def test_faq_page_shows_count_guide(self):
        page = self.client.get("/faq")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"How to read these numbers", page.data)
        self.assertIn(b"Pending review", page.data)
        self.assertIn(b"Why do", page.data)

    def test_settings_page_lists_policy_links(self):
        page = self.client.get("/settings")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b'href="/profile/password"', page.data)
        self.assertNotIn(b'Account &amp; security', page.data)
        self.assertIn(b'href="/signup"', page.data)
        self.assertIn(b'href="/privacy"', page.data)
        self.assertIn(b'href="/terms"', page.data)
        self.assertIn(b'href="/datadeletion"', page.data)

    def test_faq_and_settings_require_login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        self.assertEqual(self.client.get("/faq").status_code, 302)
        self.assertEqual(self.client.get("/settings").status_code, 302)

    def test_selected_platform_shows_its_quota(self):
        with db.connect() as conn:
            conn.execute(
                """INSERT INTO api_quota_usage
                   (platform, period_key, used, limit_value, updated_at)
                   VALUES ('instagram', 'rolling', 17, 100, '2026-09-08T00:00:00+00:00')"""
            )
        page = self.client.get("/?platform=instagram")
        self.assertIn(b">17%</strong><span>Used", page.data)
        self.assertIn(b">83%</strong><span>Remaining", page.data)
        self.assertNotIn(b"YouTube resets", page.data)

    def test_activity_summary_shows_24_hour_week_and_30_day_totals(self):
        # Timestamps are relative to now, never absolute. The assertions
        # further down read a page rendered by self.client, and that render
        # has no reference_time to inject -- it always uses the real clock.
        # With fixed dates the test therefore passed only while the wall
        # clock stayed inside the 30-day window of the hardcoded values: a
        # 2026-09-03 row aged out on 2026-10-03 and broke CI the next day,
        # on a commit that had not touched any of this.
        reference = datetime.now(timezone.utc)
        hours_2 = (reference - timedelta(hours=2)).isoformat()
        minutes_30 = (reference - timedelta(minutes=30)).isoformat()
        days_4 = (reference - timedelta(days=4)).isoformat()
        with db.connect() as conn:
            db.update_status(conn, "c1", "posted", reply_comment_id="reply")
            # Created 2h ago but replied 30m ago: outside the 1 Hour
            # "received" count, inside its "posted" count.
            conn.execute(
                "UPDATE comments SET created_at = ?, updated_at = ? WHERE comment_id = 'c1'",
                (hours_2, minutes_30),
            )
            db.insert_comment(
                conn, comment_id="week", platform="facebook", video_id="post",
                video_title="Post", author="viewer", text="Hello",
                published_at="", draft_reply="🙏",
            )
            db.update_status(conn, "week", "already_replied", reply_comment_id="manual")
            # 4 days back: in the 7 Day and 30 Days windows, out of the
            # 1 Hour and 24 Hours ones.
            conn.execute(
                "UPDATE comments SET created_at = ?, updated_at = ? WHERE comment_id = 'week'",
                (days_4, days_4),
            )
            activity = db.activity_summary(conn, reference_time=reference)

        self.assertEqual(
            activity,
            [
                {"label": "1 Hour", "received": 0, "posted": 1, "already_replied": 0, "handled": 1, "detailed_posted": 1},
                {"label": "24 Hours", "received": 1, "posted": 1, "already_replied": 0, "handled": 1, "detailed_posted": 1},
                {"label": "7 Day", "received": 2, "posted": 1, "already_replied": 1, "handled": 2, "detailed_posted": 1},
                {"label": "30 Days", "received": 2, "posted": 1, "already_replied": 1, "handled": 2, "detailed_posted": 1},
            ],
        )
        page = self.client.get("/")
        self.assertIn(b"1 Hour", page.data)
        self.assertIn(b"24 Hours", page.data)
        self.assertIn(b"7 Day", page.data)
        # 30 days is the longest window YouTube Developer Policy III.E.4
        # allows statistics to be displayed over.
        self.assertIn(b"30 Days", page.data)
        self.assertNotIn(b"365 Days", page.data)
        self.assertEqual(page.data.count(b'<button class="range-button'), 4)
        self.assertIn(b"Bot replies sent", page.data)
        self.assertIn(b"Comments taken care of", page.data)

        facebook = self.client.get("/?status=already_replied&platform=facebook")
        self.assertIn(b'<body class="theme-facebook">', facebook.data)
        self.assertIn(b'class="activity-platform active" href="/?status=already_replied&amp;platform=facebook"', facebook.data)
        self.assertIn(b'<span class="stat-label">Answered by you</span><span class="stat-value">1</span>', facebook.data)
        self.assertIn(b'data-received="1"', facebook.data)
        self.assertIn(b'data-already="1"', facebook.data)

        youtube = self.client.get("/?status=posted&platform=youtube")
        self.assertIn(b'<body class="theme-youtube">', youtube.data)
        self.assertIn(b'<span class="stat-label">posted</span><span class="stat-value">1</span>', youtube.data)
        self.assertIn(b'data-posted="1"', youtube.data)

        instagram = self.client.get("/?status=posted&platform=instagram")
        self.assertIn(b'<body class="theme-instagram">', instagram.data)

    def test_posted_failed_and_already_replied_tabs(self):
        with db.connect() as conn:
            db.update_status(conn, "c1", "posted", reply_comment_id="r1", error="")
        posted = self.client.get("/?status=posted")
        self.assertIn(b"Posted (IST)", posted.data)
        self.assertIn(b">r1<", posted.data)
        with db.connect() as conn:
            db.insert_comment(
                conn, comment_id="c2", platform="facebook", video_id="post",
                video_title="Post", author="bhakta", text="Jai Maa",
                published_at="", draft_reply="🙏",
            )
            db.update_status(conn, "c2", "failed", error="token expired")
            db.insert_comment(
                conn, comment_id="c3", platform="instagram", video_id="media",
                video_title="Reel", author="fan", text="Nice",
                published_at="", draft_reply="",
            )
            db.update_status(conn, "c3", "already_replied", reply_comment_id="manual")
        failed = self.client.get("/?status=failed")
        self.assertIn(b"token expired", failed.data)
        self.assertIn(b"Retry failed replies", failed.data)
        already = self.client.get("/?status=already_replied")
        self.assertIn(b"already_replied", already.data)
        self.assertIn(b">manual<", already.data)

    def test_bulk_retry_runs_failed_only_for_selected_platform(self):
        with db.connect() as conn:
            db.update_status(conn, "c1", "failed", error="temporary")
        self.client.get("/?status=failed&platform=youtube")
        with self.client.session_transaction() as auth_session:
            csrf_token = auth_session["csrf_token"]

        def run_thread_immediately():
            call = thread.call_args
            call.kwargs["target"](*call.kwargs["args"])

        with patch.object(dashboard, "post_approved") as retry, \
             patch.object(dashboard.threading, "Thread") as thread:
            thread.return_value.start.side_effect = run_thread_immediately
            response = self.client.post(
                "/comments/retry-failed",
                data={"csrf_token": csrf_token, "platform": "youtube"},
            )

        self.assertEqual(response.status_code, 302)
        retry.assert_called_once_with(
            platform="youtube",
            only_failed=True,
            like_comments=False,
            limit=dashboard.FAILED_RETRY_LIMIT,
            activity_log_path=Path(self.temp.name) / "polling.log",
        )
        retry_log = (Path(self.temp.name) / "polling.log").read_text()
        self.assertIn("Dashboard failed-reply retry started", retry_log)
        self.assertIn("Dashboard failed-reply retry finished", retry_log)

    def test_comments_are_sorted_by_posted_time_newest_first(self):
        with db.connect() as conn:
            db.insert_comment(
                conn, comment_id="newest", platform="facebook", video_id="post",
                video_title="Post", author="new author", text="New activity",
                published_at="", draft_reply="🙏",
            )
            db.update_status(conn, "c1", "posted", reply_comment_id="old-reply")
            db.update_status(conn, "newest", "posted", reply_comment_id="new-reply")
            conn.execute(
                "UPDATE comments SET updated_at = ? WHERE comment_id = ?",
                ("2026-09-07T10:00:00+00:00", "c1"),
            )
            conn.execute(
                "UPDATE comments SET updated_at = ? WHERE comment_id = ?",
                ("2026-09-07T11:00:00+00:00", "newest"),
            )
            rows = db.list_comments(conn, status="posted")

        self.assertEqual([row["comment_id"] for row in rows], ["newest", "c1"])

    def test_posted_column_sort_button_toggles_order(self):
        with db.connect() as conn:
            db.update_status(conn, "c1", "posted", reply_comment_id="reply")
        descending = self.client.get("/?status=posted")
        self.assertIn(b'class="sort-button"', descending.data)
        self.assertIn(b'sort=asc', descending.data)
        self.assertIn("↓".encode(), descending.data)

        ascending = self.client.get("/?status=posted&sort=asc")
        self.assertIn(b'sort=desc', ascending.data)
        self.assertIn("↑".encode(), ascending.data)

    def test_gateway_health_is_on_settings_page_not_the_banner(self):
        page = self.client.get("/")
        self.assertNotIn(b"Gateway Health", page.data)
        self.assertNotIn(b'class="service-nav"', page.data)
        self.assertNotIn(b'class="service-link"', page.data)
        settings_page = self.client.get("/settings")
        self.assertIn(b"Gateway Health", settings_page.data)
        self.assertIn(b'href="/health"', settings_page.data)

    def test_comment_table_paginates_in_batches_of_fifty(self):
        with db.connect() as conn:
            db.update_status(conn, "c1", "posted", reply_comment_id="reply-c1")
            for index in range(100):
                comment_id = f"page-comment-{index:03d}"
                db.insert_comment(
                    conn,
                    comment_id=comment_id,
                    platform="youtube",
                    video_id="video",
                    video_title="Title",
                    author="viewer",
                    text=f"Comment {index}",
                    published_at="",
                    draft_reply="🙏",
                )
                db.update_status(
                    conn, comment_id, "posted", reply_comment_id=f"reply-{index}"
                )

        # 101 total posted comments (100 seeded + the pre-existing "c1") at
        # 50 per page -> 3 pages: 50, 50, 1.
        first_page = self.client.get("/?status=posted")
        self.assertIn(b"Page 1 of 3", first_page.data)
        self.assertIn(b"Next", first_page.data)
        self.assertEqual(first_page.data.count(b"<tbody>") , 1)
        self.assertEqual(first_page.data.count(b"<tr>"), 51)

        last_page = self.client.get("/?status=posted&page=3")
        self.assertIn(b"Page 3 of 3", last_page.data)
        self.assertIn(b"Previous", last_page.data)

        # Bottom-right count: this page's range against the filtered total.
        def page_count(data):
            return " ".join(data.decode().split('class="page-count">', 1)[1].split("</p>", 1)[0]
                            .replace("<strong>", "").replace("</strong>", "").split())
        self.assertEqual(page_count(first_page.data), "Showing 1–50 of 101 comments")
        self.assertEqual(page_count(last_page.data), "Showing 101–101 of 101 comments")
        self.assertEqual(last_page.data.count(b"<tr>"), 2)

    def test_retry_posts_failed_comment(self):
        with db.connect() as conn:
            db.update_status(conn, "c1", "failed", error="token expired")

        def fake_post(**_kwargs):
            with db.connect() as conn:
                db.update_status(conn, "c1", "posted", reply_comment_id="r1", error="")
            return 1

        with patch.object(dashboard, "post_approved", side_effect=fake_post) as send:
            response = self.client.post(
                "/comments/c1/publish?status=failed",
                data={"draft_reply": "Updated"},
            )
        send.assert_called_once()
        self.assertEqual(response.status_code, 302)
        self.assertIn("status=posted", response.headers["Location"])
        with db.connect() as conn:
            self.assertEqual(db.get_comment(conn, "c1")["draft_reply"], "Updated")

    def _posted(self, comment_id="e1", platform="youtube", reply="r1", draft="Wrong reply"):
        with db.connect() as conn:
            db.insert_comment(
                conn, comment_id=comment_id, video_id="v", video_title="T",
                author="A", text="hi", published_at="", draft_reply=draft,
                platform=platform,
            )
            db.update_status(conn, comment_id, "posted", reply_comment_id=reply)
        with self.client.session_transaction() as sess:
            sess["csrf_token"] = "tok"

    def _edit(self, comment_id, text, token="tok"):
        return self.client.post(
            f"/comments/{comment_id}/edit",
            data={"draft_reply": text, "csrf_token": token},
        )

    def test_edit_youtube_reply_updates_platform_and_row(self):
        self._posted()
        with patch.object(dashboard.youtube_client, "get_client", return_value="yt"), \
             patch.object(dashboard.youtube_client, "update_reply") as update:
            response = self._edit("e1", "Fixed reply")
        self.assertEqual(response.status_code, 302)
        update.assert_called_once_with("yt", "r1", "Fixed reply", page_key=config.DEFAULT_PAGE_KEY)
        with db.connect() as conn:
            row = db.get_comment(conn, "e1")
        self.assertEqual(row["draft_reply"], "Fixed reply")
        self.assertEqual(row["status"], "posted")
        self.assertTrue(row["reply_edited_at"])

    def test_edit_facebook_reply_calls_graph(self):
        self._posted("f1", "facebook", "fr1")
        with patch.object(dashboard.meta_client, "edit_comment") as edit:
            self._edit("f1", "Fixed")
        edit.assert_called_once_with("fr1", "Fixed", page_key=config.DEFAULT_PAGE_KEY)

    def test_edit_instagram_reposts_then_deletes_old_reply(self):
        self._posted("i1", "instagram", "old")
        calls = []
        with patch.object(dashboard.meta_client, "reply_to_comment",
                          side_effect=lambda *a, **k: calls.append("post") or "new"), \
             patch.object(dashboard.meta_client, "delete_comment",
                          side_effect=lambda *a, **k: calls.append("delete")):
            self._edit("i1", "Fixed")
        self.assertEqual(calls, ["post", "delete"])
        with db.connect() as conn:
            self.assertEqual(db.get_comment(conn, "i1")["reply_comment_id"], "new")

    def test_edit_failure_leaves_row_untouched(self):
        self._posted()
        with patch.object(dashboard.youtube_client, "get_client", side_effect=RuntimeError("boom")):
            self._edit("e1", "Fixed reply")
        with db.connect() as conn:
            row = db.get_comment(conn, "e1")
        self.assertEqual(row["draft_reply"], "Wrong reply")
        self.assertFalse(row["reply_edited_at"])

    def test_edit_rejects_bad_csrf_empty_and_unposted(self):
        self._posted()
        with patch.object(dashboard.youtube_client, "update_reply") as update:
            self.assertEqual(self._edit("e1", "x", token="bad").status_code, 400)
            self._edit("e1", "   ")
            self._edit("c1", "x")  # seeded row is not posted
        update.assert_not_called()

    def test_posted_row_shows_edit_button(self):
        self._posted()
        page = self.client.get("/?status=posted").data
        self.assertIn(b"<summary>Edit</summary>", page)
        self.assertIn(b'id="comments-table"', page)  # column-resize script hook

    def _hide(self, comment_id, hidden="1", token="tok"):
        return self.client.post(
            f"/comments/{comment_id}/hide", data={"csrf_token": token, "hidden": hidden}
        )

    def test_hide_youtube_comment_rejects_unanswered_row(self):
        with self.client.session_transaction() as sess:
            sess["csrf_token"] = "tok"
        with patch.object(dashboard.youtube_client, "get_client", return_value="yt"), \
             patch.object(dashboard.youtube_client, "set_comment_hidden") as hide:
            self._hide("c1")
        hide.assert_called_once_with("yt", "c1", True, page_key=config.DEFAULT_PAGE_KEY)
        with db.connect() as conn:
            row = db.get_comment(conn, "c1")
        self.assertTrue(row["comment_hidden_at"])
        self.assertEqual(row["status"], "rejected")  # bot must not reply

    def test_hide_facebook_and_instagram_use_meta(self):
        for cid, platform in (("fh", "facebook"), ("ih", "instagram")):
            self._posted(cid, platform, "r")
            with patch.object(dashboard.meta_client, "set_comment_hidden") as hide:
                self._hide(cid)
            hide.assert_called_once_with(
                cid, True, platform=platform, page_key=config.DEFAULT_PAGE_KEY
            )
            with db.connect() as conn:
                row = db.get_comment(conn, cid)
            self.assertEqual(row["status"], "posted")  # existing reply kept
            self.assertTrue(row["comment_hidden_at"])

    def test_unhide_clears_flag_and_failure_changes_nothing(self):
        self._posted("fh", "facebook", "r")
        with patch.object(dashboard.meta_client, "set_comment_hidden"):
            self._hide("fh")
            self._hide("fh", hidden="0")
        with db.connect() as conn:
            self.assertFalse(db.get_comment(conn, "fh")["comment_hidden_at"])
        with patch.object(dashboard.meta_client, "set_comment_hidden", side_effect=RuntimeError("no")):
            self._hide("fh")
        with db.connect() as conn:
            self.assertFalse(db.get_comment(conn, "fh")["comment_hidden_at"])

    def test_delete_reply_marks_row_so_bot_will_not_reply_again(self):
        self._posted()
        with patch.object(dashboard.youtube_client, "get_client", return_value="yt"), \
             patch.object(dashboard.youtube_client, "delete_reply") as delete:
            self.client.post("/comments/e1/delete-reply", data={"csrf_token": "tok"})
        delete.assert_called_once_with("yt", "r1", page_key=config.DEFAULT_PAGE_KEY)
        with db.connect() as conn:
            row = db.get_comment(conn, "e1")
        self.assertEqual(row["status"], "rejected")
        self.assertFalse(row["reply_comment_id"])
        self.assertTrue(row["reply_deleted_at"])

    def test_delete_reply_guards(self):
        self._posted()
        with patch.object(dashboard.youtube_client, "delete_reply") as delete:
            self.assertEqual(
                self.client.post("/comments/e1/delete-reply", data={"csrf_token": "bad"}).status_code, 400
            )
            self.client.post("/comments/c1/delete-reply", data={"csrf_token": "tok"})  # not posted
        delete.assert_not_called()

    def test_actions_column_offers_hide_and_delete(self):
        self._posted()
        page = self.client.get("/?status=posted").data
        self.assertIn(b"Hide</button>", page)
        self.assertIn(b"<summary>Delete</summary>", page)

    def test_require_port_rejects_occupied_port(self):
        occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        occupied.bind(("127.0.0.1", 0))
        self.addCleanup(occupied.close)
        busy = occupied.getsockname()[1]
        with self.assertRaisesRegex(RuntimeError, "already in use"):
            dashboard.require_port("127.0.0.1", busy)

    def test_dashboard_hosts_meta_webhook_verification(self):
        with patch.object(config, "META_WEBHOOK_VERIFY_TOKEN", "verify"):
            response = self.client.get(
                "/webhooks/meta?hub.mode=subscribe&hub.verify_token=verify&hub.challenge=321"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "321")

    def test_health_page_and_machine_readable_endpoint(self):
        page = self.client.get("/health")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Gateway is healthy", page.data)
        self.assertIn(b'data-back-fallback="/settings"', page.data)
        self.assertIn(b'/static/js/page-navigation.js', page.data)
        self.assertIn(b'aria-label="Open My Profile menu"', page.data)
        self.assertEqual(self.client.get("/api/health").json, {"status": "ok"})

    def test_dashboard_requires_login_and_accepts_valid_credentials(self):
        client = self.app.test_client()
        redirect_response = client.get("/?status=posted")
        self.assertEqual(redirect_response.status_code, 302)
        self.assertIn("/login?next=", redirect_response.headers["Location"])

        login_page = client.get("/login?next=/?status=posted")
        self.assertIn(b"Welcome back", login_page.data)
        self.assertNotIn(b"Create an account", login_page.data)
        with client.session_transaction() as login_session:
            csrf_token = login_session["csrf_token"]
        invalid = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "wrong",
                "csrf_token": csrf_token,
            },
        )
        self.assertEqual(invalid.status_code, 401)
        valid = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "secret",
                "csrf_token": csrf_token,
                "next": "/?status=posted",
            },
        )
        self.assertEqual(valid.status_code, 302)
        self.assertTrue(valid.headers["Location"].endswith("/?status=posted"))
        self.assertEqual(client.get("/?status=posted").status_code, 200)

    def test_signup_creates_unique_user_and_redirects_to_login(self):
        client = self.app.test_client()
        unauthenticated = client.get("/signup")
        self.assertEqual(unauthenticated.status_code, 302)
        self.assertIn("/login", unauthenticated.headers["Location"])

        signup_page = self.client.get("/signup")
        self.assertEqual(signup_page.status_code, 200)
        self.assertIn(b"Add portal user", signup_page.data)
        self.assertIn(b'minlength="8"', signup_page.data)
        self.assertIn(
            b"one uppercase letter, one number, and one special character",
            signup_page.data,
        )
        with self.client.session_transaction() as signup_session:
            token = signup_session["csrf_token"]
        created = self.client.post(
            "/signup",
            data={
                "username": "new.user",
                "password": "Fresh1!x",
                "confirm_password": "Fresh1!x",
                "csrf_token": token,
            },
        )
        self.assertEqual(created.status_code, 302)
        self.assertIn("/settings?user_created=1", created.headers["Location"])

        duplicate = self.client.post(
            "/signup",
            data={
                "username": "NEW.USER",
                "password": "Fresh1!x",
                "confirm_password": "Fresh1!x",
                "csrf_token": token,
            },
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertIn(b"already registered", duplicate.data)

        login_client = self.app.test_client()
        login_page = login_client.get("/login")
        with login_client.session_transaction() as login_session:
            login_token = login_session["csrf_token"]
        logged_in = login_client.post(
            "/login",
            data={
                "username": "new.user",
                "password": "Fresh1!x",
                "csrf_token": login_token,
            },
        )
        self.assertEqual(logged_in.status_code, 302)
        self.assertEqual(login_client.get("/").status_code, 200)

    def test_machine_health_and_meta_webhook_remain_public(self):
        client = self.app.test_client()
        self.assertEqual(client.get("/api/health").status_code, 200)
        with patch.object(config, "META_WEBHOOK_VERIFY_TOKEN", "verify"):
            response = client.get(
                "/webhooks/meta?hub.mode=subscribe&hub.verify_token=verify&hub.challenge=321"
            )
        self.assertEqual(response.status_code, 200)

    def test_logout_requires_csrf_and_ends_session(self):
        with self.client.session_transaction() as auth_session:
            auth_session["csrf_token"] = "token"
        self.assertEqual(self.client.post("/logout").status_code, 400)
        response = self.client.post("/logout", data={"csrf_token": "token"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])
        signed_out = self.client.get(response.headers["Location"])
        self.assertIn("You’re signed out", signed_out.data.decode())
        self.assertIn(b'name="password"', signed_out.data)
        self.assertEqual(self.client.get("/").status_code, 302)

    def test_profile_menu_resets_password_and_invalidates_sessions(self):
        page = self.client.get("/")
        self.assertIn(b'aria-label="Open My Profile menu"', page.data)
        self.assertIn(b'title="My Profile">A</summary>', page.data)
        self.assertIn(b"My Profile", page.data)
        self.assertIn(b'class="profile-menu-user">admin</strong>', page.data)
        self.assertIn(b'href="/settings"', page.data)
        self.assertIn(b"Log out", page.data)

        profile_page = self.client.get("/profile")
        self.assertEqual(profile_page.status_code, 200)
        self.assertIn(b"Manage your portal account details", profile_page.data)
        self.assertIn(b'value="admin" readonly', profile_page.data)
        self.assertIn(b'data-back-fallback', profile_page.data)
        self.assertLess(profile_page.data.index(b'data-back-fallback'), profile_page.data.index(b'id="profile-form"'))
        self.assertNotIn(b"Back to dashboard", profile_page.data)
        with self.client.session_transaction() as auth_session:
            auth_session["csrf_token"] = "profile-token"
        updated_profile = self.client.post(
            "/profile",
            data={
                "csrf_token": "profile-token",
                "display_name": "Portal Admin",
                "email": "admin@example.com",
            },
        )
        self.assertEqual(updated_profile.status_code, 200)
        self.assertIn(b"Profile details updated", updated_profile.data)
        with db.connect() as conn:
            user = db.get_dashboard_user(conn, "admin")
        self.assertEqual(user["display_name"], "Portal Admin")
        self.assertEqual(user["email"], "admin@example.com")

        with db.connect() as conn:
            db.create_dashboard_user(
                conn, "second-user", generate_password_hash("Second1!")
            )
            self.assertTrue(
                db.update_dashboard_user_profile(
                    conn,
                    "second-user",
                    display_name="Second User",
                    email="second@example.com",
                )
            )
        duplicate_email = self.client.post(
            "/profile",
            data={
                "csrf_token": "profile-token",
                "display_name": "Portal Admin",
                "email": "SECOND@example.com",
            },
        )
        self.assertEqual(duplicate_email.status_code, 409)
        self.assertIn(b"already registered to another account", duplicate_email.data)
        self.assertIn(b'value="SECOND@example.com"', duplicate_email.data)
        with db.connect() as conn:
            self.assertEqual(
                db.get_dashboard_user(conn, "admin")["email"], "admin@example.com"
            )

        reset_page = self.client.get("/profile/password")
        self.assertIn(b'minlength="8"', reset_page.data)
        self.assertIn(b"one uppercase letter, one number, and one special character", reset_page.data)

        with self.client.session_transaction() as auth_session:
            auth_session["csrf_token"] = "weak-token"
        weak = self.client.post(
            "/profile/password",
            data={
                "csrf_token": "weak-token",
                "target_username": "admin",
                "current_password": "secret",
                "new_password": "lowercase1",
                "confirm_password": "lowercase1",
            },
        )
        self.assertEqual(weak.status_code, 400)
        self.assertIn(b"one uppercase letter, one number, and one special character", weak.data)

        other_client = self.app.test_client()
        with other_client.session_transaction() as other_session:
            other_session["dashboard_authenticated"] = True
            other_session["dashboard_auth_version"] = 1
            other_session["dashboard_username"] = "admin"
        with self.client.session_transaction() as auth_session:
            auth_session["csrf_token"] = "reset-token"
        response = self.client.post(
            "/profile/password",
            data={
                "csrf_token": "reset-token",
                "target_username": "admin",
                "current_password": "secret",
                "new_password": "New-secret1",
                "confirm_password": "New-secret1",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("password_changed=1", response.headers["Location"])
        self.assertEqual(other_client.get("/").status_code, 302)

        login_page = self.client.get("/login")
        with self.client.session_transaction() as login_session:
            token = login_session["csrf_token"]
        logged_in = self.client.post(
            "/login",
            data={
                "username": "admin",
                "password": "New-secret1",
                "csrf_token": token,
            },
        )
        self.assertEqual(logged_in.status_code, 302)

    def test_serving_app_starts_webhook_worker(self):
        with patch.object(config, "META_APP_SECRET", "secret"), \
             patch.object(config, "META_WEBHOOK_VERIFY_TOKEN", "verify"), \
             patch.object(config, "DASHBOARD_INSECURE_LOCAL", True), \
             patch.object(dashboard, "start_event_worker") as start:
            serving_app = dashboard.create_serving_app()
        start.assert_called_once_with(serving_app)

    def test_every_tab_trims_video_title_to_50_chars(self):
        long_title = "A" * 80
        with db.connect() as conn:
            for status in dashboard.STATUSES:
                comment_id = f"title-{status}"
                db.insert_comment(
                    conn,
                    comment_id=comment_id,
                    platform="youtube",
                    video_id="vid2",
                    video_title=long_title,
                    author="viewer",
                    text="hello",
                    published_at="",
                    draft_reply="🙏",
                )
                db.update_status(conn, comment_id, status, reply_comment_id="r2", error="")
        for status in dashboard.STATUSES:
            page = self.client.get(f"/?status={status}")
            self.assertIn(b"A" * 50, page.data, status)
            self.assertNotIn(b"A" * 51, page.data, status)

    def test_dashboard_uses_posted_ist_without_updated_column(self):
        with db.connect() as conn:
            db.update_status(conn, "c1", "posted", reply_comment_id="r2", error="")
        page = self.client.get("/?status=posted")
        self.assertIn(b"Posted (IST)", page.data)
        self.assertNotIn(b"<th>Updated</th>", page.data)

    def test_list_comments_converts_timestamps_to_ist(self):
        with db.connect() as conn:
            conn.execute(
                """UPDATE comments SET
                   published_at = '2026-09-07 00:00:00',
                   created_at = '2026-09-07 00:00:00',
                   updated_at = '2026-09-07 01:00:00' WHERE comment_id = 'c1'"""
            )
            row = db.list_comments(conn, status="pending_review")[0]
        self.assertEqual(row["published_at_ist"], "2026-09-07 05:30:00")
        self.assertEqual(row["created_at_ist"], "2026-09-07 05:30:00")
        self.assertEqual(row["posted_at_ist"], "2026-09-07 06:30:00")
        with db.connect() as conn:
            conn.execute(
                "UPDATE comments SET published_at = '2026-07-02T06:58:32+0000' WHERE comment_id = 'c1'"
            )
            row = db.list_comments(conn, status="pending_review")[0]
        self.assertEqual(row["published_at_ist"], "2026-07-02 12:28:32")

    def _with_second_page(self):
        second_page = config.PageConfig(
            key="second", label="Second Page", facebook_page_id="page-2",
            facebook_page_access_token="", meta_user_access_token="",
            instagram_user_id="", facebook_post_ids=[], instagram_media_ids=[],
            facebook_daily_reply_limit=0, instagram_daily_reply_limit=0,
            youtube_oauth_client_id="", youtube_oauth_client_secret="",
            youtube_refresh_token="", youtube_video_ids=[],
            youtube_daily_reply_limit=0,
            persona="", persona_dir=config.REPLY_EXAMPLES_DIR,
        )
        return patch.object(config, "PAGES", {**config.PAGES, "second": second_page})

    def test_page_filter_narrows_results_to_the_selected_page(self):
        with db.connect() as conn:
            db.insert_comment(
                conn, comment_id="fb-default", platform="facebook",
                page_key=config.DEFAULT_PAGE_KEY, video_id="post1", video_title="Post",
                author="viewer", text="hi", published_at="", draft_reply="hi back",
            )
            db.insert_comment(
                conn, comment_id="fb-second", platform="facebook", page_key="second",
                video_id="post2", video_title="Post 2",
                author="viewer2", text="hey", published_at="", draft_reply="hey back",
            )
        with self._with_second_page():
            page = self.client.get("/?status=pending_review&platform=facebook&page_key=second")
        self.assertIn(b"fb-second", page.data)
        self.assertNotIn(b"fb-default", page.data)

    def test_page_filter_pills_shown_only_with_multiple_pages(self):
        page = self.client.get("/?platform=facebook")
        self.assertNotIn(b'aria-label="Switch channel"', page.data)
        with self._with_second_page():
            page = self.client.get("/?platform=facebook")
        self.assertIn(b'aria-label="Switch channel"', page.data)
        self.assertIn(b"Second Page", page.data)

    def test_channel_indicator_names_the_channel_when_only_one_is_configured(self):
        label = config.PAGES[config.DEFAULT_PAGE_KEY].label.encode()
        page = self.client.get("/?platform=facebook")
        self.assertIn(b'class="channel-indicator"', page.data)
        self.assertIn(label, page.data)
        self.assertNotIn(b"All channels", page.data)

    def test_channel_indicator_says_all_channels_when_several_are_configured(self):
        with self._with_second_page():
            page = self.client.get("/?platform=facebook")
        self.assertIn(b"All channels", page.data)

    def test_youtube_page_filter_narrows_results_and_shows_channel_pills(self):
        from tests.helpers import make_page_config

        with db.connect() as conn:
            db.insert_comment(
                conn, comment_id="yt-second", platform="youtube", page_key="travel",
                video_id="vid2", video_title="Goa",
                author="viewer2", text="when", published_at="", draft_reply="winter",
            )
        pages = {
            config.DEFAULT_PAGE_KEY: make_page_config(
                key=config.DEFAULT_PAGE_KEY,
                label="Hindolroad",
                youtube_refresh_token="yt-default",
            ),
            "travel": make_page_config(
                key="travel",
                label="Travel Explorer",
                youtube_refresh_token="yt-travel",
            ),
        }
        with patch.object(config, "PAGES", pages):
            filtered = self.client.get(
                "/?status=pending_review&platform=youtube&page_key=travel"
            )
            switcher = self.client.get("/?platform=youtube")

        self.assertIn(b"yt-second", filtered.data)
        self.assertNotIn(b"What time is aarti?", filtered.data)
        self.assertIn(b'aria-label="Switch channel"', switcher.data)
        self.assertIn(b"Travel Explorer", switcher.data)
        self.assertIn(b"Hindolroad", switcher.data)

    def test_youtube_quota_cards_are_scoped_to_the_selected_channel(self):
        from zoneinfo import ZoneInfo
        from tests.helpers import make_page_config

        pages = {
            config.DEFAULT_PAGE_KEY: make_page_config(
                key=config.DEFAULT_PAGE_KEY, label="Hindolroad",
                youtube_refresh_token="yt-default",
            ),
            "travel": make_page_config(
                key="travel", label="Travel Explorer", youtube_refresh_token="yt-travel",
            ),
        }
        period = datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
        db.add_quota_usage("youtube", period, 1234, 10000)
        db.add_quota_usage("youtube:travel", period, 56, 10000)

        with patch.object(config, "PAGES", pages):
            all_channels = self.client.get("/?platform=youtube")
            default_only = self.client.get("/?platform=youtube&page_key=" + config.DEFAULT_PAGE_KEY)
            travel_only = self.client.get("/?platform=youtube&page_key=travel")

        self.assertIn(b"Hindolroad API quota", all_channels.data)
        self.assertIn(b"Travel Explorer API quota", all_channels.data)
        self.assertIn(b"1234", all_channels.data)
        self.assertIn(b"56", all_channels.data)

        self.assertIn(b"Hindolroad API quota", default_only.data)
        self.assertIn(b"1234", default_only.data)
        self.assertNotIn(b"Travel Explorer API quota", default_only.data)

        self.assertIn(b"Travel Explorer API quota", travel_only.data)
        self.assertIn(b"56", travel_only.data)
        self.assertNotIn(b"Hindolroad API quota", travel_only.data)

    def test_page_filter_pills_shown_on_all_platforms_too(self):
        with self._with_second_page():
            page = self.client.get("/")
        self.assertIn(b'aria-label="Switch channel"', page.data)
        self.assertIn(b"Second Page", page.data)

    def test_video_engagement_section_shows_window_growth(self):
        """Insights opens on a 30-day window, never on lifetime totals.

        YouTube Developer Policy III.E.4 forbids displaying statistics
        retrieved more than 30 days ago, so there is no "all time" view to
        fall back to -- the landing state is the widest window allowed.
        """
        with db.connect() as conn:
            _seed_two_snapshots(
                conn, video_id="vid", video_title="Aarti",
                first=(1000, 20, 3), second=(1234, 42, 7),
            )
        page = self.client.get("/insights")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Content performance \xc2\xb7 30 Days".decode("unicode_escape").encode("latin-1"), page.data)
        self.assertIn(b"Measured content", page.data)
        self.assertIn(b"Likes gained", page.data)
        self.assertIn(b"Views gained", page.data)
        # 234 views gained, not the 1,234 lifetime total.
        self.assertIn(b">234<", page.data)
        self.assertNotIn(b"Total views", page.data)
        self.assertNotIn(b"Tracked content", page.data)
        self.assertNotIn(b"All time", page.data)
        self.assertIn(b"Performance insights", page.data)
        self.assertNotIn(b"Creator focus", page.data)
        self.assertNotIn(b"Next content focus", page.data)
        self.assertIn(b'href="/momentum"', page.data)
        self.assertIn(b"Aarti", page.data)

    @patch.object(config, "YOUTUBE_VIDEO_STATS_REFRESH_MINUTES", 30)
    @patch.object(config, "META_VIDEO_STATS_REFRESH_MINUTES", 30)
    def test_insights_shows_platform_specific_refresh_cadence(self):
        all_platforms = self.client.get("/insights")
        youtube = self.client.get("/insights?platform=youtube")
        instagram = self.client.get("/insights?platform=instagram")

        self.assertIn(b"YouTube every 30 min", all_platforms.data)
        self.assertIn(b"Meta every 30 min", all_platforms.data)
        self.assertIn(b"YouTube auto-refreshes every 30 min", youtube.data)
        self.assertIn(b"Meta auto-refreshes every 30 min", instagram.data)

    def test_insights_period_uses_historical_metric_growth(self):
        with db.connect() as conn:
            db.upsert_video_stats(
                conn, platform="youtube", video_id="period-growth",
                page_key=config.DEFAULT_PAGE_KEY, video_title="Period growth",
                view_count=100, like_count=10, share_count=1, comment_count=2,
            )
            # Match production's actual timestamp format (db.now(), i.e.
            # datetime.isoformat()) rather than SQLite's own datetime()
            # output -- they differ (space vs "T" separator), and
            # video_stats_growth compares captured_at as a plain string for
            # index use, so a row written in the wrong format would sort
            # incorrectly relative to a real cutoff.
            backdated = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
            conn.execute(
                "UPDATE video_stats_history SET captured_at = ? WHERE video_id = 'period-growth'",
                (backdated,),
            )
            db.upsert_video_stats(
                conn, platform="youtube", video_id="period-growth",
                page_key=config.DEFAULT_PAGE_KEY, video_title="Period growth",
                view_count=250, like_count=25, share_count=4, comment_count=8,
            )

        page = self.client.get("/insights?window=1h")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b'<p class="section-label">Overview</p><nav class="range-buttons" aria-label="Reporting period">', page.data)
        self.assertIn(b'class="range-button active" href="/insights?platform=&amp;page_key=&amp;sort_by=recent&amp;sort_dir=desc&amp;window=1h">1 Hour</a>', page.data)
        self.assertIn(b"Views gained", page.data)
        self.assertIn(b"Period growth", page.data)
        self.assertIn(b">150<", page.data)
        self.assertIn(b"window=30d", page.data)

    def test_insights_content_performance_paginates_fifty_rows(self):
        with db.connect() as conn:
            for number in range(1, 56):
                _seed_two_snapshots(
                    conn, video_id=f"page-{number}", video_title=f"Content {number}",
                    first=(0, 0, 0), second=(number, number, number),
                )

        first = self.client.get("/insights?sort_by=views&sort_dir=desc")
        second = self.client.get("/insights?sort_by=views&sort_dir=desc&page=2")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data.count(b'<span class="platform-badge'), 50)
        self.assertEqual(second.data.count(b'<span class="platform-badge'), 5)
        self.assertIn(b"Showing 1\xe2\x80\x9350 of 55", first.data)
        self.assertIn(b"Showing 51\xe2\x80\x9355 of 55", second.data)
        self.assertIn(b"page=2", first.data)
        self.assertIn(b"Content 55", first.data)
        self.assertNotIn(b"Content 55", second.data)
        self.assertIn(b"Content 1", second.data)

    def test_insights_workspace_tabs_are_in_banner_below_header(self):
        markup = self.client.get("/insights").data.decode()
        header_end = markup.index("</header>")
        overview = markup.index('class="overview-head"')
        dashboard_button = markup.index('>Dashboard</span>')
        kpis = markup.index('class="kpi-grid"')

        self.assertLess(header_end, dashboard_button)
        self.assertLess(dashboard_button, overview)
        self.assertLess(overview, kpis)
        self.assertIn(">Dashboard</span>", markup)

    def test_workspace_navigation_highlights_the_current_page(self):
        dashboard = self.client.get("/").data
        insights = self.client.get("/insights").data
        momentum = self.client.get("/momentum").data

        for page in (dashboard, insights, momentum):
            self.assertIn(b'class="site-header workspace-header"', page)
            self.assertIn(b'class="topbar-title" href="/">Social Comment Bot</a>', page)
            self.assertIn(b'aria-label="Open My Profile menu"', page)
            self.assertIn(b'content-my-trip-logo.svg', page)
        self.assertIn(b'class="workspace-tab active" href="/" aria-current="page"', dashboard)
        self.assertLess(dashboard.index(b">Dashboard</span>"), dashboard.index(b">Insights</span>"))
        self.assertIn(b'class="workspace-tab active" href="/insights?platform=&amp;page_key=" aria-current="page">', insights)
        self.assertIn(b'class="workspace-tab active" href="/momentum?platform=&amp;page_key=" aria-current="page">', momentum)

    def test_banner_styling_is_identical_across_the_three_workspaces(self):
        """The banner CSS is inlined separately in all three templates, so it
        can silently drift. Pin the rules that control its size and its
        buttons -- the things that have to match for the three pages to look
        like one product."""
        import re

        templates = ("dashboard.html", "insights.html", "momentum.html")
        rules = (
            r"\.hero \{[^}]*\}",
            r"\.hero-content \{[^}]*\}",
            r"\.hero-actions \{[^}]*\}",
            r"\.eyebrow \{[^}]*\}",
            r"\.hero h1 \{[^}]*\}",
            r"\.hero-copy \{[^}]*\}",
            r"\.workspace-tab \{[^}]*\}",
            r"\.workspace-tab\.active \{[^}]*\}",
        )
        root = Path(dashboard.__file__).parent / "templates"
        for rule in rules:
            found = []
            for name in templates:
                match = re.search(rule, (root / name).read_text())
                self.assertIsNotNone(match, f"{rule} missing from {name}")
                found.append(match.group(0))
            self.assertEqual(
                len(set(found)), 1,
                f"{rule} differs between templates:\n" + "\n".join(found),
            )

    def test_every_workspace_banner_carries_the_same_three_tabs(self):
        for path in ("/", "/insights", "/momentum"):
            markup = self.client.get(path).data.decode()
            banner = markup[markup.index('class="hero"'):markup.index("</section>")]
            for label in ("Dashboard", "Insights", "Momentum"):
                self.assertIn(
                    f"<span>{label}</span>", banner,
                    f"{path} banner is missing the {label} tab",
                )
            self.assertEqual(
                banner.count('class="workspace-tab active"'), 1,
                f"{path} banner should mark exactly one tab active",
            )

    def test_insights_shows_history_based_momentum(self):
        with db.connect() as conn:
            db.upsert_video_stats(
                conn, platform="youtube", video_id="momentum", page_key=config.DEFAULT_PAGE_KEY,
                video_title="Growing Aarti", view_count=100, like_count=10,
                share_count=None, comment_count=2,
            )
            # Match production's actual timestamp format (db.now(), i.e.
            # datetime.isoformat()) rather than SQLite's own datetime()
            # output -- see test_insights_period_uses_historical_metric_growth.
            backdated = (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()
            conn.execute(
                "UPDATE video_stats_history SET captured_at = ?", (backdated,)
            )
            db.upsert_video_stats(
                conn, platform="youtube", video_id="momentum", page_key=config.DEFAULT_PAGE_KEY,
                video_title="Growing Aarti", view_count=250, like_count=24,
                share_count=None, comment_count=7,
            )

        page = self.client.get("/momentum?platform=youtube")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Momentum", page.data)
        self.assertIn(b"24-hour leader", page.data)
        self.assertIn(b"Growing Aarti", page.data)
        self.assertIn(b"2 snapshots", page.data)
        self.assertIn(b"Data science workspace", page.data)
        self.assertIn(b"Growth across comparable windows", page.data)
        self.assertIn(b"Future suggestions", page.data)
        self.assertIn(b"Audience intelligence", page.data)
        self.assertIn(b"Experiment lab", page.data)
        self.assertIn(b"Content analyzed", page.data)
        self.assertIn(b"24h views", page.data)

    def test_insights_shows_local_audience_intelligence(self):
        page = self.client.get("/momentum?platform=youtube")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Audience intelligence", page.data)
        self.assertIn(b"engagement window", page.data)
        self.assertIn(b"Engagement window", page.data)
        self.assertNotIn(b"Best audience window", page.data)
        self.assertNotIn(b"Publish window", page.data)
        self.assertIn(b"Audience score", page.data)
        self.assertIn(b"unique commenters", page.data)
        self.assertIn(b"Leading intent", page.data)
        self.assertIn(b"local rule-based analysis", page.data)
        self.assertIn(b"does not send comment text", page.data)

    def test_creator_can_track_and_complete_recommendation(self):
        with db.connect() as conn:
            db.upsert_video_stats(
                conn, platform="youtube", video_id="tracked", page_key="",
                video_title="Tracked Aarti", view_count=100, like_count=10,
                share_count=None, comment_count=2,
            )
        item = {
            "platform": "youtube", "page_key": config.DEFAULT_PAGE_KEY,
            "video_id": "tracked", "period_label": "",
            "message": (
                "Build on “Tracked Aarti”; it has the strongest current "
                "engagement signal in this group."
            ),
        }
        key = analytics.recommendation_key("current", item)
        self.client.get("/momentum")
        with self.client.session_transaction() as auth_session:
            csrf = auth_session["csrf_token"]

        created = self.client.post(
            "/momentum/experiments",
            data={
                "csrf_token": csrf, "recommendation_type": "current",
                "recommendation_key": key, "platform": "youtube",
                "page_key": config.DEFAULT_PAGE_KEY, "video_id": "tracked",
                "period_label": "", "title": "Tracked Aarti",
                "recommendation": item["message"],
                "test_dimension": "topic", "variant_label": "Morning ritual",
                "notes": "Test whether ritual topics increase discussion",
            },
        )
        with db.connect() as conn:
            experiment = db.list_recommendation_experiments(conn)[0]
        completed = self.client.post(
            f"/momentum/experiments/{experiment['id']}/status",
            data={"csrf_token": csrf, "status": "completed"},
        )
        page = self.client.get("/momentum")

        self.assertEqual(created.status_code, 302)
        self.assertEqual(completed.status_code, 302)
        self.assertIn(b"Tracked recommendations", page.data)
        self.assertIn(b"completed", page.data)
        self.assertIn(b"Variant: Morning ritual", page.data)
        self.assertIn(b"Hypothesis: Test whether ritual topics", page.data)
        self.assertIn(b"does not prove", page.data)

    def test_recommendation_rejects_invalid_test_dimension(self):
        self.client.get("/momentum")
        with self.client.session_transaction() as auth_session:
            csrf = auth_session["csrf_token"]

        response = self.client.post(
            "/momentum/experiments",
            data={
                "csrf_token": csrf, "recommendation_type": "current",
                "platform": "youtube", "page_key": config.DEFAULT_PAGE_KEY,
                "test_dimension": "subscriber_identity",
            },
        )

        self.assertEqual(response.status_code, 400)

    def test_insights_updated_header_is_sortable(self):
        with db.connect() as conn:
            _seed_two_snapshots(
                conn, video_id="vid", video_title="Aarti",
                first=(1000, 20, 3), second=(1234, 42, 7),
            )

        page = self.client.get("/insights?sort_by=updated&sort_dir=desc")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"sort_by=updated", page.data)
        self.assertIn(b'aria-label="Sort Period end lowest first"', page.data)
        self.assertIn(b"Period end", page.data)

    def test_insights_views_header_is_sortable(self):
        with db.connect() as conn:
            _seed_two_snapshots(
                conn, video_id="vid", video_title="Aarti",
                first=(1000, 20, 3), second=(1234, 42, 7),
            )

        page = self.client.get("/insights?sort_by=views&sort_dir=desc")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b'aria-label="Sort Views gained lowest first"', page.data)

    def test_video_engagement_section_shows_empty_state_with_no_cached_stats(self):
        page = self.client.get("/insights")
        self.assertIn(b"No engagement data yet", page.data)

    def test_dashboard_links_to_insights(self):
        page = self.client.get("/")
        self.assertIn(b'href="/insights"', page.data)
        self.assertIn(b'href="/momentum"', page.data)
        self.assertNotIn(b'aria-label="Video and post engagement"', page.data)

    def test_insights_requires_login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        self.assertEqual(self.client.get("/insights").status_code, 302)
        self.assertEqual(self.client.get("/momentum").status_code, 302)

    def test_momentum_analysis_is_separate_from_insights(self):
        with db.connect() as conn:
            db.upsert_video_stats(
                conn, platform="youtube", video_id="separate",
                page_key=config.DEFAULT_PAGE_KEY, video_title="Separate analysis",
                view_count=100, like_count=10, share_count=None, comment_count=2,
            )
        insights = self.client.get("/insights")
        momentum = self.client.get("/momentum")

        self.assertEqual(momentum.status_code, 200)
        self.assertIn(b"Momentum analysis", momentum.data)
        self.assertIn(b"Creator focus", momentum.data)
        self.assertIn(b"Audience intelligence", momentum.data)
        self.assertNotIn(b"Content performance", momentum.data)
        self.assertNotIn(b"Creator focus", insights.data)
        self.assertNotIn(b"Audience intelligence", insights.data)

    def test_momentum_survives_unavailable_history(self):
        with patch.object(
            db, "video_stats_growth", side_effect=RuntimeError("history unavailable")
        ):
            page = self.client.get("/momentum")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Historical momentum is temporarily unavailable", page.data)
        self.assertIn(b"Audience intelligence", page.data)

    def test_status_page_requires_login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        self.assertEqual(self.client.get("/status").status_code, 302)

    def test_status_page_shows_worker_heartbeats_and_webhook_queue(self):
        with db.connect() as conn:
            db.record_heartbeat(conn, "youtube_poller", detail="2 channel(s), 0 failure(s)")
            db.enqueue_webhook_event(conn, event_key="k1", platform="facebook", payload="{}")
            db.enqueue_webhook_event(conn, event_key="k2", platform="facebook", payload="{}")
            db.finish_webhook_event(conn, "k2", error="boom")

        page = self.client.get("/status")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"youtube_poller", page.data)
        self.assertIn(b"2 channel(s), 0 failure(s)", page.data)
        self.assertIn(b"ago", page.data)
        # 1 still pending (k1), 1 failed (k2).
        self.assertIn(b'<p class="stat-value">1</p><p class="stat-label">Pending</p>', page.data)
        self.assertIn(b'<p class="stat-value">1</p><p class="stat-label">Failed</p>', page.data)

    def test_status_page_shows_empty_states_with_no_data(self):
        page = self.client.get("/status")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"No heartbeats recorded yet", page.data)
        self.assertIn(b'<p class="stat-value">0</p><p class="stat-label">Pending</p>', page.data)

    def test_record_heartbeat_upserts_by_worker(self):
        with db.connect() as conn:
            db.record_heartbeat(conn, "video_stats", detail="updated=3")
            first = db.list_heartbeats(conn)
            db.record_heartbeat(conn, "video_stats", detail="updated=7")
            second = db.list_heartbeats(conn)

        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["detail"], "updated=3")
        # Same worker updates in place rather than accumulating rows.
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["detail"], "updated=7")

    def test_webhook_event_counts_covers_every_status(self):
        with db.connect() as conn:
            db.enqueue_webhook_event(conn, event_key="a", platform="facebook", payload="{}")
            db.enqueue_webhook_event(conn, event_key="b", platform="facebook", payload="{}")
            db.finish_webhook_event(conn, "b")
            counts = db.webhook_event_counts(conn)

        self.assertEqual(
            counts, {"pending": 1, "processing": 0, "processed": 1, "failed": 0}
        )


if __name__ == "__main__":
    unittest.main()
