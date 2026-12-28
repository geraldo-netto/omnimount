# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""MAME's CHD ("compressed hunks of data"): one .chd file holding a CD, a
GD-ROM or a DVD, cut into hunks of equal size that are compressed one by one.

Layout as read by MAME (chd.cpp, chdcodec.cpp, cdrom.cpp; version 5, all
numbers big-endian):

    header, 124 bytes   "MComprHD", header length, version at 12, up to four
                        codec names at 16, size of the data at 32, offsets of
                        the map (40) and of the metadata (48), bytes per hunk
                        (56) and per unit (60), SHA-1 of a parent at 104
    map                 for each hunk how it is stored (with one of the four
                        codecs, as it is, or as a copy of another hunk), where
                        and in how many bytes.  With codecs the map is itself
                        compressed; without, it is the place of each hunk
    metadata            a chain of entries: 4-letter tag, a byte of flags,
                        24-bit length, 64-bit offset of the next, the text
    CHT2, CHTR, CHGD    one entry per track: "TRACK:1 TYPE:MODE1_RAW
                        SUBTYPE:NONE FRAMES:1234 PREGAP:0 PGTYPE:MODE1
                        PGSUB:RW POSTGAP:0"; a GD-ROM has "PAD:0" as well
    DVD                 the image is a DVD: 2048-byte sectors and nothing else

A CD is stored as frames of 2448 bytes: a sector of up to 2352 bytes, then 96
of subchannel data.  The tracks follow each other, each padded to a multiple
of four frames.  The CD codecs compress the sectors of a hunk apart from the
subchannel data, and leave out the sync pattern and error correction of the
sectors where these can be worked out again; as only user data is read here,
they are left out for good.

Older versions of the format and images that depend on a parent are not read.
"""

import os
import re
import struct

from ..api import BLOCK, Container, ContainerFormat, ImageError, Track
from .chdfile import FRAME, MAGIC, SECTOR, Chd
from .gdi import HighDensityArea
from .sectors import SYNC, BoundedSource, header_data_offset, user_data_offset

PADDING = 4             # tracks start at a multiple of this many frames

# track type -> (mode, bytes stored per sector)
TYPES = {
    'MODE1': ('MODE1', 2048), 'MODE1/2048': ('MODE1', 2048),
    'MODE1_RAW': ('MODE1', 2352), 'MODE1/2352': ('MODE1', 2352),
    'MODE2': ('MODE2', 2336), 'MODE2/2336': ('MODE2', 2336), 'MODE2_FORM_MIX': ('MODE2', 2336),
    'MODE2_FORM1': ('MODE2', 2048), 'MODE2/2048': ('MODE2', 2048),
    'MODE2_FORM2': ('MODE2', 2324), 'MODE2/2324': ('MODE2', 2324),
    'MODE2_RAW': ('MODE2', 2352), 'MODE2/2352': ('MODE2', 2352), 'CDI/2352': ('MODE2', 2352),
    'AUDIO': ('AUDIO', 2352), 'CDG': ('AUDIO', 2352),
}
TRACK_TAGS = (b'CHTR', b'CHT2', b'CHGT', b'CHGD')
GDROM_TAGS = (b'CHGT', b'CHGD')
TRACK_TEXT = re.compile(r'TRACK:(\d+) TYPE:(\S+) SUBTYPE:\S+ FRAMES:(\d+)(?: PAD:\d+)?'
                        r'(?: PREGAP:(\d+) PGTYPE:(\S+) PGSUB:\S+ POSTGAP:(\d+))?')


class ChdTrack(Track):
    """A track stored in the hunks of a CHD image."""

    FIELDS = Track.FIELDS + (
        'first',          # int: the unit of the image that holds the track's first block
        'blocks',         # int: length in blocks
        'sector_size',    # int: bytes stored of each sector
        'data_offset',    # int: where the user data starts in them; None: there is none
    )


class ChdSource(BoundedSource):
    """The user data of one track, picked out of the hunks."""

    def __init__(self, chd, track, data_offset):
        self.chd = chd
        self.first = track.first
        # Not more than the image has, whatever the list of tracks says.
        there = chd.hunk_count * chd.per_hunk - track.first
        self.length = max(0, min(track.blocks, there)) * BLOCK
        self.sector_size = track.sector_size
        self.data_offset = data_offset
        self.per_hunk = chd.per_hunk
        chd.users += 1

    @property
    def layout(self):
        return ('%d bytes/sector, user data at +%d, in hunks of %d sectors'
                % (self.sector_size, self.data_offset, self.per_hunk))

    def _read(self, pos, size):
        block, within = divmod(pos, BLOCK)
        unit = self.first + block
        end = unit + (within + size + BLOCK - 1) // BLOCK
        per_hunk, skip, pieces = self.per_hunk, self.data_offset, []
        while unit < end:
            number, index = divmod(unit, per_hunk)
            take = min(per_hunk - index, end - unit)
            data, step = self.chd.hunk(number)
            if step == BLOCK:
                pieces.append(data[index * BLOCK:(index + take) * BLOCK])
            else:
                view = memoryview(data)
                for start in range(index * step + skip, (index + take) * step, step):
                    pieces.append(view[start:start + BLOCK])
            unit += take
        return b''.join(pieces)[within:within + size]

    def close(self):
        if self.chd is not None:
            self.chd.close()
            self.chd = None


class ChdImage(Container):

    def __init__(self, path, tracks):
        self.path = path
        self.tracks = tracks
        self._chd = None

    def _shared(self):
        if self._chd is None or self._chd.fd is None:
            self._chd = Chd(self.path)
        return self._chd

    def open_track(self, track):
        if track.data_offset is None:
            raise ImageError('track %d is %s, not a data track' % (track.number, track.kind))
        chd = self._shared()
        source = ChdSource(chd, track, track.data_offset)
        try:
            chd.hunk_map()
            if track.sector_size == SECTOR and source.length:
                # The sector header knows better than the track list whether the
                # user data starts after 16 bytes (mode 1) or 24 (mode 2 XA).
                data, step = chd.hunk(track.first // chd.per_hunk)
                at = track.first % chd.per_hunk * step
                head = data[at:at + 16]
                if head[:12] == bytes(12):          # the codecs leave the sync pattern out
                    head = SYNC + head[12:]
                source.data_offset = header_data_offset(head) or track.data_offset
        except OSError as e:
            source.close()
            raise ImageError('cannot read %s: %s' % (self.path, e.strerror))
        return source


class ChdGdRom(HighDensityArea, ChdImage):
    pass


class ChdFormat(ContainerFormat):
    name = 'CHD'
    suffixes = ('.chd',)

    def claim(self, path):
        # A CHD may as well hold a hard disk or a laserdisc, which are left
        # alone: only those cut into CD frames or DVD sectors are taken, and
        # those too old to tell, so that opening them says what to do.
        if not path.lower().endswith(self.suffixes):
            return None
        try:
            with open(path, 'rb') as f:
                head = f.read(64)
        except OSError:
            return None
        if head[:8] != MAGIC or len(head) < 16:
            return None
        if struct.unpack_from('>I', head, 12)[0] == 5:
            if len(head) < 64 or struct.unpack_from('>I', head, 60)[0] not in (FRAME, BLOCK):
                return None
        return path

    def open(self, path):
        chd = Chd(path)
        chd.users = 1
        try:
            entries = chd.metadata()
        finally:
            chd.close()
        name = os.path.basename(path)
        tags = [tag for tag, _ in entries]
        if b'DVD ' in tags:
            if chd.unit_bytes != BLOCK:
                raise ImageError('%s is damaged' % name)
            return ChdImage(path, [ChdTrack(
                number=1, kind='DVD', is_data=True, file=path, address=0, first=0,
                blocks=chd.size // BLOCK, sector_size=BLOCK, data_offset=0)])
        listed = [text for tag, text in entries if tag in TRACK_TAGS]
        if not listed:
            raise ImageError('%s lists no tracks: it holds something else than a CD or a DVD, '
                             'or lists them in a form that is no longer in use' % name)
        if chd.unit_bytes != FRAME:
            raise ImageError('%s is damaged' % name)
        tracks = self._tracks(path, listed)
        gdrom = any(tag in GDROM_TAGS for tag in tags)
        return (ChdGdRom if gdrom else ChdImage)(path, tracks)

    def _tracks(self, path, listed):
        found = {}
        for text in listed:
            m = TRACK_TEXT.match(text.split(b'\0', 1)[0].decode('ascii', 'replace'))
            if not m or m.group(2) not in TYPES:
                raise ImageError('%s lists a track that makes no sense' % os.path.basename(path))
            found[int(m.group(1))] = m
        tracks = []
        frame = address = 0         # where the next track is in the image, and on the disc
        for number in sorted(found):
            m = found[number]
            mode, sector_size = TYPES[m.group(2)]
            data_offset = user_data_offset(mode, sector_size)
            frames, pregap, postgap = (int(m.group(i) or 0) for i in (3, 4, 6))
            # The pregap is among the track's frames only where its type says
            # so with a "V"; either way the track proper comes after it.
            stored = pregap if (m.group(5) or '').startswith('V') else 0
            tracks.append(ChdTrack(
                number=number, is_data=data_offset is not None, file=path,
                kind=mode if mode == 'AUDIO' else '%s/%d' % (mode, sector_size),
                address=address + pregap, first=frame + stored, blocks=max(frames - stored, 0),
                sector_size=sector_size, data_offset=data_offset))
            address += frames + postgap + (pregap - stored)
            frame += -(-frames // PADDING) * PADDING
        return tracks
