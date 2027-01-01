#!/usr/bin/env python3
"""График скачиваний готовых сборок для README.

    python3 scripts/download_stats.py папка     записать сегодняшнюю сумму и перерисовать график

GitHub показывает только текущее число скачиваний, без истории. Поэтому .github/workflows/stats.yml
раз в сутки запускает этот скрипт и хранит результат в ветке stats: downloads.csv (дата, сумма
по всем версиям) и две картинки — для светлой и тёмной темы GitHub.
"""

import csv
import datetime
import json
import os
import sys
import urllib.request
from pathlib import Path

REPO = os.environ.get("GITHUB_REPOSITORY", "Dartanyun/call-summarizer")
MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
THEMES = {
    "light": {"bg": "#ffffff", "text": "#191919", "muted": "#666666", "grid": "#e6e6e6", "line": "#257de0"},
    "dark": {"bg": "#0d1117", "text": "#efefef", "muted": "#9c9c9c", "grid": "#2a3038", "line": "#338ced"},
}
W, H = 840, 300
LEFT, RIGHT, TOP, BOTTOM = 56, 64, 84, 40  # поля вокруг графика
MIN_DAYS = 30  # первые недели ось не растягиваем: одна точка — ещё не тенденция

Row = tuple[datetime.date, int]


def fetch_total() -> int:
    """Сумма скачиваний всех файлов всех опубликованных версий."""
    total, page = 0, 1
    while True:
        req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases?per_page=100&page={page}",
                                     headers={"Accept": "application/vnd.github+json"})
        if token := os.environ.get("GITHUB_TOKEN"):
            req.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=30) as r:
            releases = json.load(r)
        total += sum(a["download_count"] for rel in releases for a in rel["assets"])
        if len(releases) < 100:
            return total
        page += 1


def read_rows(path: Path) -> list[Row]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return [(datetime.date.fromisoformat(r["date"]), int(r["total"])) for r in csv.DictReader(f)]


def write_rows(path: Path, rows: list[Row]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(["date", "total"])
        out.writerows((d.isoformat(), n) for d, n in rows)


def number(n: int) -> str:
    return f"{n:,}".replace(",", "\u00a0")


def day(d: datetime.date, year: bool = False) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}" + (f" {d.year}" if year else "")


def step_for(top: int) -> int:
    """Круглый шаг оси, чтобы делений было не больше пяти."""
    size = 1
    while True:
        for k in (1, 2, 5):
            if k * size * 5 >= top:
                return k * size
        size *= 10


def draw(rows: list[Row], theme: str) -> str:
    c = THEMES[theme]
    first, last = rows[0][0], rows[-1][0]
    days = max(MIN_DAYS, (last - first).days)
    step = step_for(max(1, max(n for _d, n in rows)))
    top = step * (max(n for _d, n in rows) // step + 1)  # запас сверху, чтобы подпись не легла на линию сетки
    bottom = H - BOTTOM

    def x(d: datetime.date) -> float:
        return LEFT + (W - LEFT - RIGHT) * (d - first).days / days

    def y(n: float) -> float:
        return bottom - (bottom - TOP) * n / top

    total = rows[-1][1]
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img"',
        ' font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Noto Sans,Helvetica,Arial,sans-serif">',
        f"<title>Скачивания готовых сборок за всё время: {number(total)} на {day(last, True)}</title>",
        f'<rect width="{W}" height="{H}" rx="8" fill="{c["bg"]}"/>',
        f'<text x="20" y="34" font-size="16" font-weight="600" fill="{c["text"]}">Скачивания за всё время, все версии</text>',
        f'<text x="20" y="56" font-size="13" fill="{c["muted"]}">История записывается с {day(first, True)}, '
        f"обновлено {day(last, True)}</text>",
    ]
    for n in range(0, top + 1, step):
        out.append(f'<line x1="{LEFT}" x2="{W - RIGHT}" y1="{y(n):.1f}" y2="{y(n):.1f}" stroke="{c["grid"]}"/>')
        out.append(f'<text x="{LEFT - 10}" y="{y(n) + 4:.1f}" font-size="12" text-anchor="end" '
                   f'fill="{c["muted"]}">{number(n)}</text>')
    for i in range(5):
        d = first + datetime.timedelta(days=round(days * i / 4))
        out.append(f'<text x="{x(d):.1f}" y="{bottom + 22}" font-size="12" text-anchor="middle" '
                   f'fill="{c["muted"]}">{day(d, year=days > 300)}</text>')
    if len(rows) > 1:
        line = " L".join(f"{x(d):.1f},{y(n):.1f}" for d, n in rows)
        out.append(f'<path d="M{line} L{x(last):.1f},{bottom} L{x(first):.1f},{bottom} Z" '
                   f'fill="{c["line"]}" fill-opacity="0.1"/>')
        out.append(f'<path d="M{line}" fill="none" stroke="{c["line"]}" stroke-width="2" '
                   'stroke-linejoin="round" stroke-linecap="round"/>')
    out.append(f'<circle cx="{x(last):.1f}" cy="{y(total):.1f}" r="5" fill="{c["line"]}" '
               f'stroke="{c["bg"]}" stroke-width="2"/>')
    out.append(f'<text x="{x(last) + 11:.1f}" y="{y(total) + 5:.1f}" font-size="15" font-weight="600" '
               f'fill="{c["text"]}">{number(total)}</text>')
    return "\n".join([*out, "</svg>", ""])


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Использование: python3 scripts/download_stats.py папка")
    folder = Path(sys.argv[1])
    today = datetime.datetime.now(datetime.timezone.utc).date()
    total = fetch_total()
    # повторный запуск за день обновляет сегодняшнюю строку, а не добавляет вторую
    rows = [r for r in read_rows(folder / "downloads.csv") if r[0] < today] + [(today, total)]
    write_rows(folder / "downloads.csv", rows)
    for theme in THEMES:
        (folder / f"downloads-{theme}.svg").write_text(draw(rows, theme), encoding="utf-8")
    print(f"{today}: {total} скачиваний, дней в истории: {len(rows)}")


if __name__ == "__main__":
    main()
