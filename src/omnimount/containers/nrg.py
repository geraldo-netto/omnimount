# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Nero: one .nrg file holding the sectors, then a list of chunks describing
the tracks, then a footer saying where the chunks start.

Layout as read by libmirage (all numbers big-endian):

    footer   "NER5" + 64-bit offset in the last 12 bytes (new files), or
             "NERO" + 32-bit offset in the last 8 (old files)
    chunk    4-letter name, 32-bit length, payload
    DAOX     disc-at-once: 22-byte header (first track number at 20), then per
             track 42 bytes: sector size at 12, mode at 14, and at 18 the
             64-bit file offsets of the pregap, the track proper and its end
    DAOI     the same in old files: 30 bytes per track, 32-bit offsets
    ETN2     track-at-once: per track 32 bytes: 64-bit offset and size, mode
             at 19, start block at 20
    ETNF     the same in old files: 20 bytes: 32-bit offset and size, mode at
             11, start block at 12
"""

import os
import struct

from ..api import ContainerFormat, ImageError
from .sectorimage import SectorContainer
from .sectors import SectorTrack, session_gap, user_data_offset

# mode code -> (name, sector size without subchannel data, bytes of subchannel data)
MODES = {
    0x00: ('MODE1', 2048, 0),
    0x02: ('MODE2 FORM1', 2048, 0),
    0x03: ('MODE2', 2336, 0),
    0x05: ('MODE1', 2352, 0),
    0x06: ('MODE2', 2352, 0),
    0x07: ('AUDIO', 2352, 0),
    0x0F: ('MODE1', 2352, 96),
    0x10: ('AUDIO', 2352, 96),
    0x11: ('MODE2', 2352, 96),
}


def _chunks_offset(f, size):
    """Where the chunks start, read from the footer; None if there is none."""
    if size >= 12:
        f.seek(size - 12)
        footer = f.read(12)
        if footer[:4] == b'NER5':
            return struct.unpack('>Q', footer[4:])[0]
        if footer[4:8] == b'NERO':
            return struct.unpack('>I', footer[8:])[0]
    return None


class NeroFormat(ContainerFormat):
    name = 'Nero'
    suffixes = ('.nrg',)

    def claim(self, path):
        if not path.lower().endswith('.nrg'):
            return None
        try:
            with open(path, 'rb') as f:
                return path if _chunks_offset(f, os.fstat(f.fileno()).st_size) is not None \
                    else None
        except OSError:
            return None

    def open(self, path):
        try:
            with open(path, 'rb') as f:
                size = os.fstat(f.fileno()).st_size
                start = _chunks_offset(f, size)
                if start is None or start > size:
                    raise ImageError('%s is not a Nero image' % os.path.basename(path))
                f.seek(start)
                chunks = f.read(min(size - start, 1 << 20))
        except OSError as e:
            raise ImageError('cannot open %s: %s' % (path, e.strerror))
        try:
            tracks = self._tracks(path, chunks)
        except struct.error:
            raise ImageError('%s is damaged' % os.path.basename(path))
        if not tracks:
            raise ImageError('%s lists no tracks' % os.path.basename(path))
        return SectorContainer(path, tracks)

    def _tracks(self, path, chunks):
        tracks = []
        session = 0

        def add(mode, stride, offset, length, address):
            name, main_size, subchannel = MODES.get(mode, ('AUDIO', 2352, 0))
            stride = stride or main_size + subchannel
            data_offset = user_data_offset(name, main_size)
            tracks.append(SectorTrack(
                number=len(tracks) + 1, kind='%s/%d' % (name, stride),
                is_data=data_offset is not None, file=path, address=address, sector_size=stride,
                data_offset=data_offset, offset=offset, blocks=length // stride,
                session=session))

        at = 0
        while at + 8 <= len(chunks):
            name, length = struct.unpack_from('>4sI', chunks, at)
            body = chunks[at + 8:at + 8 + length]
            at += 8 + length
            if name == b'END!':
                break
            if name in (b'DAOX', b'DAOI'):
                session += 1                    # each has a chunk of its own
                step, offsets = (42, '>QQQ') if name == b'DAOX' else (30, '>III')
                first = None        # (offset, address) of the session's first track
                for p in range(22, len(body) - step + 1, step):
                    sector_size, mode = struct.unpack_from('>HB', body, p + 12)
                    _, start, end = struct.unpack_from(offsets, body, p + 18)
                    if first is None:
                        first = start, 0 if not tracks else tracks[-1].address + \
                            tracks[-1].blocks + session_gap(session - 1)
                    # The file goes on from track to track as the disc does.
                    address = first[1] + (start - first[0]) // (sector_size or 2352)
                    add(mode, sector_size, start, end - start, address)
            elif name in (b'ETN2', b'ETNF'):
                session += 1
                step, sizes, mode_at = (32, '>QQ', 19) if name == b'ETN2' else (20, '>II', 11)
                for p in range(0, len(body) - step + 1, step):
                    offset, size = struct.unpack_from(sizes, body, p)
                    mode, address = struct.unpack_from('>BI', body, p + mode_at)
                    add(mode, 0, offset, size, address)
        return tracks
