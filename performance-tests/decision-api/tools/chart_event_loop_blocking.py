"""Draw the /health latency chart for the event-loop blocking experiment.

Reads health-timeseries.csv (written by analyze_event_loop_blocking.py) and
writes a static SVG: /health latency against time since the batch started,
one line per variant, on a logarithmic latency axis so that millisecond and
minute-scale responses are both readable on a single axis.

Colors are two categorical hues checked for color-vision-deficiency
separation; text stays in the text inks, the two thresholds are dashed
reference lines rather than series, and each series' slowest response is a
dot whose value the legend states.
"""
from __future__ import annotations

import argparse
import csv
import math
import sys
from pathlib import Path
from xml.sax.saxutils import escape

WIDTH, HEIGHT = 920, 440
LEFT, RIGHT, TOP, BOTTOM = 64, 28, 92, 52
SURFACE = "#ffffff"
INK = "#191919"
INK_SECONDARY = "#666666"
GRID = "#e7e7e7"
AXIS = "#c2c2c2"
SERIES = {"before": "#257de0", "after": "#f47230"}
SERIES_NAME = {"before": "수정 전", "after": "수정 후"}
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Apple SD Gothic Neo', 'Noto Sans KR', sans-serif"
REFERENCE_LINES = ((5_000.0, "ALB 헬스체크 타임아웃 5초"), (100.0, "p99 기준 100ms"))


def read_series(path: Path) -> tuple[dict[str, list[tuple[float, float]]], dict[str, float]]:
    """Health points per variant and each variant's batch duration in seconds."""
    points: dict[str, list[tuple[float, float]]] = {}
    batch_end: dict[str, float] = {}
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle):
            offset, latency_ms = float(row["sent_offset_s"]), float(row["latency_ms"])
            if row["request"] == "health":
                points.setdefault(row["variant"], []).append((offset, latency_ms))
            elif row["request"] == "batch_build":
                batch_end[row["variant"]] = offset + latency_ms / 1000
    return points, batch_end


def tick_label(milliseconds: float) -> str:
    if milliseconds >= 1000:
        return f"{milliseconds / 1000:g}초"
    return f"{milliseconds:g}ms"


def duration_label(milliseconds: float) -> str:
    if milliseconds >= 1000:
        return f"{milliseconds / 1000:.1f}초"
    return f"{milliseconds:.1f}ms"


def text_width(text: str, size: int = 12) -> float:
    """Rough rendered width: Hangul is about square, Latin letters and digits about half."""
    return sum(size if ord(character) >= 0x1100 else size * 0.58 for character in text)


def halo_text(x: float, y: float, text: str, *, anchor: str = "start", fill: str = INK) -> str:
    """A label that stays legible where it crosses a line: surface-colored outline under the ink."""
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-size="12" text-anchor="{anchor}" fill="{fill}" '
        f'stroke="{SURFACE}" stroke-width="4" stroke-linejoin="round" paint-order="stroke">'
        f"{escape(text)}</text>"
    )


def render(points: dict[str, list[tuple[float, float]]], batch_end: dict[str, float], subtitle: str) -> str:
    every = [point for series in points.values() for point in series]
    x_min = math.floor(min(offset for offset, _ in every) / 10) * 10
    x_max = math.ceil(max(offset for offset, _ in every) / 10) * 10
    y_min = 10 ** math.floor(math.log10(min(latency for _, latency in every)))
    # A little headroom, so the slowest response is not drawn on the plot's edge.
    y_max = max(max(latency for _, latency in every), REFERENCE_LINES[0][0]) * 2
    plot_w, plot_h = WIDTH - LEFT - RIGHT, HEIGHT - TOP - BOTTOM

    def x(offset: float) -> float:
        return LEFT + (offset - x_min) / (x_max - x_min) * plot_w

    def y(latency_ms: float) -> float:
        span = math.log10(y_max) - math.log10(y_min)
        return TOP + plot_h - (math.log10(latency_ms) - math.log10(y_min)) / span * plot_h

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" '
        f'width="{WIDTH}" height="{HEIGHT}" font-family="{FONT}" role="img" '
        f'aria-label="{escape(subtitle)}">',
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{SURFACE}"/>',
        f'<text x="{LEFT}" y="28" font-size="16" font-weight="600" fill="{INK}">'
        "배치 실행 중 /health 응답 지연</text>",
        f'<text x="{LEFT}" y="48" font-size="12" fill="{INK_SECONDARY}">{escape(subtitle)}</text>',
    ]

    # Legend: a line key beside text in the text ink, never colored text. The
    # key carries the same dot that marks each series' slowest response in the
    # plot, and the legend states that value, so no label has to sit on the data.
    peaks = {variant: max(series, key=lambda point: point[1]) for variant, series in points.items()}
    legend_x = LEFT
    for variant in SERIES:
        if variant not in points:
            continue
        name = f"{SERIES_NAME[variant]}: /health 최대 {duration_label(peaks[variant][1])}"
        if variant in batch_end:
            name += f" (배치 {batch_end[variant]:.0f}초)"
        out.append(
            f'<line x1="{legend_x}" y1="68" x2="{legend_x + 24}" y2="68" stroke="{SERIES[variant]}" '
            'stroke-width="2" stroke-linecap="round"/>'
        )
        out.append(
            f'<circle cx="{legend_x + 12}" cy="68" r="4" fill="{SERIES[variant]}" '
            f'stroke="{SURFACE}" stroke-width="2"/>'
        )
        out.append(f'<text x="{legend_x + 30}" y="72" font-size="12" fill="{INK}">{escape(name)}</text>')
        legend_x += 30 + text_width(name) + 28

    # Horizontal gridlines, one per decade, with clean tick labels.
    decade = y_min
    while decade <= y_max * 1.0001:
        out.append(
            f'<line x1="{LEFT}" y1="{y(decade):.1f}" x2="{WIDTH - RIGHT}" y2="{y(decade):.1f}" '
            f'stroke="{GRID}" stroke-width="1"/>'
        )
        out.append(
            f'<text x="{LEFT - 8}" y="{y(decade) + 4:.1f}" font-size="12" text-anchor="end" '
            f'fill="{INK_SECONDARY}">{tick_label(decade)}</text>'
        )
        decade *= 10

    # X axis: baseline, ticks every 30 seconds, and the batch start.
    base_y = TOP + plot_h
    out.append(f'<line x1="{LEFT}" y1="{base_y}" x2="{WIDTH - RIGHT}" y2="{base_y}" stroke="{AXIS}" stroke-width="1"/>')
    tick = math.ceil(x_min / 30) * 30
    while tick <= x_max:
        out.append(
            f'<text x="{x(tick):.1f}" y="{base_y + 18}" font-size="12" text-anchor="middle" '
            f'fill="{INK_SECONDARY}">{tick:g}</text>'
        )
        tick += 30
    out.append(
        f'<text x="{LEFT + plot_w / 2:.1f}" y="{HEIGHT - 10}" font-size="12" text-anchor="middle" '
        f'fill="{INK_SECONDARY}">배치 시작 후 경과 시간(초)</text>'
    )
    out.append(f'<line x1="{x(0):.1f}" y1="{TOP}" x2="{x(0):.1f}" y2="{base_y}" stroke="{AXIS}" stroke-width="1"/>')
    out.append(halo_text(x(0) + 6, base_y - 8, "배치 시작", fill=INK_SECONDARY))

    # Thresholds: dashed reference lines under the data lines, named at the right end.
    for value, name in REFERENCE_LINES:
        out.append(
            f'<line x1="{LEFT}" y1="{y(value):.1f}" x2="{WIDTH - RIGHT}" y2="{y(value):.1f}" '
            f'stroke="{INK_SECONDARY}" stroke-width="1.5" stroke-dasharray="6 4"/>'
        )
        out.append(halo_text(WIDTH - RIGHT - 4, y(value) - 6, name, anchor="end", fill=INK_SECONDARY))

    # Data lines, then a dot on each series' slowest response.
    for variant, color in SERIES.items():
        series = points.get(variant)
        if not series:
            continue
        path = " ".join(
            f"{'M' if index == 0 else 'L'}{x(offset):.1f},{y(latency):.1f}"
            for index, (offset, latency) in enumerate(series)
        )
        out.append(
            f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2" '
            'stroke-linejoin="round" stroke-linecap="round"/>'
        )
    for variant, color in SERIES.items():
        if variant not in peaks:
            continue
        peak_offset, peak = peaks[variant]
        out.append(
            f'<circle cx="{x(peak_offset):.1f}" cy="{y(peak):.1f}" r="4" fill="{color}" '
            f'stroke="{SURFACE}" stroke-width="2"/>'
        )

    out.append("</svg>")
    return "\n".join(out) + "\n"


def write_chart(timeseries: Path, output: Path, *, subtitle: str) -> None:
    points, batch_end = read_series(timeseries)
    output.write_text(render(points, batch_end, subtitle), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("timeseries", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--subtitle", required=True)
    args = parser.parse_args()
    write_chart(args.timeseries, args.output, subtitle=args.subtitle)
    return 0


if __name__ == "__main__":
    sys.exit(main())
