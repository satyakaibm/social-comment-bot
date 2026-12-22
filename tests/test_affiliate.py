import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import affiliate, config, db, meta_client, webhook
from tests.helpers import make_page_config


def payload(**value):
    base = {
        "item": "video", "verb": "add", "post_id": "page-1_10", "published": 1,
        "from": {"id": "page-1"}, "message": "New video #Mic",
    }
    base.update(value)
    return {"object": "page", "entry": [{"id": "page-1", "changes": [
        {"field": "feed", "value": base}]}]}


class AffiliateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.links = Path(temp.name) / "affiliate_links.json"
        self.links.write_text(json.dumps({"hindolroad": {
            "disclosure": "Affiliate link",
            "rules": [{"tags": ["mic", "#ମାଇକ୍"], "comment": "https://example.com/mic"}],
        }}), encoding="utf-8")
        page = make_page_config(key="hindolroad", facebook_page_id="page-1")
        for p in (
            patch.object(db, "DB_PATH", Path(temp.name) / "comments.db"),
            patch.object(config, "AFFILIATE_LINKS_PATH", self.links),
            patch.object(config, "AFFILIATE_COMMENTS_MODE", "live"),
            patch.object(config, "PAGES", {"hindolroad": page}),
            patch.object(config, "DEFAULT_PAGE_KEY", "hindolroad"),
            patch.object(config, "PAGES_BY_FACEBOOK_ID", {"page-1": "hindolroad"}),
        ):
            p.start()
            self.addCleanup(p.stop)
        post = patch.object(meta_client, "comment_on_facebook_post", return_value="c1")
        self.post = post.start()
        self.addCleanup(post.stop)
        db.init_db()

    def run_payload(self, data):
        queued = webhook.queue_payload(data)
        with db.connect() as conn:
            while webhook.process_one_pending_event(conn):
                pass
        return queued

    def status(self):
        with db.connect() as conn:
            row = conn.execute("SELECT status FROM affiliate_comments").fetchone()
        return row["status"] if row else None

    def test_tagged_post_gets_one_comment_even_after_redelivery(self):
        self.run_payload(payload())
        with db.connect() as conn:
            conn.execute("DELETE FROM webhook_events")  # as pruning does
        self.run_payload(payload())
        self.post.assert_called_once_with(
            "page-1_10", "https://example.com/mic\n\nAffiliate link", page_key="hindolroad"
        )
        self.assertEqual(self.status(), "posted")

    def test_odia_tag_matches_and_longer_tag_does_not(self):
        rules = affiliate.load_rules("hindolroad")
        self.assertIsNotNone(affiliate.match_comment("ଦେଖନ୍ତୁ #ମାଇକ୍।", rules))
        self.assertIsNone(affiliate.match_comment("#microwave", rules))

    def test_ignored_events(self):
        for change in (
            {"from": {"id": "visitor"}}, {"verb": "edited"}, {"published": 0},
            {"item": "reaction"},
        ):
            self.assertEqual(self.run_payload(payload(**change)), 0, change)
        with patch.object(config, "AFFILIATE_COMMENTS_MODE", "off"):
            self.assertEqual(self.run_payload(payload()), 0)
        self.links.write_text("not json")
        self.assertEqual(self.run_payload(payload()), 0)
        self.post.assert_not_called()

    def test_caption_is_fetched_when_the_event_has_none(self):
        with patch.object(
            meta_client, "get_facebook_post_message", return_value="#mic"
        ):
            self.run_payload(payload(message=""))
        self.post.assert_called_once()

    def test_dry_run_posts_nothing_and_does_not_block_going_live(self):
        with patch.object(config, "AFFILIATE_COMMENTS_MODE", "dry_run"):
            self.run_payload(payload())
        self.post.assert_not_called()
        self.assertEqual(self.status(), "dry_run")
        with db.connect() as conn:
            conn.execute("DELETE FROM webhook_events")
        self.run_payload(payload())
        self.post.assert_called_once()

    def test_failed_write_is_never_retried(self):
        self.post.side_effect = meta_client.GraphAPIError("boom")
        self.run_payload(payload())
        self.assertEqual(self.status(), "failed")
        with db.connect() as conn:
            conn.execute("DELETE FROM webhook_events")
        self.run_payload(payload())
        self.post.assert_called_once()
