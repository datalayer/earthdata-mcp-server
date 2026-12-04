# Copyright (c) 2023-2026 Datalayer, Inc.
#
# BSD 3-Clause License

"""The Earthdata extension, on a reactor_mcp_server host and called directly."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import earthaccess
import pytest
from reactor_mcp_server import build_host, parse_selection

from earthdata_mcp_server import extension as earthdata
from earthdata_mcp_server.extension import TOOLSET, EarthdataExtension

TOOLS = {
    "search_earth_datasets",
    "search_earth_datagranules",
    "download_earth_data_granules",
}


#: One granule as NASA's CMR answers it (HLSS30, June 2024): its full UMM record.
HLS_GRANULE: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "hls_granule.json").read_text()
)


def download(**arguments: Any) -> dict[str, Any]:
    return asyncio.run(EarthdataExtension().download_earth_data_granules(**arguments))


def granule(native_id: str) -> dict[str, Any]:
    record = json.loads(json.dumps(HLS_GRANULE))
    record["meta"]["native-id"] = native_id
    record["umm"]["GranuleUR"] = native_id
    return record


# --- On a host --------------------------------------------------------------


def test_the_toolset_is_opt_in_on_a_shared_host() -> None:
    host = build_host([earthdata.extension()], name="tests")
    assert not set(host.build().tool_names) & TOOLS
    assert set(host.build(parse_selection(TOOLSET)).tool_names) == TOOLS


def test_the_toolset_is_on_when_served_alone() -> None:
    host = build_host([EarthdataExtension(default=True)], name="tests")
    assert set(host.build().tool_names) == TOOLS


def test_every_tool_says_how_it_behaves() -> None:
    host = build_host([EarthdataExtension(default=True)], name="tests")
    for spec in host.build().tools:
        annotations = spec.annotations
        assert spec.documentation, spec.name
        assert annotations.open_world_hint is True, spec.name
        assert annotations.destructive_hint is False, spec.name
        assert annotations.idempotent_hint is True, spec.name
        assert annotations.read_only_hint is (spec.name != "download_earth_data_granules")


def test_download_tool_documents_every_parameter() -> None:
    host = build_host([EarthdataExtension(default=True)], name="tests")
    [spec] = [tool for tool in host.build().tools if tool.name == "download_earth_data_granules"]

    for parameter in (
        "folder_name",
        "short_name",
        "count",
        "temporal",
        "bounding_box",
        "mode",
        "max_manifest_items",
    ):
        assert f"{parameter}:" in spec.documentation

    assert "In download mode" in spec.documentation
    assert "where the generated script runs" in spec.documentation
    assert "ignored in download and script modes" in spec.documentation


def test_the_prompts_are_served_with_the_toolset() -> None:
    host = build_host([EarthdataExtension(default=True)], name="tests")
    prompts = asyncio.run(host.build().server.list_prompts())
    assert {prompt.name for prompt in prompts} == {
        "download_analyze_global_sea_level",
        "sealevel_rise_dataset",
        "ask_datasets_format",
    }


def test_no_prompts_without_the_toolset() -> None:
    host = build_host([earthdata.extension()], name="tests")
    assert asyncio.run(host.build().server.list_prompts()) == []


# --- Called directly --------------------------------------------------------


def test_download_mode_validation_invalid_mode() -> None:
    with pytest.raises(ValueError, match="Invalid mode"):
        download(folder_name="downloads/test", short_name="TEST", count=1, mode="invalid-mode")


def test_download_mode_validation_manifest_limit() -> None:
    with pytest.raises(ValueError, match="max_manifest_items"):
        download(
            folder_name="downloads/test",
            short_name="TEST",
            count=1,
            mode="manifest",
            max_manifest_items=0,
        )


def test_download_script_mode() -> None:
    result = download(
        folder_name="downloads/test",
        short_name="TEST",
        count=2,
        mode="script",
        max_manifest_items=0,
    )
    assert result["mode"] == "script"
    assert "earthaccess.search_data" in result["script"]
    assert "downloads/test" in result["script"]
    assert "mcp-compose" in result["hint"]


def test_download_manifest_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_results = [granule("g1"), granule("g2"), granule("g3")]
    monkeypatch.setattr(earthaccess, "search_data", lambda **_: fake_results)

    result = download(
        folder_name="downloads/test",
        short_name="TEST",
        count=10,
        mode="manifest",
        max_manifest_items=2,
    )
    assert result["mode"] == "manifest"
    assert result["total_found"] == 3
    assert result["returned"] == 2
    assert result["truncated"] is True
    assert result["items"][0]["id"] == "g1"
    assert result["items"][0]["index"] == 1
    assert result["items"][0]["data_links"][0].startswith("https://")


def test_download_mode_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_results = [{"id": "g1"}, {"id": "g2"}]
    fake_files = [str(tmp_path / "a.nc"), str(tmp_path / "b.nc")]
    monkeypatch.setattr(earthdata, "BASE_DOWNLOAD_DIR", tmp_path / "earthdata_downloads")
    monkeypatch.setattr(earthaccess, "search_data", lambda **_: fake_results)
    monkeypatch.setattr(earthaccess, "login", lambda **_: object())
    monkeypatch.setattr(earthaccess, "download", lambda *_: fake_files)

    folder_name = "unit-test-downloads"
    result = download(
        folder_name=folder_name,
        short_name="TEST",
        count=2,
        mode="download",
        max_manifest_items=0,
    )
    assert result["mode"] == "download"
    assert result["downloaded_count"] == 2
    assert result["output_dir"] == str((tmp_path / "earthdata_downloads" / folder_name).resolve())
    assert result["files"] == fake_files


def test_download_refuses_a_folder_outside_its_base(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(earthdata, "BASE_DOWNLOAD_DIR", tmp_path / "earthdata_downloads")
    monkeypatch.setattr(earthaccess, "search_data", lambda **_: [{"id": "g1"}])
    with pytest.raises(ValueError, match="path traversal"):
        download(folder_name="../elsewhere", short_name="TEST", count=1, mode="download")


def test_download_mode_auth_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(earthdata, "BASE_DOWNLOAD_DIR", tmp_path / "earthdata_downloads")
    monkeypatch.setattr(earthaccess, "search_data", lambda **_: [{"id": "g1"}])

    def _raise_login(**_: object) -> None:
        raise RuntimeError("auth failed")

    monkeypatch.setattr(earthaccess, "login", _raise_login)

    with pytest.raises(RuntimeError, match="Earthdata authentication failed"):
        download(folder_name="downloads/test", short_name="TEST", count=1, mode="download")


def test_download_wraps_search_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_search(**_: object) -> None:
        raise TimeoutError("raw CMR timeout")

    monkeypatch.setattr(earthaccess, "search_data", _raise_search)

    with pytest.raises(RuntimeError, match=r"granule search failed.*TEST") as error:
        download(folder_name="downloads/test", short_name="TEST", count=1)

    assert isinstance(error.value.__cause__, TimeoutError)
    assert "raw CMR timeout" not in str(error.value)


def test_download_wraps_file_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(earthdata, "BASE_DOWNLOAD_DIR", tmp_path / "earthdata_downloads")
    monkeypatch.setattr(earthaccess, "search_data", lambda **_: [{"id": "g1"}])
    monkeypatch.setattr(earthaccess, "login", lambda **_: object())

    def _raise_download(*_: object) -> None:
        raise ConnectionError("raw socket error")

    monkeypatch.setattr(earthaccess, "download", _raise_download)

    with pytest.raises(RuntimeError, match="file download failed") as error:
        download(folder_name="downloads/test", short_name="TEST", count=1, mode="download")

    assert isinstance(error.value.__cause__, ConnectionError)
    assert "raw socket error" not in str(error.value)


def test_search_passes_filters_as_tuples(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def _search(**params: Any) -> list[Any]:
        seen.update(params)
        return []

    monkeypatch.setattr(earthaccess, "search_data", _search)
    found = asyncio.run(
        EarthdataExtension().search_earth_datagranules(
            short_name="TEST",
            count=3,
            temporal=("2020-01-01", "2020-12-31"),
            bounding_box=(0, 0, 1, 1),
        )
    )
    assert found == {"short_name": "TEST", "returned": 0, "granules": []}
    assert seen["temporal"] == ("2020-01-01", "2020-12-31")
    assert seen["bounding_box"] == (0, 0, 1, 1)


def test_granule_search_wraps_earthaccess_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_search(**_: object) -> None:
        raise ValueError("raw invalid query")

    monkeypatch.setattr(earthaccess, "search_data", _raise_search)

    with pytest.raises(RuntimeError, match="Use search_earth_datasets") as error:
        asyncio.run(EarthdataExtension().search_earth_datagranules("INVALID", 1))

    assert isinstance(error.value.__cause__, ValueError)
    assert "raw invalid query" not in str(error.value)


def test_dataset_search_wraps_earthaccess_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_search(**_: object) -> None:
        raise TimeoutError("raw CMR timeout")

    monkeypatch.setattr(earthaccess, "search_datasets", _raise_search)

    with pytest.raises(RuntimeError, match="dataset search failed") as error:
        asyncio.run(EarthdataExtension().search_earth_datasets("sea level", 1))

    assert isinstance(error.value.__cause__, TimeoutError)
    assert "raw CMR timeout" not in str(error.value)


class _Collection(dict):
    """The shape of an earthaccess 0.19 collection: properties, not methods."""

    abstract = property(lambda self: "An abstract")
    data_type = property(lambda self: "SCIENCE_QUALITY")
    landing_page = property(lambda self: "https://example.com")

    def get_umm(self, key: str) -> str:
        return f"umm:{key}"

    def _filter_related_links(self, kind: str) -> list[str]:
        return [kind]


class _OlderCollection(_Collection):
    """Before 0.19, the same values came from methods."""

    abstract = lambda self: "An abstract"  # noqa: E731
    data_type = lambda self: "SCIENCE_QUALITY"  # noqa: E731
    landing_page = lambda self: "https://example.com"  # noqa: E731


@pytest.mark.parametrize("collection", [_Collection, _OlderCollection])
def test_datasets_read_either_earthaccess_shape(
    monkeypatch: pytest.MonkeyPatch, collection: type
) -> None:
    monkeypatch.setattr(earthaccess, "search_datasets", lambda **_: [collection()])
    [found] = asyncio.run(EarthdataExtension().search_earth_datasets("sea level", 1))
    assert found["Abstract"] == "An abstract"
    assert found["Data Type"] == "SCIENCE_QUALITY"
    assert found["LandingPage"] == "https://example.com"
    assert found["ShortName"] == "umm:ShortName"


# --- What a search answers: compact, never the full CMR record --------------


def test_a_granule_is_answered_compact() -> None:
    compact = earthdata.compact_granule(HLS_GRANULE)

    assert compact == {
        "id": "HLS.S30.T10SEH.2024154T184921.v2.0",
        "concept_id": "G3063049997-LPCLOUD",
        "dataset": (
            "HLS Sentinel-2 Multi-spectral Instrument Surface Reflectance Daily Global 30m v2.0"
        ),
        "start": "2024-06-02T19:03:59.133Z",
        "end": "2024-06-02T19:03:59.133Z",
        "cloud_cover": compact["cloud_cover"],
        "bounds": [-123.0002, 37.8528, -121.735, 38.849],
        "size_mb": compact["size_mb"],
        "data_links": compact["data_links"],
        "data_links_total": 18,
        "browse": compact["browse"],
    }
    assert isinstance(compact["cloud_cover"], float)
    assert compact["size_mb"] > 0
    assert len(compact["data_links"]) == earthdata.MAX_DATA_LINKS
    assert all(link.startswith("https://") for link in compact["data_links"])
    assert compact["browse"].endswith(".jpg")


def test_a_granule_search_answers_a_fraction_of_the_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [granule(f"g{index}") for index in range(10)]
    monkeypatch.setattr(earthaccess, "search_data", lambda **_: records)

    found = asyncio.run(EarthdataExtension().search_earth_datagranules("HLSS30", 10))

    full = len(json.dumps(records))
    answered = len(json.dumps(found))
    assert found["returned"] == 10
    assert [item["id"] for item in found["granules"]] == [f"g{index}" for index in range(10)]
    # ~150 kB of UMM becomes ~13 kB: what each granule is, where, when, and its links.
    assert answered * 10 < full, (answered, full)
    assert "umm" not in json.dumps(found)
    assert "may be more" in found["note"]


def test_a_granule_search_answers_at_most_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def _search(**params: Any) -> list[Any]:
        seen.update(params)
        return [granule("g")] * params["count"]

    monkeypatch.setattr(earthaccess, "search_data", _search)
    found = asyncio.run(EarthdataExtension().search_earth_datagranules("HLSS30", 500))

    assert seen["count"] == earthdata.MAX_GRANULES
    assert found["returned"] == earthdata.MAX_GRANULES
    assert "At most 50" in found["note"]


def test_a_granule_search_refuses_a_count_below_one() -> None:
    with pytest.raises(ValueError, match="count"):
        asyncio.run(EarthdataExtension().search_earth_datagranules("HLSS30", 0))


def test_a_footprint_given_as_rectangles_is_bounded() -> None:
    record = {
        "umm": {
            "SpatialExtent": {
                "HorizontalSpatialDomain": {
                    "Geometry": {
                        "BoundingRectangles": [
                            {
                                "WestBoundingCoordinate": -10,
                                "EastBoundingCoordinate": 5,
                                "SouthBoundingCoordinate": 40,
                                "NorthBoundingCoordinate": 50,
                            }
                        ]
                    }
                }
            },
            "CloudCover": 12.345,
        },
        "meta": {"concept-id": "G1", "native-id": "n1"},
    }
    compact = earthdata.compact_granule(record)
    assert compact["bounds"] == [-10, 40, 5, 50]
    assert compact["cloud_cover"] == 12.3
    assert compact["id"] == "n1"
    assert compact["data_links"] == []


def _footprint(geometry: dict[str, Any]) -> dict[str, Any]:
    return {"umm": {"SpatialExtent": {"HorizontalSpatialDomain": {"Geometry": geometry}}}}


def test_a_rectangle_crossing_the_antimeridian_keeps_its_west_and_east() -> None:
    record = _footprint(
        {
            "BoundingRectangles": [
                {
                    "WestBoundingCoordinate": 170,
                    "EastBoundingCoordinate": -170,
                    "SouthBoundingCoordinate": -20,
                    "NorthBoundingCoordinate": -10,
                }
            ]
        }
    )
    assert earthdata.compact_granule(record)["bounds"] == [170, -20, -170, -10]


def test_a_polygon_crossing_the_antimeridian_is_bounded_across_it() -> None:
    points = [(175, 60), (-175, 60), (-175, 65), (175, 65), (175, 60)]
    record = _footprint(
        {
            "GPolygons": [
                {
                    "Boundary": {
                        "Points": [{"Longitude": lon, "Latitude": lat} for lon, lat in points]
                    }
                }
            ]
        }
    )
    assert earthdata.compact_granule(record)["bounds"] == [175, 60, -175, 65]


def test_a_footprint_around_the_globe_is_bounded_by_it() -> None:
    record = _footprint(
        {
            "BoundingRectangles": [
                {
                    "WestBoundingCoordinate": -180,
                    "EastBoundingCoordinate": 180,
                    "SouthBoundingCoordinate": -90,
                    "NorthBoundingCoordinate": 90,
                }
            ]
        }
    )
    assert earthdata.compact_granule(record)["bounds"] == [-180, -90, 180, 90]


def test_a_granule_search_at_its_limit_says_to_narrow_not_to_raise_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        earthaccess, "search_data", lambda **params: [granule("g")] * params["count"]
    )
    found = asyncio.run(
        EarthdataExtension().search_earth_datagranules("HLSS30", earthdata.MAX_GRANULES)
    )
    assert found["returned"] == earthdata.MAX_GRANULES
    assert "narrow" in found["note"]
    assert "raise count" not in found["note"]


def test_a_dataset_abstract_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Long(_Collection):
        abstract = property(lambda self: "word " * 500)

        def _filter_related_links(self, kind: str) -> list[str]:
            return [f"{kind}-{index}" for index in range(20)]

    monkeypatch.setattr(earthaccess, "search_datasets", lambda **_: [_Long()])
    [found] = asyncio.run(EarthdataExtension().search_earth_datasets("sea level", 1))
    assert len(found["Abstract"]) <= earthdata.MAX_ABSTRACT_CHARS
    assert found["Abstract"].endswith("…")
    assert len(found["DatasetURL"]) == earthdata.MAX_DATASET_LINKS
    assert len(found["DatasetViz"]) == earthdata.MAX_DATASET_LINKS
