"""Slot states of a span as pieces instead of one entry per slot (pure; integer arithmetic only).

A span holds few slots with a stored record (candle, conflict, unavailable, open interest row) next to long ranges of
slots without one. The state of a slot without a record depends on its time only, and it is piecewise constant: it
changes at a handful of times (the newest stored slot, the clock thresholds). So the slots without a record are cut at
those times and the state is evaluated once per piece, with the same expression the per-slot functions use.
"""

from collections.abc import Callable, Iterable
from collections.abc import Set as AbstractSet

type Piece[S] = tuple[int, int, S]  # [start, end) of one state, ``end`` exclusive


def align_up(value: int, step: int) -> int:
    """The first slot of the grid ``0, step, 2 * step, ...`` at or after ``value`` (floor division: no ``math``)."""
    return -(-value // step) * step


def plain_pieces[S](
    start: int,
    end: int,
    step: int,
    occupied: AbstractSet[int],
    cuts: Iterable[int],
    state_at: Callable[[int], S],
) -> list[Piece[S]]:
    """The slots of ``[start, end)`` that are not in ``occupied``, as pieces of one state each.

    ``state_at(t)`` must be constant between two consecutive ``cuts`` (a cut ``c`` is the first slot of a new piece);
    it is called once per piece, with the first slot of the piece. A cut that does not change the state leaves two
    neighbouring pieces of one state; ``merged`` joins them.
    """
    free = [t for t in range(start, end, step) if t not in occupied]
    inside = sorted({c for c in cuts if start < c < end})
    pieces: list[Piece[S]] = []
    index = 0
    while index < len(free):
        first = last = free[index]
        index += 1
        while index < len(free) and free[index] == last + step:
            last = free[index]
            index += 1
        low = first
        for cut in inside:
            if low < cut <= last:
                pieces.append((low, cut, state_at(low)))
                low = cut
        pieces.append((low, last + step, state_at(low)))
    return pieces


def merged[S](pieces: Iterable[Piece[S]]) -> list[Piece[S]]:
    """The pieces in ascending order, with neighbours of one state that touch joined into one piece."""
    out: list[Piece[S]] = []
    for start, end, state in sorted(pieces, key=lambda piece: piece[0]):
        if out and out[-1][2] == state and out[-1][1] == start:
            out[-1] = (out[-1][0], end, state)
        else:
            out.append((start, end, state))
    return out
