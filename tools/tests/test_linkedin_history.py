# mypy: ignore-errors
"""Regression tests for missed-day catch-up and duplicate prevention."""

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "linkedin"))
import history  # noqa: E402
import post  # noqa: E402


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.receipts = self.root / "posts.json"
        self.receipts.write_text(json.dumps({"start_date": "2026-11-06", "posts": {}}))
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path_patch = patch.object(history, "HISTORY_PATH", self.receipts)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.config = patch.object(history, "get_social_content_config", return_value={"posts_dir": str(self.root)})
        self.config.start()
        self.addCleanup(self.config.stop)

    def article(self, slug, date):
        (self.root / f"{slug}.mdx").write_text(f'---\ntitle: "{slug}"\ndate: "{date}"\n---\nBody')

    def test_catch_up_past_days_and_all_articles_on_same_day(self):
        for slug, date in [("old", "2026-11-05"), ("a", "2026-11-06"), ("b", "2026-11-06"), ("future", "2026-12-01")]:
            self.article(slug, date)
        self.assertEqual([p[1] for p in history.History().pending("blog", "2026-11-30")], ["a", "b"])

    def test_published_articles_stay_skipped_after_reload(self):
        self.article("a", "2026-11-06")
        ledger = history.History()
        ledger.data["posts"]["blog/a"] = {"status": "published", "id": "urn:li:share:1"}
        ledger.save()
        self.assertEqual(history.History().pending("blog", "2026-11-30"), [])

    def test_override_only_selects_requested_date(self):
        self.article("a", "2026-11-06")
        self.article("b", "2026-11-18")
        self.assertEqual([p[1] for p in history.History().pending("blog", "2026-11-18", True)], ["b"])

    def test_uncertain_outcome_blocks_duplicate(self):
        self.article("a", "2026-11-06")
        ledger = history.History()
        ledger.data["posts"]["blog/a"] = {"status": "sending"}
        ledger.save()
        with self.assertRaisesRegex(RuntimeError, "Uncertain"):
            history.History().pending("blog", "2026-11-30")

    def test_ci_requires_durable_storage(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            with self.assertRaisesRegex(RuntimeError, "GH_TOKEN"):
                history.History()

    def test_ci_reads_live_master_and_saves_with_file_sha(self):
        document = {"start_date": "2026-11-06", "posts": {}}
        fetched = MagicMock()
        fetched.json.return_value = {"sha": "live-sha", "content": base64.b64encode(json.dumps(document).encode()).decode()}
        saved = MagicMock()
        saved.json.return_value = {"content": {"sha": "new-sha"}}
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GH_TOKEN": "token", "GITHUB_REPOSITORY": "owner/repo"}), \
                patch.object(history.requests, "get", return_value=fetched) as get, \
                patch.object(history.requests, "put", return_value=saved) as put:
            ledger = history.History()
            ledger.data["posts"]["blog/a"] = {"status": "sending"}
            ledger.save()
        self.assertEqual(get.call_args.kwargs["params"], {"ref": "master"})
        payload = put.call_args.kwargs["json"]
        self.assertEqual(payload["sha"], "live-sha")
        self.assertIn("[skip ci]", payload["message"])
        self.assertEqual(json.loads(base64.b64decode(payload["content"]))["posts"]["blog/a"], {"status": "sending"})
        self.assertEqual(ledger.sha, "new-sha")

    def test_stale_writer_fails_instead_of_overwriting_history(self):
        ledger = history.History()
        ledger.token, ledger.repo, ledger.sha = "token", "owner/repo", "stale"
        response = MagicMock()
        response.raise_for_status.side_effect = requests.HTTPError("409 Conflict")
        with patch.object(history.requests, "put", return_value=response):
            with self.assertRaises(requests.HTTPError):
                ledger.save()


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.ledger = MagicMock()
        self.ledger.data = {"posts": {}}
        patches = [
            patch.object(post, "wait_for_blog_post_to_be_available"),
            patch.object(post, "generate_linkedin_text", return_value="text"),
            patch.object(post, "resolve_social_image", return_value=None),
            patch.object(post, "get_social_content_kind", return_value="blog"),
            patch.object(post, "post_to_linkedin", return_value="urn:li:share:1"),
        ]
        self.wait, self.generate, _, _, self.send = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    def publish(self):
        post.publish_article("Title", "slug", "Body", {}, "token", self.ledger)

    def test_unavailable_article_remains_pending_without_api_call(self):
        self.wait.side_effect = RuntimeError("404 timeout")
        with self.assertRaises(RuntimeError):
            self.publish()
        self.assertEqual(self.ledger.data["posts"], {})
        self.send.assert_not_called()
        self.generate.assert_not_called()

    def test_reservation_must_persist_before_sending(self):
        self.ledger.save.side_effect = RuntimeError("storage unavailable")
        with self.assertRaises(RuntimeError):
            self.publish()
        self.send.assert_not_called()

    def test_success_saves_receipt_after_reservation(self):
        states = []
        self.ledger.save.side_effect = lambda: states.append(self.ledger.data["posts"]["blog/slug"].copy())
        self.publish()
        self.assertEqual(states, [{"status": "sending"}, {"status": "published", "id": "urn:li:share:1"}])

    def test_network_timeout_retains_uncertain_reservation(self):
        self.send.side_effect = requests.Timeout("unknown outcome")
        with self.assertRaises(requests.Timeout):
            self.publish()
        self.assertEqual(self.ledger.data["posts"]["blog/slug"]["status"], "sending")

    def test_rejected_token_leaves_article_retryable(self):
        response = requests.Response()
        response.status_code = 401
        self.send.side_effect = requests.HTTPError(response=response)
        with self.assertRaises(requests.HTTPError):
            self.publish()
        self.assertEqual(self.ledger.data["posts"], {})


if __name__ == "__main__":
    unittest.main()
