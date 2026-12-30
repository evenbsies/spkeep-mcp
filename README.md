# spkeep MCP — X Spaces search and tweet media links

mcp-name: io.github.evenbsies/spkeep-mcp

A Python 3.10+ MCP server for [spkeep.com](https://spkeep.com)'s public
recorded X Space archive and tweet video/image download-link lookup.

Standard library only. No runtime dependencies, account, X login, or API key.
Uses newline-delimited JSON-RPC 2.0 over stdio.

## What it returns

The archive contains about 1,128 recorded Spaces, an approximate count supplied
for the 2026-12-30 snapshot. Counts and availability change.

Space tools return metadata, summaries, transcript excerpts when available,
and links to spkeep pages. Transcripts cover only part of the archive.
`get_space` does not return the full transcript.

**Space audio is not returned by MCP.** Listening and audio download happen
on the linked website page.

Tweet media tools return download **URLs**, not downloaded files. Depending on
the tweet and API response, these include video qualities, original-quality
photos, MP3/M4A audio links, GIF links, and an image ZIP. Signed spkeep links
expire after about one hour; call again for fresh links.

## Tools

| Tool | Purpose |
|---|---|
| `search_spaces` | Search titles/hosts by keyword, host handle, or category; includes short summaries when available. |
| `get_space` | Space id or X Space URL → metadata, summary, and a transcript excerpt when available. |
| `list_host_spaces` | One host's archived Spaces from a fetched search page, plus their host-page link. |
| `resolve_space_url` | Space id or X Space URL → archived spkeep page or explicit not-found result. Temporary failures are errors. |
| `get_video_download_links` | Tweet URL or numeric id → available video/GIF variants, metadata, direct MP4 and signed download links, available audio/GIF links, and share page. |
| `get_image_download_links` | Tweet URL or numeric id → original-quality photo links, signed download links, and available ZIP link. |

Categories: `tech`, `crypto`, `gaming`, `sports`, `music`, `news`, `business`,
and `talk`.

Search/list limits are 1–10; pages are 1–200.
`get_space.transcript_chars` is 200–8000, default 2000.
Invalid types, null values, booleans in integer fields, out-of-range values,
unknown arguments, and empty supplied strings are rejected.

Space tools accept a bare Space id or an exact X/Twitter Space URL.
Tweet tools accept a numeric id or supported X/Twitter status URL.
Credentials, explicit ports, lookalike hosts, and surrounding URL text are
not accepted. Optional alternative arguments are documented in `tools/list`.

### Search limitations

The archive API exposes one free-text query. Exact host/category filters and
combined filters are applied locally to the fetched page. Pages may therefore
be short or empty even when later matching results exist.

`total_matches` and `archived_spaces_total` preserve the upstream search total;
they are not necessarily counts after local filtering. `total_scope` explains
this in successful archive responses.

When the archive response cannot be read, search/list tools fall back to recent
Markdown explore pages. These are not a complete archive search. Fallback
results have a null total and page 1, regardless of the requested page.

HTTP 429 does not trigger retries or explore fallback.

## Run from source

```bash
git clone https://github.com/evenbsies/spkeep-mcp
cd spkeep-mcp
PYTHONPATH=src python3 -m spkeep_mcp
```

For an MCP client, use an absolute checkout path:

```json
{
  "mcpServers": {
    "spkeep": {
      "command": "python3",
      "args": ["-m", "spkeep_mcp"],
      "env": {
        "PYTHONPATH": "/absolute/path/to/spkeep-mcp/src"
      }
    }
  }
}
```

An editable local install also provides the command:

```bash
python3 -m pip install -e .
spkeep-mcp
```

## Installation

```json
{
  "mcpServers": {
    "spkeep": {
      "command": "uvx",
      "args": ["spkeep-mcp==0.1.0"]
    }
  }
}
```

Or:

```bash
python3 -m pip install spkeep-mcp==0.1.0
spkeep-mcp
```

## Docker

```bash
docker build -t spkeep-mcp .
docker run -i --rm spkeep-mcp
```

Keep stdin open with `-i`; do not allocate a TTY. The container runs as a
non-root user and executes the source directly.

## Protocol and operational behavior

Supported MCP protocol versions:

- `2025-11-25`
- `2025-06-18`
- `2025-03-26`
- `2024-11-05`

A supported requested version is returned unchanged. Otherwise initialization
offers the latest version above; the client must decide whether it supports it.

Example initialization:

```json
{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"example","version":"1.0"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":1,"method":"tools/list"}
```

Successful tool results include matching JSON text and `structuredContent`.
Tool execution/argument failures return `isError: true`; protocol failures use
JSON-RPC errors. Notifications receive no response and do not execute tools.
MCP batch requests are not supported.

The server is synchronous and processes one request at a time. It does not
implement cancellation, progress reporting, or dynamic tool-list updates.

Limits and networking:

- Request lines: 64 KiB.
- Parsed JSON nesting: at most 48 levels.
- Upstream response: at most 16 MiB transferred and 32 MiB decompressed.
- GET timeout: 25 seconds per attempt; parse POST timeout: 30 seconds.
- At most two attempts for transient transport/read failures or selected 5xx
  statuses; no retry for HTTP 429.
- Readable Space/explore pages: five-minute in-memory TTL/LRU cache, at most
  32 entries and 16 MiB of UTF-8 text.
- Archive JSON and signed media responses are fetched fresh.
- Explore fallback may visit nine pages and therefore take substantially
  longer than one network timeout.

Timeouts are urllib socket-operation timeouts, not whole-operation deadlines.
The response-size bounds limit memory consumption, but the server is intended
for a trusted local MCP client, not direct exposure as a public service.

Every tool has read-only, non-destructive, idempotent, and open-world hints.
Read-only does not mean GET-only: media lookup POSTs to the public parse API.
Fresh signed URLs can differ between otherwise equivalent calls.

## Tests

Offline, with all network access mocked or blocked:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Manual live smoke test:

```bash
python3 tests/smoke_stdio.py
```

The smoke test spawns the stdio server, calls all six tools, and checks direct
media URLs with HEAD requests. It has bounded RPC waits and process cleanup.
Live fixtures can disappear; override them when necessary:

```bash
SPKEEP_SMOKE_HOST=deep3labs \
SPKEEP_SMOKE_SPACE_ID=KNOWN_ARCHIVED_SPACE_ID \
SPKEEP_SMOKE_VIDEO_ID=KNOWN_VIDEO_TWEET_ID \
SPKEEP_SMOKE_IMAGE_ID=KNOWN_PHOTO_TWEET_ID \
python3 tests/smoke_stdio.py
```

`SPKEEP_SMOKE_TIMEOUT` controls the per-RPC wait in seconds, default 900.

## Website

- [Explore recorded Spaces](https://spkeep.com/explore)
- [Host directory](https://spkeep.com/spkeepers)
- [Space download guides](https://spkeep.com/guides/category/space-download)
- [Video and image guides](https://spkeep.com/guides/category/video-images)

Website subtitle functionality is not an MCP tool.

MIT licensed.
