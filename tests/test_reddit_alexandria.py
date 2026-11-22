import json
import os
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
from datetime import datetime, timezone

import httpx

from src.fetcher import fetch_all
from src.reddit_alexandria import fetch_reddit
from src.sources import SOURCES


def response(rows):
    obj = Mock()
    obj.json.return_value = {"success": True, "data": {"alexandria": [{"data": {"output": {"found": True, "data": {"_truncated": {"shown": 2, "total": 25}, "nextCursor": "next", "posts": rows}}}}]}}
    return obj


class RedditTests(unittest.TestCase):
    def test_articles_and_request(self):
        client = Mock()
        client.post.return_value = response([{"title": "A post", "permalink": "/r/technology/comments/a/test/", "url": "https://example.com/article", "score": 17712}])
        before = datetime.now(timezone.utc)
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test"}):
            articles, status = fetch_reddit(client, ["technology"])
        after = datetime.now(timezone.utc)
        self.assertEqual(status, {"status": "ok", "calls": 1})
        self.assertEqual(articles[0].url, "https://www.reddit.com/r/technology/comments/a/test/")
        self.assertEqual(articles[0].source, "reddit.com/r/technology")
        self.assertTrue(before <= datetime.fromisoformat(articles[0].published) <= after)
        self.assertEqual(articles[0].summary, "Score: 17712")
        options = client.post.call_args.kwargs["json"]["alexandria"]["options"]
        self.assertEqual(options["timeframe"], "day")
        self.assertEqual(options["max_items"], 5)
        self.assertEqual(options["fields"], "title,url,permalink,score,num_comments,created_utc,created")
        client.post.assert_called_once()

    def test_list_response_with_timestamp_and_comments(self):
        client = Mock()
        client.post.return_value = response([])
        output = client.post.return_value.json.return_value["data"]["alexandria"][0]["data"]["output"]
        output["data"] = [{"title": "A post", "permalink": "/r/technology/comments/a/test/", "created_utc": 1700000000, "score": 7, "num_comments": 2}]
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test"}):
            articles, status = fetch_reddit(client, ["technology"])
        self.assertEqual(status["status"], "ok")
        self.assertEqual(articles[0].published, "2023-11-14T22:13:20+00:00")
        self.assertEqual(articles[0].summary, "Score: 7; comments: 2")

    def test_one_failure_other_succeeds_and_empty_is_success(self):
        client = Mock()
        client.post.side_effect = [httpx.ConnectError("bad"), response([])]
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test"}):
            articles, status = fetch_reddit(client, ["a", "b"])
        self.assertEqual(articles, [])
        self.assertEqual(status, {"status": "partial", "calls": 2})
        self.assertEqual(client.post.call_count, 2)

    def test_all_fail_records_status_in_fetch_all(self):
        client = Mock()
        client.post.side_effect = httpx.ConnectError("bad")
        statuses = {}
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test"}):
            result = fetch_all({"social": {"reddit_subreddits": ["a", "b"]}}, client, statuses)
        self.assertEqual(result["social"], [])
        self.assertEqual(statuses["social"]["reddit"]["status"], "failed")
        self.assertTrue(statuses["social"]["reddit"]["reason"])
        self.assertEqual(client.post.call_count, 2)

    def test_missing_key(self):
        client = Mock()
        with patch.dict(os.environ, {}, clear=True):
            articles, status = fetch_reddit(client, ["a"])
        self.assertEqual(articles, [])
        self.assertEqual(status["status"], "failed")
        client.post.assert_not_called()

    def test_sources(self):
        social = SOURCES["social"]
        self.assertEqual(len(social["reddit_subreddits"]), 6)
        self.assertFalse(any("reddit.com" in x or "trends24" in x for x in social["feeds"]))
        self.assertFalse(any("superhuman.ai" in x or "bensbites" in x for x in SOURCES["ai_tools"]["feeds"]))
