# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""What lies in several places, a track or a file for each, read as one."""

from ..api import BLOCK
from .sectors import BoundedSource


class SpanSource(BoundedSource):
    """Several sources laid end to end, each starting at a given block.

    For what spreads over more than one track or file.  Where no part has
    data (other tracks lie there, or a part's file is cut short) reads stop as
    they do at the end of an image; what lies after it is read by its position.
    """

    def __init__(self, parts, called='tracks'):
        """`parts` is a list of (first block, BlockSource), `called` what they
        are, for people."""
        self.called = called
        self.parts = sorted(parts, key=lambda part: part[0])

    @property
    def layout(self):
        return '%s, in %d %s' % (self.parts[0][1].layout, len(self.parts), self.called)

    def _read(self, pos, size):
        out, end = [], pos + size
        for i, (first, source) in enumerate(self.parts):
            start = first * BLOCK
            stop = end if i + 1 == len(self.parts) else min(end, self.parts[i + 1][0] * BLOCK)
            if pos >= stop:
                continue
            if pos < start:                     # before the first part
                break
            data = source.read(pos - start, stop - pos)
            out.append(data)
            pos += len(data)
            if pos < stop:                      # zeros here would pass for file data
                break
        return b''.join(out)

    def close(self):
        for _, source in self.parts:
            source.close()


def open_span(parts, called='tracks'):
    """The SpanSource of `parts`, a list of (first block, function that opens
    what lies there).  When one of them fails, those opened are closed again."""
    opened = []
    try:
        for first, opener in parts:
            opened.append((first, opener()))
    except BaseException:
        for _, source in opened:
            source.close()
        raise
    return SpanSource(opened, called)
