"""Small server-drawn charts for the pregnancy file and the fertility cycle (inline SVG, no JavaScript): one series
of points against a reference band or reference lines. `templates/obstetrics/partials/chart.html` draws a `Chart`.

Read left to right in time (weeks / cycle days) like every growth chart, also in an Arabic page. A point outside the
reference is drawn in red *and* its tooltip says so (never colour alone); the table under the charts is the text
view of the same numbers.
"""

import math
from dataclasses import dataclass, field

W, H = 320, 172
LEFT, RIGHT, TOP, BOTTOM = 36, 10, 10, 24


@dataclass
class Point:
    x: float
    y: float
    tip: str
    flagged: bool = False
    y2: float | None = None  # a bar from y2 to y (blood pressure: diastolic to systolic)


@dataclass
class Chart:
    key: str
    title: str
    unit: str
    width: int = W
    height: int = H
    x_ticks: list = field(default_factory=list)  # [(px, label)]
    y_ticks: list = field(default_factory=list)  # [(py, label)]
    band: str = ""  # SVG path of the reference area
    band_label: str = ""
    refs: list = field(default_factory=list)  # [(py, label)] dashed horizontal lines
    curves: list = field(default_factory=list)  # [(polyline points, label, label x, label y)] reference curves
    line: str = ""  # polyline points joining the dots
    dots: list = field(default_factory=list)  # [(px, py, tip, flagged)]
    bars: list = field(default_factory=list)  # [(px, py_top, py_bottom, tip, flagged, hit_x, hit_y, hit_h)]
    note: str = ""
    plot: tuple = (LEFT, TOP, W - RIGHT, H - BOTTOM)

    @property
    def y_label_x(self) -> str:
        return _n(float(self.plot[0]) - 5)

    @property
    def x_label_y(self) -> str:
        return _n(float(self.plot[3]) + 14)

    @property
    def flagged(self) -> int:
        return sum(1 for d in self.dots if d[3]) + sum(1 for b in self.bars if b[4])


def _n(v) -> str:
    """Coordinates go into the SVG as plain text: never through the template's number formatting (an Arabic
    locale would write "٫")."""
    return f"{v:.1f}"


def nice_step(span: float, count: int = 4) -> float:
    raw = span / max(1, count)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def _fmt(v: float) -> str:
    return f"{v:.0f}" if abs(v - round(v)) < 1e-9 else f"{v:.1f}"


def build(
    key, title, unit, points, *, x_range, y_floor=None, band=(), band_label="", refs=(), x_step=4, x_label=None,
    note="", curves=(),
) -> Chart | None:  # fmt: skip
    """`points`: list of Point; `band`: [(x, low, high)] along the x axis; `refs`: [(y, label)]; `curves`:
    [(label, [(x, y)])] thin reference lines (percentiles). None without data."""
    if not points:
        return None
    x0, x1 = x_range
    ys = [p.y for p in points] + [p.y2 for p in points if p.y2 is not None]
    ys += [v for _x, lo, hi in band if x0 <= _x <= x1 for v in (lo, hi)]
    ys += [y for y, _label in refs]
    ys += [y for _label, line in curves for x, y in line if x0 <= x <= x1]
    lo, hi = min(ys), max(ys)
    if y_floor is not None:
        lo = min(lo, y_floor)
    step = nice_step((hi - lo) or abs(hi) or 1)
    y0 = math.floor(lo / step) * step
    y1 = math.ceil(hi / step) * step
    if y1 == y0:
        y1 = y0 + step
    # room on the right for the curves' labels
    left, top, right, bottom = LEFT, TOP, W - RIGHT - (12 if curves else 0), H - BOTTOM

    def px(x):
        return left + (x - x0) / ((x1 - x0) or 1) * (right - left)

    def py(y):
        return bottom - (y - y0) / (y1 - y0) * (bottom - top)

    chart = Chart(
        key=key, title=title, unit=unit, band_label=band_label, note=note,
        plot=(_n(left), _n(top), _n(right), _n(bottom)),
    )  # fmt: skip
    t = y0
    while t <= y1 + 1e-9:
        chart.y_ticks.append((_n(py(t)), _fmt(t)))
        t += step
    first = math.ceil(x0 / x_step) * x_step
    for x in range(int(first), int(x1) + 1, x_step):
        chart.x_ticks.append((_n(px(x)), (x_label or str)(x)))
    inside = [(x, lo_, hi_) for x, lo_, hi_ in band if x0 <= x <= x1]
    if len(inside) >= 2:
        upper = " L".join(f"{_n(px(x))},{_n(py(hi_))}" for x, _lo, hi_ in inside)
        lower = " L".join(f"{_n(px(x))},{_n(py(lo_))}" for x, lo_, _hi in reversed(inside))
        chart.band = f"M{upper} L{lower} Z"
    chart.refs = [(_n(py(y)), label) for y, label in refs]
    for label, line in curves:
        shown = [(x, y) for x, y in line if x0 <= x <= x1]
        if len(shown) >= 2:
            lx, ly = shown[-1]
            chart.curves.append((" ".join(f"{_n(px(x))},{_n(py(y))}" for x, y in shown), label, _n(px(lx)), _n(py(ly))))
    ordered = sorted(points, key=lambda p: p.x)
    if any(p.y2 is not None for p in ordered):
        for p in ordered:
            # (names apart from top / bottom: py() reads those plot edges)
            bx, upper, lower = px(p.x), py(p.y), py(p.y2 if p.y2 is not None else p.y)
            chart.bars.append(
                (_n(bx), _n(upper), _n(lower), p.tip, p.flagged, _n(bx - 8), _n(upper - 6), _n(lower - upper + 12))
            )
    else:
        chart.dots = [(_n(px(p.x)), _n(py(p.y)), p.tip, p.flagged) for p in ordered]
        if len(ordered) >= 2:
            chart.line = " ".join(f"{_n(px(p.x))},{_n(py(p.y))}" for p in ordered)
    return chart


def weeks_range(xs, low, high, *, before=2, after=2) -> tuple[int, int]:
    """The weeks shown: the data with a little room, kept inside the reference's own weeks, four weeks at least."""
    a = max(low, math.floor(min(xs)) - before)
    b = min(high, math.ceil(max(xs)) + after)
    if b - a < 4:
        b = min(high, a + 4)
        a = max(low, b - 4)
    return a, b
