# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Cue sheets: a text file naming one or more data files and the tracks in them.

A sheet can also describe a Dreamcast GD-ROM, as those from Redump do.  The
comment "REM HIGH-DENSITY AREA" then stands before the tracks that lie on the
disc from block 45000 on, and the disc is read as gdi.py explains.  Another
comment, "REM SESSION 02", stands before the tracks of a further session.
"""

import os
import re
from collections import OrderedDict

from ..api import ImageError
from .gdi import HIGH_DENSITY, GdRom
from .indexed import IndexFormat, find_data_file, frames, read_text
from .sectorimage import SectorContainer
from .sectors import SectorTrack, session_gap, user_data_offset

# Without quotes a name goes on up to the word for the file's type, if there is one.
FILE = re.compile(r'\s*FILE\s+(?:"([^"]*)"|(\S.*?)'
                  r'(?:\s+(?:BINARY|MOTOROLA|AIFF|WAVE|MP3|FLAC)\b.*|\s+\w+)?\s*$)', re.I)
MODE = re.compile(r'(MODE1|MODE2|CDI)/(2048|2324|2336|2352|2448)$')


def _sector_layout(mode):
    """(bytes per sector in the file, offset of the user data) for the mode of
    a TRACK; None for the latter when there is none, as in audio.
    2448 is 2352 with 96 bytes of subchannel data."""
    m = MODE.match(mode)
    if not m:
        return (2448 if mode == 'CDG' else 2352), None
    size = int(m.group(2))
    return size, user_data_offset('MODE2' if m.group(1) == 'CDI' else mode, size)


class _Entry:
    """A TRACK being read from the cue sheet."""

    def __init__(self, number, mode, path, high_density, session):
        self.number, self.mode, self.path = number, mode, path
        self.high_density = high_density    # in that area of a GD-ROM
        self.session = session
        self.sector_size, self.data_offset = _sector_layout(mode)
        self.indexes = {}
        self.pregap = 0
        self.start = 0            # byte offset where the track's part of the file begins
        self.offset = 0
        self.address = 0
        self.blocks = None


class CueSheetFormat(IndexFormat):
    name = 'cue sheet'
    index_suffix = '.cue'

    def parse(self, path):
        return self._read(path)[0]

    def open(self, path):
        tracks, is_gdrom = self._read(path)
        return (GdRom if is_gdrom else SectorContainer)(path, tracks)

    def _read(self, path):
        """The tracks a sheet describes, and whether it says the disc is a GD-ROM."""
        entries, cur_file, cur = [], None, None
        high_density, session = False, 1
        for line in read_text(path).splitlines():
            if re.match(r'\s*REM\s+HIGH\s*-?\s*DENSITY\s+AREA\s*$', line, re.I):
                high_density = True
                continue
            m = re.match(r'\s*REM\s+SESSION\s+(\d+)\s*$', line, re.I)
            if m:
                session = int(m.group(1))
                continue
            m = FILE.match(line)
            if m:
                cur_file = find_data_file(path, m.group(1) or m.group(2) or '')
                continue
            m = re.match(r'\s*TRACK\s+(\d+)\s+(\S+)', line, re.I)
            if m:
                if cur_file is None:
                    raise ImageError('cue sheet has a TRACK before any FILE')
                cur = _Entry(int(m.group(1)), m.group(2).upper(), cur_file, high_density,
                             session)
                entries.append(cur)
                continue
            m = re.match(r'\s*(INDEX\s+(\d+)|PREGAP)\s+(\d+):(\d+):(\d+)', line, re.I)
            if m and cur is not None:
                position = frames(m.group(3), m.group(4), m.group(5))
                if m.group(2) is None:
                    cur.pregap = position
                else:
                    cur.indexes[int(m.group(2))] = position
        if not entries:
            raise ImageError('cue sheet lists no tracks')

        # A cue gives positions in frames; turn them into byte offsets, allowing
        # for tracks with different sector sizes sharing one file.
        disc_address = 0
        in_high_density, session = False, entries[0].session
        by_file = OrderedDict()         # in the order the files come on the disc
        for e in entries:
            by_file.setdefault(e.path, []).append(e)
        for data_file, group in by_file.items():
            try:
                file_size = os.path.getsize(data_file)
            except OSError as e:
                if high_density and group[0].path != entries[-1].path:
                    # Files on a GD-ROM are found by the length of what lies before them.
                    raise ImageError('cannot open %s: %s' % (data_file, e.strerror))
                file_size = 0
            pos_bytes = pos_frames = 0
            prev = None
            for e in group:
                first = min(e.indexes.values()) if e.indexes else 0
                index1 = e.indexes.get(1, first)
                size = prev.sector_size if prev else e.sector_size
                pos_bytes += (first - pos_frames) * size
                pos_frames = first
                e.start = pos_bytes
                e.offset = pos_bytes + (index1 - first) * e.sector_size
                if e.high_density and not in_high_density:
                    in_high_density = True
                    # Positions count from the start of the file, which is not
                    # where the area starts if the file holds earlier tracks too.
                    disc_address = HIGH_DENSITY - (first if prev else 0)
                if e.session != session:
                    # What of the pregap is in the file, or stated, counts by itself.
                    disc_address += max(0, session_gap(session) - (index1 - first) - e.pregap)
                    session = e.session
                if prev:
                    prev.blocks = max(0, e.start - prev.offset) // prev.sector_size
                disc_address += e.pregap
                e.address = disc_address + index1
                prev = e
            tail = max(0, file_size - pos_bytes) // (prev.sector_size if prev else 2352)
            disc_address += pos_frames + tail

        tracks = [SectorTrack(number=e.number, kind=e.mode, is_data=e.data_offset is not None,
                              file=e.path, address=e.address, sector_size=e.sector_size,
                              data_offset=e.data_offset, offset=e.offset, blocks=e.blocks,
                              session=e.session)
                  for e in entries]
        return tracks, high_density
