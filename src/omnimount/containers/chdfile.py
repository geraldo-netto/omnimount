# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""A .chd file: its header, its map and its hunks, unpacked.  See chd.py for
the layout and for what the hunks of a disc hold."""

import binascii
import errno
import lzma
import os
import struct
import sys
import threading
import zlib
from array import array
from collections import OrderedDict, deque

from ..api import ImageError
from .chdcodecs import Bits, Damaged, code_table, read_symbol, unpack_flac, unpack_huffman
from .sectors import open_readonly

try:
    from compression import zstd            # Python 3.14
except ImportError:
    zstd = None

MAGIC = b'MComprHD'
HEADER = struct.Struct('>8sII4s4s4s4sQQQII20s20s20s')
FRAME = 2448            # bytes a CD sector takes in a hunk, subchannel data included
SECTOR = 2352           # of which the sector itself
CACHE = 8 << 20         # bytes of unpacked hunks kept per image
AT_ONCE = 32            # hunks unpacked side by side at most, which bounds the memory they take
LARGE = 16 << 10        # bytes in a hunk from which on that is worth it
HELPERS = min(len(os.sched_getaffinity(0)) - 1, 3)      # threads that help with it
MAX_HUNK = 16 << 20     # no hunk is larger; chdman stops at 1 MiB

# How a hunk is stored, in the map: 0 to 3 are the codecs the header names.
STORED, COPY, PARENT = 4, 5, 6
# Only in the compressed map: repeats of the last, and places told by the last.
REPEAT_FEW, REPEAT_MANY, COPY_SAME, COPY_NEXT, PARENT_SELF, PARENT_SAME, PARENT_NEXT = range(7, 14)


# --------------------------------------------------------------------------
# Codecs: each takes a packed hunk and gives (its bytes, bytes per unit in them)
# --------------------------------------------------------------------------

def unpack_deflate(data, size):
    return zlib.decompressobj(-15).decompress(data, size)


def unpack_lzma(data, size):
    # A bare LZMA stream with the encoder's default properties and no end
    # mark.  The dictionary only has to be as large as what comes out.
    unpacker = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[{
        'id': lzma.FILTER_LZMA1, 'dict_size': max(size, 4096), 'lc': 3, 'lp': 0, 'pb': 2}])
    out = unpacker.decompress(data, size)
    if len(out) < size:
        # Older versions of liblzma do not decode the last of a stream until
        # they see some twenty bytes after it, which decide nothing.
        out += unpacker.decompress(bytes(32), size - len(out))
    return out


def unpack_zstd(data, size):
    return zstd.ZstdDecompressor().decompress(data, size)


def unpack_sound(data, size):
    # FLAC, after a letter saying which way round the bytes of a sample are.
    if data[:1] not in (b'L', b'B'):
        raise Damaged('the sound is damaged')
    return unpack_flac(data[1:], size // 4, data[:1] == b'B')[0]


def unpack_cd_sound(data, size):
    return unpack_flac(data, size // 4, True)[0]


# What unpacking raises when the data is not what it should be.
BROKEN = (Damaged, zlib.error, lzma.LZMAError, EOFError, ValueError, IndexError) + \
    ((zstd.ZstdError,) if zstd else ())

PLAIN = {b'zlib': unpack_deflate, b'lzma': unpack_lzma, b'zstd': unpack_zstd,
         b'huff': unpack_huffman, b'flac': unpack_sound}
CD = {b'cdzl': unpack_deflate, b'cdlz': unpack_lzma, b'cdzs': unpack_zstd,
      b'cdfl': unpack_cd_sound}
NEEDS_ZSTD = (b'zstd', b'cdzs')


def codec(name, hunk_bytes):
    """What unpacks the hunks stored with the codec called `name`, or None
    when this is one that is not read (there is one for video)."""
    if name in PLAIN:
        unpack = PLAIN[name]
        return lambda data: (unpack(data, hunk_bytes), None)
    if name in CD:
        # The sectors come first, packed apart from the subchannel data, which
        # is not unpacked: a hunk of this kind is its sectors and nothing else.
        unpack = CD[name]
        frames = hunk_bytes // FRAME
        if name == b'cdfl':
            return lambda data: (unpack(data, frames * SECTOR), SECTOR)
        flags = (frames + 7) // 8               # which sectors lost their error correction
        head = flags + (2 if hunk_bytes < 65536 else 3)

        def sectors(data):
            packed = int.from_bytes(data[flags:head], 'big')
            return unpack(data[head:head + packed], frames * SECTOR), SECTOR
        return sectors
    return None


# --------------------------------------------------------------------------
# The file
# --------------------------------------------------------------------------

class Awaited(threading.Event):
    """Set once a hunk that others wait for is unpacked, or could not be."""
    found = None            # the hunk; handed over here, as the cache may drop it any time


class Chd:
    """An open .chd file: gives its hunks, unpacked.  Shared by the sources of
    its tracks, and closed when the last of them is."""

    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)
        self.fd = open_readonly(path)
        self.file_size = 0
        self.users = 0
        self._lock = threading.Lock()
        self._hunks = OrderedDict()             # number -> (bytes, bytes per unit): the last used
        self._unpacking = {}                    # number -> Awaited, or None: nobody waits
        self._map = None
        try:
            self._read_header()
        except BaseException:
            os.close(self.fd)
            raise

    def _pread(self, size, offset):
        if offset + size > self.file_size:      # also what a damaged offset comes to
            raise Damaged('the file is cut short')
        data = os.pread(self.fd, size, offset)
        if len(data) != size:
            raise Damaged('the file is cut short')
        return data

    def _read_header(self):
        try:
            head = os.pread(self.fd, HEADER.size, 0)
        except OSError as e:
            raise ImageError('cannot read %s: %s' % (self.path, e.strerror))
        if head[:8] != MAGIC or len(head) < 16:
            raise ImageError('%s is not a CHD image' % self.name)
        length, version = struct.unpack_from('>II', head, 8)
        if version != 5:
            raise ImageError('%s is in version %d of the CHD format, and only version 5 is '
                             'read; bring it up to date with: chdman copy -i old.chd -o new.chd'
                             % (self.name, version))
        if len(head) < HEADER.size or length != HEADER.size:
            raise ImageError('%s is damaged' % self.name)
        (_, _, _, c0, c1, c2, c3, self.size, self.map_offset, self.meta_offset,
         self.hunk_bytes, self.unit_bytes, _, _, parent) = HEADER.unpack(head)
        if not self.hunk_bytes or not self.unit_bytes or self.hunk_bytes % self.unit_bytes:
            raise ImageError('%s is damaged' % self.name)
        if parent.strip(b'\0'):
            raise ImageError('%s holds only what differs from a parent image, '
                             'which is not read' % self.name)
        self.codec_names = [c0, c1, c2, c3]
        self.compressed = c0 != bytes(4)
        self.hunk_count = (self.size + self.hunk_bytes - 1) // self.hunk_bytes
        self.file_size = os.fstat(self.fd).st_size
        # A hunk takes four bytes of a plain map; a packed one tells of at
        # most 274 with three codes of a bit each.
        if self.hunk_bytes > MAX_HUNK or self.hunk_count > self.file_size * 800:
            raise ImageError('%s is damaged' % self.name)
        self.per_hunk = self.hunk_bytes // self.unit_bytes

    def metadata(self):
        """The (tag, bytes) entries of the image, in file order."""
        entries, offset = [], self.meta_offset
        try:
            while offset and len(entries) < 1000:
                tag, flags_length, offset_next = struct.unpack('>4sIQ', self._pread(16, offset))
                entries.append((tag, self._pread(flags_length & 0xffffff, offset + 16)))
                offset = offset_next
        except (OSError, Damaged):
            raise ImageError('%s is damaged' % self.name)
        return entries

    # -- the map -------------------------------------------------------------

    def hunk_map(self):
        """(how each hunk is stored, where, in how many bytes, its checksum),
        read when a track is opened: a file manager never needs it."""
        with self._lock:
            if self._map is None:
                for name in self.codec_names:
                    if name in NEEDS_ZSTD and zstd is None:
                        raise OSError(errno.EIO, 'the image is packed with Zstandard, '
                                                 'which takes Python 3.14 or later')
                # Before the map: who finds that takes them to be there as well.
                self._codecs = [codec(name, self.hunk_bytes) for name in self.codec_names]
                try:
                    self._map = self._packed_map() if self.compressed else self._plain_map()
                except (Damaged, struct.error, IndexError, OverflowError, MemoryError) as e:
                    raise OSError(errno.EIO, 'the map of the image is damaged (%s)' % e)
            return self._map

    def _plain_map(self):
        places = array('I')
        places.frombytes(self._pread(4 * self.hunk_count, self.map_offset))
        if sys.byteorder == 'little':
            places.byteswap()
        each = self.hunk_bytes
        return (bytes([STORED]) * self.hunk_count, array('Q', [place * each for place in places]),
                None, None)

    def _packed_map(self):
        count, each = self.hunk_count, self.hunk_bytes
        packed, offset_high, offset_low, checksum, length_bits, copy_bits, parent_bits = \
            struct.unpack('>IHIHBBB', self._pread(15, self.map_offset))
        bits = Bits(self._pread(packed, self.map_offset + 16))
        peek, skip, read = bits.peek, bits.skip, bits.read

        # A code for each of the 16 ways, its lengths given with runs.
        lengths = []
        while len(lengths) < 16:
            length = read(4)
            if length == 1:
                length = read(4)
                if length != 1:
                    lengths.extend([length] * (read(4) + 3))
                    continue
            lengths.append(length)
        if len(lengths) != 16:
            raise Damaged('its codes')
        table = code_table(lengths, 8)

        # First the way each hunk is stored...
        kinds = bytearray(count)
        n = last = 0
        while n < count:
            if bits.overran():      # zeros without end follow: do not take them for hunks
                raise Damaged('it is cut short')
            stop = min(n + 65536, count)
            while n < stop:
                entry = table[peek(8)]
                skip(entry & 31)
                kind = entry >> 5
                if kind == REPEAT_FEW:
                    run = 3 + read_symbol(bits, table, 8)
                elif kind == REPEAT_MANY:
                    run = 3 + 16 + (read_symbol(bits, table, 8) << 4)
                    run += read_symbol(bits, table, 8)
                else:
                    last = kinds[n] = kind
                    n += 1
                    continue
                run = min(run, count - n)
                kinds[n:n + run] = bytes([last]) * run
                n += run
        if bits.overran():
            raise Damaged('it is cut short')

        # ...then where each is and how long.
        offsets = array('Q', bytes(8 * count))
        sizes = array('I', bytes(4 * count))
        checksums = array('H', bytes(2 * count))
        offset = offset_high << 32 | offset_low
        copied = parent = 0
        for n in range(count):
            kind = kinds[n]
            if kind < STORED:
                size = read(length_bits)
                offsets[n], sizes[n], checksums[n] = offset, size, read(16)
                offset += size
            elif kind == STORED:
                offsets[n], sizes[n], checksums[n] = offset, each, read(16)
                offset += each
            elif kind == COPY:
                copied = offsets[n] = read(copy_bits)
            elif kind == PARENT:
                parent = offsets[n] = read(parent_bits)
            elif kind in (COPY_SAME, COPY_NEXT):
                copied += kind == COPY_NEXT
                kinds[n], offsets[n] = COPY, copied
            elif kind in (PARENT_SELF, PARENT_SAME, PARENT_NEXT):
                if kind == PARENT_SELF:
                    parent = n * each // self.unit_bytes
                elif kind == PARENT_NEXT:
                    parent += self.per_hunk
                kinds[n], offsets[n] = PARENT, parent
            else:
                raise Damaged('hunk %d' % n)
        if bits.overran():
            raise Damaged('it is cut short')

        # The checksum is that of the map as 12 bytes per hunk: the way, 24
        # bits of length, 48 of offset, 16 of checksum.
        if sys.byteorder == 'little':
            for values in (offsets, sizes, checksums):
                values.byteswap()
        raw = bytearray(12 * count)
        raw[0::12] = kinds
        size_bytes, offset_bytes = sizes.tobytes(), offsets.tobytes()
        sum_bytes = checksums.tobytes()
        for i in range(3):
            raw[1 + i::12] = size_bytes[1 + i::4]
        for i in range(6):
            raw[4 + i::12] = offset_bytes[2 + i::8]
        for i in range(2):
            raw[10 + i::12] = sum_bytes[i::2]
        if sys.byteorder == 'little':
            for values in (offsets, sizes, checksums):
                values.byteswap()
        if binascii.crc_hqx(bytes(raw), 0xffff) != checksum:
            raise Damaged('its checksum is wrong')
        return bytes(kinds), offsets, sizes, checksums

    # -- hunks ---------------------------------------------------------------

    def hunk(self, number):
        """(the bytes of a hunk, bytes per unit in them): the unit is smaller
        than the image's where a codec leaves the end of each out."""
        kinds, offsets, _, _ = self._map or self.hunk_map()
        # A copy is looked for as the hunk it repeats, so that the many of an
        # empty area are unpacked and kept once.  Copies of copies and copies
        # of what is past the end are left as they are: _unpack() refuses them.
        if number < self.hunk_count and kinds[number] == COPY and offsets[number] < self.hunk_count:
            number = offsets[number]
        with self._lock:
            found = self._hunks.get(number)
            if found is not None:
                self._hunks.move_to_end(number)
                return found
            # Threads that read a file together want the same hunk at the same
            # time: the first unpacks it and the others wait.
            mine = number not in self._unpacking
            if mine:
                self._unpacking[number] = None      # most often nobody comes to wait
            else:
                awaited = self._unpacking[number] = self._unpacking[number] or Awaited()
        if not mine:
            awaited.wait()
            # If that failed, trying it here as well gives this thread its own error.
            return awaited.found or self._unpack(number)
        try:
            found = self._unpack(number)
        finally:
            with self._lock:
                awaited = self._unpacking.pop(number)
                if found is not None:
                    self._hunks[number] = found
                    while len(self._hunks) > max(4, CACHE // self.hunk_bytes):
                        self._hunks.popitem(last=False)
            if awaited is not None:
                awaited.found = found
                awaited.set()
        return found

    def hunks(self, first, last):
        """Yield the hunks from `first` to `last`, each like hunk() gives it."""
        numbers = range(first, last + 1)
        for start in range(0, len(numbers), AT_ONCE):
            some = numbers[start:start + AT_ONCE]
            if len(some) > 1 and self._worth_helpers(some):
                yield from self._side_by_side(some)
            else:
                for number in some:
                    yield self.hunk(number)

    def _worth_helpers(self, numbers):
        """Whether unpacking these takes long enough to be shared out among
        threads.  Only LZMA does: the other codecs are done before a thread has
        started, or are written in Python, of which only one thread runs at a
        time.  Hunks as small as those of most DVDs are not worth it either."""
        if self.hunk_bytes < LARGE or HELPERS < 1:
            return False
        kinds = (self._map or self.hunk_map())[0]
        slow = [number for number in numbers if number < self.hunk_count
                and kinds[number] < STORED and number not in self._hunks
                and self.codec_names[kinds[number]] in (b'cdlz', b'lzma')]
        return len(slow) > 1

    def _side_by_side(self, numbers):
        """The same hunks, unpacked by several threads.  These are started for
        each read and gone after it: starting one costs little next to its
        work, and so none is left to be stopped or to be lost in a fork."""
        found, todo = {}, deque(numbers)

        def work():
            while True:
                try:
                    number = todo.popleft()
                except IndexError:
                    return
                try:
                    found[number] = self.hunk(number)
                except Exception as e:
                    found[number] = e           # raised below, in its turn

        helpers = []
        try:
            for _ in range(min(HELPERS, len(numbers) - 1)):
                helper = threading.Thread(target=work, daemon=True)
                helper.start()
                helpers.append(helper)
        except RuntimeError:
            pass                                # no more threads to be had: do without
        work()
        for helper in helpers:
            helper.join()
        for number in numbers:
            if isinstance(found[number], Exception):
                raise found[number]
            yield found[number]

    def _unpack(self, number):
        kinds, offsets, sizes, checksums = self._map
        try:
            if number >= self.hunk_count:
                raise Damaged('there are only %d' % self.hunk_count)
            kind, offset = kinds[number], offsets[number]
            if kind == STORED:
                if not self.compressed and not offset:      # never written: zeros
                    return bytes(self.hunk_bytes), self.unit_bytes
                data, unit = self._pread(self.hunk_bytes, offset), None
            elif kind < STORED and self._codecs[kind]:
                data, unit = self._codecs[kind](self._pread(sizes[number], offset))
            elif kind < STORED:
                raise Damaged('it is packed as %s, which is not read'
                              % self.codec_names[kind].decode('ascii', 'replace'))
            else:
                raise Damaged('it is said to be somewhere else')
            if len(data) != self.hunk_bytes // self.unit_bytes * (unit or self.unit_bytes):
                raise Damaged('it is cut short')
            # A hunk without its error correction cannot be checked: the
            # checksum is that of the hunk as it was.
            if unit is None and checksums and binascii.crc_hqx(data, 0xffff) != checksums[number]:
                raise Damaged('its checksum is wrong')
        except BROKEN as e:
            raise OSError(errno.EIO, 'hunk %d of the image cannot be read: %s' % (number, e))
        return data, unit or self.unit_bytes

    def close(self):
        with self._lock:
            self.users -= 1
            if self.users <= 0 and self.fd is not None:
                os.close(self.fd)
                self.fd = None
                self._hunks.clear()
