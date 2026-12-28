# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Dreamcast GD-ROM dumps: a .gdi text index naming one file per track.

    3                               number of tracks
    1 0     4 2352 track01.bin 0    track, start block, 4 = data / 0 = audio,
    2 600   0 2352 track02.raw 0    sector size, file, offset in the file
    3 45000 4 2352 track03.bin 0

Blocks 0 to 44999 are an ordinary CD area with little of interest.  The game
is in the high-density area from block 45000 on.  Its filesystem starts in
the first data track there, but the files are usually in the last one, with
audio tracks in between, so that area is read as one source spanning all of
its data tracks.
"""

import os
import re
from functools import partial

from ..api import ImageError
from .indexed import IndexFormat, find_data_file, names_in, peek_text, read_text
from .sectorimage import SectorContainer
from .sectors import SectorTrack, user_data_offset
from .spans import open_span

HIGH_DENSITY = 45000


class HighDensityArea:
    """For a Container that holds a GD-ROM, of whatever format: put before
    the class that opens its tracks one by one."""

    def _high_density(self):
        return [t for t in self.tracks if t.is_data and t.address >= HIGH_DENSITY]

    def main_tracks(self):
        return self._high_density()[:1] or super().main_tracks()

    def open_track(self, track):
        area = self._high_density()
        if len(area) < 2 or track != area[0]:
            return super().open_track(track)
        opener = super().open_track
        return open_span([(t.address - track.address, partial(opener, t)) for t in area])


class GdRom(HighDensityArea, SectorContainer):
    pass


class GdiFormat(IndexFormat):
    name = 'GD-ROM'
    index_suffix = '.gdi'
    data_suffixes = ('.bin', '.raw', '.iso')

    def is_index(self, path):
        if not path.lower().endswith(self.index_suffix):
            return False
        try:                                    # the first line is the number of tracks
            return int(peek_text(path, 64).split('\n', 1)[0]) > 0
        except ValueError:
            return False

    def indexes_near(self, path):
        # Track files are called track01.bin and so on, whatever the index is
        # called.  A folder can hold many, of which most are ruled out by not
        # having the name in them; looking for all the files they list takes longer.
        folder, base = os.path.split(path)
        near = sorted(os.path.join(folder, name) for lower, name in names_in(folder)
                      if lower.endswith(self.index_suffix))
        if len(near) < 2 or not all(' ' <= char <= '~' for char in base):
            return near                 # the text may be in another encoding than the name
        return [index for index in near if base.lower() in peek_text(index, 1 << 20).lower()]

    def parse(self, path):
        tracks = []
        for line in read_text(path).splitlines()[1:]:
            m = re.match(r'\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(?:"([^"]*)"|(\S+))\s+(\d+)', line)
            if not m:
                continue
            number, address, control, sector_size = (int(m.group(i)) for i in range(1, 5))
            is_data = bool(control & 4)
            tracks.append(SectorTrack(
                number=number, kind='MODE1/%d' % sector_size if is_data else 'AUDIO',
                is_data=is_data, file=find_data_file(path, m.group(5) or m.group(6) or ''),
                address=address, sector_size=sector_size,
                data_offset=user_data_offset('MODE1' if is_data else 'AUDIO', sector_size),
                offset=int(m.group(7)), blocks=None, session=1))
        if not tracks:
            raise ImageError('%s lists no tracks' % os.path.basename(path))
        return GdRom(path, tracks)
