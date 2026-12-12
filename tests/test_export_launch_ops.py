import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from atlas import __main__ as atlas_cli
from atlas import export_launch_ops as exporter
from atlas.config import load_topic


GITHUB_SNAPSHOT = {
    "total_count": 2,
    "items": [
        {
            "id": 9001,
            "full_name": "acme/astra-demo",
            "html_url": "https://github.com/acme/astra-demo",
            "description": "Live benchmark demo https://demo.acme.dev/run",
            "homepage": "https://acme.dev/astra",
            "owner": {"login": "acme"},
            "created_at": "2026-11-17T08:30:00Z",
            "stargazers_count": 320,
            "forks_count": 41,
            "comments": 0,
        },
        {
            "id": 9002,
            "title": "Support GPT-6.2 tool calling",
            "html_url": "https://github.com/acme/sdk/pull/42",
            "body": "Adds streaming support for GPT-6.2.",
            "pull_request": {"url": "https://api.github.com/repos/acme/sdk/pulls/42"},
            "user": {"login": "dev42"},
            "created_at": "2026-11-17T09:00:00Z",
            "reactions": {"total_count": 15},
            "comments": 6,
            "stargazers_count": 99999,
        },
    ],
}

HN_SNAPSHOT = {
    "hits": [
        {
            "objectID": "42000123",
            "title": "Show HN: Running GPT-6.2 locally with eval harness",
            "story_text": "Benchmarked &amp; compared on <a href='https://eval.example.com'>eval</a>",
            "url": "https://eval.example.com/report",
            "author": "pgfan",
            "created_at": "2026-11-17T10:00:00.000Z",
            "points": 188,
            "num_comments": 73,
        }
    ]
}

REDDIT_SNAPSHOT = {
    "data": [
        {
            "id": "abc123",
            "subreddit": "ClaudeAI",
            "title": "Tested Opus 5.5 on a 40k-line Rust migration",
            "selftext": "Full writeup at https://blog.example.org/rust-port",
            "author": "rustacean",
            "permalink": "/r/ClaudeAI/comments/abc123/tested_opus_55/",
            "url": "https://www.reddit.com/r/ClaudeAI/comments/abc123/tested_opus_55/",
            "created_utc": 1763377200,
            "score": 412,
            "num_crossposts": 5,
            "num_comments": 89,
        }
    ]
}

BILIBILI_SNAPSHOT = {
    "code": 0,
    "data": {
        "result": [
            {
                "bvid": "BV1xx411c7mD",
                "title": '<em class="keyword">Opus 5.5</em> 实测：一镜到底做小游戏',
                "description": "开源代码见 https://github.com/bili/game-demo",
                "author": "科技UP主",
                "mid": 123456,
                "pubdate": 1763380800,
                "like": 860,
                "review": 94,
                "play": "1.2万",
            }
        ]
    },
}

YOUTUBE_HTML = """<!doctype html><html><head></head><body><script>
var ytInitialData = {
  "contents": {
    "twoColumnSearchResultsRenderer": {
      "primaryContents": {
        "sectionListRenderer": {
          "contents": [{
            "itemSectionRenderer": {
              "contents": [{
                "videoRenderer": {
                  "videoId": "dQw4w9WgXcQ",
                  "title": {"runs": [{"text": "GPT-6.2 Deep Dive & Coding Benchmark"}]},
                  "ownerText": {
                    "runs": [{
                      "text": "AI Lab Channel",
                      "navigationEndpoint": {"browseEndpoint": {"canonicalBaseUrl": "/@ailabchannel"}}
                    }]
                  },
                  "viewCountText": {"simpleText": "12,345 views"},
                  "detailedMetadataSnippets": [
                    {"snippetText": {"runs": [{"text": "Code repo: https://github.com/ailab/bench"}]}}
                  ]
                }
              }]
            }
          }]
        }
      }
    }
  }
};
</script></body></html>"""

ZENN_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Zenn Claude</title>
    <item>
      <title>Opus 5.5 Agent Workflow in Production</title>
      <link>https://zenn.dev/taro/articles/opus-55-workflow</link>
      <guid>https://zenn.dev/taro/articles/opus-55-workflow</guid>
      <description><![CDATA[<p>Notes and repo https://github.com/taro/opus-workflow</p>]]></description>
      <pubDate>Tue, 17 Nov 2026 12:00:00 GMT</pubDate>
      <dc:creator>taro</dc:creator>
    </item>
  </channel>
</rss>"""


def _write_multi_platform_run(directory):
    snapshots = [
        ("github-search", "https://api.github.com/search/repositories?q=test", json.dumps(GITHUB_SNAPSHOT).encode()),
        ("hn", "https://hn.algolia.com/api/v1/search_by_date?query=test", json.dumps(HN_SNAPSHOT).encode()),
        ("reddit-ai", "https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=ClaudeAI", json.dumps(REDDIT_SNAPSHOT).encode()),
        ("bilibili", "https://api.bilibili.com/x/web-interface/search/type?keyword=test", json.dumps(BILIBILI_SNAPSHOT).encode()),
        ("youtube", "https://www.youtube.com/results?search_query=test", YOUTUBE_HTML.encode()),
        ("zenn", "https://zenn.dev/topics/claude/feed", ZENN_RSS),
    ]
    sources = []
    for key, url, body in snapshots:
        filename = f"{key}.txt"
        (directory / filename).write_bytes(body)
        sources.append({"key": key, "url": url, "ok": True, "file": filename})
    sources.append({"key": "failed-source", "url": "https://example.com/fail", "ok": False, "status": 500})
    # Include a path-traversal entry to verify it is silently ignored.
    sources.append({"key": "bad-path", "url": "https://api.github.com/search/repositories?q=x", "ok": True, "file": "../secret.txt"})

    (directory / "manifest.json").write_text(json.dumps(sources, ensure_ascii=False))
    report = {
        "schemaVersion": 1,
        "topicId": "gpt-6-2",
        "runId": "20261117T120000Z-deadbeef",
        "since": "2026-11-15",
        "sources": sources,
        "candidates": [
            # Duplicate of GitHub snapshot repo: rich snapshot entry must win.
            {"sourceUrl": "https://github.com/acme/astra-demo", "title": "acme/astra-demo", "platform": "GitHub", "date": "2026-11-17"},
            # Extra report-only candidate with no raw snapshot entry.
            {"sourceUrl": "https://news.ycombinator.com/item?id=42000999", "title": "Report-only HN thread", "platform": "Hacker News", "date": "2026-11-17"},
        ],
    }
    (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False))


class ExportLaunchOpsTests(unittest.TestCase):
    def test_exports_all_six_platforms_and_merges_report_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _write_multi_platform_run(run_dir)
            payload = exporter.export_from_path(run_dir)

        self.assertEqual(payload["schema_version"], "1.0")
        self.assertEqual(payload["source"], "waytoagi-gallery/atlas")
        self.assertEqual(payload["topic_id"], "gpt-6-2")
        self.assertEqual(payload["run_id"], "20261117T120000Z-deadbeef")
        self.assertEqual(payload["candidate_count"], 8)

        by_url = {c["canonical_url"]: c for c in payload["candidates"]}
        for candidate in payload["candidates"]:
            self.assertEqual(tuple(candidate.keys()), exporter.CANDIDATE_FIELDS)
            self.assertTrue(candidate["source_post_id"])
            self.assertIsInstance(candidate["likes"], int)
            self.assertIsInstance(candidate["retweets"], int)
            self.assertIsInstance(candidate["replies"], int)
            self.assertIsInstance(candidate["views"], int)
            self.assertIsInstance(candidate["external_urls"], list)

        # GitHub repo (rich snapshot wins over report.json stub)
        gh_repo = by_url["https://github.com/acme/astra-demo"]
        self.assertEqual(gh_repo["platform"], "github")
        self.assertEqual(gh_repo["source_post_id"], "github:9001")
        self.assertEqual(gh_repo["author_handle"], "acme")
        self.assertEqual(gh_repo["likes"], 320)
        self.assertEqual(gh_repo["retweets"], 41)
        self.assertEqual(gh_repo["created_at"], "2026-11-17T08:30:00Z")
        self.assertEqual(gh_repo["external_urls"], ["https://acme.dev/astra", "https://demo.acme.dev/run"])

        # GitHub PR does not inherit parent stars
        gh_pr = by_url["https://github.com/acme/sdk/pull/42"]
        self.assertEqual(gh_pr["likes"], 15)
        self.assertEqual(gh_pr["replies"], 6)
        self.assertEqual(gh_pr["retweets"], 0)

        # Hacker News
        hn = by_url["https://news.ycombinator.com/item?id=42000123"]
        self.assertEqual(hn["platform"], "hn")
        self.assertEqual(hn["source_post_id"], "hn:42000123")
        self.assertEqual(hn["likes"], 188)
        self.assertEqual(hn["replies"], 73)
        self.assertIn("Benchmarked & compared", hn["content_text"])
        self.assertEqual(hn["external_urls"], ["https://eval.example.com/report"])

        # Reddit
        reddit = by_url["https://www.reddit.com/r/ClaudeAI/comments/abc123/tested_opus_55"]
        self.assertEqual(reddit["platform"], "reddit")
        self.assertEqual(reddit["source_post_id"], "reddit:abc123")
        self.assertEqual(reddit["author_handle"], "rustacean")
        self.assertEqual(reddit["likes"], 412)
        self.assertEqual(reddit["retweets"], 5)
        self.assertEqual(reddit["replies"], 89)
        self.assertEqual(reddit["external_urls"], ["https://blog.example.org/rust-port"])

        # Bilibili
        bili = by_url["https://www.bilibili.com/video/BV1xx411c7mD"]
        self.assertEqual(bili["platform"], "bilibili")
        self.assertEqual(bili["source_post_id"], "bilibili:BV1xx411c7mD")
        self.assertNotIn("<em", bili["content_text"])
        self.assertIn("Opus 5.5 实测", bili["content_text"])
        self.assertEqual(bili["likes"], 860)
        self.assertEqual(bili["replies"], 94)
        self.assertEqual(bili["views"], 12000)
        self.assertEqual(bili["external_urls"], ["https://github.com/bili/game-demo"])

        # YouTube
        yt = by_url["https://www.youtube.com/watch?v=dQw4w9WgXcQ"]
        self.assertEqual(yt["platform"], "youtube")
        self.assertEqual(yt["source_post_id"], "youtube:dQw4w9WgXcQ")
        self.assertEqual(yt["author_name"], "AI Lab Channel")
        self.assertEqual(yt["author_handle"], "ailabchannel")
        self.assertEqual(yt["views"], 12345)
        self.assertEqual(yt["external_urls"], ["https://github.com/ailab/bench"])

        # Zenn
        zenn = by_url["https://zenn.dev/taro/articles/opus-55-workflow"]
        self.assertEqual(zenn["platform"], "zenn")
        self.assertEqual(zenn["source_post_id"], "zenn:taro/opus-55-workflow")
        self.assertEqual(zenn["author_handle"], "taro")
        self.assertEqual(zenn["created_at"], "2026-11-17T12:00:00Z")
        self.assertEqual(zenn["external_urls"], ["https://github.com/taro/opus-workflow"])

        # Report-only HN fallback item
        hn_fallback = by_url["https://news.ycombinator.com/item?id=42000999"]
        self.assertEqual(hn_fallback["platform"], "hn")
        self.assertEqual(hn_fallback["source_post_id"], "hn:42000999")
        self.assertEqual(hn_fallback["created_at"], "2026-11-17T00:00:00Z")

    def test_report_only_file_works_without_raw_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            report_file = Path(tmp) / "report.json"
            report_file.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "topicId": "opus-5-5",
                        "runId": "ci-run-1",
                        "since": "2026-11-18",
                        "sources": [],
                        "candidates": [
                            {"sourceUrl": "https://github.com/org/tool", "title": "org/tool", "platform": "GitHub", "date": "2026-11-18"},
                        ],
                    }
                )
            )
            payload = exporter.export_from_path(report_file)
        self.assertEqual(payload["candidate_count"], 1)
        self.assertEqual(payload["candidates"][0]["source_post_id"], "github:org/tool")
        self.assertEqual(payload["candidates"][0]["platform"], "github")

    def test_platform_filter_and_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _write_multi_platform_run(run_dir)
            payload = exporter.export_from_path(run_dir, platforms=["reddit", "zenn", "bilibili"], limit=2)
        self.assertEqual(payload["candidate_count"], 2)
        self.assertTrue(all(c["platform"] in {"reddit", "zenn", "bilibili"} for c in payload["candidates"]))

    def test_cli_dry_run_default_and_with_post_url_never_posts(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _write_multi_platform_run(run_dir)
            out = io.StringIO()
            with patch("urllib.request.urlopen") as urlopen, contextlib.redirect_stdout(out):
                rc = exporter.main(["--input", str(run_dir), "--post-url", "https://ops.example.com/ingest", "--dry-run"])
            urlopen.assert_not_called()
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["candidate_count"], 8)

    def test_cli_post_url_sends_json_with_bearer_token_and_never_leaks_secret(self):
        class FakeResponse(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        captured = {}

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["method"] = request.get_method()
            captured["headers"] = dict(request.header_items())
            captured["body"] = json.loads(request.data.decode("utf-8"))
            captured["timeout"] = timeout
            return FakeResponse(b'{"accepted": 8}')

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _write_multi_platform_run(run_dir)
            out = io.StringIO()
            with patch.dict(os.environ, {"LAUNCH_OPS_TOKEN": "super-secret-token"}), \
                    patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                    contextlib.redirect_stdout(out):
                rc = exporter.main(["--input", str(run_dir), "--post-url", "https://ops.example.com/api/ingest"])

        self.assertEqual(rc, 0)
        self.assertEqual(captured["url"], "https://ops.example.com/api/ingest")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer super-secret-token")
        self.assertEqual(captured["body"]["candidate_count"], 8)
        output_text = out.getvalue()
        self.assertNotIn("super-secret-token", output_text)
        result = json.loads(output_text)
        self.assertTrue(result["posted"])
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["response"], {"accepted": 8})

    def test_atlas_subcommand_and_collect_dry_run_work(self):
        out = io.StringIO()
        with patch("atlas.collectors.discovery.collect") as fetch, contextlib.redirect_stdout(out):
            rc = atlas_cli.main(["export-launch-ops", "--topic", "fable-5-5", "--collect", "--dry-run"])
        fetch.assert_not_called()
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["topic_id"], "fable-5-5")
        self.assertEqual(len(payload["discovery_sources"]), 6)

    def test_rejects_invalid_post_url_and_protected_output_paths(self):
        for bad_url in ("file:///etc/passwd", "https://user:pass@ops.example.com/ingest", "not-a-url"):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                exporter.validate_post_url(bad_url)

        topic = load_topic("gpt-6-2")
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _write_multi_platform_run(run_dir)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = exporter.main(["--input", str(run_dir), "--output", str(topic.data / "should_fail.json")])
            self.assertEqual(rc, 1)
            self.assertIn("outside accepted topic data/public", err.getvalue())


if __name__ == "__main__":
    unittest.main()
