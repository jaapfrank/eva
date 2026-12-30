"""Synthetic local GeoJSON only. No household, device or network access."""
import json

import pytest

from eva.adapters.local_tokenizer import native_text


OUTER = [[3, 50], [7, 50], [7, 54], [3, 54], [3, 50]]
HOLE = [[4, 51], [6, 51], [6, 53], [4, 53], [4, 51]]
ISLAND = [[8, 50], [9, 51], [8, 52], [7.5, 51], [8, 50]]


def shape(*rings, kind="Polygon"):
    return json.dumps({"type": kind, "coordinates": rings})


def town(lat, lon, *candidates):
    return native_text().home_zone_town(lat, lon, list(candidates))


@pytest.mark.parametrize("name", ["'s-Hertogenbosch", "St. Nicolaasga", "Bergen (NH)", "Oud-West", "Eén",
                                  "Nieuw- en Sint Joosland", "Tull en 't Waal", "2e Exloërmond"])
def test_name_and_axis_order(name):
    candidate = (name, shape(OUTER))
    assert town(52, 5, candidate) == name
    assert town(5, 52, candidate) is None
    assert town(52, 5) is None


def test_holes_winding_islands_and_shared_latitude():
    candidate = ("Dorp", shape([OUTER[::-1], HOLE[::-1]], [ISLAND], kind="MultiPolygon"))
    assert town(52, 3.5, candidate) == "Dorp"
    assert town(51, 8, candidate) == "Dorp"
    assert town(51, 7.25, candidate) is None
    assert town(52, 5, candidate) is None
    assert town(52, 5, candidate, ("Enclave", shape(HOLE))) == "Enclave"


@pytest.mark.parametrize("lat,lon", [
    (50, 3), (50, 5), (53, 7), (54, 7), (51, 5), (52, 4), (53, 6), (50.5, 8.5),
])
def test_any_boundary_is_ambiguous(lat, lon):
    area = ("Dorp", shape([OUTER, HOLE], [ISLAND], kind="MultiPolygon"))
    other = ("Ander", shape([[2, 49], [10, 49], [10, 55], [2, 55], [2, 49]]))
    assert town(lat, lon, other, area) is None


def test_conflicting_names_never_depend_on_order():
    a, b = ("West", shape(OUTER)), ("Oost", shape(HOLE))
    assert town(52, 5, a, b) is None
    assert town(52, 5, b, a) is None
    assert town(52, 5, a, a) == "West"


@pytest.mark.parametrize("bad", [
    "{}", "bad", shape(), shape(kind="MultiPolygon"), shape(OUTER, kind="LineString"),
    shape(OUTER[:-1]), shape([[3, 50], [4, 50], [5, 50], [3, 50]]),
    shape([[3, 50], [6, 54], [3, 54], [7, 50], [3, 50]]),
    shape([[3, 50], [4, 91], [4, 50], [3, 50]]), shape(OUTER, ISLAND),
    shape([OUTER], [], kind="MultiPolygon"), shape(OUTER, HOLE, HOLE),
])
def test_invalid_candidate_cannot_be_ignored(bad):
    assert town(52, 5, ("West", shape(OUTER)), ("Oost", bad)) is None


@pytest.mark.parametrize("name", ["", " ", "Dorp\nextra", "Dorp\u202e", "<xml>", "A" * 65, "1234"])
def test_invalid_label(name):
    assert town(52, 5, (name, shape(OUTER))) is None


@pytest.mark.parametrize("lat,lon", [(float("nan"), 5), (52, float("inf")), (-91, 4), (52, 181)])
def test_invalid_location(lat, lon):
    assert town(lat, lon, ("Dorp", shape(OUTER))) is None
