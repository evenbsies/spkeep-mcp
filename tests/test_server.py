"""Offline tests. Run: PYTHONPATH=src python3 -m unittest discover -s tests."""

import gzip
import io
import json
from pathlib import Path
import sys
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from spkeep_mcp import server

ID = "1585341984679469056"
SPACE = "1qVRKgvNJdlLrv"
MEDIA = ("get_video_download_links", "get_image_download_links")


def request(method, params=None, req_id=0):
    obj = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        obj["params"] = params
    return server.handle_request(obj)


def call(name, args):
    return request("tools/call", {"name": name, "arguments": args})["result"]


class OfflineTest(unittest.TestCase):
    def setUp(self):
        server._cache.clear()
        network = patch.object(
            server.urllib.request, "urlopen",
            side_effect=AssertionError("Unit test attempted network access"),
        )
        self.network = network.start()
        self.addCleanup(network.stop)
        sleep = patch.object(server.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)


class ProtocolTest(OfflineTest):
    def test_initialize_negotiation_and_ids(self):
        for req_id in (0, "request", None):
            for version in (*server.PROTOCOL_VERSIONS, "unknown"):
                response = request(
                    "initialize", {"protocolVersion": version}, req_id,
                )
                self.assertEqual(response["id"], req_id)
                expected = version if version in server.PROTOCOL_VERSIONS else server.PROTOCOL_VERSIONS[0]
                self.assertEqual(response["result"]["protocolVersion"], expected)
        self.assertEqual(request("ping")["result"], {})

    def test_invalid_envelopes(self):
        for value in (None, [], 1, "hello", True, {}, {"jsonrpc": "1.0", "method": "ping"}):
            self.assertEqual(server.handle_request(value)["error"]["code"], -32600)
        for req_id in (True, [], {}, 1.5):
            self.assertEqual(request("ping", req_id=req_id)["error"]["code"], -32600)
        for method in (None, [], {}, 1, ""):
            self.assertEqual(request(method)["error"]["code"], -32600)

    def test_params_and_unknown_methods(self):
        for params in (None, [], True, "bad"):
            obj = {"jsonrpc": "2.0", "id": 0, "method": "ping", "params": params}
            self.assertEqual(server.handle_request(obj)["error"]["code"], -32602)
        self.assertEqual(request("unknown")["error"]["code"], -32601)
        for name in (None, [], {}, False, "unknown"):
            self.assertEqual(request("tools/call", {"name": name})["error"]["code"], -32602)
        self.assertEqual(request("tools/list", {"cursor": "fake"})["error"]["code"], -32602)

    def test_initialization_validation(self):
        for params in (
            {}, {"protocolVersion": None}, {"protocolVersion": True},
            {"protocolVersion": "x", "capabilities": []},
            {"protocolVersion": "x", "clientInfo": {}},
        ):
            self.assertEqual(request("initialize", params)["error"]["code"], -32602)

    def test_notifications_do_not_execute(self):
        with patch.dict(server._HANDLERS, {"search_spaces": MagicMock()}) as handlers:
            for method in ("notifications/initialized", "ping", "unknown", "tools/call"):
                self.assertIsNone(server.handle_request({
                    "jsonrpc": "2.0", "method": method,
                    "params": {"name": "search_spaces", "arguments": {}},
                }))
            handlers["search_spaces"].assert_not_called()

    def test_schemas(self):
        tools = request("tools/list")["result"]["tools"]
        self.assertEqual(len(tools), 6)
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertFalse(schema["additionalProperties"])
            self.assertIn("required", schema)
            self.assertNotIn("handler", tool)
            hints = tool["annotations"]
            self.assertTrue(hints["readOnlyHint"])
            self.assertFalse(hints["destructiveHint"])
            self.assertTrue(hints["idempotentHint"])
            self.assertTrue(hints["openWorldHint"])

    def test_argument_types_all_tools(self):
        bad = (None, [], True, 2, "bad")
        for name in server._HANDLERS:
            for args in bad:
                self.assertTrue(call(name, args)["isError"], (name, args))
            schema = server._SCHEMAS[name]
            for key, spec in schema["properties"].items():
                for value in (None, True, [], {}, 10**100):
                    result = call(name, {key: value})
                    self.assertTrue(result["isError"], (name, key, value))
            self.assertTrue(call(name, {"unknown": "field"})["isError"])

    def test_ranges_and_required(self):
        for args in (
            {"limit": 0}, {"limit": 11}, {"limit": 1.0},
            {"page": 201}, {"query": "x" * 501},
            {"category": "astrology"}, {"host": "@@bad"},
        ):
            self.assertTrue(call("search_spaces", args)["isError"])
        for name in ("get_space", "resolve_space_url", *MEDIA, "list_host_spaces"):
            self.assertTrue(call(name, {})["isError"])
        for count in (199, 8001, float("inf")):
            self.assertTrue(call("get_space", {
                "space_id": SPACE, "transcript_chars": count,
            })["isError"])

    def test_unexpected_tool_failure_is_contained(self):
        with patch.dict(server._HANDLERS, {
            "search_spaces": MagicMock(side_effect=TypeError("private detail")),
        }):
            result = call("search_spaces", {})
            self.assertTrue(result["isError"])
            self.assertNotIn("private detail", result["content"][0]["text"])

    def test_stream_recovers(self):
        lines = [
            "{", "null", "[]",
            json.dumps({"jsonrpc": "2.0", "id": 0, "method": "ping"}),
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":NaN}',
            "[" * 100 + "0" + "]" * 100,
            json.dumps({"jsonrpc": "2.0", "id": "last", "method": "ping"}),
        ]
        output = io.StringIO()
        with patch.object(server.sys, "stdin", io.StringIO("\n".join(lines) + "\n")), \
                patch.object(server.sys, "stdout", output):
            server.main()
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual(responses[-1]["id"], "last")
        self.assertEqual(responses[3]["id"], 0)

    def test_oversized_line_drained(self):
        data = "x" * 100 + "\n" + '{"jsonrpc":"2.0","id":0,"method":"ping"}\n'
        output = io.StringIO()
        with patch.object(server, "MAX_INPUT", 64), \
                patch.object(server.sys, "stdin", io.StringIO(data)), \
                patch.object(server.sys, "stdout", output):
            server.main()
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual(responses[1]["result"], {})

    def test_registry_metadata(self):
        root = Path(__file__).resolve().parents[1]
        data = json.loads((root / "server.json").read_text())
        self.assertLessEqual(len(data["description"]), 100)
        self.assertEqual(data["name"], "io.github.evenbsies/spkeep-mcp")
        self.assertEqual(data["version"], server.VERSION)


class URLTest(OfflineTest):
    def test_valid_urls(self):
        for value in (SPACE, f"https://x.com/i/spaces/{SPACE}?s=20",
                      f"https://mobile.twitter.com/i/spaces/{SPACE}/"):
            self.assertEqual(server._extract_space_id(value), SPACE)
        for value in (ID, f"https://twitter.com/user/status/{ID}",
                      f"https://www.x.com/i/status/{ID}/video/1?s=20"):
            self.assertEqual(server._normalize_tweet_url(value), f"https://x.com/i/status/{ID}")

    def test_invalid_urls(self):
        for value in (
            None, True, [], {}, "x" * 10000,
            f"https://evil.test/https://x.com/i/spaces/{SPACE}",
            f"https://evilx.com/i/spaces/{SPACE}",
            f"https://x.com.evil.test/i/spaces/{SPACE}",
            f"https://evil.test@x.com/i/spaces/{SPACE}",
            f"https://x.com:443/i/spaces/{SPACE}",
            f"ftp://x.com/i/spaces/{SPACE}",
            f"https://x.com/i/spaces/{SPACE}/extra",
            f"https://x.com/i/spaces/{SPACE}\nextra",
        ):
            with self.assertRaises(ValueError, msg=repr(value)):
                server._extract_space_id(value)
        for value in ("1234", "1" * 26, "１２３４５", f"https://x.com/u/status/{ID}abc"):
            with self.assertRaises(ValueError):
                server._normalize_tweet_url(value)

    def test_returned_urls(self):
        self.assertEqual(server._abs("//video.twimg.com/a.mp4"), "https://video.twimg.com/a.mp4")
        self.assertEqual(server._abs("api/download?t=a%2Fb"), f"{server.BASE}/api/download?t=a%2Fb")
        for value in ("javascript:alert(1)", "data:text/plain,a", "https://u:p@x.com/a", [], "a\nb"):
            with self.assertRaises(server.UpstreamError):
                server._abs(value)


class UpstreamTest(OfflineTest):
    def response(self, body, encoding=""):
        response = MagicMock()
        response.read.return_value = body
        response.headers = {"Content-Encoding": encoding}
        self.network.side_effect = None
        self.network.return_value.__enter__.return_value = response
        return response

    def test_post_and_gzip(self):
        self.response(gzip.compress(json.dumps({"tweet_id": ID}).encode()), "gzip")
        self.assertEqual(server._resolve_tweet(ID), {"tweet_id": ID})
        req = self.network.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, f"{server.BASE}/api/video/parse")
        self.assertEqual(json.loads(req.data), {"url": f"https://x.com/i/status/{ID}"})
        self.assertEqual(self.network.call_args.kwargs["timeout"], 30)
        headers = {key.lower(): value for key, value in req.header_items()}
        self.assertNotIn("origin", headers)
        self.assertNotIn("referer", headers)

    def test_invalid_json_and_gzip(self):
        for body, encoding in (
            (b"{", ""), (b"\xff", ""), (b'{"x":NaN}', ""),
            (b"not gzip", "gzip"), (gzip.compress(b"{}")[:-4], "gzip"),
        ):
            self.network.reset_mock()
            self.response(body, encoding)
            with self.assertRaises(server.UpstreamError):
                server._resolve_tweet(ID)
            self.assertEqual(self.network.call_count, 2)

    def test_invalid_shapes(self):
        values = [
            None, [], "text", {"author": []}, {"author": {"name": {}}},
            {"media": {}}, {"media": [None]}, {"media": [{"variants": [True]}]},
            {"media": [{"duration_seconds": True}]},
            {"media": [{"width": "1920"}]},
            {"media": [{"variants": [{"bitrate": -1}]}]},
            {"photos": [1]}, {"photos": [{"filename": {}}]},
            {"photos_zip_url": []}, {"tweet_id": "wrong"}, {"error": "not found"},
        ]
        for value in values:
            with self.subTest(value=value):
                self.response(json.dumps(value).encode())
                with self.assertRaises(server.UpstreamError):
                    server._resolve_tweet(ID)

    def test_response_limits(self):
        response = self.response(b"x" * 20)
        with patch.object(server, "MAX_WIRE", 10):
            with self.assertRaises(server.UpstreamError):
                server._read_text(response)
        response = self.response(gzip.compress(b"x" * 100), "gzip")
        with patch.object(server, "MAX_BODY", 20):
            with self.assertRaises(server.UpstreamError):
                server._read_text(response)
        response = self.response(b"{}", "br")
        with self.assertRaises(server.UpstreamError):
            server._read_text(response)

    def test_http_retry_policy(self):
        for code, count, exception in (
            (429, 1, server.RateLimited), (404, 1, server.NotFound),
            (403, 1, server.UpstreamError), (503, 2, server.UpstreamError),
        ):
            self.network.reset_mock()
            self.network.side_effect = [
                urllib.error.HTTPError(
                    server.BASE, code, "error", {},
                    io.BytesIO(b'{"error":"Try later"}'),
                ) for _ in range(count)
            ]
            with self.assertRaises(exception):
                server._resolve_tweet(ID)
            self.assertEqual(self.network.call_count, count)

    def test_get_timeout(self):
        self.response(b"# Space")
        self.assertEqual(server._fetch(server.BASE, "text/markdown"), "# Space")
        self.assertEqual(self.network.call_args.kwargs["timeout"], 25)

    def test_cache_ttl_lru_accept_and_bytes(self):
        with patch.object(server, "_http", return_value="abcd") as fetch, \
                patch.object(server.time, "monotonic", return_value=0), \
                patch.object(server, "_CACHE_ENTRIES", 2):
            server._fetch("a", "one")
            server._fetch("b", "one")
            server._fetch("a", "one")
            server._fetch("c", "one")
            self.assertNotIn(("b", "one"), server._cache)
            self.assertEqual(fetch.call_count, 3)
            server._fetch("a", "two")
            self.assertEqual(fetch.call_count, 4)
        with patch.object(server.time, "monotonic", return_value=301), \
                patch.object(server, "_http", return_value="fresh") as fetch:
            server._fetch("a", "two")
            fetch.assert_called_once()
        server._cache.clear()
        with patch.object(server, "_CACHE_BYTES", 5), \
                patch.object(server, "_http", return_value="abcd"):
            server._fetch("a", "one")
            server._fetch("b", "one")
            self.assertEqual(len(server._cache), 1)

    def test_media_not_cached(self):
        self.response(b"{}")
        server._resolve_tweet(ID)
        server._resolve_tweet(ID)
        self.assertEqual(self.network.call_count, 2)


class ShapingTest(OfflineTest):
    def test_media_success_and_consistency(self):
        raw = {
            "tweet_id": ID, "tweet_url": f"https://x.com/i/status/{ID}",
            "author": {"name": "Author", "screen_name": "author"},
            "text": "Example\n tweet",
            "media": [{
                "type": "video", "width": 1920, "height": 1080,
                "duration_seconds": 2.5,
                "variants": [{
                    "label": "1080p", "resolution": "1920x1080",
                    "bitrate": 2000, "size_bytes": 5000,
                    "direct_url": "//video.twimg.com/a.mp4",
                    "download_url": "/api/download?t=a%2Fb",
                }],
                "audio_mp3_url": "/audio.mp3",
            }],
            "photos": [{
                "filename": "a.jpg", "direct_url": "//pbs.twimg.com/a.jpg",
                "download_url": "/image",
            }],
            "photos_zip_url": "/zip",
        }
        with patch.object(server, "_resolve_tweet", return_value=raw):
            video = call(MEDIA[0], {"tweet_id": ID})
            image = call(MEDIA[1], {"url": ID})
        for result in (video, image):
            self.assertFalse(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
            self.assertEqual(result["structuredContent"]["text"], "Example tweet")
            self.assertIn("hour", result["structuredContent"]["note"])
        variant = video["structuredContent"]["videos"][0]["variants"][0]
        self.assertEqual(variant["direct_mp4_url"], "https://video.twimg.com/a.mp4")
        self.assertEqual(variant["size_bytes"], 5000)
        self.assertEqual(image["structuredContent"]["all_images_zip_url"], f"{server.BASE}/zip")

    def test_empty_media(self):
        with patch.object(server, "_resolve_tweet", return_value={}):
            for name, key in zip(MEDIA, ("videos", "images")):
                result = call(name, {"tweet_id": ID})
                self.assertFalse(result["isError"])
                self.assertEqual(result["structuredContent"][key], [])

    def test_malformed_media_is_tool_error(self):
        for raw in ([], {"author": True}, {"photos": [None]}, {"media": [{"variants": {}}]}):
            with patch.object(server, "_resolve_tweet", return_value=raw):
                for name in MEDIA:
                    self.assertTrue(call(name, {"tweet_id": ID})["isError"])

    def test_archive_validation_and_fallback(self):
        malformed = [
            [], {"spaces": {}}, {"spaces": [True]}, {"total": "many"},
            {"spaces": [{"space_id": SPACE, "summary": "bad"}]},
            {"spaces": [{"space_id": SPACE, "summary": {"key_points": [{}], "keywords": [1]}}]},
        ]
        for raw in malformed:
            with patch.object(server, "_http", return_value=raw):
                with self.assertRaises(server.UpstreamError):
                    server._archive({})
        with patch.object(server, "_archive", side_effect=server.UpstreamError("truncated")), \
                patch.object(server, "_explore_cards", return_value=[]):
            result = call("search_spaces", {"page": 2})["structuredContent"]
            self.assertIsNone(result["total_matches"])
            self.assertEqual(result["page"], 1)

    def test_rate_limit_does_not_fallback(self):
        with patch.object(server, "_archive", side_effect=server.RateLimited("try later")), \
                patch.object(server, "_explore_cards") as explore:
            self.assertTrue(call("search_spaces", {})["isError"])
            self.assertTrue(call("list_host_spaces", {"handle": "host"})["isError"])
            explore.assert_not_called()

    def test_archive_shaping(self):
        data = {
            "total": 100, "has_more": True,
            "spaces": [{
                "space_id": SPACE, "title": "Title", "creator_screen_name": "Host",
                "transcript": "excerpt",
                "summary": {
                    "overview": "A summary", "key_points": [{"points": ["one"]}, "two"],
                    "keywords": ["test"],
                },
            }],
        }
        with patch.object(server, "_archive", return_value=data):
            search = call("search_spaces", {"host": "@Host"})["structuredContent"]
            host = call("list_host_spaces", {"handle": "Host"})["structuredContent"]
        self.assertEqual(search["spaces"][0]["key_points"], ["one", "two"])
        self.assertEqual(host["archived_spaces_total"], 100)
        self.assertIn("not an exact", host["total_scope"])

    def test_markdown_and_resolve(self):
        markdown = "# Title\n- **Host**: Host\n## Summary\nSummary\n## Transcript (excerpt)\n" + "word " * 200
        with patch.object(server, "_fetch", return_value=markdown):
            result = call("get_space", {"space_id": SPACE, "transcript_chars": 200})
            self.assertFalse(result["isError"])
            out = result["structuredContent"]
            self.assertEqual(out["title"], "Title")
            self.assertLessEqual(len(out["transcript_excerpt"]), 201)
            self.assertTrue(call("resolve_space_url", {"space_id": SPACE})["structuredContent"]["in_spkeep_archive"])
        with patch.object(server, "_fetch", side_effect=server.NotFound("404")):
            self.assertFalse(call("resolve_space_url", {"space_id": SPACE})["structuredContent"]["in_spkeep_archive"])
        with patch.object(server, "_fetch", side_effect=server.UpstreamError("offline")):
            self.assertTrue(call("resolve_space_url", {"space_id": SPACE})["isError"])
        for markdown in ("<!doctype html><html>", "<HTML>bad", "not markdown"):
            with patch.object(server, "_fetch", return_value=markdown):
                self.assertTrue(call("get_space", {"space_id": SPACE})["isError"])


if __name__ == "__main__":
    unittest.main()
