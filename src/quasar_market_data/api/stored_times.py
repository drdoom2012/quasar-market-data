"""The stored times of a coverage window, read as one aggregated value instead of one row per time.

A 30-day window of 5-minute slots holds up to 8 640 times. ``fetchall()`` takes one SQLite step per row, and the Python
binding releases and retakes the GIL at every step, so requests running at once wait for each other at every row
(measured 2026-11-22: 0.9 ms for one request, 350 ms each at eight at once). ``group_concat`` makes the same read one
step. It needs no SQLite newer than the project's floor, unlike the JSON functions.
"""

import sqlite3
from collections.abc import Sequence


def read_time_set(conn: sqlite3.Connection, sql: str, params: Sequence[object]) -> set[int]:
    """Run ``sql``, a ``SELECT group_concat([DISTINCT] <time column>) ...``, and return its times as a set.

    No row matched gives an empty set. The time columns are ``STRICT INTEGER``, so every value is an integer; a text
    that is not a list of integers raises ``ValueError`` (a ``500``, never a rounded or skipped value).
    """
    text = conn.execute(sql, params).fetchone()[0]
    if text is None:
        return set()
    return {int(value) for value in text.split(",")}
