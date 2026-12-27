"""Tracks stored as a plain run of fixed-size sectors in a file.

Shared by every format whose data file is uncompressed (.bin, .img, .iso):
they differ only in how they find out the sector size and where a track starts.
"""

import errno
import os

from ..api import BLOCK, BlockSource, ImageError

SYNC = b'\x00' + b'\xff' * 10 + b'\x00'   # start of every raw data sector


def open_readonly(path):
    try:
        return os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError as e:
        raise ImageError('cannot open %s: %s' % (path, e.strerror))


def header_data_offset(fd, offset=0):
    """Where the user data starts in a raw 2352-byte sector, read from its header.

    16 for mode 1, 24 for mode 2 (XA), None when there is no sector header.
    """
    head = os.pread(fd, 16, offset)
    if head[:12] == SYNC and head[15] in (1, 2):
        return 24 if head[15] == 2 else 16
    return None


def detect_layout(fd, offset=0):
    """Guess (bytes per sector, user data offset) from the contents, or None.

    Raw sectors announce themselves with a sync pattern.  Without one, the only
    clue is the ISO 9660 signature, which sits in sector 16 wherever each
    sector size would put it.
    """
    head = os.pread(fd, 16, offset)
    if head[:12] == SYNC:
        return 2352, (24 if head[15] == 2 else 16)
    for sector_size, data_offset in ((2048, 0), (2336, 8), (2352, 16), (2352, 24)):
        if os.pread(fd, 6, offset + 16 * sector_size + data_offset)[1:6] == b'CD001':
            return sector_size, data_offset
    return None


class SectorFileSource(BlockSource):
    """Reads the user data out of fixed-size sectors starting at `offset` in a file.

    `blocks` is the length of the track when more data follows it in the file;
    None means the track runs to the end of the file.
    """

    def __init__(self, fd, offset, sector_size, data_offset, blocks=None):
        self.fd = fd
        self.offset = offset
        self.sector_size = sector_size
        self.data_offset = data_offset
        self.blocks = blocks

    @property
    def layout(self):
        return '%d bytes/sector, user data at +%d' % (self.sector_size, self.data_offset)

    def read(self, pos, size):
        if size <= 0:
            return b''
        if pos < 0:
            raise OSError(errno.EINVAL, 'position before the start of the track')
        if self.blocks is not None:
            size = min(size, self.blocks * BLOCK - pos)
            if size <= 0:
                return b''
        if self.data_offset == 0 and self.sector_size == BLOCK:
            return os.pread(self.fd, size, self.offset + pos)
        index, within = divmod(pos, BLOCK)
        count = (within + size + BLOCK - 1) // BLOCK
        buf = memoryview(os.pread(self.fd, count * self.sector_size,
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
