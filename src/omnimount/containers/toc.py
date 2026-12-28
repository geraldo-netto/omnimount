# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""cdrdao: a .toc text file describing each track and the data file it is in.

    CD_ROM
    TRACK MODE1_RAW
    DATAFILE "image.bin" 03:20:15
    TRACK AUDIO
    SILENCE 00:02:00
    FILE "image.bin" 0 04:10:20
    START 00:02:00

A track is a sequence of pieces: stretches of a data file (DATAFILE, FILE)
and stretches that exist only on the disc (ZERO, SILENCE, PREGAP).  START
says how far into those pieces the track proper begins.
"""

import os
import re

from ..api import ImageError
from .indexed import IndexFormat, find_data_file, frames, peek_text, read_text
from .sectorimage import SectorContainer
from .sectors import SectorTrack, user_data_offset

HEADER = re.compile(r'^\s*(CD_DA|CD_ROM_XA|CD_ROM|CD_I)\b', re.M)
MSF = r'(\d+):(\d+):(\d+)'

# TRACK mode -> bytes per sector in the file
MODES = {
    'AUDIO': 2352, 'MODE1': 2048, 'MODE1_RAW': 2352, 'MODE2': 2336, 'MODE2_FORM1': 2048,
    'MODE2_FORM2': 2324, 'MODE2_FORM_MIX': 2336, 'MODE2_RAW': 2352,
}


def _without_comment(line):
    """Drop a trailing // comment, minding that file names are quoted."""
    quoted = False
    for i, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif not quoted and line.startswith('//', i):
            return line[:i]
    return line


class _Entry:
    """A TRACK being read from the index."""

    def __init__(self, mode, subchannel):
        self.mode = mode
        self.data_offset = user_data_offset(mode, MODES[mode])
        self.stride = MODES[mode] + (96 if subchannel else 0)
        self.pieces = []        # (file or None, byte offset, length in sectors or None)
        self.start = 0          # sectors from the first piece to the track proper

    def length(self):
        return sum(self._sectors(piece) for piece in self.pieces)

    def _sectors(self, piece):
        data_file, offset, length = piece
        if length is None:      # the rest of the file
            try:
                length = max(0, os.path.getsize(data_file) - offset) // self.stride
            except OSError:
                length = 0
        return length

    def locate(self):
        """(file, byte offset, sectors or None) of the track proper, or None."""
        position = 0
        for piece in self.pieces:
            data_file, offset, length = piece
            sectors = self._sectors(piece)
            if data_file and (length is None or self.start < position + sectors):
                skip = max(0, self.start - position)
                return (data_file, offset + skip * self.stride,
                        None if length is None else length - skip)
            position += sectors
        return None


class CdrdaoFormat(IndexFormat):
    name = 'cdrdao'
    index_suffix = '.toc'

    def is_index(self, path):
        # Other programs use .toc as well, for unrelated files.
        if not path.lower().endswith(self.index_suffix):
            return False
        return bool(HEADER.search(peek_text(path, 1 << 16)))

    def parse(self, path):
        entries, cur = [], None
        used = {}               # data file -> bytes taken by the tracks so far
        for line in read_text(path).splitlines():
            line = _without_comment(line)
            m = re.match(r'\s*TRACK\s+(\w+)\s*(RW_RAW|RW)?', line)
            if m:
                if m.group(1) not in MODES:
                    raise ImageError('%s: unknown track mode %s'
                                     % (os.path.basename(path), m.group(1)))
                cur = _Entry(m.group(1), m.group(2))
                entries.append(cur)
                continue
            if cur is None:
                continue
            m = re.match(r'\s*DATAFILE\s*"(.+)"\s*(?:#(\d+))?\s*(?:%s)?' % MSF, line) or \
                re.match(r'\s*(?:AUDIO)?FILE\s*"(.+)"\s*(?:#(\d+))?\s*(?:\d+:\d+:\d+|\d+)'
                         r'\s*(?:%s)?' % MSF, line)
            if m:
                data_file = find_data_file(path, m.group(1))
                length = frames(*m.group(3, 4, 5)) if m.group(3) else None
                # Without an explicit offset, tracks sharing a file follow each other in it.
                offset = int(m.group(2)) if m.group(2) else used.get(data_file, 0)
                cur.pieces.append((data_file, offset, length))
                if length is not None:
                    used[data_file] = offset + length * cur.stride
                continue
            m = re.match(r'\s*(ZERO|SILENCE|PREGAP)\s+%s' % MSF, line)
            if m:
                cur.pieces.append((None, 0, frames(*m.group(2, 3, 4))))
                if m.group(1) == 'PREGAP':
                    cur.start = cur.length()
                continue
            m = re.match(r'\s*START(?:\s+%s)?' % MSF, line)
            if m:
                cur.start = frames(*m.group(1, 2, 3)) if m.group(1) else cur.length()
        if not entries:
            raise ImageError('%s lists no tracks' % os.path.basename(path))

        tracks, disc_address = [], 0
        for number, e in enumerate(entries, 1):
            found = e.locate()
            has_data = e.data_offset is not None and found is not None
            data_file, offset, blocks = found or (path, 0, 0)
            tracks.append(SectorTrack(
                number=number, kind=e.mode, is_data=has_data, file=data_file,
                address=disc_address + e.start, sector_size=e.stride,
                data_offset=e.data_offset if has_data else None,
                offset=offset, blocks=blocks, session=1))      # a .toc has just one
            disc_address += e.length()
        return SectorContainer(path, tracks)
