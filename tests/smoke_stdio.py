"""Manual live smoke test. Not part of offline unittest discovery.

Run: python3 tests/smoke_stdio.py
Optional environment variables:
  SPKEEP_SMOKE_VIDEO_ID, SPKEEP_SMOKE_IMAGE_ID, SPKEEP_SMOKE_HOST
  SPKEEP_SMOKE_SPACE_ID, SPKEEP_SMOKE_TIMEOUT (seconds per RPC; default 900)
"""

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    timeout = float(os.environ.get("SPKEEP_SMOKE_TIMEOUT", "900"))
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "spkeep_mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True, encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    responses = queue.Queue()
    failures = []
    next_id = 0

    def read_stdout():
        try:
            for line in proc.stdout:
                responses.put(line)
        finally:
            responses.put(None)

    threading.Thread(target=read_stdout, daemon=True).start()

    def check(label, condition, detail=""):
        print(
            ("PASS " if condition else "FAIL ") + label
            + (f" — {detail}" if detail else ""),
            flush=True,
        )
        if not condition:
            failures.append(label)

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def rpc(method, params=None):
        nonlocal next_id
        req_id = next_id
        next_id += 1
        send({
            "jsonrpc": "2.0", "id": req_id,
            "method": method, "params": params or {},
        })
        try:
            line = responses.get(timeout=timeout)
        except queue.Empty as err:
            raise RuntimeError(f"{method} timed out after {timeout}s") from err
        if line is None:
            raise RuntimeError(f"Server exited during {method}")
        response = json.loads(line)
        if response.get("jsonrpc") != "2.0" or response.get("id") != req_id:
            raise RuntimeError(f"Invalid RPC response: {response}")
        if "error" in response:
            raise RuntimeError(f"{method}: {response['error']}")
        return response["result"]

    def tool(name, args):
        result = rpc("tools/call", {"name": name, "arguments": args})
        if result.get("isError"):
            check(name, False, str(result.get("content"))[:400])
            return {}
        payload = result.get("structuredContent")
        if not isinstance(payload, dict):
            raise RuntimeError(f"{name}: missing structuredContent")
        if json.loads(result["content"][0]["text"]) != payload:
            raise RuntimeError(f"{name}: inconsistent content")
        check(name, True)
        return payload

    def head(label, url, content_type):
        if not url:
            check(label, False, "missing URL")
            return
        try:
            req = urllib.request.Request(
                url, method="HEAD",
                headers={"User-Agent": "spkeep-mcp-smoke/0.1.0"},
            )
            with urllib.request.urlopen(req, timeout=30) as response:
                kind = response.headers.get("Content-Type", "").lower()
                status = response.status
            check(label, status == 200 and kind.startswith(content_type),
                  f"HTTP {status}, type={kind}")
        except Exception as err:
            check(label, False, str(err)[:300])

    try:
        init = rpc("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "spkeep-smoke", "version": "0.1.0"},
        })
        check("initialize", init["serverInfo"]["name"] == "spkeep-mcp")
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        check("ping", rpc("ping") == {})
        tools = rpc("tools/list")["tools"]
        check("tools/list", len(tools) == 6)

        search = tool("search_spaces", {"query": "crypto", "limit": 3})
        print(f"search total={search.get('total_matches')}", flush=True)
        host = tool("list_host_spaces", {
            "handle": os.environ.get("SPKEEP_SMOKE_HOST", "deep3labs"),
            "limit": 3,
        })
        spaces = host.get("spaces", []) + search.get("spaces", [])
        space_id = os.environ.get("SPKEEP_SMOKE_SPACE_ID") or next(
            (item.get("space_id") for item in spaces if item.get("space_id")), None,
        )
        if space_id:
            space = tool("get_space", {
                "space_id": space_id, "transcript_chars": 500,
            })
            check("Space title", bool(space.get("title")))
            resolved = tool("resolve_space_url", {"space_id": space_id})
            check("Space archived", resolved.get("in_spkeep_archive") is True)
        else:
            check("Space fixture", False,
                  "No live results; set SPKEEP_SMOKE_SPACE_ID to a known archived id")

        video_id = os.environ.get("SPKEEP_SMOKE_VIDEO_ID", "1585341984679469056")
        video = tool("get_video_download_links", {"tweet_id": video_id})
        variants = [
            variant
            for media in video.get("videos", [])
            for variant in media.get("variants", [])
        ]
        check("video variants", bool(variants), f"count={len(variants)}")
        for index, variant in enumerate(variants):
            check(
                f"video signed link {index + 1}",
                (variant.get("spkeep_download_url") or "").startswith("https://spkeep.com/"),
            )
            head(
                f"video variant {index + 1} HEAD",
                variant.get("direct_mp4_url"), "video/mp4",
            )

        image_id = os.environ.get("SPKEEP_SMOKE_IMAGE_ID", "2138000856251298093")
        image = tool("get_image_download_links", {"tweet_id": image_id})
        photos = image.get("images", [])
        check("image photos", bool(photos), f"count={len(photos)}")
        if photos:
            check(
                "image signed link",
                (photos[0].get("spkeep_download_url") or "").startswith("https://spkeep.com/"),
            )
            head("image HEAD", photos[0].get("direct_image_url"), "image/")
        check(
            "image ZIP",
            (image.get("all_images_zip_url") or "").startswith("https://spkeep.com/"),
        )
    except Exception as err:
        check("smoke execution", False, str(err)[:500])
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()

    print("SMOKE OK" if not failures else f"SMOKE FAILED: {failures}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
