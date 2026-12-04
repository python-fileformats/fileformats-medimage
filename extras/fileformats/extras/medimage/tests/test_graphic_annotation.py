import xml.etree.ElementTree as ET
from pathlib import Path

import pydicom
import pytest
from PIL import Image

from fileformats.extras.medimage.graphic_annotation import (
    Shape,
    Text,
    build_scene,
    cielab_to_rgb,
    render_raster,
    render_svg,
)
from fileformats.generic import SetOf
from fileformats.image import Jpeg, Png, Svg__Xml
from fileformats.medimage import DicomSeries, GraphicAnnotation


def _sample_datasets(tmp_path: Path) -> list[pydicom.Dataset]:
    series = DicomSeries[GraphicAnnotation].sample(tmp_path)
    return [pydicom.dcmread(p) for p in sorted(series.fspaths)]


def test_cielab_to_rgb():
    # How syngo stores pure red, relative to a D65 white point
    assert cielab_to_rgb([34891, 53479, 50167]) == (255, 0, 0)
    assert cielab_to_rgb([65535, 32895, 32896]) == (255, 255, 255)
    assert cielab_to_rgb([0, 32896, 32896]) == (0, 0, 0)
    # Relative to the D50 white point specified by the standard, it isn't quite red
    assert cielab_to_rgb([34891, 53479, 50167], white_point="D50") != (255, 0, 0)


def test_build_scene(tmp_path):
    ds = _sample_datasets(tmp_path)[0]
    scene = build_scene(ds, width=1024)
    assert (scene.width, scene.height) == (1024, 1024)
    texts = [i for i in scene.items if isinstance(i, Text)]
    shapes = [i for i in scene.items if isinstance(i, Shape)]
    title = next(t for t in texts if t.text == "Sample Evaluation")
    # Anchored by the left end of the baseline, 1/64 of the display area high
    assert title.position == pytest.approx((0.2 * 1024, 0.1 * 1024))
    assert (title.anchor, title.baseline) == ("start", "alphabetic")
    assert title.size == 16
    # The run of dashes under the title is drawn as a solid line
    assert not any(set(t.text) == {"-"} for t in texts)
    rules = [
        s
        for s in shapes
        if len(s.points) == 2
        and s.points[0][1] == s.points[1][1]
        and s.points[0][0] == pytest.approx(0.2 * 1024)
    ]
    assert len(rules) == 1
    # As long as 22 dashes would be (Arial's dash is a third of an em wide)
    (x0, _), (x1, _) = rules[0].points
    assert x1 - x0 == pytest.approx(22 * 16 / 3, rel=0.01)
    assert {s.kind for s in shapes} == {"polyline", "polygon", "ellipse"}
    circle = next(s for s in shapes if s.kind == "ellipse" and s.fill)
    assert circle.radii[0] == circle.radii[1]
    assert circle.fill == (255, 0, 0)


def test_build_scene_hide_layers(tmp_path):
    ds = _sample_datasets(tmp_path)[0]
    n_items = len(build_scene(ds).items)
    assert len(build_scene(ds, hide_layers=["0_GRAPHIC"]).items) == n_items - 1


def test_render_svg(tmp_path):
    ds = _sample_datasets(tmp_path)[0]
    svg = render_svg(ds, scale=2)
    root = ET.fromstring(svg)
    assert root.get("width") == "1024"
    ns = "{http://www.w3.org/2000/svg}"
    texts = [e.text for e in root.iter(f"{ns}text")]
    assert "Sample Evaluation" in texts
    assert root.findall(f".//{ns}ellipse")


def test_render_raster(tmp_path):
    ds = _sample_datasets(tmp_path / "dicom")[0]
    png = render_raster(ds, out_dir=tmp_path / "out", stem="page", width=256)
    assert isinstance(png, Png)
    assert png.fspath == tmp_path / "out" / "page.png"
    with Image.open(png.fspath) as image:
        assert image.size == (256, 256)
        rgb = image.convert("RGBA")
        # The filled red circle is centred at (0.75, 0.7) of the display
        assert rgb.getpixel((192, 179)) == (255, 0, 0, 255)
        # The default black background is opaque
        assert rgb.getpixel((2, 2)) == (0, 0, 0, 255)
    transparent = render_raster(
        ds, out_dir=tmp_path / "transparent", background=None, width=256
    )
    with Image.open(transparent.fspath) as image:
        assert image.convert("RGBA").getpixel((2, 2))[3] == 0


def test_render_raster_text(tmp_path):
    """Text is drawn when rasterising (needs a system font, see `FONT_FAMILY`)"""
    ds = _sample_datasets(tmp_path / "dicom")[0]
    png = render_raster(ds, out_dir=tmp_path / "out", width=1024)
    # The "Sample Evaluation" title is 16 px high, with the left end of its baseline
    # at (0.2, 0.1) of the display, so its glyphs lie in the strip just above it
    with Image.open(png.fspath) as image:
        strip = image.convert("L").crop((205, 92, 330, 101))
        assert strip.getextrema()[1] > 128, "no text was drawn"


def test_render_raster_jpeg(tmp_path):
    ds = _sample_datasets(tmp_path / "dicom")[0]
    jpeg = render_raster(ds, out_dir=tmp_path / "out", raster_format=Jpeg, width=128)
    assert isinstance(jpeg, Jpeg)
    assert jpeg.fspath.suffix == ".jpg"


def test_convert_to_svg(tmp_path):
    series = DicomSeries[GraphicAnnotation].sample(tmp_path / "dicom")
    svgs = SetOf[Svg__Xml].convert(series, out_dir=tmp_path / "svg")
    assert sorted(p.name for p in svgs.fspaths) == [
        "annotations-1.svg",
        "annotations-2.svg",
    ]
    # Numbered in instance-number order
    page1 = (tmp_path / "svg" / "annotations-1.svg").read_text()
    assert "Sample Evaluation" in page1


def test_convert_to_png(tmp_path):
    series = DicomSeries[GraphicAnnotation].sample(tmp_path / "dicom")
    pngs = SetOf[Png].convert(series, out_dir=tmp_path / "png", width=300)
    assert len(pngs.fspaths) == 2
    for fspath in pngs.fspaths:
        with Image.open(fspath) as image:
            assert image.size == (300, 300)
