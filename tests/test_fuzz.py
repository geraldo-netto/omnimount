# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Fuzzing: images, requests and names that nobody would write on purpose.

Whatever an image holds, it may only be refused with an ImageError or answered
with an OSError.  It must not end the program, hang it, take all memory, leave
files open, or pass off data as something it is not.

    python3 tests/run.py fuzz
    OMNIMOUNT_FUZZ=60 python3 tests/run.py fuzz         # a minute for each test

By default each test tries a fixed number of cases, the same every time.  With
OMNIMOUNT_FUZZ it goes on for that many seconds with cases of its own.  Each
case has a number, which a failure states; OMNIMOUNT_FUZZ_CASE=<number> runs
just that one again.
"""

import contextlib
import errno
import gc
import os
import random
import re
import resource
import shutil
import signal
import socket
import stat
import struct
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_omnimount as base                                       # noqa: E402
from omnimount import containers, images, mountpoints, mounts       # noqa: E402
from omnimount.api import BLOCK, ROOT_INO, ImageError               # noqa: E402
from omnimount.containers import chdcodecs, chdfile, indexed        # noqa: E402
from omnimount.containers.sectors import SYNC                       # noqa: E402
from omnimount.filesystems import fields, rockridge                # noqa: E402
from omnimount.fuse import FuseServer                               # noqa: E402

SECONDS = float(os.environ.get('OMNIMOUNT_FUZZ') or 0)
ONLY = os.environ.get('OMNIMOUNT_FUZZ_CASE')
HANGS_AFTER = 10            # seconds one case may take
MEMORY = 1 << 30            # bytes a case may take on top of what is in use
NAME_MAX = 255
LONGEST_READ = 128 << 10    # what fits in a message of the socket that stands in for the kernel
FUSE_NAME_MAX = 1024        # a longer one spoils the listing of its whole folder

# The numbers at which something changes: signs, widths, blocks, sectors, hunks.
EDGES = sorted(set(
    edge + off for edge in [0, 0x7f, 0xff, 0x7fff, 0xffff, 0x7fffffff, 0xffffffff,
                            0x7fffffffffffffff, 0xffffffffffffffff, 16, 24, 34, 99, 512, BLOCK,
                            2324, 2336, 2352, 2448, 4096, 16 * BLOCK, 19584, 45000, 65536, 1 << 20]
    for off in (-1, 0, 1) if edge + off >= 0))


def setUpModule():
    base.setUpModule()


def tearDownModule():
    base.tearDownModule()


class TookTooLong(BaseException):
    """Not an Exception, so that nothing under test catches it."""


class FuzzCase(unittest.TestCase):

    def cases(self, count):
        """Yield a random.Random for each case to try."""
        def numbers():
            if ONLY:
                yield int(ONLY)
            elif SECONDS:
                end, number = time.time() + SECONDS, random.SystemRandom().randrange(1 << 48)
                while time.time() < end:
                    yield number
                    number += 1
            else:
                for number in range(count):
                    yield number

        def too_long(signum, frame):
            raise TookTooLong()

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        with open('/proc/self/statm') as f:
            in_use = int(f.read().split()[0]) * resource.getpagesize()
        before = signal.signal(signal.SIGALRM, too_long)
        try:
            resource.setrlimit(resource.RLIMIT_AS, (in_use + MEMORY, hard))
            for number in numbers():
                self.number = number
                signal.alarm(HANGS_AFTER)
                yield random.Random('%s %d' % (self.id().split('.')[-1], number))
        finally:
            signal.alarm(0)
            resource.setrlimit(resource.RLIMIT_AS, (soft, hard))
            signal.signal(signal.SIGALRM, before)

    @contextlib.contextmanager
    def case(self, about=''):
        """Report what goes wrong in here along with how to see it again."""
        try:
            yield
        except (Exception, TookTooLong) as e:
            raise AssertionError('case %d (%s): %s: %s' % (
                self.number, about, type(e).__name__, e)) from e


# --------------------------------------------------------------------------
# Damage
# --------------------------------------------------------------------------

def damage(rnd, data, places=()):
    """`data` with something wrong in it, most often in one of `places`, which
    are (start, end) of where its structures are."""
    data = bytearray(data)
    for _ in range(rnd.choice((1, 1, 1, 2, 3, 8))):
        if not data:
            break
        start, end = rnd.choice(places) if places and rnd.random() < 0.9 else (0, len(data))
        at = min(rnd.randrange(start, max(end, start + 1)), len(data) - 1)
        how = rnd.randrange(8)
        if how == 0:
            data[at] ^= 1 << rnd.randrange(8)
        elif how == 1:
            data[at] = rnd.choice((0, 1, 2, 0x7f, 0x80, 0xfe, 0xff, rnd.randrange(256)))
        elif how in (2, 3, 4):              # a number that is on some edge
            size = rnd.choice((1, 2, 4, 4, 4, 8))
            value = rnd.choice(EDGES) & (1 << 8 * size) - 1
            data[at:at + size] = value.to_bytes(size, rnd.choice(('little', 'big')))
        elif how == 5:
            data[at:at + rnd.choice((1, 4, 34, 512))] = b''
        elif how == 6:                      # one part over another
            piece = data[at:at + rnd.choice((1, 4, 16, 80, 512))]
            other = rnd.randrange(start, max(end, start + 1))
            data[other:other + len(piece)] = piece
        elif rnd.random() < 0.3:
            del data[at:]
    return bytes(data)


def damage_text(rnd, text):
    """The same for an index that is text."""
    lines = text.splitlines(True)
    for _ in range(rnd.choice((1, 1, 2, 4))):
        if not lines:
            break
        at = rnd.randrange(len(lines))
        how = rnd.randrange(7)
        if how <= 2:                        # another number
            numbers = list(re.finditer(r'\d+', lines[at]))
            if numbers:
                m = rnd.choice(numbers)
                value = rnd.choice([str(rnd.choice(EDGES)), '-1', '', '0', '00', '9' * 400, '1e9'])
                lines[at] = lines[at][:m.start()] + value + lines[at][m.end():]
        elif how == 3:
            del lines[at]
        elif how == 4:
            lines.insert(rnd.randrange(len(lines) + 1), lines[at])
        elif how == 5:
            other = rnd.randrange(len(lines))
            lines[at], lines[other] = lines[other], lines[at]
        else:
            where = rnd.randrange(len(lines[at]) + 1)
            lines[at] = lines[at][:where] + rnd.choice(
                ('"', '\0', '//', '\\', '/', '../', '\x85', '\u2028', '=', '[', ' ', 'é')) + \
                lines[at][where:]
    return ''.join(lines)


def structures(iso):
    """(start, end) of the volume descriptors and directories of a plain .iso."""
    places = [(16 * BLOCK, 19 * BLOCK), (16 * BLOCK, 16 * BLOCK + 190)]
    root = struct.unpack_from('<I', iso, 16 * BLOCK + 158)[0] * BLOCK
    return places + [(root, root + 600), (root, root + 8 * BLOCK)] * 2


# --------------------------------------------------------------------------
# What must hold of anything that opens
# --------------------------------------------------------------------------

def check_volume(case, volume, rnd, nodes=300):
    """Go through a volume as the kernel would.  OSError is the only excuse."""
    server = FuseServer(volume, -1)
    todo, seen = [volume.node(ROOT_INO)], 0
    while todo and seen < nodes:
        directory = todo.pop(rnd.randrange(len(todo)))
        try:
            children = volume.children(directory)
        except OSError:
            continue
        names = [child.name for child in children]
        case.assertEqual(len(set(names)), len(names), 'names repeat')
        for child in children[:nodes]:
            seen += 1
            name = child.name
            case.assertTrue(name and name not in (b'.', b'..'), name)
            case.assertFalse(b'/' in name or b'\0' in name, name)
            case.assertLessEqual(len(name), FUSE_NAME_MAX, name[:20])
            case.assertIs(volume.node(child.ino), child)
            case.assertIs(volume.lookup(directory, name), child)
            case.assertFalse(child.mode & 0o222, 'writable')
            case.assertEqual(len(server._entry(child)), 128)
            if child.is_dir:
                todo.append(child)
            elif stat.S_ISLNK(child.mode):
                case.assertTrue(0 < len(child.target) < 4096 and b'\0' not in child.target,
                                child.target[:20])
            else:
                check_file(case, volume, child, rnd)


def check_file(case, volume, node, rnd):
    whole = None
    if node.size <= 1 << 20:
        try:
            whole = volume.read(node, 0, node.size)
        except OSError:
            pass
        else:
            case.assertEqual(len(whole), node.size)
    case.assertEqual(volume.read(node, node.size, 1), b'')
    case.assertEqual(volume.read(node, node.size + 1, BLOCK), b'')
    for _ in range(3):
        offset = rnd.choice((0, 1, BLOCK - 1, max(0, node.size - 1), rnd.randrange(node.size + 1)))
        size = rnd.choice((1, BLOCK, BLOCK + 1, 131072))
        try:
            data = volume.read(node, offset, size)
        except OSError:
            continue
        case.assertEqual(len(data), max(0, min(size, node.size - offset)))
        if whole is not None:
            case.assertEqual(data, whole[offset:offset + size])


class DamagedImages(FuzzCase):
    """Every kind of image, damaged, then opened and looked through."""

    def setUp(self):
        self.folder = os.path.join(base.T, 'fuzz')
        os.makedirs(self.folder, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.folder, name)

    def look_at(self, path, rnd):
        """Open an image, whatever comes of it, and look through what is there."""
        gc.collect(0)
        before = sorted(os.listdir('/proc/self/fd'))
        for fmt in containers.FORMATS:
            claimed = fmt.claim(path)                   # must not raise
            self.assertTrue(claimed is None or os.path.isabs(claimed))
        containers.image_of(path)
        for number in (None, rnd.choice((0, 1, 2, 3, 99, -1))):
            try:
                opened = images.open_image(path, number)
            except (ImageError, OSError) as e:
                self.assertTrue(str(e))
                continue
            try:
                self.assertIsInstance(opened.source.layout, str)
                check_volume(self, opened.volume, rnd)
            finally:
                opened.source.close()
        self.assertEqual(sorted(os.listdir('/proc/self/fd')), before, 'files left open')

    def damaged(self, count, name, *samples):
        """Try `count` damaged versions of images that are one file: each of
        `samples` is (its data, places to damage)."""
        path = self.path(name)
        for rnd in self.cases(count):
            data, places = rnd.choice(samples)
            broken = damage(rnd, data, places)
            with open(path, 'wb') as f:
                f.write(broken)
            with self.case(name):
                self.look_at(path, rnd)

    def damaged_index(self, count, names, binary=False):
        """The same for images whose index is a file of its own."""
        found = []
        for name in names:
            folder = os.path.dirname(base.image(name))
            local = self.path(os.path.basename(name))
            for other in os.listdir(folder):
                source = os.path.join(folder, other)
                if os.path.isfile(source) and not os.path.exists(self.path(other)):
                    os.symlink(source, self.path(other))
            with open(base.image(name), 'rb') as f:
                found.append((local, f.read()))
        for local, _ in found:              # a link so far, to what must stay whole
            os.remove(local)
        for rnd in self.cases(count):
            path, data = rnd.choice(found)
            broken = damage(rnd, data) if binary else \
                damage_text(rnd, data.decode('utf-8')).encode('utf-8', 'surrogateescape')
            with open(path, 'wb') as f:
                f.write(broken)
            with self.case(os.path.basename(path)):
                self.look_at(path, rnd)
            os.remove(path)

    def test_rock_ridge(self):
        self.damaged(150, 'rr.iso', (base.ISO['rr'], structures(base.ISO['rr'])))

    def test_joliet(self):
        self.damaged(60, 'joliet.iso', (base.ISO['joliet'], structures(base.ISO['joliet'])))

    def test_plain(self):
        self.damaged(60, 'plain.iso', (base.ISO['plain'], structures(base.ISO['plain'])))

    def test_high_sierra(self):
        data = base.high_sierra(base.ISO['plain'])
        self.damaged(60, 'hs.iso', (data, structures(base.ISO['plain'])))

    def test_raw_sectors(self):
        data = base.raw_sectors(base.ISO['plain'], 1)
        self.damaged(60, 'raw.bin', (data, [(0, 32), (2340, 2380), (16 * 2352, 19 * 2352)]))

    def test_cso(self):
        plain, samples = base.ISO['plain'], []
        for block, shift in ((BLOCK, 0), (8192, 3)):
            data = base.cso_bytes(plain, block, shift)
            index = 24 + 4 * (len(plain) // block + 2)
            samples.append((data, [(0, 24), (0, 24), (24, index), (index, len(data))]))
        self.damaged(120, 'x.cso', *samples)

    def test_nero(self):
        samples = []
        for name in ('nero.nrg', 'nerodao2.nrg', 'nerotao2.nrg', 'nero old.NRG'):
            with open(base.image(name), 'rb') as f:
                data = f.read()
            samples.append((data, [(len(data) - 12, len(data)), (len(data) - 200, len(data))]))
        self.damaged(120, 'x.nrg', *samples)

    def test_chd(self):
        samples = []
        for path in (base.image('chd/dvd.chd'), base.image('chd/data and audio.chd'),
                     base.image('chd/not packed.chd'), base.fixture('dvd.chd'),
                     base.fixture('dvd-flac.chd'), base.fixture('dvd-huff.chd'),
                     base.fixture('gdrom.chd')):
            with open(path, 'rb') as f:
                data = f.read()
            map_at, meta_at = struct.unpack_from('>QQ', data, 40)
            samples.append((data, [
                (0, 124), (0, 124), (map_at, map_at + 16), (map_at, map_at + 60),
                (meta_at, meta_at + 120), (124, len(data))]))
        self.damaged(60, 'x.chd', *samples)

    def test_cue(self):
        self.damaged_index(150, ['mode1.cue', 'mixed, v1.cue', 'offset.cue', 'session2.cue',
                                 'dc/Game.cue'])

    def test_clonecd(self):
        self.damaged_index(80, ['clonemix.ccd', 'clone2.ccd', 'added.ccd'])

    def test_cdrdao(self):
        self.damaged_index(80, ['dao.toc', 'daosub.toc'])

    def test_gdi(self):
        self.damaged_index(80, ['gd/disc.gdi'])

    def test_alcohol(self):
        self.damaged_index(150, ['alcohol.mds', 'alcoholsub.mds', 'mdsadded.mds',
                                 'alcoholdvd.mds'], binary=True)

    def test_garbage(self):
        """Files with nothing right in them but their name and first bytes."""
        starts = {'.cue': b'FILE "x.bin" BINARY\n', '.ccd': b'[CloneCD]\n', '.gdi': b'3\n',
                  '.toc': b'CD_ROM\n', '.mds': b'MEDIA DESCRIPTOR', '.cso': b'CISO',
                  '.chd': b'MComprHD\0\0\0\x7c\0\0\0\5', '.nrg': b'', '.bin': SYNC, '.iso': b''}
        for rnd in self.cases(300):
            suffix = rnd.choice(sorted(starts))
            path = self.path('x' + suffix)
            size = rnd.choice(EDGES[:EDGES.index(4097) + 1] + [40000])
            body = bytes(size) if rnd.random() < 0.2 else \
                bytes(rnd.getrandbits(8) for _ in range(size))
            with open(path, 'wb') as f:
                f.write(starts[suffix] + body + (b'NER5' + bytes(7) + b'\x10'
                                                 if suffix == '.nrg' else b''))
            with self.case(suffix):
                self.look_at(path, rnd)
            os.remove(path)


# --------------------------------------------------------------------------
# Limits: every source, asked for what is just inside, just outside and far off
# --------------------------------------------------------------------------

class Limits(FuzzCase):

    SOURCES = (('mode1.cue', 'rr'), ('mode2.cue', 'rr'), ('cooked.cue', 'plain'),
               ('offset.cue', 'plain'), ('alcoholsub.mds', 'rr'), ('nero.nrg', 'plain'),
               ('psp.cso', 'plain'), ('large blocks.CSO', 'rr'), ('chd/dvd.chd', 'plain'),
               ('chd/data and audio.chd', 'rr'), ('chd/pregaps.chd', 'plain'))

    def test_reads_at_the_edges(self):
        opened = []
        for name, iso in self.SOURCES:
            fmt, key = containers.identify(base.image(name))
            container = fmt.open(key)
            source = container.open_track(images.candidates(container)[0])
            self.addCleanup(source.close)
            opened.append((name, source, base.ISO[iso]))
        for rnd in self.cases(3000):
            name, source, expected = rnd.choice(opened)
            unit = rnd.choice((1, BLOCK, 8 * BLOCK, 16 * BLOCK, len(expected)))
            pos = rnd.choice((rnd.randrange(len(expected) + 1) // unit * unit, len(expected),
                              rnd.choice(EDGES))) + rnd.choice((-1, 0, 0, 1))
            size = rnd.choice((0, 1, 2, BLOCK, 131072, rnd.choice(EDGES))) + rnd.choice((-1, 0, 1))
            size = min(size, 1 << 28)
            with self.case('%s, %d bytes at %d' % (name, size, pos)):
                if size <= 0:
                    self.assertEqual(source.read(pos, size), b'')
                elif pos < 0:
                    self.assertRaises(OSError, source.read, pos, size)
                else:
                    data = source.read(pos, size)
                    self.assertIsInstance(data, bytes)
                    self.assertLessEqual(len(data), size)
                    # Padding may follow the filesystem, but nothing is missing before.
                    self.assertEqual(data[:max(0, len(expected) - pos)], expected[pos:pos + size])

    def test_track_numbers(self):
        for rnd in self.cases(100):
            number = rnd.choice(EDGES) * rnd.choice((1, -1))
            with self.case(number):
                try:
                    opened = images.open_image(base.image('mixed, v1.cue'), number)
                except ImageError:
                    self.assertNotEqual(number, 1)
                else:
                    self.assertEqual(number, 1)
                    opened.source.close()


# --------------------------------------------------------------------------
# The kernel's side
# --------------------------------------------------------------------------

class Requests(FuzzCase):
    """Requests with numbers and sizes the kernel would not send."""

    def test_requests(self):
        opened = images.open_image(base.image('mode1.cue'))
        self.addCleanup(opened.source.close)
        kernel, device = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        kernel.settimeout(HANGS_AFTER)
        logged = []
        server = FuseServer(opened.volume, device.detach(), logged.append)
        thread = threading.Thread(target=server._loop, daemon=True)
        thread.start()

        def ask(opcode, unique, nodeid, body):
            kernel.send(struct.pack('<IIQQIIII', 40 + len(body), opcode, unique, nodeid,
                                    0, 0, 0, 0) + body)
            reply = kernel.recv(1 << 21)
            length, error, replied = struct.unpack_from('<IiQ', reply)
            self.assertEqual((length, replied), (len(reply), unique))
            self.assertTrue(-4096 < error <= 0, error)
            self.assertTrue(not error or length == 16)
            return error, reply[16:]

        try:
            ask(26, 1, 0, struct.pack('<IIII', 7, 40, 131072, 0xffffffff))
            opcodes = sorted(set(server.handlers) - {2, 26, 42}) + [36, 37, 99]
            for rnd in self.cases(4000):
                opcode = rnd.choice(opcodes)
                nodeid = rnd.choice((0, 1, 2, 3, rnd.randrange(80), rnd.choice(EDGES)))
                nodeid &= (1 << 64) - 1
                size = rnd.choice((0, 1, 23, 24, 25, 4096, 131072, 1 << 20,
                                   rnd.choice(EDGES))) & 0xffffffff
                offset = rnd.choice((0, 1, 2, 3, 50, rnd.choice(EDGES))) & (1 << 64) - 1
                if opcode == 1:
                    body = rnd.choice((b'big\0', b'run.sh\0', b'\0', b'..\0', b'x' * 5000 + b'\0',
                                       b'no end', b'', bytes(range(1, 256)) + b'\0'))
                else:
                    body = struct.pack('<QQIIQII', 0, offset, min(size, LONGEST_READ), 0, 0, 0, 0)
                del logged[:]
                with self.case('opcode %d, node %d, offset %d, size %d'
                               % (opcode, nodeid, offset, size)):
                    error, reply = ask(opcode, rnd.getrandbits(63), nodeid, body)
                    self.assertFalse(logged)
                    if opcode in (15, 28, 44) and not error:
                        self.assertLessEqual(len(reply), min(size, LONGEST_READ))
        finally:
            kernel.close()
            os.close(server.fd)
            thread.join(5)

    def test_folders_in_pieces(self):
        """A folder reads the same whatever room there is for it."""
        opened = images.open_image(base.image('mode1.cue'))
        self.addCleanup(opened.source.close)
        volume = opened.volume
        server = FuseServer(volume, -1)
        for rnd in self.cases(60):
            plus = rnd.random() < 0.5
            directory = rnd.choice((volume.node(ROOT_INO),
                                    volume.lookup(volume.node(ROOT_INO), b'big')))
            names, offset = [], 0
            with self.case('plus' if plus else 'plain'):
                while True:
                    size = rnd.choice((512, 513, 700, 4096, 1 << 20))
                    data = server._readdir(directory.ino,
                                           struct.pack('<QQI', 0, offset, size), plus)
                    self.assertLessEqual(len(data), size)
                    if not data:
                        break
                    at = 0
                    while at < len(data):
                        at += 128 if plus else 0
                        ino, offset, length, _ = struct.unpack_from('<QQII', data, at)
                        names.append(data[at + 24:at + 24 + length])
                        at += -(-(24 + length) // 8) * 8
                self.assertEqual(names, [b'.', b'..'] +
                                 [child.name for child in volume.children(directory)])


# --------------------------------------------------------------------------
# The small readers, each by itself
# --------------------------------------------------------------------------

def noise(rnd, size):
    return bytes(rnd.getrandbits(8) for _ in range(size))


class Readers(FuzzCase):

    def test_bits(self):
        for rnd in self.cases(400):
            data = noise(rnd, rnd.randrange(40))
            bits, at = chdcodecs.Bits(data), 0
            padded = int.from_bytes(data + bytes(64), 'big')
            total = 8 * (len(data) + 64)
            with self.case(len(data)):
                while at < 8 * len(data) + 100:
                    count = rnd.randrange(34)
                    value = padded >> (total - at - count) & (1 << count) - 1
                    if rnd.random() < 0.3:
                        self.assertEqual(bits.peek(count), value)
                    if rnd.random() < 0.2 and count:
                        value -= (value >> (count - 1)) << count
                        self.assertEqual(bits.signed(count), value)
                    else:
                        self.assertEqual(bits.read(count), value)
                    at += count
                    if rnd.random() < 0.1:
                        bits.to_byte()
                        at = -(-at // 8) * 8
                    self.assertEqual(bits.used(), -(-at // 8))
                    self.assertEqual(bits.overran(), at > 8 * len(data))

    def test_code_tables(self):
        for rnd in self.cases(600):
            widest = rnd.choice((6, 8, 12))
            lengths = [rnd.randrange(widest + 2) if rnd.random() < 0.5 else 0
                       for _ in range(rnd.choice((2, 16, 24)))]
            if rnd.random() < 0.7:          # one that does add up
                lengths = [1, 1]
                while len(lengths) < 16:
                    n = lengths.pop(rnd.randrange(len(lengths)))
                    lengths += [n + 1] * 2 if n < widest else [n]
                    if min(lengths) == widest:
                        break
            with self.case(lengths):
                try:
                    table = chdcodecs.code_table(lengths, widest)
                except chdcodecs.Damaged:
                    continue
                self.assertEqual(len(table), 1 << widest)
                for symbol, length in enumerate(lengths):
                    if length:
                        self.assertEqual(table.count(symbol << 5 | length), 1 << widest - length)

    def test_codecs(self):
        """What unpacks a hunk gives as much as was asked for, or one of BROKEN."""
        samples = {}
        for name in ('dvd.chd', 'dvd-flac.chd', 'dvd-huff.chd', 'cd.chd'):
            opened = chdfile.Chd(base.fixture(name))
            opened.users = 1
            kinds, offsets, sizes, _ = opened.hunk_map()
            for n, kind in enumerate(kinds):
                if kind < 4 and len(samples.get(opened.codec_names[kind], ())) < 4:
                    samples.setdefault(opened.codec_names[kind], []).append(
                        (opened._codecs[kind], opened.hunk_bytes,
                         opened._pread(sizes[n], offsets[n])))
            opened.close()
        self.assertLess(4, len(samples))
        for rnd in self.cases(300):
            name = rnd.choice(sorted(samples))
            unpack, hunk_bytes, data = rnd.choice(samples[name])
            data = noise(rnd, rnd.randrange(300)) if rnd.random() < 0.2 else \
                damage(rnd, data, [(0, 40)])
            with self.case(name):
                try:
                    out, _ = unpack(data)
                except chdfile.BROKEN:
                    continue
                self.assertLessEqual(len(out), hunk_bytes)

    def test_times(self):
        for rnd in self.cases(1000):
            data = bytes(rnd.choice((0, 1, 12, 13, 31, 32, 59, 60, 61, 99, 127, 128, 255,
                                     0x30, 0x39)) for _ in range(rnd.randrange(20)))
            with self.case(data):
                for read in (fields.short_time, fields.long_time):
                    self.assertTrue(0 <= read(data) < 1 << 63)

    def test_rock_ridge_entries(self):
        def blocks(block, size, offset=0):
            if rnd.random() < 0.1:
                raise OSError(errno.EIO, 'nothing there')
            return area(rnd.randrange(300))

        def area(size):
            out = b''
            while len(out) < size:
                body = noise(rnd, rnd.choice((0, 1, 4, 8, 24, 32, 40)))
                if rnd.random() < 0.5:
                    body = body[:4] + body[4:].replace(body[4:5] or b'\0', b'\0')
                out += rnd.choice((b'NM', b'SL', b'PX', b'TF', b'CE', b'CL', b'RE', b'ST',
                                   b'SP')) + \
                    bytes((rnd.choice((4 + len(body), 0, 3, 5, 255)) if rnd.random() < 0.1
                           else 4 + len(body), 1)) + body
            return out

        for rnd in self.cases(1000):
            with self.case():
                info = {}
                with contextlib.suppress(OSError):
                    rockridge.describe(area(rnd.randrange(230)), rnd.choice((0, 0, 14, 255)),
                                       blocks, info)
                self.assertTrue(info.get('name', b'x'))
                self.assertIsInstance(info.get('target', b''), bytes)

    def test_texts_and_names(self):
        folder = os.path.join(base.T, 'img')
        for rnd in self.cases(600):
            data = noise(rnd, rnd.choice((0, 1, 2, 7, 8, 9, 255, 256, 257)))
            if rnd.random() < 0.3:
                data = rnd.choice((b'\xff\xfe', b'\xfe\xff', b'\xef\xbb\xbf')) + data
            with self.case(data[:20]):
                text = indexed.decode_text(data)
                self.assertIsInstance(text, str)
                try:
                    found = indexed.find_data_file(os.path.join(folder, 'x.cue'), text)
                except ImageError:
                    continue
                self.assertTrue(os.path.isabs(found))
                self.assertFalse('\0' in found)


# --------------------------------------------------------------------------
# Mount points
# --------------------------------------------------------------------------

class Places(FuzzCase):

    def test_mount_points_for_any_name(self):
        """Every image gets a folder directly in the root, whatever it is called."""
        root = os.path.join(base.T, 'places')
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        parts = [b'a', b'Game', b' ', b'.', b'..', b'(2)', b'\xff', b'\r', b'\n', b'\t', b'\\',
                 b',', '\u00e9'.encode(), '\u6f22'.encode(), b'x' * 100, b'x' * 251, b'%s',
                 b'-', b'~']
        with mock.patch.dict(os.environ, OMNIMOUNT_ROOT=root):
            for rnd in self.cases(300):
                name = b''.join(rnd.choice(parts) for _ in range(rnd.randrange(1, 5)))
                name = os.fsdecode(name[:NAME_MAX - 4] + b'.cue')
                with self.case(name):
                    places = [mountpoints.MountPoint.pick('/images/' + name, suffix)
                              for suffix in ('', ' (track 99)')]
                    if rnd.random() < 0.5:      # taken by something else
                        open(os.path.join(places[0].path, 'file'), 'w').close()
                        places.append(mountpoints.MountPoint.pick('/images/' + name))
                        os.remove(os.path.join(places[0].path, 'file'))
                    self.assertEqual(len(set(place.path for place in places)), len(places))
                    for place in places:
                        self.assertEqual(os.path.dirname(place.path), root)
                        self.assertTrue(os.path.isdir(place.path))
                        place.tidy()
                        self.assertFalse(os.path.exists(place.path))
                    for place in places:
                        for made in (place.folder, place.root):
                            if made:
                                os.close(made.fd)

    def test_mount_table(self):
        """Whatever else is mounted, the table is read, and ours are found in it."""
        def escaped(name):
            for char in '\\ \t\n':
                name = name.replace(char, '\\%03o' % ord(char))
            return name

        for rnd in self.cases(150):
            pool = ['a', ' ', '\t', '\n', '\r', '\\', '\\040', '-', ' - ', '/', '\x85', '\u2028',
                    'é', os.fsdecode(b'\xff'), ',', '#']
            made = made_up_mounts(rnd, pool)
            lines = ['1 2 0:3 / %s rw,relatime shared:1 - fuse.omnimount %s ro,user_id=%d'
                     % (escaped(place), escaped(name), os.getuid()) for name, place in made.items()]
            lines += rnd.sample(['', 'x', '1 2 0:3 / /x rw - ext4', ' - ', '- - -',
                                 '1 2 0:3 / /y rw - fuse.omnimount /o ro,user_id=99999'], 3)
            rnd.shuffle(lines)
            path = os.path.join(base.T, 'mountinfo')
            with open(path, 'wb') as f:
                f.write(os.fsencode('\n'.join(lines) + '\n'))
            real_open = open
            with self.case(made), mock.patch.object(
                    mounts, 'open', lambda name, **how: real_open(path, **how), create=True):
                self.assertEqual(dict(mounts.mounted_images()), made)


def made_up_mounts(rnd, pool):
    """{image: mount point} of a few made-up mounts."""
    return {'/' + ''.join(rnd.choice(pool) for _ in range(rnd.randrange(1, 6))) + str(n):
            '/m' + ''.join(rnd.choice(pool) for _ in range(rnd.randrange(1, 6))) + str(n)
            for n in range(3)}


if __name__ == '__main__':
    unittest.main()
