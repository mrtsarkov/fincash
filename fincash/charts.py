"""SVG-графики без внешних библиотек: отчёт получается одним файлом,
который открывается где угодно и через год, и без интернета."""

from __future__ import annotations

from html import escape

FONT = "-apple-system, 'Segoe UI', Roboto, Arial, sans-serif"
GRID = "#e6e9ee"
AXIS = "#9aa5b1"
TEXT = "#243b53"
PALETTE = [
    "#2f6fed", "#00a37a", "#ef6c00", "#8e44ad", "#00838f", "#c62828",
    "#5d4037", "#3949ab", "#7cb342", "#d81b60", "#6d4c41", "#455a64",
]


def esc(text) -> str:
    return escape(str(text), quote=True)


def short_money(value: float, currency: str = "RUB") -> str:
    symbol = {"RUB": "₽", "USD": "$", "EUR": "€"}.get(currency, "")
    number = abs(float(value))
    sign = "-" if float(value) < 0 else ""
    if number >= 1_000_000:
        text = f"{number / 1_000_000:.2f}".rstrip("0").rstrip(".").replace(".", ",") + " млн"
    elif number >= 10_000:
        text = f"{number / 1000:.0f} тыс"
    elif number >= 1000:
        text = f"{number / 1000:.1f}".replace(".", ",") + " тыс"
    else:
        text = f"{number:.0f}"
    return f"{sign}{text} {symbol}".strip()


def _nice_max(value: float) -> float:
    value = abs(float(value))
    if value <= 0:
        return 1.0
    magnitude = 10 ** (len(str(int(value))) - 1)
    for factor in (1, 1.5, 2, 2.5, 3, 4, 5, 7.5, 10):
        if value <= magnitude * factor:
            return magnitude * factor
    return magnitude * 10


def _svg(width: int, height: int, body: str) -> str:
    return (
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="auto" '
        f'preserveAspectRatio="xMidYMid meet" role="img" '
        f'style="font-family:{FONT};max-width:100%">{body}</svg>'
    )


def bar_chart(labels: list[str], series: list[dict], width: int = 900, height: int = 320,
              currency: str = "RUB", legend: bool = True) -> str:
    """Сгруппированные столбцы: доходы / расходы / сальдо по месяцам.

    Шкала знаковая: положительные столбцы вверх от нуля, отрицательные вниз,
    поэтому подписи месяцев не пересекаются со столбцами.
    """
    if not labels:
        return '<p class="muted">Нет данных для графика.</p>'
    pad_left, pad_right, pad_top = 64, 16, 44 if legend else 16
    pad_bottom = 46
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom

    values = [float(value) for item in series for value in item["values"]]
    top = _nice_max(max([0.0] + [value for value in values if value > 0])) if any(v > 0 for v in values) else 0.0
    bottom = _nice_max(max([0.0] + [-value for value in values if value < 0])) if any(v < 0 for v in values) else 0.0
    span = (top + bottom) or 1.0
    scale = plot_h / span
    zero_y = pad_top + plot_h * (top / span)
    group_w = plot_w / len(labels)
    bar_w = max(3.0, min(26.0, group_w / (len(series) + 0.8)))

    parts = []
    for step in range(5):
        value = -bottom + span * step / 4
        y = pad_top + plot_h - plot_h * step / 4
        parts.append(f'<line x1="{pad_left}" y1="{y:.1f}" x2="{width - pad_right}" y2="{y:.1f}" stroke="{GRID}"/>')
        parts.append(
            f'<text x="{pad_left - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="11" fill="{AXIS}">'
            f'{esc(short_money(value, currency).replace(" ₽", ""))}</text>'
        )
    for index, label in enumerate(labels):
        center = pad_left + group_w * (index + 0.5)
        for slot, item in enumerate(series):
            value = float(item["values"][index])
            bar_h = abs(value) * scale
            x = center - (bar_w * len(series)) / 2 + slot * bar_w
            y = zero_y - bar_h if value >= 0 else zero_y
            parts.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w - 1:.1f}" height="{max(bar_h, 0.6):.1f}" '
                f'rx="2" fill="{item["color"]}">'
                f'<title>{esc(item["name"])} · {esc(label)}: {esc(short_money(value, currency))}</title></rect>'
            )
        parts.append(
            f'<text x="{center:.1f}" y="{height - 26}" text-anchor="middle" font-size="11" fill="{TEXT}">'
            f'{esc(label)}</text>'
        )
    parts.append(f'<line x1="{pad_left}" y1="{zero_y:.1f}" x2="{width - pad_right}" y2="{zero_y:.1f}" stroke="{AXIS}"/>')
    if legend:
        x = pad_left
        for item in series:
            parts.append(f'<rect x="{x}" y="14" width="10" height="10" rx="2" fill="{item["color"]}"/>')
            parts.append(f'<text x="{x + 15}" y="23" font-size="12" fill="{TEXT}">{esc(item["name"])}</text>')
            x += 26 + len(str(item["name"])) * 7
    return _svg(width, height, "".join(parts))


def hbar_chart(items: list[dict], width: int = 900, bar_height: int = 24, gap: int = 8,
               label_width: int = 250, currency: str = "RUB") -> str:
    """Горизонтальные полосы: расходы по категориям."""
    if not items:
        return '<p class="muted">Нет данных для графика.</p>'
    height = max(60, len(items) * (bar_height + gap) + 20)
    plot_x = label_width + 10
    plot_w = width - plot_x - 110
    maximum = max(abs(float(item["value"])) for item in items) or 1.0
    parts = []
    for index, item in enumerate(items):
        y = 10 + index * (bar_height + gap)
        value = float(item["value"])
        bar_w = max(2.0, plot_w * abs(value) / maximum)
        color = item.get("color") or PALETTE[index % len(PALETTE)]
        parts.append(
            f'<text x="{label_width}" y="{y + bar_height * 0.7:.1f}" text-anchor="end" font-size="12" '
            f'fill="{TEXT}">{esc(item["label"])}</text>'
        )
        parts.append(
            f'<rect x="{plot_x}" y="{y:.1f}" width="{bar_w:.1f}" height="{bar_height}" rx="4" fill="{color}">'
            f'<title>{esc(item["label"])}: {esc(short_money(value, currency))}</title></rect>'
        )
        caption = item.get("caption") or short_money(value, currency)
        parts.append(
            f'<text x="{plot_x + bar_w + 8:.1f}" y="{y + bar_height * 0.7:.1f}" font-size="12" '
            f'fill="{AXIS}">{esc(caption)}</text>'
        )
    return _svg(width, height, "".join(parts))


def donut_chart(items: list[dict], size: int = 300, currency: str = "RUB") -> str:
    """Кольцевая диаграмма со легендой справа."""
    if not items:
        return '<p class="muted">Нет данных для графика.</p>'
    total = sum(abs(float(item["value"])) for item in items) or 1.0
    cx = cy = size / 2
    radius = size * 0.36
    inner = size * 0.22
    parts = []
    angle = -90.0
    for index, item in enumerate(items):
        value = abs(float(item["value"]))
        sweep = value / total * 360.0
        if sweep <= 0:
            continue
        color = item.get("color") or PALETTE[index % len(PALETTE)]
        large = 1 if sweep > 180 else 0
        x1 = cx + radius * _cos(angle)
        y1 = cy + radius * _sin(angle)
        x2 = cx + radius * _cos(angle + sweep)
        y2 = cy + radius * _sin(angle + sweep)
        x3 = cx + inner * _cos(angle + sweep)
        y3 = cy + inner * _sin(angle + sweep)
        x4 = cx + inner * _cos(angle)
        y4 = cy + inner * _sin(angle)
        parts.append(
            f'<path d="M {x1:.2f} {y1:.2f} A {radius:.2f} {radius:.2f} 0 {large} 1 {x2:.2f} {y2:.2f} '
            f'L {x3:.2f} {y3:.2f} A {inner:.2f} {inner:.2f} 0 {large} 0 {x4:.2f} {y4:.2f} Z" '
            f'fill="{color}" stroke="#fff" stroke-width="1">'
            f'<title>{esc(item["label"])}: {esc(short_money(item["value"], currency))} '
            f'({value / total * 100:.0f}%)</title></path>'
        )
        angle += sweep
    parts.append(
        f'<text x="{cx}" y="{cy - 2}" text-anchor="middle" font-size="13" fill="{AXIS}">Итого</text>'
    )
    parts.append(
        f'<text x="{cx}" y="{cy + 16}" text-anchor="middle" font-size="14" font-weight="600" fill="{TEXT}">'
        f'{esc(short_money(total, currency))}</text>'
    )
    legend_x = size + 12
    height = max(size, len(items) * 20 + 20)
    for index, item in enumerate(items):
        y = 16 + index * 20
        color = item.get("color") or PALETTE[index % len(PALETTE)]
        share = abs(float(item["value"])) / total * 100
        parts.append(f'<rect x="{legend_x}" y="{y - 10}" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(
            f'<text x="{legend_x + 16}" y="{y - 1}" font-size="12" fill="{TEXT}">'
            f'{esc(item["label"])} — {share:.0f}%</text>'
        )
    return _svg(size + 320, height, "".join(parts))


def line_chart(labels: list[str], series: list[dict], width: int = 900, height: int = 300,
               currency: str = "RUB") -> str:
    """Линии: динамика остатков по счетам."""
    if not labels or not series:
        return '<p class="muted">Нет данных для графика.</p>'
    pad_left, pad_right, pad_top, pad_bottom = 70, 16, 40, 40
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom
    maximum = _nice_max(max((max(item["values"]) for item in series if item["values"]), default=1))
    minimum = 0.0
    span = maximum - minimum or 1.0
    parts = []
    for step in range(5):
        value = minimum + span * step / 4
        y = pad_top + plot_h - plot_h * step / 4
        parts.append(f'<line x1="{pad_left}" y1="{y:.1f}" x2="{width - pad_right}" y2="{y:.1f}" stroke="{GRID}"/>')
        parts.append(
            f'<text x="{pad_left - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="11" fill="{AXIS}">'
            f'{esc(short_money(value, currency).replace(" ₽", ""))}</text>'
        )
    count = len(labels)
    step_x = plot_w / max(1, count - 1)
    label_step = max(1, count // 8)
    for index, label in enumerate(labels):
        if index % label_step:
            continue
        x = pad_left + step_x * index
        parts.append(
            f'<text x="{x:.1f}" y="{height - 18}" text-anchor="middle" font-size="11" fill="{TEXT}">'
            f'{esc(label)}</text>'
        )
    legend_y = 16
    x_legend = pad_left
    for item in series:
        color = item["color"]
        points = " ".join(
            f"{pad_left + step_x * index:.1f},{pad_top + plot_h - plot_h * (float(value) - minimum) / span:.1f}"
            for index, value in enumerate(item["values"])
        )
        parts.append(f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2"/>')
        for index, value in enumerate(item["values"]):
            cx_ = pad_left + step_x * index
            cy_ = pad_top + plot_h - plot_h * (float(value) - minimum) / span
            parts.append(
                f'<circle cx="{cx_:.1f}" cy="{cy_:.1f}" r="2.6" fill="{color}">'
                f'<title>{esc(item["name"])} · {esc(labels[index])}: {esc(short_money(value, currency))}</title></circle>'
            )
        parts.append(f'<rect x="{x_legend}" y="{legend_y - 10}" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(
            f'<text x="{x_legend + 15}" y="{legend_y - 1}" font-size="12" fill="{TEXT}">{esc(item["name"])}</text>'
        )
        x_legend += 26 + len(str(item["name"])) * 7
    return _svg(width, height, "".join(parts))


def sankey(left: list[dict], right: list[dict], links: list[dict], width: int = 900,
           node_width: int = 16, currency: str = "RUB") -> str:
    """Потоки между счетами: слева «откуда», справа «куда».

    left/right: [{'name':..., 'value':...}], links: [{'source':name,'target':name,'value':...}]
    """
    if not links:
        return '<p class="muted">Переводов между своими счетами не найдено.</p>'
    gap = 26
    top = 30
    total = sum(float(link["value"]) for link in links) or 1.0
    scale = 320.0 / total
    height = max(220, top + max(len(left), len(right)) * (gap + 34) + 30)

    left_order = [node["name"] for node in left]
    right_order = [node["name"] for node in right]
    left_offsets, right_offsets = {}, {}
    y = top
    for node in left:
        left_offsets[node["name"]] = y
        y += max(30.0, float(node["value"]) * scale) + gap
    y = top
    for node in right:
        right_offsets[node["name"]] = y
        y += max(30.0, float(node["value"]) * scale) + gap

    parts = []
    x_left = 150
    x_right = width - 150
    cursor_left = dict(left_offsets)
    cursor_right = dict(right_offsets)
    ordered = sorted(links, key=lambda item: (left_order.index(item["source"]), right_order.index(item["target"])))
    for index, link in enumerate(ordered):
        thickness = max(1.5, float(link["value"]) * scale)
        y1 = cursor_left[link["source"]]
        y2 = cursor_right[link["target"]]
        cursor_left[link["source"]] = y1 + thickness
        cursor_right[link["target"]] = y2 + thickness
        color = PALETTE[left_order.index(link["source"]) % len(PALETTE)]
        parts.append(
            f'<path d="M {x_left + node_width} {y1:.1f} C {(x_left + x_right) / 2:.0f} {y1:.1f}, '
            f'{(x_left + x_right) / 2:.0f} {y2:.1f}, {x_right} {y2:.1f}" '
            f'fill="none" stroke="{color}" stroke-width="{thickness:.1f}" stroke-opacity="0.35">'
            f'<title>{esc(link["source"])} → {esc(link["target"])}: {esc(short_money(link["value"], currency))}</title></path>'
        )
    for node in left:
        node_height = max(30.0, float(node["value"]) * scale)
        y = left_offsets[node["name"]]
        color = PALETTE[left_order.index(node["name"]) % len(PALETTE)]
        parts.append(
            f'<rect x="{x_left}" y="{y:.1f}" width="{node_width}" height="{node_height:.1f}" rx="3" fill="{color}"/>'
        )
        parts.append(
            f'<text x="{x_left - 10}" y="{y + node_height / 2 + 4:.1f}" text-anchor="end" font-size="12" '
            f'fill="{TEXT}">{esc(node["name"])} · {esc(short_money(node["value"], currency))}</text>'
        )
    for node in right:
        node_height = max(30.0, float(node["value"]) * scale)
        y = right_offsets[node["name"]]
        parts.append(
            f'<rect x="{x_right}" y="{y:.1f}" width="{node_width}" height="{node_height:.1f}" rx="3" fill="#7b8794"/>'
        )
        parts.append(
            f'<text x="{x_right + node_width + 10}" y="{y + node_height / 2 + 4:.1f}" font-size="12" '
            f'fill="{TEXT}">{esc(node["name"])} · {esc(short_money(node["value"], currency))}</text>'
        )
    return _svg(width, height, "".join(parts))


def _cos(degrees: float) -> float:
    import math

    return math.cos(math.radians(degrees))


def _sin(degrees: float) -> float:
    import math

    return math.sin(math.radians(degrees))
