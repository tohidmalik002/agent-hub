"""ULIDs: 48-bit millisecond timestamp + 80 random bits, 26 chars of Crockford base32.

Lexicographic order = time order. Within one process ids are monotonic: two ids for the same
millisecond increment the random part instead of drawing a new one, so they still sort in creation order.
"""
from __future__ import annotations

import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_DECODE = {c: i for i, c in enumerate(_ALPHABET)}
_MAX_TS = (1 << 48) - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

_lock = threading.Lock()
# Last (ts, random) handed out: one track for "now" ids, one for ids at an explicit time, so a
# back-dated or future `ts_ms` never drags the "now" sequence along with it.
_last: dict[bool, tuple[int, int]] = {False: (-1, 0), True: (-1, 0)}


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(out))


def new_ulid(ts_ms: int | None = None) -> str:
    """Return a new ULID for `ts_ms` (milliseconds since the epoch; default: now).

    Ids made without `ts_ms` strictly increase within the process, even if the clock steps back.
    Ids made with the same explicit `ts_ms` strictly increase too.
    """
    explicit = ts_ms is not None
    ts = ts_ms if explicit else time.time_ns() // 1_000_000
    if not 0 <= ts <= _MAX_TS:
        raise ValueError(f"ULID timestamp out of range: {ts}")
    with _lock:
        last_ts, last_rand = _last[explicit]
        if ts == last_ts or (not explicit and ts < last_ts):
            ts, rand = last_ts, last_rand + 1
            if rand >= 1 << 80:  # random part exhausted within one millisecond: borrow the next one
                ts, rand = ts + 1, secrets.randbits(79)
        else:
            # 79 bits: the top bit is headroom, so increments within a millisecond can't overflow in practice.
            rand = secrets.randbits(79)
        _last[explicit] = (ts, rand)
    return _encode(ts, 10) + _encode(rand, 16)


def ulid_time(ulid: str) -> datetime:
    """Decode the timestamp of a ULID as an aware UTC datetime. Raises ValueError if malformed."""
    if len(ulid) != 26:
        raise ValueError(f"not a ULID (length {len(ulid)}): {ulid!r}")
    try:
        digits = [_DECODE[c] for c in ulid.upper()]
    except KeyError as e:
        raise ValueError(f"not a ULID (bad character {e.args[0]!r}): {ulid!r}") from None
    if digits[0] > 7:
        raise ValueError(f"not a ULID (timestamp overflow): {ulid!r}")
    ts = 0
    for d in digits[:10]:
        ts = ts * 32 + d
    return _EPOCH + timedelta(milliseconds=ts)
