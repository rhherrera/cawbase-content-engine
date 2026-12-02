"""Segmentation, literal location and reconciliation (docs/inference-adapter.md, sections 5 and 6). Pure functions.

Offsets are Python code points over the exact original text (A03 section 6.4). A segment covers ``[start, end)``;
its *own* span ``[own_start, own_end)`` is the non-overlapping partition between cuts (used to weight scores).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

_SENTENCE_ENDS = (". ", "? ", "! ", "; ", ".\n", "?\n", "!\n")


@dataclass(frozen=True)
class Segment:
    start: int
    end: int
    own_start: int
    own_end: int

    @property
    def length(self) -> int:
        return self.end - self.start

    def touches_cut(self, s: int, e: int, n: int) -> bool:
        """True if ``[s, e)`` starts at this segment's inner start or ends at its inner end (a cut edge)."""
        return (self.start > 0 and s == self.start) or (self.end < n and e == self.end)


def _crlf(text: str, b: int) -> bool:
    return 0 < b < len(text) and text[b - 1] == "\r" and text[b] == "\n"


def _cut(text: str, lo: int, hi: int) -> int:
    """The best boundary in ``(lo, hi]``: after a blank line, a line break, a sentence end, a space; else ``hi``.

    Never between ``\r`` and ``\n`` (the boundary moves before the ``\r`` when it can).
    """
    window = text[lo:hi]
    b = hi
    for sep in ("\n\n", "\n", *_SENTENCE_ENDS):
        i = window.rfind(sep)
        if i >= 0:
            b = lo + i + len(sep)
            break
    else:
        for i in range(len(window) - 1, -1, -1):
            if window[i].isspace() and not _crlf(text, lo + i + 1):
                b = lo + i + 1
                break
    if _crlf(text, b):
        b = b - 1 if b - 1 > lo else b + 1
    return b


def _next_start(text: str, cut: int, overlap: int, floor: int) -> int:
    """Start of the next segment: ``overlap`` before the cut, moved forward to the beginning of a word."""
    p = max(floor, cut - overlap)
    q = p
    while q < cut and not text[q - 1].isspace():
        q += 1
    if q < cut:
        p = q
    if _crlf(text, p):
        p += 1
    return min(p, cut)


def plan_segments(text: str, max_chars: int, overlap: int) -> list[Segment]:
    """Cover the whole text with segments of at most ``max_chars`` and ``overlap`` code points of lead-in."""
    n = len(text)
    if n <= max_chars:
        return [Segment(0, n, 0, n)]
    out: list[Segment] = []
    start = own = 0
    while n - start > max_chars:
        hi = start + max_chars
        lo = max(start + max_chars // 2, own + 1)
        c = max(_cut(text, lo, hi), own + 1)
        c = min(c, hi)
        out.append(Segment(start, c, own, c))
        start = _next_start(text, c, overlap, floor=start + 1)
        own = c
    out.append(Segment(start, n, own, n))
    return out


def split_segment(text: str, seg: Segment, overlap: int, min_chars: int) -> tuple[Segment, Segment] | None:
    """Split ``seg`` near its middle (preferred boundary). ``None`` when it is shorter than ``2 * min_chars``."""
    if seg.length < 2 * min_chars:
        return None
    third = seg.length // 3
    lo = max(seg.start + third, seg.own_start + 1)
    hi = max(seg.start + 2 * third, lo + 1)
    c = min(max(_cut(text, lo, hi), seg.own_start + 1), seg.end - 1)
    second_start = _next_start(text, c, overlap, floor=seg.start + 1)
    return Segment(seg.start, c, seg.own_start, c), Segment(second_start, seg.end, c, seg.own_end)


def _is_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def locate(segment_text: str, fragment: str) -> list[tuple[int, int]]:
    """All occurrences of ``fragment`` in the segment, at the first level that finds any (section 6.1):

    1. exact and respecting word boundaries; 2. exact; 3. whitespace-flexible. ``[]`` if none (or blank).
    """
    if not fragment or not fragment.strip():
        return []
    exact: list[tuple[int, int]] = []
    pos = segment_text.find(fragment)
    while pos >= 0:
        exact.append((pos, pos + len(fragment)))
        pos = segment_text.find(fragment, pos + len(fragment))
    if exact:
        first_w, last_w = _is_word(fragment[0]), _is_word(fragment[-1])
        bounded = [
            (s, e)
            for s, e in exact
            if not (first_w and s > 0 and _is_word(segment_text[s - 1]))
            and not (last_w and e < len(segment_text) and _is_word(segment_text[e]))
        ]
        return bounded or exact
    words = fragment.split()
    if len(words) < 2:
        return []
    pattern = re.compile(r"\s+".join(re.escape(w) for w in words))
    return [(m.start(), m.end()) for m in pattern.finditer(segment_text)]


def reconcile(
    candidates: Iterable[tuple[str, int, int, int]], segments: Sequence[Segment], n: int
) -> list[tuple[str, int, int]]:
    """Global findings from ``(type_id, start, end, segment_index)`` candidates (section 6.2).

    Exact duplicates collapse; a finding that touches a cut edge in every segment that produced it is dropped if a
    finding of the same type from another segment strictly contains it. The rest is kept, sorted.
    """
    seen: dict[tuple[str, int, int], set[int]] = {}
    for t, s, e, i in candidates:
        seen.setdefault((t, s, e), set()).add(i)
    by_type: dict[str, list[tuple[int, int, set[int]]]] = {}
    for (t, s, e), idx in seen.items():
        by_type.setdefault(t, []).append((s, e, idx))
    out: list[tuple[str, int, int]] = []
    for (t, s, e), idx in seen.items():
        if all(segments[i].touches_cut(s, e, n) for i in idx) and any(
            s2 <= s and e <= e2 and (s2, e2) != (s, e) and (idx2 - idx) for s2, e2, idx2 in by_type[t]
        ):
            continue
        out.append((t, s, e))
    out.sort(key=lambda f: (f[1], f[2], f[0]))
    return out


def weighted_scores(per_segment: Sequence[tuple[Segment, dict[str, int]]], scale: int) -> dict[str, float]:
    """Per-category score in [0, 1]: own-span-weighted mean of the segment scores (one segment: its own score)."""
    if len(per_segment) == 1:
        return {k: v / scale for k, v in per_segment[0][1].items()}
    total = sum(max(seg.own_end - seg.own_start, 1) for seg, _ in per_segment)
    ids = per_segment[0][1].keys()
    return {
        k: sum(max(seg.own_end - seg.own_start, 1) * scores[k] for seg, scores in per_segment) / (total * scale)
        for k in ids
    }
