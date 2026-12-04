# Copyright (c) 2023-2026 Datalayer, Inc.
#
# BSD 3-Clause License

"""The Earthdata extension: NASA Earthdata search and download, as one toolset.

A `reactor_mcp_server` extension. Installed beside any host of that foundation
— the ``reactor-mcp-server`` command, a hosted gateway — it is discovered on
the ``reactor.mcp.extensions`` entry-point group and served to a client that
asks for it by name (``/mcp?earthdata``). The ``earthdata-mcp-server`` command
serves it on its own, where it is on without asking.

Searching is anonymous. Downloading needs a NASA Earthdata Login, read from
``EARTHDATA_USERNAME`` and ``EARTHDATA_PASSWORD``.

@module earthdata_mcp_server.extension
"""

from __future__ import annotations

import functools
import itertools
import logging
import pprint
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import anyio
import earthaccess
from mcp.types import ToolAnnotations
from reactor import PluginCompatibility, PluginManifest
from reactor_mcp_server import McpExtension, Toolset, on_toolset, tool

from earthdata_mcp_server.__version__ import __version__

logger = logging.getLogger(__name__)

#: The toolset a client names in its URL: ``/mcp?earthdata``.
TOOLSET = "earthdata"

#: The modes `download_earth_data_granules` understands.
DOWNLOAD_MODES = ("manifest", "download", "script")

# Base directory under which all downloads will be stored. User-supplied
# folder names are interpreted as subdirectories of this path.
BASE_DOWNLOAD_DIR = Path.cwd() / "earthdata_downloads"


def _annotations(title: str, *, read_only: bool) -> ToolAnnotations:
    # Every tool reads NASA's catalogue, which this server does not own, so all
    # three are open-world. Asking twice answers the same, and nothing here
    # deletes anything.
    return ToolAnnotations(
        title=title,
        read_only_hint=read_only,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )


SEARCH_DATASETS_ANNOTATIONS = _annotations("Search Earthdata Datasets", read_only=True)
SEARCH_GRANULES_ANNOTATIONS = _annotations("Search Earthdata Granules", read_only=True)
# Not read-only: in `download` mode it writes files where the server runs.
DOWNLOAD_GRANULES_ANNOTATIONS = _annotations("Download Earthdata Granules", read_only=False)


def _get_safe_output_dir(folder_name: str) -> Path:
    """
    Return a filesystem path for downloads that is safely constrained under
    BASE_DOWNLOAD_DIR. Reject absolute paths and directory traversal.
    """
    base = BASE_DOWNLOAD_DIR.resolve()

    try:
        if folder_name:
            candidate = (base / folder_name).resolve()
        else:
            candidate = base
    except Exception as exc:  # Defensive: malformed paths, etc.
        raise ValueError("Invalid folder_name for download directory.") from exc

    # Ensure the resolved path is under the base directory.
    if candidate == base or base in candidate.parents:
        return candidate

    raise ValueError("Invalid folder_name: path traversal outside base directory is not allowed.")


def _build_search_params(
    short_name: str,
    count: int,
    temporal: tuple | None,
    bounding_box: tuple | None,
) -> dict[str, Any]:
    search_params: dict[str, Any] = {
        "short_name": short_name,
        "count": count,
        "cloud_hosted": True,
    }
    if temporal and len(temporal) == 2:
        search_params["temporal"] = tuple(temporal)
    if bounding_box and len(bounding_box) == 4:
        search_params["bounding_box"] = tuple(bounding_box)
    return search_params


#: The most granules one search answers. A granule's full record from NASA's
#: CMR (its UMM: every band file twice, the processing attributes, the
#: footprint) is ~5,500 tokens; the compact one this server answers is ~150.
MAX_GRANULES = 50

#: The most data links a granule lists. HLS has eighteen band files: the agent
#: reads which ones exist from ``data_links_total`` and asks for a band by name.
MAX_DATA_LINKS = 5

#: The most characters of a dataset's abstract a search answers.
MAX_ABSTRACT_CHARS = 400

#: The most links of each kind a dataset lists.
MAX_DATASET_LINKS = 3


def _umm(granule: Any) -> dict[str, Any]:
    umm = granule.get("umm") if isinstance(granule, dict) else None
    return umm if isinstance(umm, dict) else {}


def _meta(granule: Any) -> dict[str, Any]:
    meta = granule.get("meta") if isinstance(granule, dict) else None
    return meta if isinstance(meta, dict) else {}


def _related(umm: dict[str, Any], kind: str) -> list[str]:
    return [
        str(link["URL"])
        for link in umm.get("RelatedUrls") or []
        if isinstance(link, dict) and link.get("Type") == kind and link.get("URL")
    ]


def _cloud_cover(umm: dict[str, Any]) -> float | None:
    value = umm.get("CloudCover")
    if value is None:
        for attribute in umm.get("AdditionalAttributes") or []:
            if isinstance(attribute, dict) and str(attribute.get("Name", "")).upper() in (
                "CLOUD_COVERAGE",
                "CLOUD_COVER",
                "CLOUDCOVER",
            ):
                values = attribute.get("Values") or []
                value = values[0] if values else None
                break
    try:
        return round(float(value), 1) if value is not None else None
    except (TypeError, ValueError):
        return None


def _longitude_span(intervals: list[tuple[float, float]]) -> tuple[float, float]:
    """The shortest west-to-east arc covering every interval, antimeridian-aware.

    Each interval runs eastward from its first longitude to its second; one whose
    west is greater than its east crosses the antimeridian. The arc answered is the
    circle less its widest uncovered gap, so its west is greater than its east when
    it crosses the antimeridian too, as CMR's own rectangles do.
    """
    pieces: list[tuple[float, float]] = []
    for west, east in intervals:
        if west > east:
            pieces += [(west, 180.0), (-180.0, east)]
        else:
            pieces.append((west, east))
    pieces.sort()
    merged: list[list[float]] = []
    for west, east in pieces:
        if merged and west <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], east)
        else:
            merged.append([west, east])
    # The gap across the antimeridian, then the gaps between the merged pieces.
    gap = merged[0][0] + 360 - merged[-1][1]
    span = (merged[0][0], merged[-1][1])
    if merged[0][0] <= -180 and merged[-1][1] >= 180:
        gap, span = 0.0, (-180.0, 180.0)
    for before, after in itertools.pairwise(merged):
        if after[0] - before[1] > gap:
            gap, span = after[0] - before[1], (after[0], before[1])
    return span


def _bounds(umm: dict[str, Any]) -> list[float] | None:
    """The footprint's bounding box, ``[west, south, east, north]``, not its polygon.

    A footprint crossing the antimeridian keeps its west greater than its east
    (``[170, south, -170, north]``), as CMR's rectangles say it.
    """
    geometry = ((umm.get("SpatialExtent") or {}).get("HorizontalSpatialDomain") or {}).get(
        "Geometry"
    ) or {}
    intervals: list[tuple[float, float]] = []
    lats: list[float] = []
    for rectangle in geometry.get("BoundingRectangles") or []:
        intervals.append(
            (
                float(rectangle["WestBoundingCoordinate"]),
                float(rectangle["EastBoundingCoordinate"]),
            )
        )
        lats += [rectangle["SouthBoundingCoordinate"], rectangle["NorthBoundingCoordinate"]]
    points: list[dict[str, Any]] = list(geometry.get("Points") or [])
    for polygon in geometry.get("GPolygons") or []:
        points += (polygon.get("Boundary") or {}).get("Points") or []
    for line in geometry.get("Lines") or []:
        points += line.get("Points") or []
    for point in points:
        intervals.append((float(point["Longitude"]), float(point["Longitude"])))
        lats.append(point["Latitude"])
    if not intervals:
        return None
    west, east = _longitude_span(intervals)
    return [round(west, 4), round(min(lats), 4), round(east, 4), round(max(lats), 4)]


def _dates(umm: dict[str, Any]) -> tuple[str | None, str | None]:
    temporal = umm.get("TemporalExtent") or {}
    span = temporal.get("RangeDateTime") or {}
    single = temporal.get("SingleDateTime")
    return span.get("BeginningDateTime") or single, span.get("EndingDateTime") or single


def compact_granule(granule: Any) -> dict[str, Any]:
    """What an agent needs of a granule, not its full CMR record.

    Its id, its dataset, its dates, its cloud cover, its footprint's bounds,
    its size, a few of its data links (HTTPS, not the in-region S3 twins) with
    how many there are, and its browse image.
    """
    umm = _umm(granule)
    meta = _meta(granule)
    start, end = _dates(umm)
    links = _related(umm, "GET DATA")
    browse = _related(umm, "GET RELATED VISUALIZATION")
    size = granule.get("size") if isinstance(granule, dict) else None
    compact: dict[str, Any] = {
        "id": umm.get("GranuleUR") or meta.get("native-id"),
        "concept_id": meta.get("concept-id"),
        "dataset": (umm.get("CollectionReference") or {}).get("ShortName")
        or (umm.get("CollectionReference") or {}).get("EntryTitle"),
        "start": start,
        "end": end,
        "cloud_cover": _cloud_cover(umm),
        "bounds": _bounds(umm),
        "size_mb": round(float(size), 1) if isinstance(size, (int, float)) and size else None,
        "data_links": links[:MAX_DATA_LINKS],
        "data_links_total": len(links),
        "browse": browse[0] if browse else None,
    }
    return {key: value for key, value in compact.items() if value is not None}


def _granule_to_manifest_item(granule: Any, index: int) -> dict[str, Any]:
    return {"index": index + 1, **compact_granule(granule)}


def _build_download_script(folder_name: str, search_params: dict[str, Any]) -> str:
    folder_name_literal = repr(folder_name)
    search_params_literal = pprint.pformat(search_params, indent=4)
    return f"""import os

import earthaccess

earthaccess.login(strategy=\"environment\")

search_params = {search_params_literal}
results = earthaccess.search_data(**search_params)

folder_name = {folder_name_literal}
os.makedirs(folder_name, exist_ok=True)
files = earthaccess.download(results, folder_name)
print(f\"Downloaded {{len(files)}} files to {{folder_name}}\")
"""


#: What `script` mode says to do with its script.
SCRIPT_HINT = (
    "Run this script where the data should land: a notebook or a code sandbox "
    "reached through another MCP server, for example jupyter-mcp-server "
    "composed with this one through mcp-compose."
)


def _read(collection: Any, name: str) -> Any:
    # earthaccess 0.19 made these properties; earlier releases have methods.
    value = getattr(collection, name)
    return value() if callable(value) else value


def search_datasets(
    search_keywords: str,
    count: int,
    temporal: tuple | None = None,
    bounding_box: tuple | None = None,
) -> list[dict[str, Any]]:
    """Search NASA Earthdata for datasets, blocking."""
    search_params: dict[str, Any] = {
        "keyword": search_keywords,
        "count": count,
        "cloud_hosted": True,
    }
    if temporal and len(temporal) == 2:
        search_params["temporal"] = tuple(temporal)
    if bounding_box and len(bounding_box) == 4:
        search_params["bounding_box"] = tuple(bounding_box)

    try:
        datasets = earthaccess.search_datasets(**search_params)
    except Exception as exc:
        raise RuntimeError(
            "Earthdata dataset search failed. Check search_keywords, temporal, and "
            "bounding_box, then retry; NASA Earthdata may be temporarily unavailable."
        ) from exc
    return [compact_dataset(dataset) for dataset in datasets]


def _abstract(text: Any) -> str | None:
    if not text:
        return None
    text = " ".join(str(text).split())
    if len(text) <= MAX_ABSTRACT_CHARS:
        return text
    return text[: MAX_ABSTRACT_CHARS - 1].rstrip() + "…"


def compact_dataset(dataset: Any) -> dict[str, Any]:
    """What an agent needs of a dataset: its names, the start of its abstract, a few links."""
    return {
        "Title": dataset.get_umm("EntryTitle"),
        "ShortName": dataset.get_umm("ShortName"),
        "Abstract": _abstract(_read(dataset, "abstract")),
        "Data Type": _read(dataset, "data_type"),
        "DOI": dataset.get_umm("DOI"),
        "LandingPage": _read(dataset, "landing_page"),
        "DatasetViz": list(dataset._filter_related_links("GET RELATED VISUALIZATION"))[
            :MAX_DATASET_LINKS
        ],
        "DatasetURL": list(dataset._filter_related_links("GET DATA"))[:MAX_DATASET_LINKS],
    }


def search_granules(
    short_name: str,
    count: int,
    temporal: tuple | None = None,
    bounding_box: tuple | None = None,
) -> dict[str, Any]:
    """Search NASA Earthdata for a dataset's granules, blocking: each compact."""
    if count < 1:
        raise ValueError("count must be >= 1.")
    asked = count
    count = min(count, MAX_GRANULES)
    search_params = _build_search_params(short_name, count, temporal, bounding_box)
    try:
        granules = list(earthaccess.search_data(**search_params))
    except Exception as exc:
        raise RuntimeError(
            f"Earthdata granule search failed for short_name '{short_name}'. Use "
            "search_earth_datasets to find valid short names, check temporal and "
            "bounding_box, then retry; NASA Earthdata may be temporarily unavailable."
        ) from exc
    found: dict[str, Any] = {
        "short_name": short_name,
        "returned": len(granules),
        "granules": [compact_granule(granule) for granule in granules],
    }
    if asked > MAX_GRANULES:
        found["note"] = (
            f"At most {MAX_GRANULES} granules are answered at once ({asked} asked): "
            "narrow temporal or bounding_box to see the others."
        )
    elif len(granules) == MAX_GRANULES:
        found["note"] = (
            f"There may be more granules, and {MAX_GRANULES} is the most answered at "
            "once: narrow temporal or bounding_box to see the others."
        )
    elif len(granules) == count:
        found["note"] = (
            "There may be more granules: narrow temporal or bounding_box, or raise count."
        )
    return found


def download_granules(
    folder_name: str,
    short_name: str,
    count: int,
    temporal: tuple | None = None,
    bounding_box: tuple | None = None,
    mode: str = "manifest",
    max_manifest_items: int = 20,
) -> dict[str, Any]:
    """Search, then describe, download or script the granules found, blocking."""
    if mode not in DOWNLOAD_MODES:
        raise ValueError(f"Invalid mode '{mode}'. Use one of: {sorted(DOWNLOAD_MODES)}.")
    if mode == "manifest" and max_manifest_items < 1:
        raise ValueError("max_manifest_items must be >= 1.")

    logger.info("Preparing Earthdata granule operation for '%s' in mode '%s'", short_name, mode)
    search_params = _build_search_params(short_name, count, temporal, bounding_box)

    if mode == "script":
        return {
            "mode": mode,
            "search_params": search_params,
            "folder_name": folder_name,
            "script": _build_download_script(folder_name, search_params),
            "hint": SCRIPT_HINT,
        }

    try:
        results = earthaccess.search_data(**search_params)
    except Exception as exc:
        raise RuntimeError(
            f"Earthdata granule search failed for short_name '{short_name}'. Use "
            "search_earth_datasets to find valid short names, check temporal and "
            "bounding_box, then retry; NASA Earthdata may be temporarily unavailable."
        ) from exc
    total_found = len(results)

    if mode == "manifest":
        limited = results[:max_manifest_items]
        return {
            "mode": mode,
            "search_params": search_params,
            "total_found": total_found,
            "returned": len(limited),
            "items": [
                _granule_to_manifest_item(granule, idx) for idx, granule in enumerate(limited)
            ],
            "truncated": total_found > max_manifest_items,
            "download_folder": folder_name,
        }

    output_dir = _get_safe_output_dir(folder_name)
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Prefer environment credentials for non-interactive server contexts.
        earthaccess.login(strategy="environment")
    except Exception as exc:
        raise RuntimeError(
            "Earthdata authentication failed. Set EARTHDATA_USERNAME and EARTHDATA_PASSWORD."
        ) from exc

    try:
        files = earthaccess.download(results, str(output_dir))
    except Exception as exc:
        raise RuntimeError(
            "Earthdata file download failed. Check network access to NASA Earthdata and retry."
        ) from exc
    return {
        "mode": mode,
        "search_params": search_params,
        "total_found": total_found,
        "downloaded_count": len(files),
        "output_dir": str(output_dir),
        "files": [str(Path(file_path)) for file_path in files],
    }


async def _off_the_loop(function: Callable[..., Any], /, **arguments: Any) -> Any:
    # earthaccess is synchronous and talks to NASA over the network. Called on
    # the event loop, one slow search would stall every other session this server
    # holds, so it runs in a worker thread.
    return await anyio.to_thread.run_sync(functools.partial(function, **arguments))


# --- Prompts ----------------------------------------------------------------


def download_analyze_global_sea_level() -> str:
    """Generate a prompt for downloading and analyzing Global Mean Sea Level Trend dataset."""
    return (
        "I want to analyze the Global Mean Sea Level Trend dataset. "
        "First call download_earth_data_granules with mode='script' to generate a "
        "reproducible script, then execute it in a notebook or a code sandbox. "
        "After the data is available, produce a concise trend analysis with at least "
        "one visualization."
    )


def sealevel_rise_dataset(start_year: int, end_year: int) -> str:
    """Ask for datasets about sea level rise worldwide between two years."""
    return (
        "I'm interested in datasets about sea level rise worldwide "
        f"from {start_year} to {end_year}. Can you list relevant datasets?"
    )


def ask_datasets_format() -> str:
    """Ask for the data formats of the datasets found."""
    return "What are the data formats of those datasets?"


PROMPTS = (download_analyze_global_sea_level, sealevel_rise_dataset, ask_datasets_format)


def register_prompts(server: Any) -> None:
    """Put the Earthdata prompts on a server."""
    for prompt in PROMPTS:
        server.prompt(name=prompt.__name__)(prompt)


# --- The extension ------------------------------------------------------------


class EarthdataExtension(McpExtension):
    """NASA Earthdata search and download, as the ``earthdata`` toolset.

    ``default`` says whether a client that names no toolset gets it. A host
    shared with other extensions leaves it off, so a client that did not ask
    for Earthdata does not read three more tool descriptions, and the
    extension is only woken by a URL that names it. A server that is nothing
    but Earthdata turns it on.
    """

    def __init__(self, *, default: bool = False) -> None:
        self._default = default

    def manifest(self) -> PluginManifest:
        return PluginManifest(
            name="earthdata",
            version=__version__,
            description="Search NASA Earthdata for datasets and granules, and download them.",
            author="Datalayer",
            tags=["earthdata", "nasa", "earth-science", "datasets"],
            # Opt-in: registered, but not woken until a URL names the toolset.
            activation_events=[] if self._default else [on_toolset(TOOLSET)],
            compatibility=PluginCompatibility(api_version="v1"),
        )

    def toolsets(self) -> Sequence[Toolset]:
        return (
            Toolset(
                name=TOOLSET,
                description="Search NASA Earthdata for datasets and granules, and download them.",
                default=self._default,
            ),
        )

    def prompts(self) -> Sequence[Any]:
        return (register_prompts,)

    @tool(annotations=SEARCH_DATASETS_ANNOTATIONS)
    async def search_earth_datasets(
        self,
        search_keywords: str,
        count: int,
        temporal: tuple[str, str] | None = None,
        bounding_box: tuple[float, float, float, float] | None = None,
    ) -> list[dict[str, Any]]:
        """Search for datasets on NASA Earthdata.

        Args:
            search_keywords: Keywords to search for in the dataset titles.
            count: Number of datasets to return.
            temporal: (Optional) Temporal range in the format (date_from, date_to).
            bounding_box: (Optional) Bounding box in the format
                (lower_left_lon, lower_left_lat, upper_right_lon, upper_right_lat).

        Returns:
            The datasets found: title, short name, the start of the abstract,
            data type, DOI, landing page, and up to three visualization and data
            links each.
        """
        return await _off_the_loop(
            search_datasets,
            search_keywords=search_keywords,
            count=count,
            temporal=temporal,
            bounding_box=bounding_box,
        )

    @tool(annotations=SEARCH_GRANULES_ANNOTATIONS)
    async def search_earth_datagranules(
        self,
        short_name: str,
        count: int,
        temporal: tuple[str, str] | None = None,
        bounding_box: tuple[float, float, float, float] | None = None,
    ) -> dict[str, Any]:
        """Search for data granules on NASA Earthdata.

        Args:
            short_name: Short name of the dataset.
            count: Number of data granules to return, at most 50.
            temporal: (Optional) Temporal range in the format (date_from, date_to).
            bounding_box: (Optional) Bounding box in the format
                (lower_left_lon, lower_left_lat, upper_right_lon, upper_right_lat).

        Returns:
            The granules found, each compact: its id and concept id, its dataset,
            start and end, cloud cover (percent, when the dataset says it), the
            bounds of its footprint (west, south, east, north; west is greater
            than east when it crosses the antimeridian), its size in MB, up
            to five data links with how many there are, and its browse image.
            A note says when there may be more.
        """
        return await _off_the_loop(
            search_granules,
            short_name=short_name,
            count=count,
            temporal=temporal,
            bounding_box=bounding_box,
        )

    @tool(annotations=DOWNLOAD_GRANULES_ANNOTATIONS)
    async def download_earth_data_granules(
        self,
        folder_name: str,
        short_name: str,
        count: int,
        temporal: tuple[str, str] | None = None,
        bounding_box: tuple[float, float, float, float] | None = None,
        mode: str = "manifest",
        max_manifest_items: int = 20,
    ) -> dict[str, Any]:
        """Search Earthdata granules, then describe, download or script them.

        Modes:
        - manifest: return searchable granule metadata, no download performed.
        - download: download files immediately to folder_name on this server.
          Needs EARTHDATA_USERNAME and EARTHDATA_PASSWORD where the server runs.
        - script: return a Python script that performs the same search and
          download, to run in a notebook or a code sandbox.

        Start with manifest to check what a query matches before downloading.

        Args:
            folder_name: In download mode, a path relative to this server's safe output
                directory. In script mode, the path is embedded unchanged and resolves
                where the generated script runs. In manifest mode, it is reported as
                the intended download folder.
            short_name: Short name of the dataset.
            count: Number of data granules to return.
            temporal: (Optional) Temporal range in the format (date_from, date_to).
            bounding_box: (Optional) Bounding box in the format
                (lower_left_lon, lower_left_lat, upper_right_lon, upper_right_lat).
            mode: Operation to perform: manifest, download, or script.
            max_manifest_items: Maximum number of granules returned in manifest mode;
                ignored in download and script modes.
        """
        return await _off_the_loop(
            download_granules,
            folder_name=folder_name,
            short_name=short_name,
            count=count,
            temporal=temporal,
            bounding_box=bounding_box,
            mode=mode,
            max_manifest_items=max_manifest_items,
        )


def extension() -> EarthdataExtension:
    """The entry point ``reactor.mcp.extensions`` loads: opt-in, ``/mcp?earthdata``."""
    return EarthdataExtension()
