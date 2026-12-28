# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""The two ways a CHD packs its hunks that Python cannot unpack by itself:
MAME's own Huffman coding and FLAC.

FLAC is meant for sound, but chdman uses it wherever it does best, and that
includes files of uncompressed sound in a data track.  Decoding it here is
slow, a few megabytes a second, next to the other codecs; it is only met
where such files are.

The Huffman coding is as in MAME's huffman.cpp; FLAC is as in RFC 9639, of
which only what chdman writes is read: two channels of 16 bits.
"""

import struct
from operator import mul


class Damaged(Exception):
    """What was read makes no sense."""


class Bits:
    """A byte string read bit by bit, the most significant first.  Zeros follow its end."""

    def __init__(self, data):
        self.data = bytes(data)
        self.at = 0             # bytes taken from data
        self.value = 0          # the bits taken and not yet read
        self.count = 0          # how many those are

    def peek(self, count):
        while self.count < count:
            chunk = self.data[self.at:self.at + 8]
            self.at += 8
            self.value = self.value << 64 | int.from_bytes(chunk.ljust(8, b'\0'), 'big')
            self.count += 64
        return self.value >> (self.count - count)

    def skip(self, count):
        self.count -= count
        self.value &= (1 << self.count) - 1

    def read(self, count):
        value = self.peek(count)
        self.skip(count)
        return value

    def signed(self, count):
        value = self.read(count)
        return value - (1 << count) if count and value >> (count - 1) else value

    def to_byte(self):
        """Drop what is left of the byte being read."""
        self.skip(self.count % 8)

    def used(self):
        """How many bytes were read, the one being read included."""
        return self.at - self.count // 8

    def overran(self):
        return self.used() > len(self.data)


# --------------------------------------------------------------------------
# Huffman codes, as MAME writes them
# --------------------------------------------------------------------------

def code_table(lengths, widest):
    """The table that decodes canonical Huffman codes of these lengths, one
    per symbol: for each value of `widest` bits, symbol << 5 | length of its code."""
    counts = [0] * (widest + 1)
    for length in lengths:
        if length > widest:
            raise Damaged('a code is too long')
        counts[length] += 1
    first, start = [0] * (widest + 1), 0
    for length in range(widest, 0, -1):         # the longest codes are the lowest numbers
        following = (start + counts[length]) >> 1
        if following * 2 != start + counts[length] if length != 1 else start + counts[1] > 2:
            raise Damaged('the codes do not add up')
        first[length], start = start, following
    table = [0] * (1 << widest)
    for symbol, length in enumerate(lengths):
        if length:
            shift = widest - length
            code = first[length]
            first[length] += 1
            table[code << shift:(code + 1) << shift] = [symbol << 5 | length] * (1 << shift)
    return table


def read_symbol(bits, table, widest):
    entry = table[bits.peek(widest)]
    bits.skip(entry & 31)
    return entry >> 5


def unpack_huffman(data, size):
    """A hunk packed with the "huff" codec: a code for each byte value, then the bytes."""
    bits = Bits(data)
    # The lengths of the 256 codes are themselves coded, with a tree of 24 codes.
    small = [bits.read(3)]
    start = bits.read(3) + 1
    count = 0
    for index in range(1, 24):
        if index < start or count == 7:
            small.append(0)
        else:
            count = bits.read(3)
            small.append(0 if count == 7 else count)
    table = code_table(small, 6)
    lengths, last = [], 0
    while len(lengths) < 256:
        value = read_symbol(bits, table, 6)
        if value:
            last = value - 1
            lengths.append(last)
        else:
            repeat = bits.read(3) + 2
            if repeat == 7 + 2:
                repeat += bits.read(8)
            lengths.extend([last] * min(repeat, 256 - len(lengths)))
    table = code_table(lengths, 16)
    out = bytearray(size)
    peek, skip = bits.peek, bits.skip
    for i in range(size):
        entry = table[peek(16)]
        skip(entry & 31)
        out[i] = entry >> 5
    if bits.overran():
        raise Damaged('the hunk is cut short')
    return bytes(out)


# --------------------------------------------------------------------------
# FLAC
# --------------------------------------------------------------------------

BLOCK_SIZES = {1: 192, 2: 576, 3: 1152, 4: 2304, 5: 4608, 8: 256, 9: 512, 10: 1024,
               11: 2048, 12: 4096, 13: 8192, 14: 16384, 15: 32768}
DEPTHS = {0: 16, 4: 16}             # 0: as the stream says, and chdman's are of 16 bits
SIDE_FIRST, SIDE_SECOND = (9,), (8, 10)     # which channel is a difference, by assignment


def _rice(bits, count, parameter, out):
    """Append `count` Rice-coded numbers: zeros ended by a one give the high
    part, `parameter` bits the low part, and the lowest bit of all the sign."""
    data, at, value, have = bits.data, bits.at, bits.value, bits.count
    end = len(data) + 16
    append = out.append
    for _ in range(count):
        high = 0
        while not value:                    # nothing but zeros: count them and get more
            high += have
            value = int.from_bytes(data[at:at + 8].ljust(8, b'\0'), 'big')
            at += 8
            have = 64
            if at > end:
                raise Damaged('the sound is cut short')
        length = value.bit_length()
        high += have - length
        have = length - 1
        value ^= 1 << have                  # the one that ends the zeros
        if have < parameter:
            value = value << 64 | int.from_bytes(data[at:at + 8].ljust(8, b'\0'), 'big')
            at += 8
            have += 64
        have -= parameter
        number = high << parameter | value >> have
        value &= (1 << have) - 1
        append(number >> 1 ^ -(number & 1))
    bits.at, bits.value, bits.count = at, value, have


def _residual(bits, size, order, out):
    """Append what is left of `size` samples after the first `order`: the
    differences between the samples and what was predicted for them."""
    method = bits.read(2)
    if method > 1:
        raise Damaged('the sound is coded in an unknown way')
    width = 5 if method else 4
    partitions = bits.read(4)
    for partition in range(1 << partitions):
        count = (size >> partitions) - (0 if partition else order)
        if count < 0:
            raise Damaged('the sound is divided wrongly')
        parameter = bits.read(width)
        if parameter == (1 << width) - 1:       # not coded at all
            each = bits.read(5)
            out.extend(bits.signed(each) for _ in range(count))
        else:
            _rice(bits, count, parameter, out)


def _channel(bits, size, depth):
    """The samples of one channel of a frame."""
    if bits.read(1):
        raise Damaged('the sound is damaged')
    kind = bits.read(6)
    wasted = 0
    if bits.read(1):                            # low bits that are zero in every sample
        wasted = 1
        while not bits.read(1):
            wasted += 1
            if wasted > depth:
                raise Damaged('the sound is damaged')
        depth -= wasted
    if kind == 0:                               # one value throughout
        out = [bits.signed(depth)] * size
    elif kind == 1:                             # as they are
        out = [bits.signed(depth) for _ in range(size)]
    elif 8 <= kind <= 12:                       # predicted from the last few, fixed weights
        order = kind - 8
        out = [bits.signed(depth) for _ in range(order)]
        rest = []
        _residual(bits, size, order, rest)
        append = out.append
        if order == 0:
            out = rest
        elif order == 1:
            a = out[-1]
            for x in rest:
                a += x
                append(a)
        elif order == 2:
            b, a = out[-2:]
            for x in rest:
                b, a = a, x + 2 * a - b
                append(a)
        elif order == 3:
            c, b, a = out[-3:]
            for x in rest:
                c, b, a = b, a, x + 3 * a - 3 * b + c
                append(a)
        else:
            d, c, b, a = out[-4:]
            for x in rest:
                d, c, b, a = c, b, a, x + 4 * a - 6 * b + 4 * c - d
                append(a)
    elif kind >= 32:                            # the same, with weights of its own
        order = (kind & 31) + 1
        out = [bits.signed(depth) for _ in range(order)]
        precision = bits.read(4) + 1
        shift = bits.signed(5)
        if precision == 16 or shift < 0:
            raise Damaged('the sound is damaged')
        weights = [bits.signed(precision) for _ in range(order)][::-1]
        rest = []
        _residual(bits, size, order, rest)
        append = out.append
        for x in rest:
            append(x + (sum(map(mul, weights, out[-order:])) >> shift))
    else:
        raise Damaged('the sound is coded in an unknown way')
    if len(out) != size:
        raise Damaged('the sound is cut short')
    return [sample << wasted for sample in out] if wasted else out


def unpack_flac(data, samples, big_endian):
    """(the bytes of `samples` pairs of 16-bit samples, the bytes of `data`
    they took): frames of FLAC with nothing before them, as chdman writes."""
    bits = Bits(data)
    left, right = [], []
    while len(left) < samples:
        if bits.read(15) != 0x7ffc:             # the sync code, and a bit that is zero
            raise Damaged('the sound is damaged')
        bits.read(1)                            # whether frames or samples are numbered
        size_code, rate_code = bits.read(4), bits.read(4)
        assignment, depth_code = bits.read(4), bits.read(3)
        bits.read(1)
        number = bits.read(8)                   # the number, of as many bytes as it needs
        if number >= 0xc0:
            while number & 0x40:
                bits.read(8)
                number <<= 1
        if size_code in (6, 7):
            size = bits.read(8 if size_code == 6 else 16) + 1
        else:
            size = BLOCK_SIZES.get(size_code)
        if rate_code >= 12:
            bits.read(8 if rate_code == 12 else 16)
        bits.read(8)                            # checksum of the header
        depth = DEPTHS.get(depth_code)
        if not size or not depth or assignment not in (1, 8, 9, 10):
            raise Damaged('the sound is not what chdman writes')
        first = _channel(bits, size, depth + (assignment in SIDE_FIRST))
        second = _channel(bits, size, depth + (assignment in SIDE_SECOND))
        bits.to_byte()
        bits.read(16)                           # checksum of the frame
        if assignment == 8:                     # left, and left minus right
            second = [a - b for a, b in zip(first, second)]
        elif assignment == 9:                   # left minus right, and right
            first = [a + b for a, b in zip(first, second)]
        elif assignment == 10:                  # their mean, and left minus right
            mids = [m << 1 | s & 1 for m, s in zip(first, second)]
            first = [m + s >> 1 for m, s in zip(mids, second)]
            second = [m - s >> 1 for m, s in zip(mids, second)]
        left += first
        right += second
    if bits.overran():
        raise Damaged('the sound is cut short')
    pairs = [0] * (2 * samples)
    pairs[0::2], pairs[1::2] = left[:samples], right[:samples]
    try:
        return struct.pack('%s%dh' % ('>' if big_endian else '<', len(pairs)), *pairs), bits.used()
    except struct.error:
        raise Damaged('the sound is damaged')
