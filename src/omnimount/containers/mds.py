# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Alcohol 120%: a binary .mds index beside an .mdf of sectors.

Layout as read by libmirage (all numbers little-endian):

    header, 88 bytes         "MEDIA DESCRIPTOR", ..., kind of disc at 18, number
                             of sessions at 20, offset of the session blocks at 80
    session block, 24 bytes  ..., number of track blocks at 10, their offset at 20
    track block, 80 bytes    mode at 0, subchannel at 1, point at 4, offset of the
                             extra block at 12 (for a DVD there is none, and this
                             is the length), sector size at 16, start sector
                             at 36, start offset in the data file at 40, number
                             of files at 48, offset of the footer at 52
    extra block, 8 bytes     pregap, length in sectors
    footer, 16 bytes         offset of the file name, whether it is UTF-16
"""

import os
import struct

from ..api import ImageError
from .indexed import IndexFormat, find_data_file
from .sectors import SectorTrack, user_data_offset

SIGNATURE = b'MEDIA DESCRIPTOR'
KINDS = {1: 'AUDIO', 2: 'MODE1', 4: 'MODE2 FORM1', 5: 'MODE2 FORM2'}   # others: MODE2
DVD = 0x10              # set in the kind of disc: 0x10 DVD-ROM, 0x12 DVD-R; CDs are 0 to 2
SUBCHANNEL = 8          # value of the subchannel field: 96 bytes follow each sector


class MdsFormat(IndexFormat):
    name = 'Alcohol 120%'
    index_suffix = '.mds'
    data_suffixes = ('.mdf',)

    def is_index(self, path):
        if not path.lower().endswith(self.index_suffix):
            return False
        try:
            with open(path, 'rb') as f:
                return f.read(16) == SIGNATURE
        except OSError:
            return False

    def parse(self, path):
        try:
            with open(path, 'rb') as f:
                index = f.read(1 << 20)
        except OSError as e:
            raise ImageError('cannot open %s: %s' % (path, e.strerror))
        if index[:16] != SIGNATURE:
            raise ImageError('%s is not an Alcohol 120%% index' % os.path.basename(path))
        try:
            tracks = self._tracks(path, index)
        except (struct.error, IndexError, ValueError):
            raise ImageError('%s is damaged' % os.path.basename(path))
        if not tracks:
            raise ImageError('%s lists no tracks' % os.path.basename(path))
        return tracks

    def _tracks(self, path, index):
        medium, sessions = struct.unpack_from('<HH', index, 18)
        session_blocks, = struct.unpack_from('<I', index, 80)
        tracks = []
        for s in range(sessions):
            count, = struct.unpack_from('<B', index, session_blocks + 24 * s + 10)
            blocks, = struct.unpack_from('<I', index, session_blocks + 24 * s + 20)
            for at in range(blocks, blocks + 80 * count, 80):
                mode, subchannel, _, _, point = struct.unpack_from('<5B', index, at)
                if not 1 <= point <= 99:
                    continue                    # lead-in entries, not tracks
                extra, sector_size = struct.unpack_from('<IH', index, at + 12)
                start_sector, start_offset, files, footer = \
                    struct.unpack_from('<IQII', index, at + 36)
                # The one track of a DVD is all there is: up to the end of the file.
                length = None if medium & DVD or not extra else \
                    struct.unpack_from('<I', index, extra + 4)[0]
                kind = KINDS.get(mode & 7, 'MODE2')     # 0xA9 audio, 0xAA mode 1 ...
                main_size = sector_size - (96 if subchannel == SUBCHANNEL else 0)
                data_offset = user_data_offset(kind, main_size)
                tracks.append(SectorTrack(
                    number=point,
                    kind='%s/%d' % (kind, sector_size),
                    is_data=data_offset is not None,
                    file=self._data_file(path, index, footer) if files else path,
                    address=start_sector, sector_size=sector_size,
                    data_offset=data_offset,
                    offset=start_offset, blocks=length))
        return tracks

    def _data_file(self, path, index, footer):
        name_at, wide = struct.unpack_from('<II', index, footer)
        if wide:
            end = name_at
            while index[end:end + 2] not in (b'\0\0', b''):
                end += 2
            name = index[name_at:end].decode('utf-16-le', 'replace')
        else:
            name = index[name_at:index.index(b'\0', name_at)].decode('latin-1')
        if name.startswith('*.'):               # "the file beside me with this suffix"
            name = os.path.splitext(os.path.basename(path))[0] + name[1:]
        return find_data_file(path, name)
