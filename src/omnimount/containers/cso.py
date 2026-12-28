# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""CSO ("compressed ISO"): a plain image whose blocks are deflated one by one,
the usual way of storing PlayStation Portable discs.

Layout as described with maxcso (version 1, all numbers little-endian):

    header, 24 bytes    "CISO", header size (unreliable), 64-bit size of the
                        image at 8, bytes per block at 16, version at 20,
                        left shift of the index values at 21
    index               one 32-bit value per block and one more to mark the
                        end: where the block is in the file, shifted right;
                        the top bit says that the block is stored as it is
    blocks              raw deflate streams, padded to the next multiple of
                        what the shift allows

Version 2, which may also use LZ4, is not read.
"""

import errno
import os
import struct
import sys
import zlib
from array import array

from ..api import Container, ContainerFormat, ImageError, Track
from .sectors import BoundedSource, open_readonly

MAGIC = b'CISO'
HEADER = struct.Struct('<4sIQIBB2x')
MAX_BLOCK = 16 << 20        # no block is larger; most images have them of 2 KiB
STORED = 0x80000000         # in an index value: the block is not compressed


def _header(fd, path):
    """(size of the image, bytes per block, shift of the index values)."""
    name = os.path.basename(path)
    try:
        head = os.pread(fd, HEADER.size, 0)
    except OSError as e:
        raise ImageError('cannot read %s: %s' % (path, e.strerror))
    if len(head) < HEADER.size or head[:4] != MAGIC:
        raise ImageError('%s is not a CSO image' % name)
    _, _, size, block_size, version, shift = HEADER.unpack(head)
    if version > 1:
        raise ImageError('%s is a version %d CSO image; only version 1 is read' % (name, version))
    if not 0 < block_size <= MAX_BLOCK or not size or shift > 31:
        raise ImageError('%s is damaged' % name)
    return size, block_size, shift


class CsoSource(BoundedSource):
    """Reads the blocks of a CSO image, inflating them as they are asked for."""

    def __init__(self, fd, size, block_size, shift):
        self.fd = fd
        self.length = size
        self.block_size = block_size
        self.shift = shift
        self.index = array('I')         # where each block is; a file manager never needs it
        wanted = ((size + block_size - 1) // block_size + 1) * self.index.itemsize
        self.file_size = os.fstat(fd).st_size
        if wanted > self.file_size - HEADER.size:
            raise OSError(errno.EIO, 'the index of the image is cut short')
        self.index.frombytes(os.pread(fd, wanted, HEADER.size))
        if sys.byteorder == 'big':
            self.index.byteswap()

    @property
    def layout(self):
        return 'deflated blocks of %d bytes' % self.block_size

    def _read(self, pos, size):
        index, shift, each = self.index, self.shift, self.block_size
        first, within = divmod(pos, each)
        last = (pos + size - 1) // each
        start = (index[first] & ~STORED) << shift
        # A damaged index can point anywhere; a block outside of the file is
        # found missing below, and none is worth asking for that much memory.
        end = min((index[last + 1] & ~STORED) << shift, self.file_size)
        if end < start:
            raise OSError(errno.EIO, 'the index of the image is damaged')
        packed = memoryview(os.pread(self.fd, end - start, start))
        blocks = []
        for n in range(first, last + 1):
            at = ((index[n] & ~STORED) << shift) - start
            upto = ((index[n + 1] & ~STORED) << shift) - start
            if not 0 <= at <= upto <= len(packed):
                raise OSError(errno.EIO, 'block %d of the image is missing' % n)
            expected = min(each, self.length - n * each)
            if index[n] & STORED:
                block = packed[at:at + expected]
            else:
                try:        # what follows the stream is padding
                    block = zlib.decompressobj(-15).decompress(packed[at:upto], expected)
                except zlib.error as e:
                    raise OSError(errno.EIO, 'block %d of the image is damaged: %s' % (n, e))
            if len(block) != expected:
                raise OSError(errno.EIO, 'block %d of the image is cut short' % n)
            blocks.append(block)
        if len(blocks) == 1:
            return bytes(blocks[0][within:within + size])
        return b''.join(blocks)[within:within + size]

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class CsoImage(Container):

    def __init__(self, path, block_size):
        self.path = path
        self.tracks = [Track(number=1, kind='CSO/%d' % block_size, is_data=True,
                             file=path, address=0)]

    def open_track(self, track):
        fd = open_readonly(self.path)
        try:
            return CsoSource(fd, *_header(fd, self.path))
        except (OSError, ValueError, EOFError) as e:
            os.close(fd)
            raise ImageError('cannot read %s: %s' % (self.path, getattr(e, 'strerror', e) or e))
        except BaseException:
            os.close(fd)
            raise


class CsoFormat(ContainerFormat):
    name = 'CSO'
    suffixes = ('.cso',)

    def claim(self, path):
        if not path.lower().endswith(self.suffixes):
            return None
        try:
            with open(path, 'rb') as f:
                return path if f.read(4) == MAGIC else None
        except OSError:
            return None

    def open(self, path):
        fd = open_readonly(path)
        try:
            return CsoImage(path, _header(fd, path)[1])
        finally:
            os.close(fd)
