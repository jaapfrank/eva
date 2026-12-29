"""Pairing is offline and the same byte-mode matrix reaches the SVG and URI."""
import re
from urllib.parse import unquote
from xml.etree import ElementTree

import pytest

from eva.application.qr_svg import encode_qr_matrix, render_qr_svg, render_qr_data_uri


@pytest.mark.parametrize("text,size", [("a", 21), ("a"*17, 21), ("é"*9, 25), ("x"*271, 57)])
def test_pairing_matrix(text, size):
    matrix = encode_qr_matrix(text)
    assert len(matrix) == size and all(len(row) == size for row in matrix)
    svg = render_qr_svg(text, border=100)
    assert unquote(render_qr_data_uri(text, border=8).split(",", 1)[1]) == svg
    image = ElementTree.fromstring(svg)
    assert image.attrib["viewBox"] == f"0 0 {size+16} {size+16}"
    pixels = {(x+i-8, y-8) for run in re.findall(r"M(\d+),(\d+)h(\d+)v1h-\3z", image[1].attrib["d"])
              for x, y, width in [map(int, run)] for i in range(width)}
    assert pixels == {(x, y) for y, row in enumerate(matrix) for x, black in enumerate(row) if black}


@pytest.mark.parametrize("invalid", ["", None, "é"*136])
def test_pairing_invalid(invalid):
    with pytest.raises(ValueError):
        render_qr_svg(invalid)
