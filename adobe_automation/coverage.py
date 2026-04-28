"""
coverage.py — Per-destination coverage selector.

After AI scoring produces a list of passing images, this module selects
a balanced subset that satisfies per-category count targets, time-of-day
distribution, and orientation distribution.

Selection is greedy by score: the highest-scoring image in each category
gets priority.  monument + architecture share a combined budget because
they are often the same landmark photographed in different styles.

Usage:
    selected, report = select_for_coverage(scored_images)
    report.log_summary(log.info)
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass

from extractors import ImageResult

log = logging.getLogger("adobe_tool.coverage")

# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

# (min_count, max_count) per category
# monument + architecture are handled as a combined pool (see MONUMENT_ARCH_MAX)
CATEGORY_TARGETS: dict[str, tuple[int, int]] = {
    "monument":         (8, 12),
    "architecture":     (8, 12),  # shares budget with monument
    "cityscape":        (3,  5),
    "nature_landscape": (5,  8),
    "waterfall":        (3,  6),
    "beach_coast":      (3,  6),
    "lake_river":       (3,  6),
    "aerial_view":      (3,  6),
    "wildlife":         (3,  6),
    "cultural":         (3,  6),
    "food":             (3,  6),
    "activity":         (3,  6),
    "other":            (0,  3),
}

MONUMENT_ARCH_MAX = 12   # combined cap for monument + architecture

# Ideal fractions — used for reporting only (not enforced as hard caps)
TIME_TARGETS    = {"day": 0.50, "golden_hour": 0.35, "blue_hour": 0.15}
ORIENT_TARGETS  = {"landscape": 0.60, "portrait": 0.30, "square": 0.10}


# ---------------------------------------------------------------------------
# Report dataclasses
# ---------------------------------------------------------------------------

@dataclass
class CategoryRow:
    category: str
    target_min: int
    target_max: int
    achieved: int

    @property
    def met(self) -> bool:
        return self.achieved >= self.target_min

    def __str__(self) -> str:
        tick = "✓" if self.met else "↓"
        return (f"  {tick}  {self.category:<20}  "
                f"got {self.achieved:>3}  "
                f"(target {self.target_min}–{self.target_max})")


@dataclass
class CoverageReport:
    total_selected: int
    categories: list[CategoryRow]
    time_dist: dict[str, int]
    orient_dist: dict[str, int]

    def log_summary(self, log_fn) -> None:
        n = self.total_selected or 1

        lines = ["=" * 60,
                 f"Coverage Report  ({self.total_selected} images selected)",
                 "",
                 "Categories:"]

        for row in sorted(self.categories, key=lambda r: r.category):
            if row.achieved > 0 or row.target_min > 0:
                lines.append(str(row))

        lines += ["", "Time of day:"]
        for tod in ("day", "golden_hour", "blue_hour"):
            count  = self.time_dist.get(tod, 0)
            actual = count / n * 100
            target = TIME_TARGETS.get(tod, 0) * 100
            gap    = actual - target
            marker = "  " if abs(gap) <= 10 else ("↑ " if gap > 0 else "↓ ")
            lines.append(f"  {marker}{tod:<15}  {count:>3}  "
                         f"({actual:4.1f}% actual  vs {target:.0f}% target)")

        lines += ["", "Orientation:"]
        for orient in ("landscape", "portrait", "square"):
            count  = self.orient_dist.get(orient, 0)
            actual = count / n * 100
            target = ORIENT_TARGETS.get(orient, 0) * 100
            gap    = actual - target
            marker = "  " if abs(gap) <= 10 else ("↑ " if gap > 0 else "↓ ")
            lines.append(f"  {marker}{orient:<12}  {count:>3}  "
                         f"({actual:4.1f}% actual  vs {target:.0f}% target)")

        lines.append("=" * 60)

        under = [r for r in self.categories if not r.met and r.target_min > 0]
        if under:
            lines.append("Under-target (broaden search terms to fill these):")
            for row in under:
                lines.append(f"  • {row.category} — got {row.achieved}, needed {row.target_min}")

        for line in lines:
            log_fn(line)


# ---------------------------------------------------------------------------
# Selector
# ---------------------------------------------------------------------------

def select_for_coverage(
    items: list[ImageResult],
) -> tuple[list[ImageResult], CoverageReport]:
    """
    Select a coverage-balanced subset from a list of AI-scored images.

    Algorithm:
      1. Sort all items by validation_score descending (best first).
      2. Walk the list; accept each item if its category still has room.
      3. monument + architecture share a combined cap of MONUMENT_ARCH_MAX.
      4. Stop when all category maxima are filled or the list is exhausted.

    Returns (selected_items, CoverageReport).
    """
    sorted_items = sorted(items, key=lambda x: x.validation_score, reverse=True)

    cat_counts: dict[str, int]  = defaultdict(int)
    time_counts: dict[str, int] = defaultdict(int)
    orient_counts: dict[str, int] = defaultdict(int)
    selected: list[ImageResult] = []

    for item in sorted_items:
        cat    = item.category    or "other"
        tod    = item.time_of_day or "day"
        orient = item.orientation or "landscape"

        # Monument + architecture combined budget
        if cat in ("monument", "architecture"):
            combined = cat_counts["monument"] + cat_counts["architecture"]
            if combined >= MONUMENT_ARCH_MAX:
                log.debug("Skipping %s — monument/architecture cap reached", item.url[:60])
                continue
        else:
            _, cat_max = CATEGORY_TARGETS.get(cat, (0, 6))
            if cat_counts[cat] >= cat_max:
                log.debug("Skipping %s — %s cap (%d) reached", item.url[:60], cat, cat_max)
                continue

        selected.append(item)
        cat_counts[cat]    += 1
        time_counts[tod]   += 1
        orient_counts[orient] += 1

    # Build report
    rows = [
        CategoryRow(
            category=cat,
            target_min=tmin,
            target_max=tmax,
            achieved=cat_counts.get(cat, 0),
        )
        for cat, (tmin, tmax) in CATEGORY_TARGETS.items()
    ]

    report = CoverageReport(
        total_selected=len(selected),
        categories=rows,
        time_dist=dict(time_counts),
        orient_dist=dict(orient_counts),
    )

    log.info(
        "Coverage selection: %d → %d images  "
        "(categories: %d active, time: %s, orientation: %s)",
        len(items), len(selected),
        sum(1 for v in cat_counts.values() if v > 0),
        dict(time_counts),
        dict(orient_counts),
    )

    return selected, report
