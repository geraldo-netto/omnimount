# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""The Container of every format whose data files are uncompressed."""

import os
from functools import partial

from ..api import BlockSource, Container, ImageError
from .sectors import SectorFileSource, header_data_offset, open_readonly, read_at
from .spans import open_span


class LaterSession(BlockSource):
    """A track that was added to a disc along with the sessions before it."""

    def __init__(self, source, earlier):
        self.source, self.earlier = source, earlier

    @property
    def layout(self):
        return self.source.layout

    def read(self, pos, size):
        return self.source.read(pos, size)

    def close(self):
        self.source.close()
        self.earlier.close()


class SectorContainer(Container):
    """An image whose tracks are all SectorTracks, whatever index describes them.

    When a disc is added to in a further session, the filesystem written with
    it lists the files that are to be seen from then on, old and new.  So it is
    the last session that is mounted, as Linux does with the disc itself, and
    a track gives access to the sessions before its own."""

    def __init__(self, path, tracks):
        self.path = path
        self.tracks = tracks

    def main_tracks(self):
        first = {}                  # session -> its first data track
        for track in self.tracks:
            if track.is_data:
                first.setdefault(track.session, track)
        return [first[session] for session in sorted(first, reverse=True)]

    def open_track(self, track):
        source = self._open_alone(track)
        before = [t for t in self.tracks if t.is_data and t.session < track.session]
        if not before:
            return source
        try:
            return LaterSession(source, open_span(
                [(t.address, partial(self._open_alone, t)) for t in before]))
        except ImageError:          # then its own files are what can be had
            return source

    def _open_alone(self, track):
        if track.data_offset is None:
            raise ImageError('track %d is %s, not a data track' % (track.number, track.kind))
        fd = open_readonly(track.file)
        data_offset = track.data_offset
        try:
            if track.sector_size >= 2352:
                # The sector header knows better than any index whether the user
                # data starts after 16 bytes (mode 1) or 24 (mode 2 XA).
                data_offset = header_data_offset(read_at(fd, 16, track.offset)) or data_offset
        except OSError as e:
            os.close(fd)
            raise ImageError('cannot read %s: %s' % (track.file, e.strerror))
        return SectorFileSource(fd, track.offset, track.sector_size, data_offset, track.blocks)
