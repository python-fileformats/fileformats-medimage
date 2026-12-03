"""Rendering of the graphic annotations stored in DICOM presentation states (see
`fileformats.medimage.GraphicAnnotation`) to SVG or raster images.

The annotations (text and vector graphics) are first parsed into a list of drawing
primitives in output-pixel coordinates (a "scene"), which is then drawn either as SVG
(`render_svg`) or directly onto a Pillow image (`render_image`). Drawing with Pillow,
rather than rasterising the SVG, avoids needing system libraries (e.g. Cairo) or fonts,
as Pillow bundles a fallback font.

Supported:

* Graphic Annotation module: text objects (anchor point and bounding box placement)
  and graphic objects (POINT, POLYLINE, INTERPOLATED, CIRCLE, ELLIPSE, filled or not)
* Graphic Layer module: layer ordering and recommended display colours
* Line, fill and text style sequences: CIELab colours, thickness, dashing, opacity,
  shadows, bold/italic/underline and alignment
* DISPLAY and PIXEL annotation units and the Displayed Area Selection
* Optionally drawing the referenced image underneath, applying the presentation
  state's rescale, VOI window, flip/rotation and presentation LUT shape

Where the standard leaves the presentation up to the implementation, the choices
match Siemens syngo, which uses presentation states without images to store its
reports: CIELab values are interpreted relative to a D65 white point (syngo's pure red
is stored as L*a*b* = 53.24/80.09/67.20, which is sRGB red relative to D65, whereas
PS3.3 specifies D50), text is 1/64 of the height of the displayed area, and text
positioned only by an anchor point has the left end of its baseline on the anchor.
"""

import base64
import io
import math
import tempfile
import typing as ty
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

import pydicom
import pydicom.uid
from fileformats.core import (
    FileSet,
    SampleFileGenerator,
    converter,
    extra_implementation,
)
from fileformats.generic import SetOf
from fileformats.image import Png, Svg__Xml
from pydra.compose import python

from fileformats.medimage import (
    DicomCollection,
    DicomDir,
    DicomImage,
    DicomSeries,
    GraphicAnnotation,
)

if ty.TYPE_CHECKING:
    from PIL import Image as PILImage

Point = ty.Tuple[float, float]

FONT_FAMILY = "Arial, Helvetica, 'Liberation Sans', 'DejaVu Sans', sans-serif"
# Fonts tried in turn when drawing text with Pillow, before falling back to the font
# bundled with Pillow
TRUETYPE_FONTS = (
    "Arial.ttf",
    "arial.ttf",
    "LiberationSans-Regular.ttf",
    "Helvetica.ttc",
    "DejaVuSans.ttf",
)
# Text height as a fraction of the height of the displayed area (8 px at 512 and 16 px
# at 1024 like syngo). DICOM doesn't have an attribute for the size of text
DEFAULT_FONT_FRACTION = 1 / 64
# Width of the stroke drawn around text to thicken it, as a fraction of its size,
# which brings it closer to the heavier look of syngo's text
DEFAULT_TEXT_WEIGHT = 0.04
# Characters that are drawn as a solid rule when a text object only contains them
# (e.g. the "-----------" used to underline headings), with their advance width as a
# fraction of the font size (in Arial) and their height above the baseline
RULE_CHARS = {"-": (0.333, 0.27), "_": (0.556, -0.12), "=": (0.584, 0.27)}


# ---------------------------------------------------------------------- colour ---


def cielab_to_rgb(
    lab: ty.Sequence[int], white_point: str = "D65"
) -> ty.Tuple[int, int, int]:
    """Converts a CIELab colour, in the scaled unsigned 16-bit integers DICOM stores
    them as, to 8-bit sRGB

    Parameters
    ----------
    lab : Sequence[int]
        the L*, a* and b* values, scaled to 0-65535
    white_point : str
        the reference white the values are relative to, "D65" (what syngo uses) or
        "D50" (what PS3.3 specifies)

    Returns
    -------
    tuple[int, int, int]
        the red, green and blue values
    """
    L = lab[0] * 100.0 / 65535.0
    a = lab[1] * 255.0 / 65535.0 - 128.0
    b = lab[2] * 255.0 / 65535.0 - 128.0
    fy = (L + 16.0) / 116.0
    fx = fy + a / 500.0
    fz = fy - b / 200.0

    def finv(t: float) -> float:
        return t**3 if t**3 > 0.008856 else (t - 16.0 / 116.0) / 7.787

    if white_point == "D50":
        X, Y, Z = 0.9642 * finv(fx), finv(fy), 0.8249 * finv(fz)
        # XYZ (D50) -> linear sRGB (Bradford adapted)
        rgb = (
            3.1338561 * X - 1.6168667 * Y - 0.4906146 * Z,
            -0.9787684 * X + 1.9161415 * Y + 0.0334540 * Z,
            0.0719453 * X - 0.2289914 * Y + 1.4052427 * Z,
        )
    elif white_point == "D65":
        X, Y, Z = 0.95047 * finv(fx), finv(fy), 1.08883 * finv(fz)
        rgb = (
            3.2404542 * X - 1.5371385 * Y - 0.4985314 * Z,
            -0.9692660 * X + 1.8760108 * Y + 0.0415560 * Z,
            0.0556434 * X - 0.2040259 * Y + 1.0572252 * Z,
        )
    else:
        raise ValueError(f"Unrecognised white point {white_point!r}, use D65 or D50")

    def gamma(c: float) -> int:
        c = min(max(c, 0.0), 1.0)
        c = 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055
        return round(c * 255)

    return gamma(rgb[0]), gamma(rgb[1]), gamma(rgb[2])


def _hex(rgb: ty.Tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb)


# ----------------------------------------------------------------- primitives ---


@dataclass
class Shadow:
    dx: float
    dy: float
    colour: ty.Tuple[int, int, int]
    opacity: float


@dataclass
class Shape:
    """A polyline/polygon, ellipse or point to draw"""

    kind: str  # "polyline", "polygon", "ellipse" or "point"
    points: ty.List[Point]  # vertices, or [centre] for ellipses and points
    stroke: ty.Tuple[int, int, int]
    width: float
    opacity: float = 1.0
    fill: ty.Optional[ty.Tuple[int, int, int]] = None
    fill_opacity: float = 1.0
    dash: ty.Optional[ty.Tuple[float, float]] = None
    radii: Point = (0.0, 0.0)  # ellipses only
    angle: float = 0.0  # rotation of ellipses in degrees
    shadow: ty.Optional[Shadow] = None


@dataclass
class Text:
    text: str
    position: Point
    size: float
    colour: ty.Tuple[int, int, int]
    anchor: str = "start"  # "start", "middle" or "end"
    baseline: str = "alphabetic"  # "alphabetic", "hanging" or "central"
    weight: float = DEFAULT_TEXT_WEIGHT  # extra stroke, as a fraction of size
    bold: bool = False
    italic: bool = False
    underline: bool = False
    shadow: ty.Optional[Shadow] = None


@dataclass
class Scene:
    """The graphic annotations of a presentation state, ready to be drawn"""

    width: float
    height: float
    background: ty.Optional[ty.Tuple[int, int, int]]
    items: ty.List[ty.Union[Shape, Text]] = field(default_factory=list)
    underlay: ty.Optional["PILImage.Image"] = None


# ------------------------------------------------------------------- parsing ---


def _first(ds: "pydicom.Dataset", keyword: str) -> ty.Optional["pydicom.Dataset"]:
    seq = ds.get(keyword)
    return seq[0] if seq else None


class _Canvas:
    """Maps annotation coordinates onto the output canvas"""

    def __init__(
        self,
        ps: "pydicom.Dataset",
        image: ty.Optional["pydicom.Dataset"],
        scale: ty.Optional[float],
        width: ty.Optional[int],
    ):
        das = _first(ps, "DisplayedAreaSelectionSequence")
        if das is not None and "DisplayedAreaTopLeftHandCorner" in das:
            self.tlhc = [float(v) for v in das.DisplayedAreaTopLeftHandCorner]
            self.brhc = [float(v) for v in das.DisplayedAreaBottomRightHandCorner]
        elif image is not None:
            self.tlhc = [1.0, 1.0]
            self.brhc = [float(image.Columns), float(image.Rows)]
        else:
            self.tlhc, self.brhc = [1.0, 1.0], [512.0, 512.0]
        self.area_w = self.brhc[0] - self.tlhc[0] + 1
        self.area_h = self.brhc[1] - self.tlhc[1] + 1
        if width is not None:
            if scale is not None:
                raise ValueError("Only one of 'scale' and 'width' can be provided")
            scale = width / self.area_w
        self.scale = 1.0 if scale is None else scale
        self.width = self.area_w * self.scale
        self.height = self.area_h * self.scale

    def point(self, values: ty.Sequence[ty.Any], units: str) -> Point:
        """Maps a pair of DICOM coordinate values"""
        return self.xy(float(values[0]), float(values[1]), units)

    def xy(self, x: float, y: float, units: str) -> Point:
        if units == "DISPLAY":
            return x * self.width, y * self.height
        # PIXEL: image coordinates, where (0, 0) is the top-left corner of the
        # top-left pixel (1, 1)
        return (
            (x - (self.tlhc[0] - 1)) * self.scale,
            (y - (self.tlhc[1] - 1)) * self.scale,
        )


def _layer_colour(
    layer: ty.Optional["pydicom.Dataset"], white_point: str
) -> ty.Optional[ty.Tuple[int, int, int]]:
    if layer is None:
        return None
    if "GraphicLayerRecommendedDisplayCIELabValue" in layer:
        return cielab_to_rgb(
            layer.GraphicLayerRecommendedDisplayCIELabValue, white_point
        )
    if "GraphicLayerRecommendedDisplayRGBValue" in layer:  # retired but still seen
        r, g, b = layer.GraphicLayerRecommendedDisplayRGBValue
        return r >> 8, g >> 8, b >> 8
    if "GraphicLayerRecommendedDisplayGrayscaleValue" in layer:
        v = round(layer.GraphicLayerRecommendedDisplayGrayscaleValue / 65535 * 255)
        return v, v, v
    return None


def _shadow(
    style: ty.Optional["pydicom.Dataset"], canvas: _Canvas, white_point: str
) -> ty.Optional[Shadow]:
    if style is None or style.get("ShadowStyle", "OFF") == "OFF":
        return None
    opacity = float(style.get("ShadowOpacity", 1.0))
    if not opacity:
        return None
    colour = (
        cielab_to_rgb(style.ShadowColorCIELabValue, white_point)
        if "ShadowColorCIELabValue" in style
        else (0, 0, 0)
    )
    return Shadow(
        dx=float(style.get("ShadowOffsetX", 1)) * canvas.scale,
        dy=float(style.get("ShadowOffsetY", 1)) * canvas.scale,
        colour=colour,
        opacity=opacity,
    )


def _pairs(values: ty.Sequence[ty.Any]) -> ty.List[Point]:
    vals = [float(v) for v in values]
    return list(zip(vals[0::2], vals[1::2]))


def _graphic(
    go: "pydicom.Dataset",
    colour: ty.Tuple[int, int, int],
    canvas: _Canvas,
    white_point: str,
) -> ty.Optional[Shape]:
    units = go.get("GraphicAnnotationUnits", "PIXEL")
    points = [canvas.xy(x, y, units) for x, y in _pairs(go.GraphicData)]
    if not points:
        return None
    stroke, width, opacity, dashed = colour, 1.0, 1.0, False
    line_style = _first(go, "LineStyleSequence")
    if line_style is not None:
        if "PatternOnColorCIELabValue" in line_style:
            stroke = cielab_to_rgb(line_style.PatternOnColorCIELabValue, white_point)
        width = float(line_style.get("LineThickness", width))
        opacity = float(line_style.get("PatternOnOpacity", opacity))
        dashed = line_style.get("LineDashingStyle") == "DASHED"
    width *= canvas.scale
    shape = Shape(
        kind="polyline",
        points=points,
        stroke=stroke,
        width=width,
        opacity=opacity,
        dash=(4 * width, 3 * width) if dashed else None,
        shadow=_shadow(line_style, canvas, white_point),
    )
    if go.get("GraphicFilled", "N") == "Y":
        shape.fill = stroke
        fill_style = _first(go, "FillStyleSequence")
        if fill_style is not None:
            if "PatternOnColorCIELabValue" in fill_style:
                shape.fill = cielab_to_rgb(
                    fill_style.PatternOnColorCIELabValue, white_point
                )
            shape.fill_opacity = float(fill_style.get("PatternOnOpacity", 1.0))
    graphic_type = go.GraphicType
    if graphic_type == "POINT":
        shape.kind = "point"
    elif graphic_type in ("POLYLINE", "INTERPOLATED"):
        closed = len(points) > 2 and points[0] == points[-1]
        shape.kind = "polygon" if closed or shape.fill else "polyline"
    elif graphic_type == "CIRCLE":
        (cx, cy), (px, py) = points[:2]
        r = math.hypot(px - cx, py - cy)
        shape.kind, shape.points, shape.radii = "ellipse", [(cx, cy)], (r, r)
    elif graphic_type == "ELLIPSE":
        # The end points of the major axis followed by those of the minor axis
        (x1, y1), (x2, y2), (x3, y3), (x4, y4) = points[:4]
        shape.kind = "ellipse"
        shape.points = [((x1 + x2) / 2, (y1 + y2) / 2)]
        shape.radii = (
            math.hypot(x2 - x1, y2 - y1) / 2,
            math.hypot(x4 - x3, y4 - y3) / 2,
        )
        shape.angle = math.degrees(math.atan2(y2 - y1, x2 - x1))
    else:
        return None
    return shape


def _texts(
    to: "pydicom.Dataset",
    colour: ty.Tuple[int, int, int],
    canvas: _Canvas,
    font_size: float,
    text_weight: float,
    white_point: str,
) -> ty.List[ty.Union[Shape, Text]]:
    value = str(to.get("UnformattedTextValue", "") or "")
    if not value.strip():
        return []
    style = _first(to, "TextStyleSequence")
    item = Text(
        text=value,
        position=(0.0, 0.0),
        size=font_size * canvas.scale,
        colour=colour,
        weight=text_weight,
    )
    halign = valign = ""
    if style is not None:
        if "TextColorCIELabValue" in style:
            item.colour = cielab_to_rgb(style.TextColorCIELabValue, white_point)
        item.bold = style.get("Bold") == "Y"
        item.italic = style.get("Italic") == "Y"
        item.underline = style.get("Underlined") == "Y"
        halign = str(style.get("HorizontalAlignment", ""))
        valign = str(style.get("VerticalAlignment", ""))
        item.shadow = _shadow(style, canvas, white_point)
    items: ty.List[ty.Union[Shape, Text]] = []
    if "BoundingBoxTopLeftHandCorner" in to:
        units = to.get("BoundingBoxAnnotationUnits", "PIXEL")
        x1, y1 = canvas.point(to.BoundingBoxTopLeftHandCorner, units)
        x2, y2 = canvas.point(to.BoundingBoxBottomRightHandCorner, units)
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        justification = halign or to.get(
            "BoundingBoxTextHorizontalJustification", "LEFT"
        )
        item.anchor = {"RIGHT": "end", "CENTER": "middle"}.get(justification, "start")
        x = {"start": x1, "end": x2, "middle": (x1 + x2) / 2}[item.anchor]
        if valign == "BOTTOM":
            y, item.baseline = y2, "alphabetic"
        elif valign == "CENTER":
            y, item.baseline = (y1 + y2) / 2, "central"
        else:
            y, item.baseline = y1, "hanging"
        item.position = (x, y)
        if "AnchorPoint" in to and to.get("AnchorPointVisibility") == "Y":
            anchor_pt = canvas.point(
                to.AnchorPoint,
                to.get("AnchorPointAnnotationUnits", "PIXEL"),
            )
            items.append(
                Shape("polyline", [anchor_pt, (x, y)], item.colour, canvas.scale)
            )
    elif "AnchorPoint" in to:
        units = to.get("AnchorPointAnnotationUnits", "PIXEL")
        item.position = canvas.point(to.AnchorPoint, units)
        # Where text is placed relative to a bare anchor point is up to the
        # implementation; syngo puts the left end of the baseline on the anchor
        item.anchor = {"RIGHT": "end", "CENTER": "middle"}.get(halign, "start")
        item.baseline = {"TOP": "hanging", "CENTER": "central"}.get(
            valign, "alphabetic"
        )
    else:
        return []
    stripped = value.strip()
    if set(stripped) <= set(RULE_CHARS) and len(set(stripped)) == 1:
        items.append(_rule(item, stripped))
    else:
        items.append(item)
    return items


def _rule(text: Text, chars: str) -> Shape:
    """Draws a run of dashes/underscores (e.g. used to underline a heading) as one
    unbroken line that extends as far as the characters would"""
    advance, rise = RULE_CHARS[chars[0]]
    length = advance * text.size * len(chars)
    x, y = text.position
    x0 = {"start": x, "end": x - length, "middle": x - length / 2}[text.anchor]
    baseline = {"hanging": y + 0.75 * text.size, "central": y + 0.35 * text.size}.get(
        text.baseline, y
    )
    yy = baseline - rise * text.size
    return Shape(
        "polyline", [(x0, yy), (x0 + length, yy)], text.colour, 0.08 * text.size
    )


def _underlay(
    ps: "pydicom.Dataset", image: "pydicom.Dataset", canvas: _Canvas, frame: int
) -> "PILImage.Image":
    import numpy
    from PIL import Image

    arr = image.pixel_array
    if int(image.get("NumberOfFrames", 1)) > 1:
        arr = arr[frame - 1]
    arr = arr.astype(float)
    if arr.ndim == 2:
        slope = float(ps.get("RescaleSlope", image.get("RescaleSlope", 1)))
        intercept = float(ps.get("RescaleIntercept", image.get("RescaleIntercept", 0)))
        arr = arr * slope + intercept
        voi = _first(ps, "SoftcopyVOILUTSequence")
        if voi is not None and "WindowCenter" in voi:
            centre, window = float(voi.WindowCenter), float(voi.WindowWidth)
        elif "WindowCenter" in image:
            centre = float(numpy.atleast_1d(image.WindowCenter)[0])
            window = float(numpy.atleast_1d(image.WindowWidth)[0])
        else:
            centre, window = (arr.max() + arr.min()) / 2, arr.max() - arr.min() + 1
        lower = centre - 0.5 - (window - 1) / 2
        upper = centre - 0.5 + (window - 1) / 2
        arr = numpy.clip((arr - lower) / max(upper - lower, 1e-9), 0, 1)
        if ps.get("PresentationLUTShape") == "INVERSE":
            arr = 1 - arr
        pil = Image.fromarray((arr * 255).astype("uint8"), "L")
    else:
        pil = Image.fromarray(arr.astype("uint8"))
    if ps.get("ImageHorizontalFlip") == "Y":
        pil = pil.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    rotation = int(ps.get("ImageRotation", 0) or 0)
    if rotation:
        pil = pil.rotate(-rotation, expand=True)
    pil = pil.crop(
        (
            int(canvas.tlhc[0]) - 1,
            int(canvas.tlhc[1]) - 1,
            int(canvas.brhc[0]),
            int(canvas.brhc[1]),
        )
    )
    return pil.convert("RGB").resize(
        (round(canvas.width), round(canvas.height)), Image.Resampling.NEAREST
    )


def build_scene(
    ps: "pydicom.Dataset",
    image: ty.Optional["pydicom.Dataset"] = None,
    frame: int = 1,
    scale: ty.Optional[float] = None,
    width: ty.Optional[int] = None,
    font_size: ty.Optional[float] = None,
    text_weight: float = DEFAULT_TEXT_WEIGHT,
    background: ty.Optional[ty.Tuple[int, int, int]] = (0, 0, 0),
    white_point: str = "D65",
    hide_layers: ty.Collection[str] = (),
) -> Scene:
    """Parses the graphic annotations of a presentation state into a scene of drawing
    primitives in output-pixel coordinates

    Parameters
    ----------
    ps : pydicom.Dataset
        the presentation state
    image : pydicom.Dataset, optional
        the referenced image, to draw underneath the annotations
    frame : int
        the frame of a multi-frame referenced image to draw
    scale : float, optional
        the number of output pixels per pixel of the displayed area (default 1)
    width : int, optional
        the width of the output in pixels (an alternative to `scale`)
    font_size : float, optional
        the size of text in pixels of the displayed area, by default 1/64 of its height
    text_weight : float
        width of a stroke drawn around text to thicken it, as a fraction of its size
    background : tuple[int, int, int], optional
        the background colour, or None for a transparent background
    white_point : str
        the reference white CIELab colours are relative to, "D65" (what syngo uses)
        or "D50" (what PS3.3 specifies)
    hide_layers : Collection[str]
        names of graphic layers not to draw

    Returns
    -------
    Scene
        the drawing primitives
    """
    canvas = _Canvas(ps, image, scale, width)
    if font_size is None:
        font_size = canvas.area_h * DEFAULT_FONT_FRACTION
    layers = {lyr.GraphicLayer: lyr for lyr in ps.get("GraphicLayerSequence", [])}

    def layer_order(annotation: "pydicom.Dataset") -> int:
        layer = layers.get(annotation.get("GraphicLayer"))
        if layer is not None and "GraphicLayerOrder" in layer:
            return int(layer.GraphicLayerOrder)
        return 0

    scene = Scene(width=canvas.width, height=canvas.height, background=background)
    if image is not None:
        scene.underlay = _underlay(ps, image, canvas, frame)
    for annotation in sorted(ps.get("GraphicAnnotationSequence", []), key=layer_order):
        name = annotation.get("GraphicLayer", "")
        if name in hide_layers:
            continue
        colour = _layer_colour(layers.get(name), white_point) or (255, 255, 255)
        for go in annotation.get("GraphicObjectSequence", []):
            if (shape := _graphic(go, colour, canvas, white_point)) is not None:
                scene.items.append(shape)
        for to in annotation.get("TextObjectSequence", []):
            scene.items.extend(
                _texts(to, colour, canvas, font_size, text_weight, white_point)
            )
    return scene


# ----------------------------------------------------------------------- SVG ---


def _ellipse_polygon(shape: Shape, n: int = 72) -> ty.List[Point]:
    (cx, cy), (rx, ry) = shape.points[0], shape.radii
    angle = math.radians(shape.angle)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    points = []
    for i in range(n):
        t = 2 * math.pi * i / n
        x, y = rx * math.cos(t), ry * math.sin(t)
        points.append((cx + x * cos_a - y * sin_a, cy + x * sin_a + y * cos_a))
    return points


def scene_to_svg(scene: Scene) -> str:
    """Draws a scene as an SVG document"""
    defs: ty.Dict[ty.Tuple[ty.Any, ...], str] = {}

    def filter_attr(shadow: ty.Optional[Shadow]) -> str:
        if shadow is None:
            return ""
        key = (shadow.dx, shadow.dy, shadow.colour, shadow.opacity)
        if key not in defs:
            defs[key] = f"shadow{len(defs)}"
        return f' filter="url(#{defs[key]})"'

    body = []
    for item in scene.items:
        if isinstance(item, Text):
            attrs = (
                f'x="{item.position[0]:.2f}" y="{item.position[1]:.2f}" '
                f'fill="{_hex(item.colour)}" font-family="{escape(FONT_FAMILY)}" '
                f'font-size="{item.size:g}" text-anchor="{item.anchor}" '
                f'dominant-baseline="{item.baseline}"'
            )
            if item.weight:
                attrs += (
                    f' stroke="{_hex(item.colour)}" '
                    f'stroke-width="{item.weight * item.size:g}" stroke-linejoin="round"'
                )
            if item.bold:
                attrs += ' font-weight="bold"'
            if item.italic:
                attrs += ' font-style="italic"'
            if item.underline:
                attrs += ' text-decoration="underline"'
            attrs += filter_attr(item.shadow)
            body.append(
                f'<text {attrs} xml:space="preserve">{escape(item.text)}</text>'
            )
            continue
        stroke = (
            f'stroke="{_hex(item.stroke)}" stroke-width="{item.width:g}" '
            'stroke-linecap="butt" stroke-linejoin="miter"'
        )
        if item.opacity < 1:
            stroke += f' stroke-opacity="{item.opacity:g}"'
        if item.dash:
            stroke += f' stroke-dasharray="{item.dash[0]:g},{item.dash[1]:g}"'
        fill = f'fill="{_hex(item.fill)}"' if item.fill else 'fill="none"'
        if item.fill and item.fill_opacity < 1:
            fill += f' fill-opacity="{item.fill_opacity:g}"'
        extra = filter_attr(item.shadow)
        if item.kind == "point":
            r = max(item.width, 1.0)
            body.extend(
                f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{r:g}" fill="{_hex(item.stroke)}"/>'
                for x, y in item.points
            )
        elif item.kind == "ellipse":
            (cx, cy), (rx, ry) = item.points[0], item.radii
            body.append(
                f'<ellipse cx="{cx:.2f}" cy="{cy:.2f}" rx="{rx:.2f}" ry="{ry:.2f}" '
                f'transform="rotate({item.angle:.3f} {cx:.2f} {cy:.2f})" '
                f"{stroke} {fill}{extra}/>"
            )
        else:
            points = " ".join(f"{x:.2f},{y:.2f}" for x, y in item.points)
            body.append(f'<{item.kind} points="{points}" {stroke} {fill}{extra}/>')

    filters = "".join(
        f'<filter id="{fid}" x="-20%" y="-20%" width="140%" height="140%">'
        f'<feDropShadow dx="{dx:g}" dy="{dy:g}" stdDeviation="0" '
        f'flood-color="{_hex(colour)}" flood-opacity="{opacity:g}"/></filter>'
        for (dx, dy, colour, opacity), fid in defs.items()
    )
    background = (
        f'<rect width="100%" height="100%" fill="{_hex(scene.background)}"/>'
        if scene.background is not None
        else ""
    )
    underlay = ""
    if scene.underlay is not None:
        buf = io.BytesIO()
        scene.underlay.save(buf, "PNG")
        underlay = (
            f'<image x="0" y="0" width="{scene.width:g}" height="{scene.height:g}" '
            'preserveAspectRatio="none" style="image-rendering:pixelated" '
            f'href="data:image/png;base64,{base64.b64encode(buf.getvalue()).decode()}"/>'
        )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{scene.width:g}" '
        f'height="{scene.height:g}" viewBox="0 0 {scene.width:g} {scene.height:g}">'
        f"<defs>{filters}</defs>{background}{underlay}{''.join(body)}</svg>"
    )


# -------------------------------------------------------------------- Pillow ---

_font_cache: ty.Dict[int, ty.Any] = {}


def _font(size: int) -> ty.Any:
    from PIL import ImageFont

    if size not in _font_cache:
        for name in TRUETYPE_FONTS:
            try:
                _font_cache[size] = ImageFont.truetype(name, size)
                break
            except OSError:
                continue
        else:
            _font_cache[size] = ImageFont.load_default(size=size)
    return _font_cache[size]


def scene_to_image(scene: Scene, supersample: int = 4) -> "PILImage.Image":
    """Draws a scene onto a Pillow image. It is drawn at `supersample` times the size
    and then shrunk, so that lines and text are anti-aliased"""
    from PIL import Image, ImageDraw

    s = supersample
    size = (max(round(scene.width * s), 1), max(round(scene.height * s), 1))
    canvas = Image.new(
        "RGBA", size, (*scene.background, 255) if scene.background else (0, 0, 0, 0)
    )
    if scene.underlay is not None:
        canvas.paste(scene.underlay.resize(size, Image.Resampling.NEAREST), (0, 0))

    def pts(points: ty.Sequence[Point], dx: float = 0, dy: float = 0) -> ty.List[Point]:
        return [((x + dx) * s, (y + dy) * s) for x, y in points]

    def draw_on(
        layer_fn: ty.Callable[
            [
                "ImageDraw.ImageDraw",
                float,
                float,
                ty.Tuple[int, ...],
                ty.Optional[ty.Tuple[int, ...]],
            ],
            None,
        ],
        colour: ty.Tuple[int, int, int],
        opacity: float,
        fill: ty.Optional[ty.Tuple[int, int, int]] = None,
        fill_opacity: float = 1.0,
        shadow: ty.Optional[Shadow] = None,
    ) -> None:
        # Draw on a separate layer and composite it, so that opacities blend
        layer = Image.new("RGBA", size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        if shadow is not None:
            shadow_rgba = (*shadow.colour, round(255 * shadow.opacity))
            layer_fn(
                draw, shadow.dx, shadow.dy, shadow_rgba, shadow_rgba if fill else None
            )
        layer_fn(
            draw,
            0,
            0,
            (*colour, round(255 * opacity)),
            (*fill, round(255 * fill_opacity)) if fill else None,
        )
        canvas.alpha_composite(layer)

    for item in scene.items:
        if isinstance(item, Text):
            font = _font(max(round(item.size * s), 1))
            anchor = {"start": "l", "middle": "m", "end": "r"}[item.anchor] + {
                "alphabetic": "s",
                "hanging": "a",
                "central": "m",
            }[item.baseline]
            stroke = round(item.weight * item.size * s / 2)
            if item.bold:
                stroke += max(round(0.03 * item.size * s), 1)
            text = item.text

            def text_fn(
                draw: "ImageDraw.ImageDraw",
                dx: float,
                dy: float,
                col: ty.Tuple[int, ...],
                _: ty.Any,
                item: Text = item,
                font: ty.Any = font,
                anchor: str = anchor,
                stroke: int = stroke,
                text: str = text,
            ) -> None:  # noqa: E501
                ((x, y),) = pts([item.position], dx, dy)
                draw.text(
                    (x, y),
                    text,
                    fill=col,
                    font=font,
                    anchor=anchor,
                    stroke_width=stroke,
                    stroke_fill=col,
                )
                if item.underline:
                    left, _t, right, bottom = draw.textbbox(
                        (x, y), text, font=font, anchor=anchor
                    )
                    draw.line(
                        [(left, bottom), (right, bottom)],
                        fill=col,
                        width=max(round(item.size * s / 16), 1),
                    )

            draw_on(text_fn, item.colour, 1.0, shadow=item.shadow)
            continue

        width = max(round(item.width * s), 1)
        if item.kind == "point":
            r = max(item.width, 1.0) * s

            def point_fn(
                draw: "ImageDraw.ImageDraw",
                dx: float,
                dy: float,
                col: ty.Tuple[int, ...],
                _: ty.Any,
                item: Shape = item,
                r: float = r,
            ) -> None:  # noqa: E501
                for x, y in pts(item.points, dx, dy):
                    draw.ellipse([x - r, y - r, x + r, y + r], fill=col)

            draw_on(point_fn, item.stroke, item.opacity)
            continue
        vertices = _ellipse_polygon(item) if item.kind == "ellipse" else item.points
        closed = item.kind in ("polygon", "ellipse")

        def shape_fn(
            draw: "ImageDraw.ImageDraw",
            dx: float,
            dy: float,
            col: ty.Tuple[int, ...],
            fill_col: ty.Optional[ty.Tuple[int, ...]],
            vertices: ty.Sequence[Point] = vertices,
            closed: bool = closed,
            width: int = width,
            item: Shape = item,
        ) -> None:  # noqa: E501
            xy = pts(vertices, dx, dy)
            if closed and fill_col is not None:
                draw.polygon(xy, fill=fill_col)
            if closed:
                xy = xy + xy[:1]
            segments = _dash_segments(xy, item.dash, s) if item.dash else [xy]
            for segment in segments:
                draw.line(
                    segment,
                    fill=col,
                    width=width,
                    joint="curve" if len(segment) > 2 else None,
                )

        draw_on(
            shape_fn,
            item.stroke,
            item.opacity,
            item.fill,
            item.fill_opacity,
            item.shadow,
        )

    out = canvas.resize(
        (max(round(scene.width), 1), max(round(scene.height), 1)),
        Image.Resampling.LANCZOS,
    )
    return out if scene.background is None else out.convert("RGB")


def _dash_segments(
    xy: ty.Sequence[Point], dash: ty.Tuple[float, float], s: int
) -> ty.List[ty.List[Point]]:
    """Splits a polyline into the "on" segments of a dash pattern"""
    on, off = dash[0] * s, dash[1] * s
    segments: ty.List[ty.List[Point]] = []
    current: ty.List[Point] = []
    drawing, remaining = True, on
    for (x0, y0), (x1, y1) in zip(xy[:-1], xy[1:]):
        length = math.hypot(x1 - x0, y1 - y0)
        pos = 0.0
        if drawing and not current:
            current = [(x0, y0)]
        while length - pos > remaining:
            pos += remaining
            pt = (x0 + (x1 - x0) * pos / length, y0 + (y1 - y0) * pos / length)
            if drawing:
                current.append(pt)
                segments.append(current)
                current = []
            else:
                current = [pt]
            drawing = not drawing
            remaining = on if drawing else off
        remaining -= length - pos
        if drawing:
            current.append((x1, y1))
    if drawing and len(current) > 1:
        segments.append(current)
    return segments


# -------------------------------------------------------------- entry points ---


def render_svg(ps: "pydicom.Dataset", **kwargs: ty.Any) -> str:
    """Renders the graphic annotations of a presentation state as an SVG document,
    see `build_scene` for the keyword arguments"""
    return scene_to_svg(build_scene(ps, **kwargs))


def render_image(
    ps: "pydicom.Dataset", supersample: int = 4, **kwargs: ty.Any
) -> "PILImage.Image":
    """Renders the graphic annotations of a presentation state onto a Pillow image,
    see `build_scene` for the keyword arguments"""
    return scene_to_image(build_scene(ps, **kwargs), supersample=supersample)


# ------------------------------------------------------- fileformats hooks ---

GRAYSCALE_SOFTCOPY_PRESENTATION_STATE = "1.2.840.10008.5.1.4.1.1.11.1"


def instances_in_order(collection: DicomCollection) -> ty.List[DicomImage]:
    """The DICOM files of a collection in the order they are presented in, i.e. by
    instance number (e.g. the pages of a report)"""

    def key(dicom: DicomImage) -> ty.Tuple[int, str]:
        metadata = dicom.read_metadata(
            metadata_keys=["InstanceNumber", "SOPInstanceUID"]
        )
        number = metadata.get("InstanceNumber")
        return (int(number) if number not in (None, "") else 0), str(
            metadata["SOPInstanceUID"]
        )

    return sorted(collection.contents, key=key)


def _write_rendered(
    in_file: DicomCollection,
    out_dir: ty.Optional[Path],
    stem: str,
    ext: str,
    write: ty.Callable[["pydicom.Dataset", Path], None],
) -> ty.List[Path]:
    if out_dir is None:
        out_dir = Path(tempfile.mkdtemp())
    out_dir = Path(out_dir).absolute()
    out_dir.mkdir(parents=True, exist_ok=True)
    fspaths = []
    for i, dicom in enumerate(instances_in_order(in_file), start=1):
        fspath = out_dir / f"{stem}-{i}{ext}"
        write(pydicom.dcmread(dicom.fspath), fspath)
        fspaths.append(fspath)
    return fspaths


@converter(source_format=DicomSeries[GraphicAnnotation], target_format=SetOf[Svg__Xml])  # type: ignore[untyped-decorator,misc]
@converter(source_format=DicomDir[GraphicAnnotation], target_format=SetOf[Svg__Xml])  # type: ignore[untyped-decorator,misc]
@python.define(outputs=["out_file"])  # type: ignore[untyped-decorator]
def GraphicAnnotationsToSvg(
    in_file: DicomCollection,
    out_dir: ty.Optional[Path] = None,
    stem: str = "annotations",
    width: ty.Optional[int] = None,
    font_size: ty.Optional[float] = None,
    text_weight: float = DEFAULT_TEXT_WEIGHT,
    white_point: str = "D65",
) -> SetOf[Svg__Xml]:  # type: ignore[type-arg]
    """Renders the graphic annotations of each presentation state in the collection
    to an SVG file, '<stem>-<n>.svg', numbered in instance-number order. See
    `build_scene` for the rendering options"""

    def write(ds: "pydicom.Dataset", fspath: Path) -> None:
        fspath.write_text(
            render_svg(
                ds,
                width=width,
                font_size=font_size,
                text_weight=text_weight,
                white_point=white_point,
            )
        )

    return SetOf[Svg__Xml](_write_rendered(in_file, out_dir, stem, ".svg", write))  # type: ignore[misc,no-any-return]


@converter(source_format=DicomSeries[GraphicAnnotation], target_format=SetOf[Png])  # type: ignore[untyped-decorator,misc]
@converter(source_format=DicomDir[GraphicAnnotation], target_format=SetOf[Png])  # type: ignore[untyped-decorator,misc]
@python.define(outputs=["out_file"])  # type: ignore[untyped-decorator]
def GraphicAnnotationsToPng(
    in_file: DicomCollection,
    out_dir: ty.Optional[Path] = None,
    stem: str = "annotations",
    width: ty.Optional[int] = None,
    font_size: ty.Optional[float] = None,
    text_weight: float = DEFAULT_TEXT_WEIGHT,
    white_point: str = "D65",
) -> SetOf[Png]:  # type: ignore[type-arg]
    """Renders the graphic annotations of each presentation state in the collection
    to a PNG file, '<stem>-<n>.png', numbered in instance-number order. See
    `build_scene` for the rendering options"""

    def write(ds: "pydicom.Dataset", fspath: Path) -> None:
        render_image(
            ds,
            width=width,
            font_size=font_size,
            text_weight=text_weight,
            white_point=white_point,
        ).save(fspath)

    return SetOf[Png](_write_rendered(in_file, out_dir, stem, ".png", write))  # type: ignore[misc,no-any-return]


def _cielab(rgb: ty.Tuple[int, int, int]) -> ty.List[int]:
    """Approximate inverse of `cielab_to_rgb` (D65) for generating sample data"""

    def linear(c: int) -> float:
        v = c / 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(c) for c in rgb)
    X = (0.4124564 * r + 0.3575761 * g + 0.1804375 * b) / 0.95047
    Y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
    Z = (0.0193339 * r + 0.1191920 * g + 0.9503041 * b) / 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    L, a, b_ = 116 * f(Y) - 16, 500 * (f(X) - f(Y)), 200 * (f(Y) - f(Z))
    return [
        round(L * 65535 / 100),
        round((a + 128) * 65535 / 255),
        round((b_ + 128) * 65535 / 255),
    ]


def _sample_presentation_state(
    fspath: Path,
    study_uid: str,
    series_uid: str,
    series_number: int,
    instance_number: int,
    title: str,
) -> None:
    """Writes a synthetic presentation state, which only contains graphic
    annotations, laid out like a page of a syngo report"""
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.sequence import Sequence

    sop_instance_uid = pydicom.uid.generate_uid()
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = pydicom.uid.UID(
        GRAYSCALE_SOFTCOPY_PRESENTATION_STATE
    )
    meta.MediaStorageSOPInstanceUID = sop_instance_uid
    meta.TransferSyntaxUID = pydicom.uid.ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.SOPClassUID = GRAYSCALE_SOFTCOPY_PRESENTATION_STATE
    ds.SOPInstanceUID = sop_instance_uid
    ds.Modality = "PR"
    ds.PatientName = "Sample^Annotations"
    ds.PatientID = "SAMPLE"
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.SeriesNumber = series_number
    ds.InstanceNumber = instance_number
    ds.SeriesDescription = "sample_report"
    ds.ContentLabel = "GRAPHICOVERLAY"
    ds.PresentationLUTShape = "IDENTITY"
    area = Dataset()
    area.DisplayedAreaTopLeftHandCorner = [1, 1]
    area.DisplayedAreaBottomRightHandCorner = [512, 512]
    area.PresentationSizeMode = "SCALE TO FIT"
    area.PresentationPixelAspectRatio = [1, 1]
    ds.DisplayedAreaSelectionSequence = Sequence([area])

    white = (255, 255, 255)
    annotations: ty.List[Dataset] = []
    layers: ty.List[Dataset] = []

    def add(
        text: ty.Optional[ty.Tuple[str, Point]] = None,
        graphic: ty.Optional[ty.Tuple[str, ty.List[Point], bool]] = None,
        colour: ty.Tuple[int, int, int] = white,
        thickness: float = 1,
    ) -> None:
        name = f"{len(annotations)}_GRAPHIC"
        layer = Dataset()
        layer.GraphicLayer = name
        layer.GraphicLayerOrder = len(layers)
        layer.GraphicLayerRecommendedDisplayCIELabValue = _cielab(colour)
        layers.append(layer)
        annotation = Dataset()
        annotation.GraphicLayer = name
        if text is not None:
            to = Dataset()
            to.AnchorPointAnnotationUnits = "DISPLAY"
            to.UnformattedTextValue = text[0]
            to.AnchorPoint = list(text[1])
            to.AnchorPointVisibility = "N"
            annotation.TextObjectSequence = Sequence([to])
        if graphic is not None:
            graphic_type, points, filled = graphic
            go = Dataset()
            go.GraphicAnnotationUnits = "DISPLAY"
            go.GraphicDimensions = 2
            go.NumberOfGraphicPoints = len(points)
            go.GraphicData = [v for p in points for v in p]
            go.GraphicType = graphic_type
            go.GraphicFilled = "Y" if filled else "N"
            line_style = Dataset()
            line_style.PatternOnColorCIELabValue = _cielab(colour)
            line_style.LineThickness = thickness
            line_style.LineDashingStyle = "SOLID"
            line_style.PatternOnOpacity = 1.0
            line_style.ShadowStyle = "OFF"
            go.LineStyleSequence = Sequence([line_style])
            annotation.GraphicObjectSequence = Sequence([go])
        annotations.append(annotation)

    add(text=(title, (0.2, 0.1)))
    add(text=("-" * 22, (0.2, 0.13)))
    add(text=("mean", (0.5, 0.2)))
    add(text=("std", (0.65, 0.2)))
    add(text=("ROI", (0.2, 0.25)))
    add(text=(f"{instance_number}.7%", (0.5, 0.25)))
    add(text=("0.4%", (0.65, 0.25)))
    # A colour bar drawn as lines of graduated colour, like syngo's
    for i in range(40):
        x = 0.1 + i * 0.02
        add(
            graphic=("POLYLINE", [(x, 0.35), (x, 0.45)], False),
            colour=(
                round(255 * i / 39),
                round(255 * (1 - abs(i - 20) / 20)),
                255 - round(255 * i / 39),
            ),
            thickness=11,
        )
    add(
        graphic=("POLYLINE", [(0.2, 0.3), (0.21, 0.33), (0.22, 0.3), (0.2, 0.3)], False)
    )
    add(text=("0%", (0.1, 0.5)))
    add(text=("100%", (0.9, 0.5)))
    # Axes and bars of a histogram
    add(graphic=("POLYLINE", [(0.2, 0.6), (0.2, 0.9), (0.8, 0.9)], False))
    for i, height in enumerate([0.05, 0.25, 0.15, 0.08, 0.03]):
        x = 0.2 + i * 0.04
        add(
            graphic=(
                "POLYLINE",
                [
                    (x, 0.9),
                    (x, 0.9 - height),
                    (x + 0.04, 0.9 - height),
                    (x + 0.04, 0.9),
                    (x, 0.9),
                ],
                False,
            )
        )
    add(graphic=("CIRCLE", [(0.75, 0.7), (0.8, 0.7)], True), colour=(255, 0, 0))
    add(
        graphic=(
            "ELLIPSE",
            [(0.55, 0.65), (0.7, 0.65), (0.625, 0.62), (0.625, 0.68)],
            False,
        ),
        colour=(0, 255, 255),
    )
    ds.GraphicAnnotationSequence = Sequence(annotations)
    ds.GraphicLayerSequence = Sequence(layers)
    pydicom.dcmwrite(fspath, ds, enforce_file_format=True)


@extra_implementation(FileSet.generate_sample_data)
def graphic_annotation_series_generate_sample_data(
    series: DicomSeries[GraphicAnnotation],  # type: ignore[type-arg]
    generator: SampleFileGenerator,
) -> ty.List[Path]:
    stem = generator.generate_fspath().stem
    study_uid = pydicom.uid.generate_uid()
    series_uid = pydicom.uid.generate_uid()
    series_number = generator.rng.randint(1, 1000)
    fspaths = []
    for instance_number, title in enumerate(
        ["Sample Evaluation", "Histograms"], start=1
    ):
        fspath = generator.dest_dir / f"{stem}-{instance_number}.dcm"
        _sample_presentation_state(
            fspath, study_uid, series_uid, series_number, instance_number, title
        )
        fspaths.append(fspath)
    return fspaths
