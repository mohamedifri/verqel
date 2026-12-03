"""
VERQEL charts: report-style Altair charts for the research app.

- x-axis by calendar quarter ("Q3 '25"); the exact quarter-end date and the
  company's fiscal label are in the tooltip
- a title that says what is shown, and a subtitle with units and period
- a zero line when values go below zero, and light gridlines
- the latest value labelled at the end of each line; highest and lowest marked
- one colour per company, the same in every chart (colour-blind-safe palette,
  checked with a CVD validator for light and dark mode)
- derived Q4 points (full year minus 9 months) drawn as hollow markers
- a PNG version with the source line under the chart (needs the free
  vl-convert-python package; without it the app simply hides the button)

VERQEL shows public financial data for research and education.
It is not investment advice.
"""

from datetime import date, timedelta

import altair as alt
import pandas as pd

SOURCE_LINE = "Source: SEC EDGAR (10-Q/10-K filings). Figures may contain errors; check the filing."
# The full VERQEL disclaimer (same words as verqel.DISCLAIMER), printed under every chart picture.
DISCLAIMER = "VERQEL shows public financial data for research and education. It is not investment advice."
DERIVED_NOTE = ("Hollow marker or outlined bar = derived Q4: the full year (10-K) minus the first "
                "nine months (Q3 10-Q), because Q4 is not reported on its own.")

# Colour-blind-safe categorical colours, in a fixed order (never cycled).
# Checked for both modes: adjacent CVD Delta E >= 11, normal-vision Delta E >= 21.
PALETTES = {
    "light": ["#257de0", "#f47230", "#00b894", "#f2a600"],   # blue, orange, aqua, yellow
    "dark": ["#338ced", "#e76624", "#00a888", "#d28e05"],
}
SURFACES = {   # used for the PNG export (inside the app, Streamlit's theme styles the chart)
    "light": {"background": "#ffffff", "text": "#191919", "muted": "#666666", "grid": "#e8e8e8", "zero": "#8c8c8c"},
    "dark": {"background": "#0e1117", "text": "#efefef", "muted": "#a3a3a3", "grid": "#262b33", "zero": "#8c9099"},
}
HEIGHT = 280


# ---------------------------------------------------------------------------
# 1. Calendar quarters and colours
# ---------------------------------------------------------------------------

def calendar_quarter(end):
    """
    The calendar quarter whose end is closest to a fiscal quarter's end date,
    the same rule the SEC uses for its calendar frames.
    '2025-09-27' -> ('2025Q3', "Q3 '25"); '2026-10-02' -> ('2026Q3', "Q3 '26").
    """
    day = date.fromisoformat(end)
    candidates = []
    for year in (day.year - 1, day.year, day.year + 1):
        for quarter, (month, last) in enumerate([(3, 31), (6, 30), (9, 30), (12, 31)], start=1):
            candidates.append((abs((date(year, month, last) - day).days), year, quarter))
    _, year, quarter = min(candidates)
    return f"{year}Q{quarter}", f"Q{quarter} '{year % 100:02d}"


def assign_colors(tickers, memory, slots=4):
    """
    Give each company a colour slot that stays the same in every chart.
    `memory` (ticker -> slot) is kept for the whole session: a company keeps
    its slot as long as no other company on screen uses it; new companies get
    the first free slot. Returns {ticker: slot}.
    """
    chosen = {}
    for ticker in tickers:                       # keep remembered slots first
        slot = memory.get(ticker)
        if slot is not None and slot not in chosen.values():
            chosen[ticker] = slot
    for ticker in tickers:                       # then fill in the rest
        if ticker not in chosen:
            free = [s for s in range(slots) if s not in chosen.values()]
            chosen[ticker] = free[0] if free else len(chosen) % slots
            memory[ticker] = chosen[ticker]
    return chosen


def colors_for(slots, mode):
    palette = PALETTES.get(mode, PALETTES["light"])
    return {ticker: palette[slot % len(palette)] for ticker, slot in slots.items()}


def period_text(ends):
    """"Q4 '24 to Q3 '26" for the first and last quarter shown."""
    labels = [calendar_quarter(e) for e in sorted(ends)]
    return f"{labels[0][1]} to {labels[-1][1]}" if labels else ""


# ---------------------------------------------------------------------------
# 2. Label placement
# ---------------------------------------------------------------------------

def spread_labels(values, min_gap):
    """
    Nudge end-of-line label positions apart so they do not overlap.
    `values` maps series -> y value; returns series -> label y (same units).
    """
    order = sorted(values, key=lambda s: values[s])
    placed = {}
    previous = None
    for series in order:
        y = values[series]
        if previous is not None and y - previous < min_gap:
            y = previous + min_gap
        placed[series] = previous = y
    return placed


def prepare(points):
    """Add the calendar-quarter columns used by every chart."""
    data = points.copy()
    quarters = data["end"].map(calendar_quarter)
    data["cq_key"] = quarters.map(lambda q: q[0])
    data["Quarter"] = quarters.map(lambda q: q[1])
    data["derived"] = data["derived"].fillna(False).astype(bool)
    return data


def quarter_order(data):
    return list(data.sort_values("cq_key").drop_duplicates("cq_key")["Quarter"])


# ---------------------------------------------------------------------------
# 3. Charts
# ---------------------------------------------------------------------------

def line_chart(points, *, title, subtitle, colors, mode="light", unit="%", decimals=1):
    """
    One line per company. `points` columns: series, end (YYYY-MM-DD), value,
    derived (bool), fiscal (e.g. 'Q3 FY2026'). `colors` maps series -> hex.
    """
    ink = SURFACES.get(mode, SURFACES["light"])
    data = prepare(points.dropna(subset=["value"]))
    order = quarter_order(data)
    series = [s for s in colors if s in set(data["series"])]
    fmt = lambda v: f"{v:,.{decimals}f}{unit}"
    data["Value"] = data["value"].map(fmt)
    data["Type"] = data["derived"].map({True: "derived Q4 (full year − 9 months)", False: "reported"})

    low, high = data["value"].min(), data["value"].max()
    has_negative = bool(low < 0)
    span = max(high - low, 1e-9)

    # Latest value at the end of each line, nudged apart so labels never overlap.
    last = data.sort_values("cq_key").groupby("series").tail(1).set_index("series")
    label_y = spread_labels(last["value"].to_dict(), min_gap=span * 0.09)
    ends = last.reset_index()
    ends["label_y"] = ends["series"].map(label_y)
    ends["label"] = [(f"{s} " if len(series) > 1 else "") + fmt(v) for s, v in zip(ends["series"], ends["value"])]

    # Highest and lowest point of each line (skipped where the end label already sits).
    marks = []
    for name, group in data.groupby("series"):
        if len(group) < 3:
            continue
        last_key = group["cq_key"].max()
        for kind, row in (("high", group.loc[group["value"].idxmax()]), ("low", group.loc[group["value"].idxmin()])):
            if row["cq_key"] != last_key:
                marks.append({"series": name, "Quarter": row["Quarter"], "value": row["value"],
                              "kind": kind, "label": f"{kind} {fmt(row['value'])}"})
    marks = pd.DataFrame(marks, columns=["series", "Quarter", "value", "kind", "label"])

    x = alt.X("Quarter:O", sort=order, title=None,
              axis=alt.Axis(labelAngle=0, labelOverlap="greedy", ticks=False, domain=False, labelPadding=6))
    # Room above and below the lines for the high/low labels (and 0 when values go negative).
    bottom, top = (min(low, 0.0), max(high, 0.0)) if has_negative else (low, high)
    pad = max(top - bottom, abs(top) * 0.1, 1e-9) * 0.14
    y_scale = alt.Scale(domain=[float(bottom - pad), float(top + pad)], nice=False, zero=False)
    y = alt.Y("value:Q", title=None, scale=y_scale,
              axis=alt.Axis(format=f",.{min(decimals, 1)}f", labelExpr=f"datum.label + '{unit}'",
                            tickCount=5, domain=False, ticks=False, gridOpacity=0.6))
    legend = alt.Legend(orient="top", title=None, direction="horizontal", symbolType="stroke",
                        symbolStrokeWidth=3, labelFontSize=12, offset=4) if len(series) > 1 else None
    color = alt.Color("series:N", scale=alt.Scale(domain=series, range=[colors[s] for s in series]),
                      legend=legend)

    base = alt.Chart(data)
    hover = alt.selection_point(fields=["Quarter"], nearest=True, on="pointerover",
                                empty=False, clear="pointerout")
    layers = []
    if has_negative:
        layers.append(alt.Chart(pd.DataFrame({"zero": [0]})).mark_rule(strokeWidth=1.2, color=ink["zero"])
                      .encode(y="zero:Q"))
    layers += [
        base.mark_line(strokeWidth=2, strokeCap="round", strokeJoin="round").encode(x=x, y=y, color=color),
        # reported quarters: filled dots; derived Q4: hollow dots
        base.transform_filter("!datum.derived").mark_circle(size=42, opacity=1).encode(x=x, y="value:Q", color=color),
        base.transform_filter("datum.derived").mark_point(size=58, filled=False, strokeWidth=2, opacity=1)
            .encode(x=x, y="value:Q", color=color),
        # hover: a vertical rule at the nearest quarter, and a big invisible hit target with the tooltip
        base.mark_rule(strokeWidth=1, color=ink["muted"], opacity=0.5).encode(x=x).transform_filter(hover),
        base.mark_circle(size=500, opacity=0).encode(
            x=x, y="value:Q",
            tooltip=[alt.Tooltip("series:N", title="Company"), alt.Tooltip("Quarter:N", title="Calendar quarter"),
                     alt.Tooltip("fiscal:N", title="Fiscal quarter"), alt.Tooltip("end:N", title="Quarter end"),
                     alt.Tooltip("Value:N", title=title.split(",")[0]), alt.Tooltip("Type:N", title="Figure")],
        ).add_params(hover),
        alt.Chart(ends).mark_text(align="left", dx=9, fontSize=12, fontWeight=600, color=ink["text"]).encode(
            x=alt.X("Quarter:O", sort=order), y="label_y:Q", text="label:N"),
    ]
    if len(marks):
        layers += [
            alt.Chart(marks[marks["kind"] == "high"]).mark_text(dy=-11, fontSize=10, color=ink["muted"]).encode(
                x=alt.X("Quarter:O", sort=order), y="value:Q", text="label:N"),
            alt.Chart(marks[marks["kind"] == "low"]).mark_text(dy=14, fontSize=10, color=ink["muted"]).encode(
                x=alt.X("Quarter:O", sort=order), y="value:Q", text="label:N"),
        ]
    return finish(alt.layer(*layers), title, subtitle, right_padding=78 if len(series) > 1 else 52, ink=ink)


def bar_chart(points, *, title, subtitle, color, mode="light"):
    """
    Quarterly bars (e.g. revenue in $B) for one company. `points` columns:
    end, value (already in billions), derived, fiscal.
    """
    ink = SURFACES.get(mode, SURFACES["light"])
    data = prepare(points.dropna(subset=["value"]).assign(series="Revenue"))
    order = quarter_order(data)
    data["Value"] = data["value"].map(lambda v: f"${v:,.1f}B")
    data["Type"] = data["derived"].map({True: "derived Q4 (full year − 9 months)", False: "reported"})
    latest = data.sort_values("cq_key").tail(1)

    x = alt.X("Quarter:O", sort=order, title=None,
              axis=alt.Axis(labelAngle=0, labelOverlap="greedy", ticks=False, domain=False, labelPadding=6))
    y = alt.Y("value:Q", title=None, scale=alt.Scale(zero=True, nice=True),
              axis=alt.Axis(labelExpr="'$' + datum.label + 'B'", tickCount=5, domain=False, ticks=False,
                            gridOpacity=0.6))
    tooltip = [alt.Tooltip("Quarter:N", title="Calendar quarter"), alt.Tooltip("fiscal:N", title="Fiscal quarter"),
               alt.Tooltip("end:N", title="Quarter end"), alt.Tooltip("Value:N", title="Revenue"),
               alt.Tooltip("Type:N", title="Figure")]
    corner = {"cornerRadiusTopLeft": 4, "cornerRadiusTopRight": 4}
    layers = [
        alt.Chart(data).transform_filter("!datum.derived").mark_bar(size=22, color=color, **corner)
            .encode(x=x, y=y, tooltip=tooltip),
        # derived Q4: an outlined ("hollow") bar
        alt.Chart(data).transform_filter("datum.derived").mark_bar(size=22, color=color, fillOpacity=0.18,
                                                                   stroke=color, strokeWidth=2, **corner)
            .encode(x=x, y=y, tooltip=tooltip),
        alt.Chart(latest).mark_text(dy=-8, fontSize=12, fontWeight=600, color=ink["text"]).encode(
            x=alt.X("Quarter:O", sort=order), y="value:Q", text="Value:N"),
    ]
    return finish(alt.layer(*layers), title, subtitle, right_padding=8, ink=ink)


def finish(chart, title, subtitle, right_padding, ink):
    return chart.properties(
        height=HEIGHT,
        padding={"left": 2, "top": 4, "right": right_padding, "bottom": 2},
        title=alt.TitleParams(text=title, subtitle=subtitle, anchor="start", fontSize=15, fontWeight=600,
                              subtitleFontSize=12, subtitleFontWeight="normal", offset=10,
                              color=ink["text"], subtitleColor=ink["muted"]),
    ).configure_axis(labelFontSize=11, grid=True, gridWidth=1).configure_view(stroke=None)


# ---------------------------------------------------------------------------
# 4. PNG export (free vl-convert-python package; optional)
# ---------------------------------------------------------------------------

def png_spec(chart, mode):
    """
    The chart as a stand-alone Vega-Lite spec for PNG export: fixed size,
    explicit colours for the chosen mode, and the source line underneath.
    """
    s = SURFACES.get(mode, SURFACES["light"])
    spec = chart.to_dict()
    spec.pop("config", None)
    spec["width"] = 640
    spec["height"] = HEIGHT
    spec["title"] = dict(spec.get("title", {}), color=s["text"], subtitleColor=s["muted"])
    # Two text lines under the plot area: the source line, then the full disclaimer.
    for offset, line in ((36, SOURCE_LINE), (52, DISCLAIMER)):
        spec["layer"].append({
            "data": {"values": [{"source": line}]},
            "mark": {"type": "text", "align": "left", "baseline": "top", "fontSize": 11, "color": s["muted"]},
            "encoding": {"text": {"field": "source", "type": "nominal"},
                         "x": {"value": 0}, "y": {"value": HEIGHT + offset}},
        })
    return {
        **spec,
        "background": s["background"],
        "padding": {"left": 12, "top": 12, "right": 12 + spec.get("padding", {}).get("right", 0), "bottom": 32},
        "config": {
            "font": "Helvetica, Arial, sans-serif",
            "view": {"stroke": None},
            "axis": {"labelColor": s["muted"], "labelFontSize": 11, "gridColor": s["grid"], "gridWidth": 1,
                     "domain": False, "ticks": False, "titleColor": s["muted"]},
            "legend": {"labelColor": s["text"], "labelFontSize": 12},
            "text": {"color": s["text"]},
            "rule": {"color": s["zero"]},
        },
    }


def png_from_spec(spec_json):
    """PNG bytes (2x scale) for a png_spec() as JSON, or None if vl-convert-python is not installed."""
    try:
        import vl_convert
    except ImportError:
        return None
    return vl_convert.vegalite_to_png(vl_spec=spec_json, scale=2)


def to_png(chart, mode):
    """PNG bytes of a chart, or None if vl-convert-python is not installed."""
    import json
    return png_from_spec(json.dumps(png_spec(chart, mode)))
