# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Tracks stored as a plain run of fixed-size sectors in a file.

Shared by every format whose data file is uncompressed (.bin, .img, .iso):
they differ only in how they find out the sector size and where a track starts.
"""

import errno
import os
from abc import abstractmethod

from ..api import BLOCK, BlockSource, ImageError, Track

FARTHEST = (1 << 63) - 1                  # the largest position in a file
LARGEST_SECTOR = 2352 + 96                # with all its subchannel data
SYNC = b'\x00' + b'\xff' * 10 + b'\x00'   # start of every raw data sector


class SectorTrack(Track):
    """A track stored as fixed-size sectors in a file."""

    FIELDS = Track.FIELDS + (
        'sector_size',    # int: bytes per sector in the file, subchannel data included
        'data_offset',    # int: where the user data starts in a sector; None: there is none
        'offset',         # int: byte offset of the track's first sector in the file
        'blocks',         # int: length in sectors; None: up to the end of the file
        'session',        # int: the session it was written in
    )

    def check(self):
        """Raise ImageError unless blocks of user data can be read from it."""
        if self.data_offset is None:
            raise ImageError('track %d is %s, not a data track' % (self.number, self.kind))
        if not self.data_offset + BLOCK <= self.sector_size <= LARGEST_SECTOR:
            raise ImageError('track %d has sectors of %d bytes, as no disc does'
                             % (self.number, self.sector_size))


def user_data_offset(mode, size):
    """Where the user data starts in a sector of `size` bytes when no sector
    header says otherwise, or None when there is none in blocks of 2048 bytes.
    `mode` is "AUDIO", or begins with "MODE1" or "MODE2".  The one place that
    knows this, however a format spells its modes."""
    if mode == 'AUDIO' or size == 2324:     # 2324: mode 2 form 2, for sound and video
        return None
    if size >= 2352:                        # with subchannel data after it or without
        return 16 if mode.startswith('MODE1') else 24
    return 8 if size == 2336 else 0


def session_gap(session):
    """How many blocks lie on a disc between the end of a session and the first
    track of the next: a lead-out of a minute and a half after the first
    session and of half a minute after others, a lead-in of a minute, and a
    pregap of two seconds.  An image does not hold these."""
    return (6750 if session == 1 else 2250) + 4500 + 150


def open_readonly(path):
    try:
        return os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError as e:
        raise ImageError('cannot open %s: %s' % (path, e.strerror))


def read_at(fd, size, offset):
    """os.pread(), but there is just nothing where no file can reach: a damaged
    index may put a track before the start of the file, or further out than the
    system can count."""
    return os.pread(fd, size, offset) if 0 <= offset <= FARTHEST - size else b''


def header_data_offset(head):
    """Where the user data starts in a raw sector that begins with `head`: 16
    for mode 1, 24 for mode 2 (XA), None when that is no sector header."""
    if len(head) >= 16 and head[:12] == SYNC and head[15] in (1, 2):
        return 24 if head[15] == 2 else 16
    return None


def detect_layout(fd, offset=0):
    """Guess (bytes per sector, user data offset) from the contents, or None.

    Raw sectors announce themselves with a sync pattern, and the next one tells
    whether 96 bytes of subchannel data follow each.  Without any, the only
    clue is the signature of an ISO 9660 or High Sierra volume, which sits in
    sector 16 wherever each sector size would put it.
    """
    head = read_at(fd, 16, offset)
    if len(head) == 16 and head[:12] == SYNC:
        sector_size = 2352                  # also when there is no second sector
        if read_at(fd, 12, offset + 2352) != SYNC and read_at(fd, 12, offset + 2448) == SYNC:
            sector_size = 2448
        return sector_size, (24 if head[15] == 2 else 16)
    for sector_size, data_offset in ((2048, 0), (2336, 8), (2352, 16), (2352, 24)):
        start = read_at(fd, 14, offset + 16 * sector_size + data_offset)
        if start[1:6] == b'CD001' or start[9:14] == b'CDROM':
            return sector_size, data_offset
    return None


class BoundedSource(BlockSource):
    """A BlockSource that only ever has to read what is inside of it."""

    length = None           # in bytes; None: until there is nothing more to be read

    def read(self, pos, size):
        if size <= 0:
            return b''
        if pos < 0:
            raise OSError(errno.EINVAL, 'position before the start of the track')
        if self.length is not None:
            size = min(size, self.length - pos)
            if size <= 0:
                return b''
        return self._read(pos, size)

    @abstractmethod
    def _read(self, pos, size):
        """Like read(), for at least one byte, all of them within `length`."""


class SectorFileSource(BoundedSource):
    """Reads the user data out of fixed-size sectors starting at `offset` in a file.

    `blocks` is the length of the track when more data follows it in the file;
    None means the track runs to the end of the file.
    """

    def __init__(self, fd, offset, sector_size, data_offset, blocks=None):
        self.fd = fd
        self.offset = offset
        self.sector_size = sector_size
        self.data_offset = data_offset
        self.length = None if blocks is None else blocks * BLOCK

    @property
    def layout(self):
        return '%d bytes/sector, user data at +%d' % (self.sector_size, self.data_offset)

    def _read(self, pos, size):
        if self.data_offset == 0 and self.sector_size == BLOCK:
            return read_at(self.fd, size, self.offset + pos)
        index, within = divmod(pos, BLOCK)
        count = (within + size + BLOCK - 1) // BLOCK
        buf = memoryview(read_at(self.fd, count * self.sector_size,
                                 self.offset + index * self.sector_size))
        skip, step = self.data_offset, self.sector_size
        if count == 1:
            return bytes(buf[skip + within:skip + min(BLOCK, within + size)])
        data = b''.join([buf[i + skip:i + skip + BLOCK] for i in range(0, len(buf), step)])
        return data[within:within + size]

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
