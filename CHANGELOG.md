<!--
  ~ Copyright (c) 2023-2024 Datalayer, Inc.
  ~
  ~ BSD 3-Clause License
-->

# Changelog

## 0.7.0

- `search_earth_datagranules` answers each granule compact, not its full CMR record:
  its id and concept id, dataset, start and end, cloud cover, the bounds of its
  footprint, its size, up to five data links with how many there are, and its browse
  image. Ten HLS granules were ~56,000 tokens in an agent's context, they are ~5,600.
  It answers `{short_name, returned, granules, note?}`, at most 50 granules a search,
  with a note when there may be more (narrow the filters, or raise `count` below 50).
  A footprint crossing the antimeridian keeps its west greater than its east.
- `search_earth_datasets` cuts each abstract to 400 characters and lists at most three
  links of each kind (~half the tokens).
- `download_earth_data_granules`' manifest mode lists each granule the same compact way;
  it read fields earthaccess's granules do not have, and listed every one as
  `granule-N` with no link.

## 0.5.0

- The server is now a [`reactor_mcp_server`](https://pypi.org/project/reactor-mcp-server/)
  extension. Installed beside any host of that foundation, it is discovered on the
  `reactor.mcp.extensions` entry-point group and served as the opt-in `earthdata`
  toolset (`/mcp?earthdata`). `earthdata-mcp-server start` still serves it on its
  own, over stdio or streamable HTTP.
- Requires the MCP Python SDK 2 (`mcp>=2,<3`) and `reactor_mcp_server>=1.0.4`.
- Every tool carries its annotations: the searches are read-only, and all three are
  idempotent and open-world.
- The tools no longer block the event loop: earthaccess runs in a worker thread.
- `search_earth_datasets` works with earthaccess 0.19, which turned `abstract`, `data_type` and
  `landing_page` into properties; it failed on a fresh install before.
- `start` takes `--host`.
- Releases are cut by pushing a `vX.Y.Z` tag, published to PyPI through trusted
  publishing. See RELEASE.md.
