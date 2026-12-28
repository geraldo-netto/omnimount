# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Numbers and times as ISO 9660 and Rock Ridge write them."""

import calendar
import struct


def u32(buf, at):
    return struct.unpack_from('<I', buf, at)[0]


def short_time(b):
    """Decode the 7-byte directory record timestamp to Unix time."""
    try:
        if not (1 <= b[1] <= 12 and 1 <= b[2] <= 31):
            return 0
        tz = struct.unpack_from('b', b, 6)[0] if len(b) > 6 else 0
        t = calendar.timegm((b[0] + 1900, b[1], b[2], b[3], b[4], b[5])) - tz * 900
        return max(0, t)
    except (IndexError, ValueError, OverflowError, struct.error):
        return 0


def long_time(b):
    """Decode the 17-byte "YYYYMMDDHHMMSSccZ" timestamp to Unix time."""
    try:
        s = bytes(b[:14]).decode('ascii')
        fields = (int(s[0:4]), int(s[4:6]), int(s[6:8]), int(s[8:10]), int(s[10:12]),
                  int(s[12:14]))
        if not (1 <= fields[1] <= 12 and 1 <= fields[2] <= 31):
            return 0
        tz = struct.unpack_from('b', b, 16)[0] if len(b) > 16 else 0
        return max(0, calendar.timegm(fields) - tz * 900)
    except (IndexError, ValueError, OverflowError, struct.error):
        return 0
