"""Inclusive bounds in epoch seconds. Never round a Double to milliseconds."""
from decimal import Decimal, InvalidOperation
from uuid import UUID

import pandas as pd


def seconds(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        instant = pd.Timestamp(value)
        if instant.tzinfo is None:
            raise ValueError('Trip bounds must include a timezone')
        number = Decimal(instant.value) / 1_000_000_000
    if not number.is_finite():
        raise ValueError('Invalid trip bound')
    return number


def instant(value):
    return pd.Timestamp(int(value * 1_000_000_000), unit='ns', tz='UTC').isoformat().replace('+00:00', 'Z')


def expand(lower, upper, rows):
    """Merge device fragments by UUID before testing gaps and transitive overlaps."""
    start, end = seconds(lower), seconds(upper)
    if start is not None and end is not None and start > end:
        raise ValueError('lowerbound exceeds upperbound')
    spans = {}
    for row in rows:
        key = str(UUID(row['window']))
        a, b = seconds(row['first']), seconds(row['last'])
        if key in spans:
            left, right = spans[key]
            a, b = min(left, a), max(right, b)
        spans[key] = a, b

    # Merge intersecting intervals first, so a chain of overlaps costs O(n log n).
    groups = []
    for a, b, key in sorted((a, b, k) for k, (a, b) in spans.items()):
        if groups and a <= groups[-1][1]:
            groups[-1][1] = max(groups[-1][1], b)
            groups[-1][2].append(key)
        else:
            groups.append([a, b, [key]])
    affected = []
    for a, b, keys in groups:
        if (start is not None and b < start) or (end is not None and a > end):
            continue
        affected.extend(keys)
        if start is not None:
            start = min(start, a)
        if end is not None:
            end = max(end, b)
    return start, end, affected
