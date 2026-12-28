# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Tests for omnimount.

    python3 tests/run.py                    # side by side
    python3 -m unittest discover -s tests   # one after the other

Test images are built on the fly with genisoimage.  The tests are grouped by
layer: container formats are checked against the BlockSource contract,
filesystems against the Volume contract (both without mounting anything), and
the last group mounts for real through the command line (needs fusermount3).
"""

import binascii
import calendar
import errno
import hashlib
import lzma
import os
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from array import array
from collections import OrderedDict
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from omnimount import containers, filesystems, fuse                # noqa: E402
from omnimount.containers import chdcodecs, chdfile               # noqa: E402
from omnimount.containers.sectors import detect_layout             # noqa: E402
from omnimount.containers.spans import SpanSource                  # noqa: E402
from omnimount.api import (BLOCK, ROOT_INO, BlockSource, Container, ContainerFormat,  # noqa: E402
                          FilesystemFormat, ImageError, Track, Volume)
from omnimount.filesystems import iso9660, rockridge               # noqa: E402
from omnimount.filesystems.highsierra import HighSierra            # noqa: E402
from omnimount.fuse import FuseServer                              # noqa: E402
from omnimount.filesystems.iso9660 import Iso9660                  # noqa: E402
from omnimount.images import candidates, image_keys, open_image    # noqa: E402
from omnimount.mountpoints import MountPoint                      # noqa: E402

OMNIMOUNT = os.environ.get('OMNIMOUNT_BIN') or os.path.join(ROOT, 'omnimount')  # command under test
SYNC = b'\x00' + b'\xff' * 10 + b'\x00'
GAME_AUDIO = b'\x11' * 800000    # where the audio of the GD-ROM will be; longer than a pregap
T = None                # temporary directory holding the fixtures
ISO = {}                # name -> bytes of a plain .iso built by genisoimage
BUILDERS = []           # functions that add a format's fixtures; run by setUpModule
LAYOUTS = []            # (image file, tree it must show) for the mount test


def fixtures(build):
    BUILDERS.append(build)
    return build


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------

def write(path, data=b''):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data if isinstance(data, bytes) else data.encode())


def genisoimage(name, tree, *options):
    out = os.path.join(T, name + '.iso')
    subprocess.run(['genisoimage', '-quiet', *options, '-o', out, os.path.join(T, tree)],
                   check=True, stderr=subprocess.DEVNULL)
    with open(out, 'rb') as f:
        ISO[name] = f.read()


def raw_sectors(iso, mode=1, subchannel=0):
    """Wrap 2048-byte blocks in raw 2352-byte sectors (mode 1, or mode 2 XA form 1),
    each followed by `subchannel` bytes."""
    out = []
    for i in range(0, len(iso), BLOCK):
        block = iso[i:i + BLOCK].ljust(BLOCK, b'\0')
        head = SYNC + bytes([0, 0, 0, mode])
        out.append((head + block + bytes(288) if mode == 1
                    else head + bytes([0, 0, 8, 0]) * 2 + block + bytes(280))
                   + b'\x55' * subchannel)
    return b''.join(out)


def msf(frames):
    return '%02d:%02d:%02d' % (frames // 4500, frames // 75 % 60, frames % 75)


def setUpModule():
    global T
    if not shutil.which('genisoimage'):
        raise unittest.SkipTest('genisoimage is needed to build the test images')
    T = tempfile.mkdtemp(prefix='omnimount-test-')

    # rich: everything Rock Ridge can express
    rich = os.path.join(T, 'rich')
    write(os.path.join(rich, 'a/b/c/d/e/f/g/h/i/j/k/deep.txt'), 'deep\n')
    write(os.path.join(rich, 'Dir With Spaces/A Long File Name With Mixed Case.Text'), 'hi\n')
    write(os.path.join(rich, 'ünïcödé/файл.txt'), 'x\n')
    write(os.path.join(rich, 'empty'))
    write(os.path.join(rich, 'run.sh'), '#!/bin/sh\necho ok\n')
    os.chmod(os.path.join(rich, 'run.sh'), 0o755)
    write(os.path.join(rich, 'L' * 200 + '.txt'), 'long\n')
    write(os.path.join(rich, 'big/random.bin'), os.urandom(300000))
    write(os.path.join(rich, 'big/exact-block'), os.urandom(BLOCK))
    write(os.path.join(rich, 'big/block-plus-1'), os.urandom(BLOCK + 1))
    for i in range(40):
        write(os.path.join(rich, 'big/f%d.txt' % i), 'file %d\n' % i)
    os.symlink('run.sh', os.path.join(rich, 'link-rel'))
    os.symlink('/etc/hostname', os.path.join(rich, 'link-abs'))
    os.symlink('Dir With Spaces/A Long File Name With Mixed Case.Text',
               os.path.join(rich, 'link-long'))

    # names: what Joliet can express;  simple: what plain ISO 9660 can
    write(os.path.join(T, 'names/Mixed Case Name.Text'), 'mixed\n')
    write(os.path.join(T, 'names/ünï/файл.txt'), 'x\n')
    write(os.path.join(T, 'simple/readme.txt'), 'read me\n')
    write(os.path.join(T, 'simple/data.bin'), os.urandom(10000))
    write(os.path.join(T, 'simple/sub/file1.txt'), 'one\n')

    genisoimage('rr', 'rich', '-R', '-J', '-V', 'RRTEST')
    genisoimage('joliet', 'names', '-J', '-joliet-long', '-V', 'JOLIET')
    genisoimage('plain', 'simple', '-V', 'PLAIN')
    genisoimage('session2', 'rich', '-R', '-C', '0,12000')   # blocks numbered from 12000
    write(os.path.join(T, 'game/1st_read.bin'), os.urandom(5000))
    write(os.path.join(T, 'game/music.raw'), GAME_AUDIO)       # stands where audio will be
    write(os.path.join(T, 'game/zdata/level1.dat'), os.urandom(30000))
    # like the audio of a real disc it takes up blocks but is not in the directory
    genisoimage('game', 'game', '-C', '0,45000', '-V', 'GAME', '-hide', 'music.raw')
    os.remove(os.path.join(T, 'game/music.raw'))

    # the same data in every container layout
    img = os.path.join(T, 'img')
    rr, plain = ISO['rr'], ISO['plain']
    write(os.path.join(img, 'mode1.bin'), raw_sectors(rr, 1))
    write(os.path.join(img, 'mode1.cue'),
          'FILE "mode1.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n')
    write(os.path.join(img, 'mode1.scram'), b'not an image')      # shares the cue's name
    write(os.path.join(img, 'mode2.bin'), raw_sectors(rr, 2))
    write(os.path.join(img, 'mode2.cue'),                         # wrong case, CRLF
          'FILE "MODE2.BIN" BINARY\r\n  TRACK 01 MODE2/2352\r\n    INDEX 01 00:00:00\r\n')
    write(os.path.join(img, 'cooked.iso'), plain)
    write(os.path.join(img, 'cooked.cue'),
          'FILE "cooked.iso" BINARY\n  TRACK 01 MODE1/2048\n    INDEX 01 00:00:00\n')
    write(os.path.join(img, 'bare.img'), raw_sectors(rr, 2))
    write(os.path.join(img, 'bare.iso'), plain)
    write(os.path.join(img, 'mixed, v1.bin'), raw_sectors(rr, 1) + os.urandom(2352 * 30))
    n = len(rr) // BLOCK
    write(os.path.join(img, 'mixed, v1.cue'),
          'FILE "mixed, v1.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
          '  TRACK 02 AUDIO\n    INDEX 00 %s\n    INDEX 01 %s\n' % (msf(n), msf(n + 10)))
    write(os.path.join(img, 'audio.bin'), os.urandom(2352 * 20))
    write(os.path.join(img, 'audiofirst.cue'),
          'FILE "audio.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
          'FILE "mode1.bin" BINARY\n  TRACK 02 MODE1/2352\n    INDEX 01 00:00:00\n')
    write(os.path.join(img, 'offset.bin'), os.urandom(2352 * 20) + raw_sectors(plain, 1))
    write(os.path.join(img, 'offset.cue'),
          'FILE "offset.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
          '  TRACK 02 MODE1/2352\n    INDEX 01 %s\n' % msf(20))
    write(os.path.join(img, 'audioonly.cue'),
          'FILE "audio.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n')
    write(os.path.join(img, 'session2.bin'),
          os.urandom(2352 * 50) + raw_sectors(ISO['session2'], 1))
    write(os.path.join(img, 'session2.cue'),                      # data track at 02:40:00
          'FILE "session2.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
          '  TRACK 02 MODE1/2352\n    PREGAP %s\n    INDEX 01 %s\n' % (msf(11950), msf(50)))
    for build in BUILDERS:
        build()


def tearDownModule():
    if T:
        shutil.rmtree(T, ignore_errors=True)
    ISO.clear()
    del LAYOUTS[:]


def image(name):
    return os.path.join(T, 'img', name)


# --------------------------------------------------------------------------
# Comparing trees
# --------------------------------------------------------------------------

def describe_dir(top):
    """{relative path: (type, permissions without write bits, link target, sha1)}"""
    found = {}
    for folder, dirs, files in os.walk(top):
        for name in dirs + files:
            path = os.path.join(folder, name)
            st = os.lstat(path)
            rel = os.path.relpath(path, top)
            if stat.S_ISLNK(st.st_mode):
                found[rel] = ('link', None, os.readlink(path), None)
            elif stat.S_ISDIR(st.st_mode):
                found[rel] = ('dir', None, None, None)
            else:
                with open(path, 'rb') as f:
                    digest = hashlib.sha1(f.read()).hexdigest()
                found[rel] = ('file', st.st_mode & 0o111, None, digest)
    return found


def describe_volume(volume):
    """The same description, obtained only through the Volume contract."""
    found = {}

    def walk(directory, prefix):
        for node in volume.children(directory):
            rel = os.path.join(prefix, os.fsdecode(node.name))
            if stat.S_ISLNK(node.mode):
                found[rel] = ('link', None, os.fsdecode(node.target), None)
            elif node.is_dir:
                found[rel] = ('dir', None, None, None)
                walk(node, rel)
            else:
                data = volume.read(node, 0, node.size)
                found[rel] = ('file', node.mode & 0o111, None, hashlib.sha1(data).hexdigest())

    walk(volume.node(ROOT_INO), '')
    return found


class MemorySource(BlockSource):
    """A BlockSource over bytes: lets filesystems be tested without any container."""

    def __init__(self, data):
        self.data = data

    layout = 'in memory'

    def read(self, pos, size):
        if pos < 0:
            raise OSError('negative position')
        return self.data[pos:pos + size]


def image_key(path):
    return image_keys(path)[0]


def track(address=0):
    return Track(number=1, kind='test', is_data=True, file='', address=address)


# --------------------------------------------------------------------------
# Contracts
# --------------------------------------------------------------------------

class Contracts(unittest.TestCase):

    def test_registered_formats_implement_the_contracts(self):
        for fmt in containers.FORMATS:
            self.assertIsInstance(fmt, ContainerFormat)
            self.assertTrue(fmt.name)
        for fmt in filesystems.FORMATS:
            self.assertIsInstance(fmt, FilesystemFormat)
            self.assertTrue(fmt.name)

    def test_incomplete_implementations_cannot_be_created(self):
        class Half(BlockSource):
            layout = 'x'
        for incomplete in (Half, BlockSource, Container, ContainerFormat, Volume,
                           FilesystemFormat):
            with self.assertRaises(TypeError):
                incomplete()

    def test_tracks_are_values(self):
        self.assertEqual(track(5), track(5))
        self.assertNotEqual(track(5), track(6))
        self.assertEqual(len({track(5), track(5), track(6)}), 2)
        self.assertIn('address=5', repr(track(5)))
        with self.assertRaises(AttributeError):
            track().address = 1
        with self.assertRaises(TypeError):
            Track(number=1)

    def test_api_module_stands_alone(self):
        code = ('import sys; sys.path.insert(0, %r); import omnimount.api; '
                'extra = [m for m in sys.modules if m.startswith("omnimount.")'
                ' and m != "omnimount.api"]; sys.exit(1 if extra else 0)'
                % os.path.join(ROOT, 'src'))
        self.assertEqual(subprocess.run([sys.executable, '-c', code]).returncode, 0)


# --------------------------------------------------------------------------
# Containers, against the BlockSource contract
# --------------------------------------------------------------------------

class ContainerCase(unittest.TestCase):

    def check_source(self, source, expected):
        """What every BlockSource must do, whatever the format behind it."""
        end = len(expected)
        for pos, size in ((0, BLOCK), (0, 1), (BLOCK - 1, 2), (BLOCK, BLOCK), (5, 3 * BLOCK),
                          (16 * BLOCK + 1, 5), (7 * BLOCK + 100, 70000), (end - 10, 10),
                          (0, end)):
            self.assertEqual(source.read(pos, size), expected[pos:pos + size], (pos, size))
        self.assertEqual(source.read(0, 0), b'')
        self.assertEqual(source.read(end - 10, 100)[:10], expected[-10:])   # short at the end
        self.assertEqual(source.read(end + 10 * BLOCK, 10), b'')
        self.assertIsInstance(source.layout, str)
        source.close()
        self.assertIsInstance(source.layout, str)       # still known: "info" asks afterwards

    def open(self, name, number=None):
        fmt, key = containers.identify(image(name))
        container = fmt.open(key)
        chosen = candidates(container, number)[0]
        return container, chosen, container.open_track(chosen)


class Containers(ContainerCase):

    def test_cue_mode1(self):
        container, chosen, source = self.open('mode1.cue')
        self.assertEqual((chosen.number, chosen.kind, chosen.is_data), (1, 'MODE1/2352', True))
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +16')
        self.check_source(source, ISO['rr'])

    def test_cue_mode2_with_crlf_and_wrong_case_file_name(self):
        _, chosen, source = self.open('mode2.cue')
        self.assertEqual(chosen.file, image('mode2.bin'))
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +24')
        self.check_source(source, ISO['rr'])

    def test_cue_with_subchannel_data(self):
        for mode in (1, 2):
            write(image('sub%d.bin' % mode), raw_sectors(ISO['rr'], mode, 96))
            write(image('sub%d.cue' % mode), 'FILE "sub%d.bin" BINARY\n  TRACK 01 MODE%d/2448\n'
                  '    INDEX 01 00:00:00\n' % (mode, mode))
            self.assertEqual(containers.image_of(image('sub%d.bin' % mode)),
                             image('sub%d.cue' % mode))
            _, chosen, source = self.open('sub%d.cue' % mode)
            self.assertEqual((chosen.kind, chosen.sector_size), ('MODE%d/2448' % mode, 2448))
            self.check_source(source, ISO['rr'])

    def test_cue_names_a_file_without_quotes(self):
        write(image('un quoted.bin'), raw_sectors(ISO['rr'], 1))
        for line in ('un quoted.bin BINARY', 'un quoted.bin', '  un quoted.bin   Binary  ',
                     'UN QUOTED.BIN MOTOROLA ; x', 'un quoted.bin SOMETHING',
                     '"un quoted.bin" BINARY', '"un quoted.bin"BINARY'):
            write(image('unquoted.cue'),
                  'FILE %s\r\n  TRACK 01 MODE1/2352\r\n    INDEX 01 00:00:00\r\n' % line)
            _, chosen, source = self.open('unquoted.cue')
            self.assertEqual(chosen.file, image('un quoted.bin'), line)
            source.close()

    def test_cue_of_a_disc_that_was_added_to(self):
        first, second, later = two_sessions()
        blocks = len(first) // BLOCK
        write(image('added1.bin'), raw_sectors(first, 1))
        write(image('added2.bin'), raw_sectors(later, 1))
        write(image('added2 pregap.bin'), raw_sectors(bytes(150 * BLOCK) + later, 1))
        write(image('added all.bin'), raw_sectors(first + later, 1))
        begin = 'REM SESSION 01\nFILE "%s" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
        between = ('REM LEAD-OUT %s\nREM SESSION 02\nREM LEAD-IN 01:00:00\nREM PREGAP 00:02:00\n'
                   % msf(blocks))
        track = '  TRACK 02 MODE1/2352\n'
        for name, sheet in (
                ('files', begin % 'added1.bin' + between + 'FILE "added2.bin" BINARY\n' + track +
                 '    INDEX 01 00:00:00\n'),
                ('stated', begin % 'added1.bin' + between + 'FILE "added2.bin" BINARY\n' + track +
                 '    PREGAP 00:02:00\n    INDEX 01 00:00:00\n'),
                ('stored', begin % 'added1.bin' + between + 'FILE "added2 pregap.bin" BINARY\n' +
                 track + '    INDEX 00 00:00:00\n    INDEX 01 00:02:00\n'),
                ('one', begin % 'added all.bin' + between + track +
                 '    INDEX 01 %s\n' % msf(blocks))):
            with self.subTest(name):
                write(image('added %s.cue' % name), sheet)
                container, _, source = self.open('added %s.cue' % name)
                source.close()
                self.assertEqual([(t.session, t.address) for t in container.tracks],
                                 [(1, 0), (2, second)])
                check_sessions(self, 'added %s.cue' % name)

    def test_cue_cooked(self):
        _, _, source = self.open('cooked.cue')
        self.assertEqual(source.layout, '2048 bytes/sector, user data at +0')
        self.check_source(source, ISO['plain'])

    def test_cue_data_then_audio_in_one_file(self):
        container, chosen, source = self.open('mixed, v1.cue')
        self.assertEqual([t.is_data for t in container.tracks], [True, False])
        self.check_source(source, ISO['rr'])          # must stop where the audio starts

    def test_cue_audio_then_data_in_one_file(self):
        _, chosen, source = self.open('offset.cue')
        self.assertEqual((chosen.number, chosen.address), (2, 20))
        self.assertEqual(source.read(0, len(ISO['plain'])), ISO['plain'])
        source.close()

    def test_cue_audio_then_data_in_separate_files(self):
        _, chosen, source = self.open('audiofirst.cue')
        self.assertEqual((chosen.number, chosen.file), (2, image('mode1.bin')))
        self.check_source(source, ISO['rr'])

    def test_cue_pregap_counts_towards_the_disc_address(self):
        _, chosen, source = self.open('session2.cue')
        self.assertEqual(chosen.address, 12000)
        self.check_source(source, ISO['session2'])

    def test_position_beyond_what_the_system_can_count(self):
        for name in ('mode1.cue', 'cooked.cue'):
            _, _, source = self.open(name)
            for pos in ((1 << 63) - 1, 1 << 63, 1 << 70):
                self.assertEqual(source.read(pos, 10), b'')
            source.close()

    def test_bare_raw_image(self):
        container, chosen, source = self.open('bare.img')
        self.assertEqual((len(container.tracks), chosen.kind), (1, 'raw image'))
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +24')
        self.check_source(source, ISO['rr'])

    def test_bare_raw_image_with_subchannel_data(self):
        for mode, name in ((1, 'baresub1.mdf'), (2, 'baresub2.bin')):
            write(image(name), raw_sectors(ISO['rr'], mode, 96))
            _, chosen, source = self.open(name)
            self.assertEqual(chosen.kind, 'raw image')
            self.assertEqual(source.layout,
                             '2448 bytes/sector, user data at +%d' % (16 if mode == 1 else 24))
            self.check_source(source, ISO['rr'])
            opened = open_image(image(name))
            self.assertEqual(describe_volume(opened.volume),
                             describe_dir(os.path.join(T, 'rich')))
            opened.source.close()

    def test_sector_size_when_no_other_sector_tells(self):
        sector = raw_sectors(bytes(BLOCK), 1)
        for name, data in (('one.bin', sector), ('onesub.bin', sector + bytes(96)),
                           ('oneaudio.bin', sector + b'\x55' * 2352 * 3)):
            write(image('single/' + name), data)
            with open(image('single/' + name), 'rb') as f:
                self.assertEqual(detect_layout(f.fileno()), (2352, 16), name)

    def test_bare_cooked_image(self):
        _, _, source = self.open('bare.iso')
        self.check_source(source, ISO['plain'])

    def test_data_file_belongs_to_the_cue_sheet_that_names_it(self):
        self.assertEqual(image_key(image('mode1.bin')), image('mode1.cue'))
        self.assertEqual(image_key(image('mode2.bin')), image('mode2.cue'))
        self.assertEqual(image_key(image('mode1.cue')), image('mode1.cue'))

    def test_unrelated_file_with_the_cue_sheets_name_is_not_claimed(self):
        self.assertEqual(image_key(image('mode1.scram')), image('mode1.scram'))
        with self.assertRaisesRegex(ImageError, 'does not look like a CD image'):
            open_image(image('mode1.scram'))

    def test_what_a_file_manager_should_offer_to_mount(self):
        for name, expected in (('mode1.cue', 'mode1.cue'), ('mode1.bin', 'mode1.cue'),
                               ('cooked.iso', 'cooked.cue'), ('bare.img', 'bare.img'),
                               ('bare.iso', None),            # the desktop mounts these itself
                               ('mode1.scram', None), ('audio.bin', None),   # its cue has another name
                               ('missing.bin', None),
                               ('audioonly.cue', None)):      # nothing on it to mount
            self.assertEqual(containers.image_of(image(name)), expected and image(expected), name)
        for fmt in containers.FORMATS:
            self.assertTrue(all(s == s.lower() and s.startswith('.') for s in fmt.suffixes))

    def test_errors(self):
        with self.assertRaisesRegex(ImageError, 'no data track'):
            open_image(image('audioonly.cue'))
        with self.assertRaisesRegex(ImageError, 'no track 7'):
            open_image(image('mode1.cue'), 7)
        with self.assertRaisesRegex(ImageError, 'not a data track'):
            open_image(image('mixed, v1.cue'), 2)
        with self.assertRaisesRegex(ImageError, 'no such file'):
            open_image(image('missing.cue'))
        with self.assertRaisesRegex(ImageError, 'no filesystem found'):
            write(image('junk.bin'), SYNC + bytes([0, 0, 0, 1]) + os.urandom(2352 * 40))
            open_image(image('junk.bin'))


@fixtures
def build_awkward():
    """Images as they come from other systems, and broken ones (all in odd/)."""
    plain = raw_sectors(ISO['plain'], 1)
    cue = 'FILE "%s" BINARY\r\n  TRACK 01 MODE1/2352\r\n    INDEX 01 00:00:00\r\n'
    write(image('odd/data/sub.bin'), plain)
    write(image('odd/sub.cue'), cue % 'Data\\Sub.BIN')         # a folder, the wrong case
    write(image('odd/wide.bin'), plain)
    write(image('odd/wide.cue'), (cue % 'wide.bin').encode('utf-16'))
    write(image('odd/widele.cue'), (cue % 'wide.bin').encode('utf-16-le'))   # no byte order mark
    write(image('odd/Multi (Track 1).BIN'), plain)
    write(image('odd/Multi (Track 2).BIN'), os.urandom(2352 * 20))
    write(image('odd/multi.cue'),
          cue % 'multi (track 1).bin' +
          'FILE "multi (track 2).bin" BINARY\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n')
    write(image('odd/named.mdf'), plain)                       # not what a cue's file is called
    write(image('odd/named.cue'), cue % 'named.mdf')
    write(image('odd/album.cue'), 'FILE "album.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n')
    write(image('odd/noname.bin'), plain)
    write(image('odd/noname.cue'), cue % '')
    write(image('odd/loose.mdf'), plain)
    write(image('odd/loose.mds'), mds_bytes([dict(
        point=1, mode=0xaa, subchannel=0, sector_size=2352, start_sector=0, start_offset=0,
        length=10)])[:-1])                                     # the name never ends
    write(image('odd/tiny.bin'), SYNC)


class AwkwardImages(ContainerCase):

    def test_cue_names_a_file_in_a_folder(self):
        _, chosen, source = self.open('odd/sub.cue')
        self.assertEqual(chosen.file, image('odd/data/sub.bin'))
        self.check_source(source, ISO['plain'])

    def test_cue_in_utf16(self):
        for name in ('odd/wide.cue', 'odd/widele.cue'):
            _, chosen, source = self.open(name)
            self.assertEqual(chosen.file, image('odd/wide.bin'), name)
            self.check_source(source, ISO['plain'])

    def test_file_manager_and_command_agree_on_the_image(self):
        for name, expected in (('odd/Multi (Track 1).BIN', 'odd/multi.cue'),
                               ('odd/Multi (Track 2).BIN', 'odd/multi.cue'),
                               ('odd/named.mdf', 'odd/named.cue'),
                               ('odd/wide.bin', 'odd/wide.cue'),
                               ('odd/data/sub.bin', 'odd/data/sub.bin')):
            self.assertEqual(image_key(image(name)), image(expected), name)
            self.assertEqual(containers.image_of(image(name)), image(expected), name)

    def test_folder_is_listed_once_however_many_formats_look(self):
        for name in ('audio.bin', 'mode1.bin', 'gd/stray.bin'):     # nobody's, a cue's, nobody's
            with mock.patch('os.listdir', wraps=os.listdir) as listdir:
                containers.image_of(image(name))
            self.assertEqual([call[0][0] for call in listdir.call_args_list],
                             [os.path.dirname(image(name))], name)

    def test_index_is_read_once_to_find_it_and_to_open_it(self):
        read_text = containers.cue.read_text
        for look in (containers.image_of, lambda path: open_image(path).source.close()):
            with mock.patch.object(containers.cue, 'read_text', wraps=read_text) as read:
                look(image('mode1.bin'))
                self.assertEqual(read.call_count, 1)
                look(image('mode1.bin'))                # but is looked at anew the next time
                self.assertEqual(read.call_count, 2)

    def test_audio_only_images_are_not_offered(self):
        self.assertIsNone(containers.image_of(image('odd/album.cue')))
        self.assertEqual(image_key(image('odd/album.cue')), image('odd/album.cue'))

    def test_broken_indexes_claim_nothing_and_fail_politely(self):
        for name in ('odd/noname.bin', 'odd/loose.mdf'):
            self.assertEqual(image_key(image(name)), image(name), name)       # a bare image
            self.assertEqual(containers.image_of(image(name)), image(name), name)
        for name, message in (('odd/noname.cue', 'does not name its data file'),
                              ('odd/loose.mds', 'is damaged'),
                              ('odd/tiny.bin', 'does not look like a CD image')):
            with self.assertRaisesRegex(ImageError, message):
                open_image(image(name))
        self.assertIsNone(containers.image_of(os.path.join(T, 'img')))       # a folder
        self.assertEqual(image_key(os.path.join(T, 'img')), os.path.join(T, 'img'))


# --------------------------------------------------------------------------
# CloneCD
# --------------------------------------------------------------------------

def two_sessions():
    """(first session, block number the second starts at, second session): the
    tree "simple" and then what is in "added", in the way a disc is added to."""
    if 'later' not in ISO:
        write(os.path.join(T, 'added/new.txt'), 'new\n')
        write(os.path.join(T, 'added/more/new.bin'), os.urandom(9000))
        genisoimage('first', 'simple', '-R', '-V', 'FIRST')
        genisoimage('later', 'added', '-R', '-V', 'LATER', '-M', os.path.join(T, 'first.iso'),
                    '-C', '0,%d' % (len(ISO['first']) // BLOCK + 11400))
        shutil.copytree(os.path.join(T, 'simple'), os.path.join(T, 'both'))
        for name in os.listdir(os.path.join(T, 'added')):
            shutil.move(os.path.join(T, 'added', name), os.path.join(T, 'both', name))
    return ISO['first'], len(ISO['first']) // BLOCK + 11400, ISO['later']


def check_sessions(case, name):
    """An image of the two sessions shows both by default, the first on request."""
    for number, label, tree, called in ((None, 'LATER', 'both', ''), (2, 'LATER', 'both', ''),
                                        (1, 'FIRST', 'simple', ' (track 1)')):
        opened = open_image(image(name), number)
        case.assertEqual((opened.name, opened.volume.label), (image(name) + called, label))
        case.assertEqual(describe_volume(opened.volume), describe_dir(os.path.join(T, tree)))
        opened.source.close()


def ccd_text(sessions):
    """A .ccd index.  `sessions` is a list of (tracks, lead-out address); a track
    is (number, control, address, mode, index 0, index 1)."""
    out = ['[CloneCD]', 'Version=3', '[Disc]', 'Sessions=%d' % len(sessions)]
    count = 0

    def entry(session, point, control, lba):
        nonlocal count
        out.extend(['[Entry %d]' % count, 'Session=%d' % session, 'Point=0x%02x' % point,
                    'ADR=0x01', 'Control=0x%02x' % control, 'TrackNo=0', 'ALBA=-150',
                    'PLBA=%d' % lba])
        count += 1

    for number, (tracks, lead_out) in enumerate(sessions, 1):
        out.extend(['[Session %d]' % number, 'PreGapMode=1', 'PreGapSubC=0'])
        entry(number, 0xa0, 4, 4350)
        entry(number, 0xa1, 4, 4350)
        entry(number, 0xa2, 4, lead_out)
        for track in tracks:
            entry(number, track[0], track[1], track[2])
    for tracks, _ in sessions:
        for track, _, _, mode, index0, index1 in tracks:
            out.extend(['[TRACK %d]' % track, 'MODE=%d' % mode])
            if index0 is not None:
                out.append('INDEX 0=%d' % index0)
            out.append('INDEX 1=%d' % index1)
    return '\r\n'.join(out) + '\r\n'


@fixtures
def build_clonecd():
    rr, n = ISO['rr'], len(ISO['rr']) // BLOCK
    # one data track
    write(image('clone.img'), raw_sectors(rr, 1))
    write(image('clone.ccd'), ccd_text([([(1, 4, 0, 1, None, 0)], n)]))
    # mode 2 data, then audio with a 150-sector pregap that is part of the file
    write(image('clonemix.img'), raw_sectors(rr, 2) + os.urandom(2352 * 180))
    write(image('clonemix.ccd'), ccd_text([([(1, 4, 0, 2, None, 0),
                                              (2, 0, n + 150, 0, n, n + 150)], n + 180)]))
    # an audio session, then a data session: 11400 sectors apart on disc, adjacent in the file
    write(image('clone2.img'), os.urandom(2352 * 40) + raw_sectors(ISO['session2'], 1))
    write(image('clone2.ccd'), ccd_text([
        ([(1, 0, 0, 0, None, 0)], 40),
        ([(2, 4, 12000, 1, None, 12000)], 12000 + len(ISO['session2']) // BLOCK)]))
    first, second, later = two_sessions()
    write(image('added.img'), raw_sectors(first, 1) + raw_sectors(later, 1))
    write(image('added.ccd'), ccd_text([
        ([(1, 4, 0, 1, None, 0)], len(first) // BLOCK),
        ([(2, 4, second, 1, None, second)], second + len(later) // BLOCK)]))
    write(image('notclone.ccd'), 'something else entirely')
    LAYOUTS.extend([('clone.ccd', 'rich'), ('clonemix.img', 'rich'), ('clone2.ccd', 'rich'),
                    ('added.ccd', 'both')])


class CloneCD(ContainerCase):

    def test_single_data_track(self):
        container, chosen, source = self.open('clone.ccd')
        self.assertEqual((chosen.number, chosen.kind, chosen.file),
                         (1, 'MODE1/2352', image('clone.img')))
        self.check_source(source, ISO['rr'])

    def test_data_then_audio(self):
        container, chosen, source = self.open('clonemix.ccd')
        self.assertEqual([(t.number, t.is_data, t.kind) for t in container.tracks],
                         [(1, True, 'MODE2/2352'), (2, False, 'AUDIO')])
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +24')
        self.check_source(source, ISO['rr'])              # stops before the audio pregap
        audio = container.tracks[1]
        self.assertEqual(audio.offset, (len(ISO['rr']) // BLOCK + 150) * 2352)

    def test_second_session_follows_the_first_in_the_file(self):
        _, chosen, source = self.open('clone2.ccd')
        self.assertEqual((chosen.number, chosen.address, chosen.offset), (2, 12000, 40 * 2352))
        self.check_source(source, ISO['session2'])

    def test_disc_that_was_added_to(self):
        check_sessions(self, 'added.ccd')

    def test_track_that_begins_before_the_file(self):
        shutil.copy(image('clone.img'), image('before.img'))
        for index in (-1, -(1 << 62)):
            write(image('before.ccd'), ccd_text([([(1, 4, 0, 1, None, index)], 1000)]))
            with self.assertRaisesRegex(ImageError, 'no filesystem found'):
                open_image(image('before.ccd'))

    def test_later_session_without_a_filesystem(self):
        first, second, _ = two_sessions()
        write(image('nothing.img'), raw_sectors(first, 1) + os.urandom(2352 * 300))
        write(image('nothing.ccd'), ccd_text([
            ([(1, 4, 0, 1, None, 0)], len(first) // BLOCK),
            ([(2, 4, second, 1, None, second)], second + 300)]))
        opened = open_image(image('nothing.ccd'))
        self.assertEqual((opened.name, opened.track.number), (image('nothing.ccd'), 1))
        opened.source.close()
        with self.assertRaisesRegex(ImageError, 'no filesystem .*track 2'):
            open_image(image('nothing.ccd'), 2)

    def test_claims(self):
        self.assertEqual(image_key(image('clone.img')), image('clone.ccd'))
        self.assertEqual(containers.image_of(image('clone.ccd')), image('clone.ccd'))
        self.assertEqual(containers.image_of(image('clone.img')), image('clone.ccd'))
        self.assertIsNone(containers.image_of(image('notclone.ccd')))
        with self.assertRaisesRegex(ImageError, 'does not look like a CD image'):
            open_image(image('notclone.ccd'))


# --------------------------------------------------------------------------
# Alcohol 120%
# --------------------------------------------------------------------------

def mds_bytes(tracks, name='*.mdf', wide=False, medium=0, more=(), sessions=1):
    """An .mds index, all sessions but the first with one track.  A track is a dict with point, mode,
    subchannel, sector_size, start_sector, start_offset and length (None: no
    extra block; on a DVD the length stands where the block would be named).
    `more` are the files after the first when it is split."""
    blocks = [dict(point=p, mode=0, subchannel=0, sector_size=0, start_sector=0,
                   start_offset=0, length=None) for p in (0xa0, 0xa1, 0xa2)] + tracks
    blocks_at = 88 + 24 * sessions
    extra_at = blocks_at + 80 * len(blocks)
    footer_at = extra_at + 8 * len(blocks)
    name_at = footer_at + 16 * (1 + len(more))
    out = bytearray(struct.pack('<16s2BHH58xII', b'MEDIA DESCRIPTOR', 1, 5, medium, sessions, 88, 0))
    assert len(out) == 88
    for session in range(sessions):
        before = len(blocks) - sessions + session if session else 0
        count = 1 if session else len(blocks) - sessions + 1
        out += struct.pack('<iiHBBHHII', -150, 0, session + 1, count, 3, 1, len(tracks), 0,
                           blocks_at + 80 * before)
    for i, t in enumerate(blocks):
        is_track = t['point'] < 99
        extra = extra_at + 8 * i if t['length'] is not None else 0
        if medium >= 0x10:
            extra = t['length'] or 0
        out += struct.pack('<5B7xIH18xIQII24x', t['mode'], t['subchannel'], 0x14, 0, t['point'],
                           extra, t['sector_size'], t['start_sector'], t['start_offset'],
                           1 + len(more) if is_track else 0, footer_at if is_track else 0)
    for t in blocks:
        out += struct.pack('<II', 0, t['length'] or 0)
    names = b''
    for name in (name,) + tuple(more):
        out += struct.pack('<IIII', name_at + len(names), 1 if wide else 0, 0, 0)
        names += name.encode('utf-16-le') + b'\0\0' if wide else name.encode() + b'\0'
    return bytes(out) + names


@fixtures
def build_alcohol():
    rr, n = ISO['rr'], len(ISO['rr']) // BLOCK
    write(image('alcohol.mdf'), raw_sectors(rr, 1))
    write(image('alcohol.mds'), mds_bytes([dict(
        point=1, mode=0xaa, subchannel=0, sector_size=2352, start_sector=0, start_offset=0,
        length=n)]))
    # mode 2 with subchannel data after every sector, then an audio track
    write(image('alcoholsub.mdf'), raw_sectors(rr, 2, 96) + os.urandom(2448 * 20))
    write(image('alcoholsub.mds'), mds_bytes([
        dict(point=1, mode=0xab, subchannel=8, sector_size=2448, start_sector=0,
             start_offset=0, length=n),
        dict(point=2, mode=0xa9, subchannel=8, sector_size=2448, start_sector=n + 150,
             start_offset=n * 2448, length=20)]))
    # the DVD flavour: 2048-byte sectors, no extra block, the file named in UTF-16
    write(image('Alcohol DVD.MDF'), ISO['plain'])
    write(image('alcoholdvd.mds'), mds_bytes([dict(
        point=1, mode=0x02, subchannel=0, sector_size=2048, start_sector=0, start_offset=0,
        length=None)], name='alcohol dvd.mdf', wide=True))
    first, second, later = two_sessions()
    write(image('mdsadded.mdf'), raw_sectors(first, 1) + raw_sectors(later, 1))
    write(image('mdsadded.mds'), mds_bytes([
        dict(point=1, mode=0xaa, subchannel=0, sector_size=2352, start_sector=0, start_offset=0,
             length=len(first) // BLOCK),
        dict(point=2, mode=0xaa, subchannel=0, sector_size=2352, start_sector=second,
             start_offset=len(first) // BLOCK * 2352, length=len(later) // BLOCK)], sessions=2))
    write(image('truncated.mds'), mds_bytes([dict(
        point=1, mode=0xaa, subchannel=0, sector_size=2352, start_sector=0, start_offset=0,
        length=n)])[:150])
    LAYOUTS.extend([('alcohol.mds', 'rich'), ('alcoholsub.mdf', 'rich'),
                    ('alcoholdvd.mds', 'simple')])


class Alcohol(ContainerCase):

    def test_single_data_track(self):
        _, chosen, source = self.open('alcohol.mds')
        self.assertEqual((chosen.number, chosen.kind, chosen.file),
                         (1, 'MODE1/2352', image('alcohol.mdf')))
        self.check_source(source, ISO['rr'])

    def test_subchannel_data_is_skipped(self):
        container, chosen, source = self.open('alcoholsub.mds')
        self.assertEqual([(t.number, t.is_data, t.kind) for t in container.tracks],
                         [(1, True, 'MODE2/2448'), (2, False, 'AUDIO/2448')])
        self.assertEqual(source.layout, '2448 bytes/sector, user data at +24')
        self.check_source(source, ISO['rr'])

    def test_dvd_with_named_data_file(self):
        _, chosen, source = self.open('alcoholdvd.mds')
        self.assertEqual((chosen.kind, chosen.file), ('MODE1/2048', image('Alcohol DVD.MDF')))
        self.check_source(source, ISO['plain'])

    def test_claims(self):
        self.assertEqual(image_key(image('alcohol.mdf')), image('alcohol.mds'))
        self.assertEqual(containers.image_of(image('alcoholsub.mdf')), image('alcoholsub.mds'))
        self.assertEqual(containers.image_of(image('alcohol.mds')), image('alcohol.mds'))
        write(image('other.mds'), b'not an index at all')
        self.assertIsNone(containers.image_of(image('other.mds')))

    def test_disc_that_was_added_to(self):
        check_sessions(self, 'mdsadded.mds')

    def test_dvd_that_states_its_length(self):
        for medium in (0x10, 0x12):
            write(image('dvdlength.mds'), mds_bytes([dict(
                point=1, mode=0xaa, subchannel=0, sector_size=2048, start_sector=0,
                start_offset=0, length=2295104)], name='alcohol dvd.mdf', medium=medium))
            _, _, source = self.open('dvdlength.mds')
            self.check_source(source, ISO['plain'])

    def test_image_split_into_several_files(self):
        def split(name, data, stride, medium, length, **track):
            step = len(data) // stride // 3 * stride
            pieces = (data[:step], data[step:2 * step], data[2 * step:])
            names = [name + ending for ending in ('.mdf', '.md1', '.md2')]
            for each, piece in zip(names, pieces):
                write(image(each), piece)
            write(image(name + '.mds'), mds_bytes([dict(
                point=1, subchannel=0, sector_size=stride, start_sector=0, start_offset=0,
                length=length, **track)], name=names[0], more=names[1:], medium=medium))

        split('splitdvd', ISO['rr'], 2048, 0x10, 5000, mode=0xaa)
        blocks = len(ISO['rr']) // BLOCK
        split('splitcd', raw_sectors(ISO['rr'], 2) + bytes(2352 * 9), 2352, 0, blocks, mode=0xab)
        for name in ('splitdvd', 'splitcd'):
            for ending in ('.mdf', '.md1', '.md2', '.mds'):
                self.assertEqual(image_key(image(name + ending)), image(name + '.mds'))
            _, _, source = self.open(name + '.mds')
            self.assertIn(', in 3 files', source.layout)
            self.check_source(source, ISO['rr'])
            opened = open_image(image(name + '.mds'))
            self.assertEqual(describe_volume(opened.volume), describe_dir(os.path.join(T, 'rich')))
            opened.source.close()
        os.remove(image('splitdvd.md2'))
        before = os.listdir('/proc/self/fd')
        with self.assertRaisesRegex(ImageError, 'cannot open .*splitdvd.md2'):
            open_image(image('splitdvd.mds'))
        self.assertEqual(os.listdir('/proc/self/fd'), before)

    def test_damaged_index(self):
        with self.assertRaisesRegex(ImageError, 'damaged'):
            open_image(image('truncated.mds'))


# --------------------------------------------------------------------------
# Dreamcast GD-ROM
# --------------------------------------------------------------------------

REDUMP_LOW = """\
REM SINGLE-DENSITY AREA
FILE "Game (Track 1).bin" BINARY
  TRACK 01 MODE1/2352
    INDEX 01 00:00:00
FILE "Game (Track 2).bin" BINARY
  TRACK 02 AUDIO
    INDEX 00 00:00:00
    INDEX 01 00:02:00
"""
REDUMP_HIGH = """\
REM HIGH-DENSITY AREA
FILE "Game (Track 3).bin" BINARY
  TRACK 03 MODE1/2352
    INDEX 01 00:00:00
FILE "Game (Track 4).bin" BINARY
  TRACK 04 AUDIO
    INDEX 00 00:00:00
    INDEX 01 00:02:00
FILE "Game (Track 5).bin" BINARY
  TRACK 05 MODE1/2352
    INDEX 00 00:00:00
    INDEX 01 00:03:00
"""


@fixtures
def build_gdrom():
    # The game's filesystem, numbered from block 45000, cut in three: the part
    # taken up by music.raw becomes an audio track, as on a real disc, so the files
    # after it end up in a later data track than the directory.
    game = ISO['game']
    first, rest = divmod(game.index(GAME_AUDIO), BLOCK)
    after = first + -(-len(GAME_AUDIO) // BLOCK)
    assert rest == 0
    assert 16 < first < after < len(game) // BLOCK
    gd = os.path.join(T, 'img', 'gd')
    write(os.path.join(gd, 'track01.bin'), raw_sectors(ISO['plain'], 1))
    write(os.path.join(gd, 'track02.raw'), os.urandom(2352 * 10))
    write(os.path.join(gd, 'track03.bin'), raw_sectors(game[:first * BLOCK], 1))
    write(os.path.join(gd, 'track04.raw'), os.urandom(2352 * (after - first)))
    write(os.path.join(gd, 'Track 05.bin'), raw_sectors(game[after * BLOCK:], 1))
    write(os.path.join(gd, 'disc.gdi'),
          '5\r\n1 0 4 2352 track01.bin 0\r\n2 600 0 2352 track02.raw 0\r\n'
          '3 45000 4 2352 track03.bin 0\r\n4 %d 0 2352 track04.raw 0\r\n'
          '5 %d 4 2352 "track 05.bin" 0\r\n' % (45000 + first, 45000 + after))
    write(os.path.join(gd, 'stray.bin'), b'nothing to do with the disc')
    # the same with the last sector of track 3 lost, which ends 1st_read.bin
    write(image('gdcut/track03.bin'), raw_sectors(game[:(first - 1) * BLOCK], 1))
    write(image('gdcut/track05.bin'), raw_sectors(game[after * BLOCK:], 1))
    write(image('gdcut/disc.gdi'),
          '2\n3 45000 4 2352 track03.bin 0\n5 %d 4 2352 track05.bin 0\n' % (45000 + after))
    # the same disc as Redump describes it: a cue sheet, pregaps in the files
    dc = os.path.join(T, 'img', 'dc')
    audio = after - first - 225             # track 5 has a pregap of 225 sectors
    assert audio > 150
    parts = [raw_sectors(ISO['plain'], 1), os.urandom(2352 * 160),
             raw_sectors(game[:first * BLOCK], 1), os.urandom(2352 * audio),
             os.urandom(2352 * 225) + raw_sectors(game[after * BLOCK:], 1)]
    for number, data in enumerate(parts, 1):
        write(os.path.join(dc, 'Game (Track %d).bin' % number), data)
    write(os.path.join(dc, 'Game.cue'), REDUMP_LOW + REDUMP_HIGH)
    write(os.path.join(dc, 'spaced.cue'),
          REDUMP_LOW + REDUMP_HIGH.replace('REM HIGH-DENSITY AREA', '  rem  High-Density   Area '))
    write(os.path.join(dc, 'unmarked.cue'),
          'REM GENRE Game\nREM COMMENT "HIGH-DENSITY AREA"\n' + (REDUMP_LOW + REDUMP_HIGH)
          .replace('REM SINGLE-DENSITY AREA\n', '').replace('REM HIGH-DENSITY AREA\n', ''))
    write(os.path.join(dc, 'nothing after.cue'), REDUMP_LOW + 'REM HIGH-DENSITY AREA\n')
    write(os.path.join(dc, 'audio.cue'),
          'REM HIGH-DENSITY AREA\nFILE "Game (Track 2).bin" BINARY\n'
          '  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n')
    # all tracks in one file, so that both areas are in it
    starts = [sum(len(p) for p in parts[:i]) // 2352 for i in range(5)]
    write(os.path.join(dc, 'joined.bin'), b''.join(parts))
    write(os.path.join(dc, 'joined.cue'),
          'FILE "joined.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
          '  TRACK 02 AUDIO\n    INDEX 00 %s\n    INDEX 01 %s\nREM HIGH-DENSITY AREA\n'
          '  TRACK 03 MODE1/2352\n    INDEX 01 %s\n'
          '  TRACK 04 AUDIO\n    INDEX 00 %s\n    INDEX 01 %s\n'
          '  TRACK 05 MODE1/2352\n    INDEX 00 %s\n    INDEX 01 %s\n'
          % tuple(msf(n) for n in (starts[1], starts[1] + 150, starts[2], starts[3],
                                   starts[3] + 150, starts[4], starts[4] + 225)))
    # a dump of the ordinary CD area only
    write(image('lowdensity.gdi'), '1\n1 0 4 2048 cooked.iso 0\n')
    write(image('notes.gdi'), 'not a track list\n')
    LAYOUTS.extend([('gd/disc.gdi', 'game'), ('gd/Track 05.bin', 'game'),
                    ('dc/Game.cue', 'game'), ('lowdensity.gdi', 'simple')])


class GdRom(ContainerCase):

    def test_high_density_area_spans_its_data_tracks(self):
        container, chosen, source = self.open('gd/disc.gdi')
        self.assertEqual([(t.number, t.is_data, t.address >= 45000) for t in container.tracks],
                         [(1, True, False), (2, False, False), (3, True, True),
                          (4, False, True), (5, True, True)])
        self.assertEqual((chosen.number, chosen.address), (3, 45000))
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +16, in 2 tracks')
        game, (first, after) = ISO['game'], [t.address - 45000 for t in container.tracks[3:]]
        for start, stop in ((0, first), (after, len(game) // BLOCK)):
            self.assertEqual(source.read(start * BLOCK, (stop - start) * BLOCK),
                             game[start * BLOCK:stop * BLOCK])
        self.assertEqual(source.read(first * BLOCK - 5, 10), game[first * BLOCK - 5:first * BLOCK])
        self.assertEqual(source.read(first * BLOCK, BLOCK), b'')    # the audio between
        source.close()

    def test_mounts_the_game_by_default(self):
        opened = open_image(image('gd/disc.gdi'))
        self.assertEqual((opened.track.number, opened.volume.label), (3, 'GAME'))
        self.assertEqual(describe_volume(opened.volume), describe_dir(os.path.join(T, 'game')))
        opened.source.close()

    def test_sectors_of_a_size_no_disc_has(self):
        for size, wrong in ((0, True), (1, True), (2047, True), (2048, False), (2063, False),
                            (2448, False), (2449, True), (1 << 32, True), (1 << 70, True)):
            write(image('odd.gdi'), '1\n1 0 4 %d mode1.bin 0\n' % size)
            with self.assertRaisesRegex(ImageError, 'track 1 has sectors of %d bytes' % size
                                        if wrong else 'mounted|no filesystem found'):
                open_image(image('odd.gdi')).source.close()
                raise ImageError('mounted')

    def test_other_tracks_on_request(self):
        opened = open_image(image('gd/disc.gdi'), 1)
        self.assertEqual(opened.volume.label, 'PLAIN')
        opened.source.close()
        _, _, source = self.open('gd/disc.gdi', 5)   # just that track's own file
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +16')
        source.close()
        with self.assertRaisesRegex(ImageError, 'not a data track'):
            open_image(image('gd/disc.gdi'), 4)

    def test_cue_sheet_with_a_high_density_area(self):
        low = len(ISO['plain']) // BLOCK
        audio = os.path.getsize(image('dc/Game (Track 4).bin')) // 2352
        boot = os.path.getsize(image('dc/Game (Track 3).bin')) // 2352
        for name in ('dc/Game.cue', 'dc/spaced.cue', 'dc/joined.cue'):
            with self.subTest(name):
                container, chosen, source = self.open(name)
                self.assertEqual([(t.number, t.address) for t in container.tracks],
                                 [(1, 0), (2, low + 150), (3, 45000), (4, 45000 + boot + 150),
                                  (5, 45000 + boot + audio + 225)])
                self.assertEqual(chosen.number, 3)
                self.assertEqual(source.layout,
                                 '2352 bytes/sector, user data at +16, in 2 tracks')
                game, after = ISO['game'], boot + audio + 225
                for start, stop in ((0, boot), (after, len(game) // BLOCK)):
                    self.assertEqual(source.read(start * BLOCK, (stop - start) * BLOCK),
                                     game[start * BLOCK:stop * BLOCK])
                self.assertEqual(source.read(boot * BLOCK, BLOCK), b'')     # the audio between
                source.close()

    def test_cue_sheet_mounts_the_game_by_default(self):
        opened = open_image(image('dc/Game.cue'))
        self.addCleanup(opened.source.close)
        self.assertEqual((opened.track.number, opened.volume.label), (3, 'GAME'))
        self.assertEqual(opened.name, image('dc/Game.cue'))
        volume = opened.volume
        level = volume.lookup(volume.lookup(volume.node(ROOT_INO), b'zdata'), b'level1.dat')
        self.assertGreaterEqual(level.extents[0][0], opened.track.address
                                + os.path.getsize(image('dc/Game (Track 3).bin')) // 2352)
        with open(os.path.join(T, 'game/zdata/level1.dat'), 'rb') as f:     # in track 5
            self.assertEqual(volume.read(level, 0, level.size), f.read())
        self.assertEqual(describe_volume(volume), describe_dir(os.path.join(T, 'game')))

    def test_cue_sheet_other_tracks_on_request(self):
        opened = open_image(image('dc/Game.cue'), 1)
        self.addCleanup(opened.source.close)
        self.assertEqual(opened.volume.label, 'PLAIN')
        self.assertEqual(opened.name, image('dc/Game.cue') + ' (track 1)')
        self.assertEqual(describe_volume(opened.volume), describe_dir(os.path.join(T, 'simple')))

    def test_cue_sheet_claims_its_data_files(self):
        for number in range(1, 6):
            fmt, key = containers.identify(image('dc/Game (Track %d).bin' % number))
            self.assertEqual((fmt.name, key), ('cue sheet', image('dc/Game.cue')))
        opened = open_image(image('dc/Game (Track 5).bin'))
        self.assertEqual(opened.track.number, 3)
        opened.source.close()

    def test_cue_sheet_of_a_gdrom_needs_every_track_file(self):
        with open(image('dc/Game.cue')) as f:
            sheet = f.read()
        names = [line.split('"')[1] for line in sheet.splitlines() if line.startswith('FILE')]
        write(image('dc/Holes.cue'), sheet.replace(names[3], 'gone.bin'))
        with self.assertRaisesRegex(ImageError, 'cannot open .*gone.bin'):
            open_image(image('dc/Holes.cue'))

    def test_cue_sheet_without_a_high_density_track(self):
        for name in ('dc/unmarked.cue', 'dc/nothing after.cue'):    # the first data track
            with self.subTest(name):
                container, chosen, source = self.open(name)
                self.assertEqual(chosen.number, 1)
                self.assertTrue(all(t.address < 45000 for t in container.tracks))
                self.check_source(source, ISO['plain'])
        with self.assertRaisesRegex(ImageError, 'no data track'):
            open_image(image('dc/audio.cue'))

    def test_low_density_only(self):
        _, chosen, source = self.open('lowdensity.gdi')
        self.assertEqual((chosen.number, chosen.kind), (1, 'MODE1/2048'))
        self.check_source(source, ISO['plain'])

    def test_claims(self):
        index = image('gd/disc.gdi')
        for name in ('disc.gdi', 'track03.bin', 'Track 05.bin', 'track04.raw'):
            self.assertEqual(containers.image_of(image('gd/' + name)), index, name)
        self.assertIsNone(containers.image_of(image('gd/stray.bin')))
        self.assertIsNone(containers.image_of(image('notes.gdi')))

    def test_only_an_index_that_mentions_the_file_is_followed(self):
        for name in ('one', 'two', 'three'):
            write(image('many/%s.gdi' % name), '1\n1 45000 4 2352 "%s 1.BIN" 0\n' % name)
            write(image('many/%s 1.bin' % name), raw_sectors(ISO['game'], 1))
        with mock.patch.object(containers.GdiFormat, 'parse', autospec=True,
                               side_effect=containers.GdiFormat.parse) as parsed:
            self.assertEqual(containers.image_of(image('many/two 1.bin')), image('many/two.gdi'))
            self.assertEqual(parsed.call_count, 1)

    def test_span_source(self):
        a, b = os.urandom(20 * BLOCK), os.urandom(20 * BLOCK + 10)
        self.check_source(SpanSource([(20, MemorySource(b)), (0, MemorySource(a))]), a + b)

    def test_span_source_stops_where_nothing_is_stored(self):
        a, b = MemorySource(b'A' * 3 * BLOCK), MemorySource(b'B' * BLOCK + b'b' * 10)
        span = SpanSource([(10, b), (2, a)])
        for pos, size, expected in ((0, 5 * BLOCK, b''), (2 * BLOCK, 3 * BLOCK, a.data),
                                    (4 * BLOCK, 20 * BLOCK, b'A' * BLOCK), (5 * BLOCK, 10, b''),
                                    (10 * BLOCK - 1, 5, b''), (10 * BLOCK, 5 * BLOCK, b.data)):
            self.assertEqual(span.read(pos, size), expected, (pos, size))

    def test_truncated_track_is_not_filled_up_with_zeros(self):
        opened = open_image(image('gdcut/disc.gdi'))
        volume = opened.volume
        root = volume.node(ROOT_INO)
        cut = volume.lookup(root, b'1st_read.bin')
        with self.assertRaisesRegex(OSError, 'incomplete') as caught:
            volume.read(cut, 0, cut.size)
        self.assertEqual(caught.exception.errno, errno.EIO)
        level = volume.lookup(volume.lookup(root, b'zdata'), b'level1.dat')
        with open(os.path.join(T, 'game/zdata/level1.dat'), 'rb') as f:
            self.assertEqual(volume.read(level, 0, level.size), f.read())
        opened.source.close()


# --------------------------------------------------------------------------
# cdrdao
# --------------------------------------------------------------------------

@fixtures
def build_cdrdao():
    rr, plain = ISO['rr'], ISO['plain']
    n = len(rr) // BLOCK
    write(image('dao.bin'), raw_sectors(rr, 1))
    write(image('dao.toc'), 'CD_ROM\n\n\n// Track 1\nTRACK MODE1_RAW\nNO COPY\n'
                            'DATAFILE "dao.bin" %s // length in bytes: %d\n' % (msf(n), n * 2352))
    # data then audio in one file, no offsets given: the audio follows the data
    write(image('dao mix.bin'), raw_sectors(rr, 2) + os.urandom(2352 * 20))
    write(image('daomix.toc'),
          'CD_ROM_XA\n\nTRACK MODE2_RAW\nNO COPY\nDATAFILE "dao mix.bin" %s\n\n'
          '// Track 2\nTRACK AUDIO\nNO COPY\nNO PRE_EMPHASIS\nTWO_CHANNEL_AUDIO\n'
          'SILENCE 00:02:00\nFILE "dao mix.bin" 0 00:00:20\nSTART 00:02:00\n' % msf(n))
    # audio first; the data track has a pregap that is not in the file, an
    # explicit offset, and subchannel data after every sector
    write(image('daosub.bin'), os.urandom(2352 * 20) + raw_sectors(plain, 1, 96))
    write(image('daosub.toc'),
          'CD_ROM\nTRACK AUDIO\nFILE "daosub.bin" 0 00:00:20\n'
          'TRACK MODE1_RAW RW\nZERO 00:02:00\nDATAFILE "daosub.bin" #%d %s\nSTART 00:02:00\n'
          % (2352 * 20, msf(len(plain) // BLOCK)))
    write(image('daocooked.toc'), 'CD_ROM\nTRACK MODE1\nDATAFILE "cooked.iso"\n')
    write(image('daoaudio.toc'), 'CD_DA\nTRACK AUDIO\nFILE "audio.bin" 0\n')
    write(image('dump.toc'), bytes([0, 18, 1, 1, 0, 0x14, 1, 0, 0, 0, 0, 0]))   # another program's
    LAYOUTS.extend([('dao.toc', 'rich'), ('daomix.toc', 'rich'), ('daosub.bin', 'simple'),
                    ('daocooked.toc', 'simple')])


class Cdrdao(ContainerCase):

    def test_single_data_track(self):
        _, chosen, source = self.open('dao.toc')
        self.assertEqual((chosen.number, chosen.kind, chosen.file),
                         (1, 'MODE1_RAW', image('dao.bin')))
        self.check_source(source, ISO['rr'])

    def test_tracks_sharing_a_file_follow_each_other(self):
        container, _, source = self.open('daomix.toc')
        n = len(ISO['rr']) // BLOCK
        audio = container.tracks[1]
        self.assertEqual((audio.is_data, audio.offset, audio.address, audio.blocks),
                         (False, n * 2352, n + 150, 20))
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +24')
        self.check_source(source, ISO['rr'])

    def test_pregap_offset_and_subchannel(self):
        _, chosen, source = self.open('daosub.toc')
        self.assertEqual((chosen.number, chosen.address, chosen.offset), (2, 170, 2352 * 20))
        self.assertEqual(source.layout, '2448 bytes/sector, user data at +16')
        self.check_source(source, ISO['plain'])

    def test_cooked_to_the_end_of_the_file(self):
        _, chosen, source = self.open('daocooked.toc')
        self.assertEqual((chosen.kind, chosen.blocks), ('MODE1', None))
        self.check_source(source, ISO['plain'])

    def test_claims(self):
        self.assertEqual(image_key(image('dao.bin')), image('dao.toc'))
        self.assertEqual(containers.image_of(image('daosub.bin')), image('daosub.toc'))
        self.assertEqual(containers.image_of(image('dao.toc')), image('dao.toc'))
        self.assertIsNone(containers.image_of(image('dump.toc')))    # not cdrdao's
        with self.assertRaisesRegex(ImageError, 'no data track'):
            open_image(image('daoaudio.toc'))


# --------------------------------------------------------------------------
# Nero
# --------------------------------------------------------------------------

def nrg_bytes(data, chunks, new=True):
    """A .nrg file: the sectors, the chunks, the footer pointing at the chunks."""
    body = b''.join(name + struct.pack('>I', len(payload)) + payload
                    for name, payload in chunks + [(b'END!', b'')])
    footer = b'NER5' + struct.pack('>Q', len(data)) if new \
        else b'NERO' + struct.pack('>I', len(data))
    return data + body + footer


def nrg_dao(tracks, new=True):
    """A disc-at-once chunk; a track is (sector size, mode, pregap, start, end)."""
    payload = struct.pack('>I13sBBBBB', 0, b'', 0, 0, 1, 1, len(tracks))
    for sector_size, mode, pregap, start, end in tracks:
        payload += struct.pack('>12sHBBH' + ('QQQ' if new else 'III'), b'', sector_size, mode,
                               0, 1, pregap, start, end)
    return (b'DAOX' if new else b'DAOI', payload)


def nrg_tao(tracks, new=True):
    """A track-at-once chunk; a track is (offset, size, mode, start block)."""
    payload = b''.join(struct.pack('>QQ3xBIQ' if new else '>II3xBII', offset, size, mode,
                                   block, 0) for offset, size, mode, block in tracks)
    return (b'ETN2' if new else b'ETNF', payload)


@fixtures
def build_nero():
    rr, plain = ISO['rr'], ISO['plain']
    # the usual data disc: 2048-byte sectors after a 150-sector pregap
    gap = 150 * BLOCK
    write(image('nero.nrg'), nrg_bytes(
        os.urandom(gap) + plain,
        [(b'CUEX', bytes(16)), nrg_dao([(2048, 0x00, 0, gap, gap + len(plain))]),
         (b'SINF', struct.pack('>I', 1)), (b'MTYP', struct.pack('>I', 1))]))
    # an old file: raw mode 2 data, then audio
    gap, data = 150 * 2352, raw_sectors(rr, 2)
    write(image('nero old.NRG'), nrg_bytes(
        os.urandom(gap) + data + os.urandom(2352 * 20),
        [nrg_dao([(2352, 0x06, 0, gap, gap + len(data)),
                  (2352, 0x07, gap + len(data), gap + len(data), gap + len(data) + 2352 * 20)],
                 new=False)], new=False))
    # track-at-once, new and old, the second with subchannel data and audio first
    write(image('nerotao.nrg'), nrg_bytes(plain, [nrg_tao([(0, len(plain), 0x00, 0)])]))
    data = raw_sectors(rr, 1, 96)
    write(image('nerotao1.nrg'), nrg_bytes(
        os.urandom(2352 * 20) + data,
        [nrg_tao([(0, 2352 * 20, 0x07, 0), (2352 * 20, len(data), 0x0f, 170)], new=False)],
        new=False))
    # two sessions, each with chunks of its own
    first, second, later = two_sessions()
    ends = gap + len(first), gap + len(first) + len(later)
    write(image('nerodao2.nrg'), nrg_bytes(
        bytes(gap) + first + later,
        [nrg_dao([(2048, 0x00, 0, gap, ends[0])]), (b'SINF', struct.pack('>I', 1)),
         nrg_dao([(2048, 0x00, ends[0], ends[0], ends[1])]), (b'SINF', struct.pack('>I', 1))]))
    write(image('nerotao2.nrg'), nrg_bytes(
        first + later, [nrg_tao([(0, len(first), 0x00, 0)]),
                        nrg_tao([(len(first), len(later), 0x00, second)])]))
    write(image('junk.nrg'), os.urandom(5000))
    LAYOUTS.extend([('nero.nrg', 'simple'), ('nero old.NRG', 'rich'), ('nerotao.nrg', 'simple'),
                    ('nerotao1.nrg', 'rich')])


class Nero(ContainerCase):

    def test_disc_at_once_new(self):
        _, chosen, source = self.open('nero.nrg')
        self.assertEqual((chosen.number, chosen.kind, chosen.offset, chosen.address),
                         (1, 'MODE1/2048', 150 * BLOCK, 0))
        self.check_source(source, ISO['plain'])       # must not run on into the chunks

    def test_disc_at_once_old(self):
        container, chosen, source = self.open('nero old.NRG')
        self.assertEqual([(t.number, t.kind, t.is_data) for t in container.tracks],
                         [(1, 'MODE2/2352', True), (2, 'AUDIO/2352', False)])
        self.assertEqual(container.tracks[1].address, len(ISO['rr']) // BLOCK)
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +24')
        self.check_source(source, ISO['rr'])

    def test_disc_that_was_added_to(self):
        for name in ('nerodao2.nrg', 'nerotao2.nrg'):
            container, chosen, source = self.open(name)
            source.close()
            self.assertEqual([(t.session, t.address) for t in container.tracks],
                             [(1, 0), (2, two_sessions()[1])])
            check_sessions(self, name)

    def test_track_that_begins_further_out_than_a_file_can_reach(self):
        for offset in ((1 << 63) - 1, 1 << 63, (1 << 64) - 1):
            for mode in (0x00, 0x05):
                write(image('far.nrg'), nrg_bytes(
                    ISO['plain'], [nrg_tao([(offset, 1 << 40, mode, 0)])]))
                with self.assertRaisesRegex(ImageError, 'no filesystem found'):
                    open_image(image('far.nrg'))

    def test_track_at_once_new(self):
        _, chosen, source = self.open('nerotao.nrg')
        self.assertEqual((chosen.kind, chosen.offset), ('MODE1/2048', 0))
        self.check_source(source, ISO['plain'])

    def test_track_at_once_old_with_subchannel(self):
        _, chosen, source = self.open('nerotao1.nrg')
        self.assertEqual((chosen.number, chosen.kind, chosen.address), (2, 'MODE1/2448', 170))
        self.assertEqual(source.layout, '2448 bytes/sector, user data at +16')
        self.check_source(source, ISO['rr'])

    def test_claims(self):
        self.assertEqual(containers.image_of(image('nero.nrg')), image('nero.nrg'))
        self.assertEqual(containers.image_of(image('nero old.NRG')), image('nero old.NRG'))
        self.assertIsNone(containers.image_of(image('junk.nrg')))
        with self.assertRaisesRegex(ImageError, 'does not look like a CD image'):
            open_image(image('junk.nrg'))


# --------------------------------------------------------------------------
# CSO
# --------------------------------------------------------------------------

def deflated(data):
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    return packer.compress(data) + packer.flush()


def cso_bytes(iso, block=BLOCK, shift=0, version=1):
    """A CSO image of `iso` as ciso writes it; a block that deflating would not
    make smaller is stored as it is."""
    count = -(-len(iso) // block)
    step = 1 << shift
    at = -(-(24 + 4 * (count + 1)) // step) * step
    index, body = [], b''
    for n in range(count):
        data = iso[n * block:(n + 1) * block]
        packed = deflated(data)
        plain = len(packed) >= len(data)
        index.append(at + len(body) >> shift | (0x80000000 if plain else 0))
        body += data if plain else packed
        body += bytes(-len(body) % step)
    index.append(at + len(body) >> shift)
    head = struct.pack('<4sIQIBB2x', b'CISO', 24, len(iso), block, version, shift)
    return (head + struct.pack('<%dI' % len(index), *index)).ljust(at, b'\0') + body


@fixtures
def build_cso():
    rr, plain = ISO['rr'], ISO['plain']
    write(image('psp.cso'), cso_bytes(plain))
    write(image('aligned.cso'), cso_bytes(rr, shift=3))       # as images over 2 GB need
    write(image('large blocks.CSO'), cso_bytes(rr, block=8 * BLOCK + 512))
    write(image('two.cso'), cso_bytes(plain, version=2))
    write(image('short.cso'), cso_bytes(plain)[:200])
    damaged = bytearray(cso_bytes(plain))
    at = struct.unpack_from('<I', damaged, 24)[0]
    damaged[at:at + 4] = b'\xff' * 4                          # in its first block
    write(image('damaged.cso'), bytes(damaged))
    write(image('junk.cso'), os.urandom(5000))
    LAYOUTS.extend([('psp.cso', 'simple'), ('aligned.cso', 'rich')])


class Cso(ContainerCase):

    def test_blocks_are_inflated(self):
        container, chosen, source = self.open('psp.cso')
        self.assertEqual((len(container.tracks), chosen.kind, chosen.address), (1, 'CSO/2048', 0))
        self.assertEqual(source.layout, 'deflated blocks of 2048 bytes')
        self.check_source(source, ISO['plain'])
        self.assertIn('layout:      track 1, CSO/2048 (deflated blocks of 2048 bytes)\n',
                      run('info', image('psp.cso')).stdout)

    def test_padding_between_blocks_and_blocks_stored_as_they_are(self):
        data = cso_bytes(ISO['rr'], shift=3)
        index = struct.unpack_from('<%dI' % (len(ISO['rr']) // BLOCK), data, 24)
        self.assertTrue(any(i & 0x80000000 for i in index) and not all(i & 0x80000000 for i in index))
        _, _, source = self.open('aligned.cso')
        self.check_source(source, ISO['rr'])

    def test_blocks_of_another_size(self):
        _, _, source = self.open('large blocks.CSO')
        self.assertEqual(source.layout, 'deflated blocks of 16896 bytes')
        self.check_source(source, ISO['rr'])        # the last block is a short one

    def test_claims(self):
        self.assertEqual(containers.image_of(image('psp.cso')), image('psp.cso'))
        self.assertEqual(containers.image_of(image('large blocks.CSO')), image('large blocks.CSO'))
        self.assertIsNone(containers.image_of(image('junk.cso')))
        with self.assertRaisesRegex(ImageError, 'does not look like a CD image'):
            open_image(image('junk.cso'))

    def test_index_that_points_far_outside_of_the_file(self):
        data = bytearray(cso_bytes(ISO['plain'], shift=8))
        struct.pack_into('<I', data, 24 + 4 * 17, 0x7fffffff)       # where block 17 starts
        write(image('far.cso'), bytes(data))
        _, _, source = self.open('far.cso')
        self.assertEqual(source.read(0, 16 * BLOCK), ISO['plain'][:16 * BLOCK])
        for block in (16, 17):
            with self.assertRaisesRegex(OSError, 'missing|damaged'):
                source.read(block * BLOCK, BLOCK)
        source.close()

    def test_blocks_too_large_to_be_true(self):
        iso = ISO['plain'] + bytes((16 << 20) + 1 - len(ISO['plain']))
        write(image('huge.cso'), cso_bytes(iso, block=16 << 20))
        _, _, source = self.open('huge.cso')
        self.assertEqual(source.read(16 * BLOCK, BLOCK), iso[16 * BLOCK:17 * BLOCK])
        source.close()
        write(image('huge.cso'), cso_bytes(iso, block=(16 << 20) + 1))
        with self.assertRaisesRegex(ImageError, 'is damaged'):
            open_image(image('huge.cso'))

    def test_index_that_ends_with_the_file(self):
        data = cso_bytes(ISO['plain'])
        whole = 24 + 4 * (len(ISO['plain']) // BLOCK + 1)
        for size, error in ((whole, 'block 0 of the image is missing|damaged'),
                            (whole - 1, 'cut short'), (whole - 4, 'cut short'),
                            (whole - 24, 'cut short'), (24, 'cut short')):
            write(image('index.cso'), data[:size])
            with self.assertRaisesRegex((ImageError, OSError), error):
                _, _, source = self.open('index.cso')
                self.addCleanup(source.close)
                source.read(0, BLOCK)

    def test_what_cannot_be_read_is_said(self):
        with self.assertRaisesRegex(ImageError, 'version 2 CSO image; only version 1'):
            open_image(image('two.cso'))
        with self.assertRaisesRegex(ImageError, 'index of the image is cut short'):
            open_image(image('short.cso'))
        _, _, source = self.open('damaged.cso')
        with self.assertRaisesRegex(OSError, 'block 0 of the image is damaged'):
            source.read(0, BLOCK)
        self.assertEqual(source.read(BLOCK, BLOCK), ISO['plain'][BLOCK:2 * BLOCK])   # the rest is fine
        source.close()


# --------------------------------------------------------------------------
# CHD
# --------------------------------------------------------------------------

# Images made by chdman 0.285, MAME's own tool, to hold the readers to what it
# really writes: every codec, and the sectors whose error correction it leaves
# out.  Each holds the same small ISO 9660 volume, as a DVD (createdvd, the
# second to fourth with "-c huff", "-c flac" and "-c zstd") or as the data
# track of a CD followed by four sectors of music (createcd from a cue sheet).
# gdrom.chd is a GD-ROM (createcd from a .gdi): two tracks in the low-density
# area, then the game in tracks 3 and 5 around the audio of track 4.
FIXTURES = os.path.join(ROOT, 'tests', 'fixtures')
VOLUME = (67584, 'cc2910d323cd1aa9ace7a4913c04b394b9d0da714bf3e43691c29d7f9af34981')
MUSIC = (9408, 'd0f34843aba97cc61bb1142c753e4c2b50c7b5de2a029399c2521e66d5315fe0')
GAME = (67584, 'a18bea45f9d774dda83fbf05ff2496d759f6ede40d3602bbb9ae643192280e31')


def fixture(name):
    return os.path.join(FIXTURES, name)


def crc16(data):
    return binascii.crc_hqx(data, 0xffff)


def chd_bytes(data, hunk, unit, metadata, codecs=(b'zlib',), version=5, parent=bytes(20)):
    """A CHD of `data` as chdman writes it, with `metadata` a list of (tag, text).

    A hunk is deflated, or left as it is when that gains nothing, or said to
    be a copy of an earlier one; with a CD codec the sectors are deflated
    apart from what follows them, without their sync pattern.  Without codecs
    the hunks are stored as they are and those of zeros not at all."""
    hunks = [data[i:i + hunk].ljust(hunk, b'\0') for i in range(0, len(data), hunk)]

    def pack(raw):
        if not codecs[0].startswith(b'cd'):
            return deflated(raw)
        frames = [raw[i:i + 2448] for i in range(0, hunk, 2448)]
        flags = bytearray((len(frames) + 7) // 8)
        sectors = []
        for n, frame in enumerate(frames):
            if frame[:12] == SYNC:      # can be worked out again: left out
                flags[n // 8] |= 1 << n % 8
                frame = bytes(12) + frame[12:]
            sectors.append(frame[:2352])
        sectors = deflated(b''.join(sectors))
        return (bytes(flags) + len(sectors).to_bytes(2 if hunk < 65536 else 3, 'big') + sectors
                + deflated(b''.join(frame[2352:] for frame in frames)))

    if codecs:
        body, entries, seen = b'', [], {}       # entries: how, length, where, checksum
        for n, raw in enumerate(hunks):
            if raw in seen:
                entries.append((5, 0, seen[raw], 0))
                continue
            seen[raw] = n
            packed = pack(raw)
            stored = len(packed) >= hunk
            entries.append((4 if stored else 0, hunk if stored else len(packed),
                            124 + len(body), crc16(raw)))
            body += raw if stored else packed
        # The map: a 4-bit code for each of the 16 ways, the way of each hunk,
        # then its length and checksum, or the hunk it is a copy of.
        fields = [(4, 4)] * 16 + [(how, 4) for how, _, _, _ in entries]
        for how, length, where, checksum in entries:
            fields += [(where, 32)] if how == 5 else \
                ([(length, 24)] if how < 4 else []) + [(checksum, 16)]
        value = count = 0
        for number, width in fields:
            value, count = value << width | number, count + width
        packed_map = (value << -count % 8).to_bytes((count + 7) // 8, 'big')
        raw_map = b''.join(bytes([how]) + length.to_bytes(3, 'big') + where.to_bytes(6, 'big')
                           + checksum.to_bytes(2, 'big') for how, length, where, checksum in entries)
        body += struct.pack('>IHIHBBBx', len(packed_map), 0, 124, crc16(raw_map), 24, 32, 0) \
            + packed_map
        map_at = 124 + len(body) - len(packed_map) - 16
    else:
        kept = [raw for raw in hunks if raw.strip(b'\0')]
        places = iter(range(-(-(124 + 4 * len(hunks)) // hunk), len(hunks) + 2))
        table = b''.join(struct.pack('>I', next(places) if raw.strip(b'\0') else 0) for raw in hunks)
        body = (table + bytes(-(124 + len(table)) % hunk)) + b''.join(kept)
        map_at = 124
    for n, (tag, text) in enumerate(metadata):
        text = text.encode() + b'\0'
        following = 124 + len(body) + 16 + len(text) if n + 1 < len(metadata) else 0
        entry = tag + bytes([1]) + len(text).to_bytes(3, 'big') + struct.pack('>Q', following) + text
        if n == 0:
            meta_at = 124 + len(body)
        body += entry
    names = [name for name in codecs] + [bytes(4)] * (4 - len(codecs))
    return struct.pack('>8sII4s4s4s4sQQQII20s20s20s', b'MComprHD', 124, version, *names,
                       len(data), map_at, meta_at if metadata else 0, hunk, unit,
                       bytes(20), bytes(20), parent) + body


def cd_frames(*tracks):
    """(The frames of a CD as a CHD holds them, its track list): each track
    is (type, bytes per sector, its sectors, the rest of its text or None)."""
    frames, texts = [], []
    for number, (kind, size, sectors, more) in enumerate(tracks, 1):
        count = len(sectors) // size
        frames += [sectors[i * size:(i + 1) * size].ljust(2352, b'\0') + b'\x55' * 96
                   for i in range(count)]
        frames += [bytes(2448)] * (-count % 4)        # tracks start at a multiple of four
        texts.append((b'CHT2', 'TRACK:%d TYPE:%s SUBTYPE:NONE FRAMES:%d %s' % (
            number, kind, count, more or 'PREGAP:0 PGTYPE:MODE1 PGSUB:NONE POSTGAP:0')))
    return b''.join(frames), texts


def chd_cd(*tracks, **how):
    data, texts = cd_frames(*tracks)
    return chd_bytes(data, 8 * 2448, 2448, texts, **how)


@fixtures
def build_chd():
    rr, plain = ISO['rr'], ISO['plain']
    noise = os.urandom(2352 * 10)

    def put(name, data):
        write(image('chd/' + name), data)

    put('data and audio.chd', chd_cd(('MODE1_RAW', 2352, raw_sectors(rr, 1), None),
                                     ('AUDIO', 2352, noise, None), codecs=(b'cdzl',)))
    # the track list says mode 1 of what are mode 2 sectors
    put('mode2.chd', chd_cd(('MODE1_RAW', 2352, raw_sectors(rr, 2), None), codecs=(b'cdzl',)))
    put('cooked.chd', chd_cd(('MODE1', 2048, plain, None)))
    put('mode2 short.chd', chd_cd(('MODE2', 2336, b''.join(
        raw_sectors(plain, 2)[i + 16:i + 2352] for i in range(0, len(plain) // BLOCK * 2352, 2352)),
        None)))
    # audio, a data track whose pregap is in the image, audio after a pregap that is not
    put('pregaps.chd', chd_cd(
        ('AUDIO', 2352, noise, None),
        ('MODE1_RAW', 2352, raw_sectors(bytes(150 * BLOCK) + plain, 1),
         'PREGAP:150 PGTYPE:VMODE1_RAW PGSUB:NONE POSTGAP:0'),
        ('AUDIO', 2352, noise, 'PREGAP:30 PGTYPE:MODE1 PGSUB:NONE POSTGAP:0'),
        ('MODE2_FORM2', 2324, bytes(2324 * 4), None), codecs=(b'cdzl',)))
    put('not packed.chd', chd_bytes(plain, 2 * BLOCK, BLOCK, [(b'DVD ', '')], codecs=()))
    put('dvd.chd', chd_bytes(plain, 2 * BLOCK, BLOCK, [(b'DVD ', '')]))
    put('audio only.chd', chd_cd(('AUDIO', 2352, noise, None), codecs=(b'cdzl',)))
    # what is not read, and what is damaged
    put('old.chd', chd_bytes(plain, 2 * BLOCK, BLOCK, [(b'DVD ', '')], version=4))
    put('child.chd', chd_bytes(plain, 2 * BLOCK, BLOCK, [(b'DVD ', '')], parent=b'\x01' * 20))
    put('hard disk.chd', chd_bytes(plain, 4096, 512,
                                   [(b'GDDD', 'CYLS:1,HEADS:1,SECS:1,BPS:512')]))
    put('no tracks.chd', chd_bytes(bytes(8 * 2448), 8 * 2448, 2448, [(b'ABCD', 'something')]))
    put('odd track.chd', chd_cd(('MODE9', 2352, raw_sectors(plain, 1), None)))
    put('video.chd', chd_bytes(plain, 2 * BLOCK, BLOCK, [(b'DVD ', '')], codecs=(b'avhu',)))
    dvd = chd_bytes(plain, 2 * BLOCK, BLOCK, [(b'DVD ', '')])
    put('short.chd', dvd[:len(dvd) // 2])
    map_at = struct.unpack_from('>Q', dvd, 40)[0]
    put('map.chd', dvd[:map_at + 40] + bytes([dvd[map_at + 40] ^ 0x10]) + dvd[map_at + 41:])
    put('hunk.chd', dvd[:130] + bytes([dvd[130] ^ 0xff]) + dvd[131:])     # in its first hunk
    LAYOUTS.extend([('chd/data and audio.chd', 'rich'), ('chd/dvd.chd', 'simple'),
                    ('chd/pregaps.chd', 'simple')])


class Chd(ContainerCase):

    def read_fixture(self, name, expected, number=None, gap=None):
        fmt, key = containers.identify(fixture(name))
        container = fmt.open(key)
        chosen = candidates(container, number)[0]
        source = container.open_track(chosen)
        data = source.read(0, expected[0])
        if gap:                         # between two tracks; zeros in what `expected` is of
            self.assertEqual(len(data), gap[0] * BLOCK)
            data += bytes((gap[1] - gap[0]) * BLOCK)
            data += source.read(len(data), expected[0] - len(data))
        self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), expected, name)
        self.assertEqual(source.read(expected[0] - 5, 5), data[-5:])
        return container, chosen, source

    def test_what_chdman_writes_as_a_dvd(self):
        for name in ('dvd.chd', 'dvd-huff.chd', 'dvd-flac.chd'):
            container, chosen, source = self.read_fixture(name, VOLUME)
            self.assertEqual((len(container.tracks), chosen.kind, chosen.blocks), (1, 'DVD', 33))
            self.assertEqual(source.layout,
                             '2048 bytes/sector, user data at +0, in hunks of 2 sectors')
            source.close()
        opened = open_image(fixture('dvd.chd'))
        self.assertEqual((opened.volume.label, opened.volume.naming), ('FIXTURE', 'Rock Ridge'))
        opened.source.close()

    def test_what_chdman_writes_as_a_cd(self):
        container, chosen, source = self.read_fixture('cd.chd', VOLUME)
        self.assertEqual([(t.number, t.kind, t.is_data, t.address, t.blocks)
                          for t in container.tracks],
                         [(1, 'MODE1/2352', True, 0, 33), (2, 'AUDIO', False, 33, 4)])
        self.assertEqual(source.layout,
                         '2352 bytes/sector, user data at +16, in hunks of 8 sectors')
        # chdman left the sync pattern of these sectors out, to be worked out again
        self.assertEqual(source.chd.hunk(0)[0][:16], bytes(12) + b'\x00\x02\x00\x01')
        source.close()

    def test_music_that_chdman_packed_as_flac(self):
        container, _, source = self.read_fixture('cd.chd', VOLUME)
        music, held = container.tracks[1], source.chd
        self.assertEqual(held.codec_names[held.hunk_map()[0][music.first // held.per_hunk]],
                         b'cdfl')
        sectors = b''
        for unit in range(music.first, music.first + music.blocks):
            data, step = held.hunk(unit // held.per_hunk)
            sectors += data[unit % held.per_hunk * step:][:2352]
        self.assertEqual((len(sectors), hashlib.sha256(sectors).hexdigest()), MUSIC)
        source.close()

    @unittest.skipUnless(chdfile.zstd, 'needs Python 3.14 for Zstandard')
    def test_what_chdman_packs_with_zstandard(self):
        self.read_fixture('dvd-zstd.chd', VOLUME)[2].close()

    def test_zstandard_without_the_module_for_it(self):
        with mock.patch.object(chdfile, 'zstd', None):
            with self.assertRaisesRegex(ImageError, 'Zstandard, which takes Python 3.14'):
                open_image(fixture('dvd-zstd.chd'))

    def test_gdrom_that_chdman_made(self):
        container, chosen, source = self.read_fixture('gdrom.chd', GAME, gap=(26, 31))
        self.assertEqual([(t.number, t.is_data, t.address) for t in container.tracks],
                         [(1, True, 0), (2, False, 600), (3, True, 45000), (4, False, 45026),
                          (5, True, 45031)])
        self.assertEqual(chosen.number, 3)
        self.assertEqual(source.layout, '2352 bytes/sector, user data at +16, '
                                        'in hunks of 8 sectors, in 2 tracks')
        source.close()
        opened = open_image(fixture('gdrom.chd'))
        self.assertEqual(opened.volume.label, 'GAME')
        root = opened.volume.node(ROOT_INO)
        self.assertEqual(sorted(n.name for n in opened.volume.children(root)),
                         [b'1st_read.bin', b'music.raw', b'zdata'])
        level = opened.volume.lookup(opened.volume.lookup(root, b'zdata'), b'level1.dat')
        self.assertEqual(len(opened.volume.read(level, 0, 10000)), 2500)    # in track 5
        with self.assertRaisesRegex(OSError, 'incomplete'):                 # in no data track
            opened.volume.read(opened.volume.lookup(root, b'music.raw'), 0, 10)
        opened.source.close()
        opened = open_image(fixture('gdrom.chd'), 1)
        self.assertEqual(opened.volume.label, 'LOW')
        opened.source.close()
        self.assertIn('layout:      track 3, MODE1/2352 (2352 bytes/sector, user data at +16, '
                      'in hunks of 8 sectors, in 2 tracks)\n',
                      run('info', fixture('gdrom.chd')).stdout)

    def test_data_then_audio(self):
        container, chosen, source = self.open('chd/data and audio.chd')
        self.assertEqual([(t.number, t.kind, t.is_data) for t in container.tracks],
                         [(1, 'MODE1/2352', True), (2, 'AUDIO', False)])
        self.assertEqual(container.tracks[1].address, len(ISO['rr']) // BLOCK)
        self.check_source(source, ISO['rr'])          # must stop where the audio starts

    def test_track_that_goes_on_after_the_end_of_the_image(self):
        data, ((tag, text),) = cd_frames(('MODE1', 2048, ISO['plain'], None))
        blocks = len(data) // 2448
        text = text.replace('FRAMES:%d' % (len(ISO['plain']) // BLOCK), 'FRAMES:9999')
        write(image('chd/long.chd'), chd_bytes(data, 4 * 2448, 2448, [(tag, text)]))
        _, _, source = self.open('chd/long.chd')
        there = source.read(0, 9999 * BLOCK)            # what is missing is not made up
        self.assertEqual(there, ISO['plain'].ljust(blocks * BLOCK, b'\0'))
        self.assertEqual(source.read(len(there), BLOCK), b'')
        source.close()

    def test_sector_header_says_where_the_user_data_starts(self):
        _, chosen, source = self.open('chd/mode2.chd')
        self.assertEqual(chosen.kind, 'MODE1/2352')
        self.assertEqual(source.layout,
                         '2352 bytes/sector, user data at +24, in hunks of 8 sectors')
        self.check_source(source, ISO['rr'])

    def test_sector_without_a_header_says_nothing(self):
        sectors = b''.join(b'\x02' * 16 + ISO['plain'][i:i + BLOCK] + bytes(288)
                           for i in range(0, len(ISO['plain']), BLOCK))
        write(image('chd/headless.chd'), chd_cd(('MODE1_RAW', 2352, sectors, None)))
        _, _, source = self.open('chd/headless.chd')
        self.check_source(source, ISO['plain'])

    def test_sectors_without_headers(self):
        _, chosen, source = self.open('chd/cooked.chd')
        self.assertEqual(chosen.kind, 'MODE1/2048')
        self.assertEqual(source.layout,
                         '2048 bytes/sector, user data at +0, in hunks of 8 sectors')
        self.check_source(source, ISO['plain'])
        _, chosen, source = self.open('chd/mode2 short.chd')
        self.assertEqual(source.layout,
                         '2336 bytes/sector, user data at +8, in hunks of 8 sectors')
        self.check_source(source, ISO['plain'])

    def test_pregaps_in_the_image_and_not(self):
        container, chosen, source = self.open('chd/pregaps.chd')
        blocks = len(ISO['plain']) // BLOCK
        self.assertEqual([(t.number, t.kind, t.is_data, t.address, t.first, t.blocks)
                          for t in container.tracks],
                         [(1, 'AUDIO', False, 0, 0, 10),
                          (2, 'MODE1/2352', True, 160, 12 + 150, blocks),
                          (3, 'AUDIO', False, 160 + blocks + 30, 12 + -(-(150 + blocks) // 4) * 4, 10),
                          (4, 'MODE2/2324', False, 160 + blocks + 40,
                           24 + -(-(150 + blocks) // 4) * 4, 4)])
        self.assertEqual(chosen.number, 2)
        self.check_source(source, ISO['plain'])
        with self.assertRaisesRegex(ImageError, 'track 4 is MODE2/2324, not a data track'):
            open_image(image('chd/pregaps.chd'), 4)

    def test_image_that_is_not_packed(self):
        _, _, source = self.open('chd/not packed.chd')
        self.assertFalse(source.chd.compressed)
        self.assertIn(0, source.chd.hunk_map()[1])      # a hunk of zeros is not in the file
        self.check_source(source, ISO['plain'])

    def test_dvd(self):
        container, chosen, source = self.open('chd/dvd.chd')
        self.assertEqual((chosen.kind, chosen.address), ('DVD', 0))
        self.check_source(source, ISO['plain'])

    def count_unpacking(self, held, first=lambda: None):
        """The packed hunks `held` unpacks from now on, as a list that grows;
        `first` is called ahead of each."""
        seen = []

        def counted(unpack):
            def counting(data):
                seen.append(data)
                first()
                return unpack(data)
            return counting
        held._codecs = [unpack and counted(unpack) for unpack in held._codecs]
        return seen

    def test_repeated_hunks_are_unpacked_and_kept_once(self):
        size = 2 * BLOCK
        a, b, zeros = b'a' * size, b'b' * size, bytes(size)
        data = a + zeros + b + zeros * 5000 + a
        write(image('chd/repeats.chd'), chd_bytes(data, size, BLOCK, [(b'DVD ', '')]))
        _, _, source = self.open('chd/repeats.chd')
        held = source.chd
        seen = self.count_unpacking(held)
        self.assertEqual(source.read(0, len(data)), data)
        self.assertEqual(len(seen), 3)
        self.assertEqual(sorted(held._hunks), [0, 1, 2])
        self.check_source(source, data)
        self.assertEqual(len(seen), 3)

    def test_copies_that_lead_nowhere(self):
        size = 2 * BLOCK
        data = b'a' * size * 5
        write(image('chd/copies.chd'), chd_bytes(data, size, BLOCK, [(b'DVD ', '')]))
        _, _, source = self.open('chd/copies.chd')
        held = source.chd
        self.assertEqual(held.hunk_map()[0][1:], bytes([chdfile.COPY]) * 4)
        held.hunk_map()[1][2:5] = array('Q', [1, 5, 4])     # a copy, past the end, itself
        for number, said in ((2, 1), (3, 3), (4, 4)):
            with self.assertRaisesRegex(OSError, 'hunk %d of the image cannot be read: it is said '
                                                 'to be somewhere else' % said):
                held.hunk(number)
        self.assertEqual(held.hunk(1), (b'a' * size, BLOCK))
        with self.assertRaisesRegex(OSError, 'hunk 5 .* there are only 5'):
            held.hunk(5)
        source.close()

    def read_at_once(self, held, numbers, meanwhile=lambda: None):
        """What a thread for each of `numbers` gets for that hunk, or the
        error.  `meanwhile` is called when all have looked into the cache."""
        looked, results = threading.Semaphore(0), [None] * len(numbers)

        class Watched:
            lock = held._lock

            def __enter__(self):
                self.lock.acquire()

            def __exit__(self, *exc):
                self.lock.release()
                looked.release()

        def read(i):
            try:
                results[i] = held.hunk(numbers[i])
            except Exception as e:
                results[i] = e
        held._lock = Watched()
        threads = [threading.Thread(target=read, args=(i,), daemon=True)
                   for i in range(len(numbers))]
        for thread in threads:
            thread.start()
        for _ in threads:
            self.assertTrue(looked.acquire(timeout=10))
        meanwhile()
        for thread in threads:
            thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads), 'a reader hangs')
        held._lock = Watched.lock
        self.assertEqual(held._unpacking, {})       # nothing is left to wait for
        return results

    def test_map_that_ends_long_before_the_hunks_do(self):
        with open(fixture('dvd.chd'), 'rb') as f:
            data = bytearray(f.read().ljust(50000, b'\0'))
        struct.pack_into('>Q', data, 32, len(data) * 800 * 4096)    # the size it says it has
        write(image('endless.chd'), bytes(data))
        start = time.monotonic()
        with self.assertRaisesRegex(ImageError, 'map of the image is damaged .it is cut short'):
            open_image(image('endless.chd'))
        self.assertLess(time.monotonic() - start, 5)

    def test_hunk_wanted_by_several_threads_is_unpacked_once(self):
        _, _, source = self.open('chd/dvd.chd')
        held, release = source.chd, threading.Event()
        seen = self.count_unpacking(held, lambda: release.wait(10))

        class Full(OrderedDict):        # what goes in is dropped before anyone sees it
            def __setitem__(self, number, found):
                pass
        held._hunks = Full()
        self.assertEqual(self.read_at_once(held, [0] * 4, release.set),
                         [(ISO['plain'][:2 * BLOCK], BLOCK)] * 4)
        self.assertEqual(len(seen), 1)
        source.close()

    def test_different_hunks_are_unpacked_at_the_same_time(self):
        _, _, source = self.open('chd/dvd.chd')
        together = threading.Barrier(2, timeout=10)     # an error unless both get there
        seen = self.count_unpacking(source.chd, together.wait)
        self.assertEqual(self.read_at_once(source.chd, [0, 8]),
                         [(ISO['plain'][n * BLOCK:(n + 2) * BLOCK], BLOCK) for n in (0, 16)])
        self.assertEqual(len(seen), 2)
        source.close()

    def lzma_cd(self, name, sectors):
        """A CD packed with LZMA, whose hunks are worth unpacking side by side."""
        def packed(data):
            return lzma.compress(data, lzma.FORMAT_RAW, filters=[{
                'id': lzma.FILTER_LZMA1, 'dict_size': max(len(data), 4096),
                'lc': 3, 'lp': 0, 'pb': 2}])
        data, texts = cd_frames(('MODE1', 2048, sectors, None))
        with mock.patch.object(sys.modules[__name__], 'deflated', packed):
            write(image(name), chd_bytes(data, 8 * 2448, 2448, texts, codecs=(b'cdlz',)))
        return self.open(name)[2]

    def test_hunks_of_one_read_are_unpacked_side_by_side(self):
        sectors = b''.join(b'%06d' % n + bytes(range(200)) + bytes(BLOCK - 206) for n in range(800))
        source = self.lzma_cd('side.chd', sectors)
        with mock.patch.object(chdfile, 'HELPERS', 3):
            together = threading.Barrier(4, timeout=10)     # an error unless four get there
            seen = self.count_unpacking(source.chd, together.wait)
            self.assertEqual(source.read(0, 64 * BLOCK), sectors[:64 * BLOCK])
            self.assertEqual(len(seen), 8)
            self.assertEqual(source.read(5, 60 * BLOCK), sectors[5:5 + 60 * BLOCK])
            self.assertEqual(len(seen), 8)                  # those were kept
            self.assertEqual(threading.active_count(), 1)   # and nobody is left
        source.close()
        for helpers in (0, 1, 3, 40):
            with mock.patch.object(chdfile, 'HELPERS', helpers):
                source = self.open('side.chd')[2]
                self.check_source(source, sectors)
                source.close()

    def test_no_more_threads_to_be_had(self):
        sectors = os.urandom(100) * (BLOCK * 64 // 100 + 1)
        source = self.lzma_cd('alone.chd', sectors[:64 * BLOCK])
        with mock.patch.object(chdfile, 'HELPERS', 3), \
                mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError("can't start")):
            self.assertEqual(source.read(0, 64 * BLOCK), sectors[:64 * BLOCK])
        source.close()

    def test_damaged_hunk_among_those_unpacked_side_by_side(self):
        sectors = bytes(range(256)) * (BLOCK // 256 * 64)
        sectors = b''.join(b'%06d' % n + sectors[:BLOCK - 6] for n in range(64))
        source = self.lzma_cd('torn.chd', sectors)
        offsets = source.chd.hunk_map()[1]
        source.close()
        with open(image('torn.chd'), 'r+b') as f:           # the fourth of eight
            f.seek(offsets[3] + 8)
            f.write(b'\xff' * 20)
        source = self.open('torn.chd')[2]
        with mock.patch.object(chdfile, 'HELPERS', 3):
            with self.assertRaisesRegex(OSError, 'hunk 3 of the image cannot be read'):
                source.read(0, 64 * BLOCK)
            self.assertEqual(source.read(0, 24 * BLOCK), sectors[:24 * BLOCK])
            self.assertEqual(source.read(32 * BLOCK, 32 * BLOCK), sectors[32 * BLOCK:])
        source.close()

    def test_failure_reaches_all_who_wait_for_the_hunk(self):
        for error, expected in ((chdcodecs.Damaged('torn'), OSError), (MemoryError(), MemoryError)):
            _, _, source = self.open('chd/dvd.chd')
            held, release = source.chd, threading.Event()
            codecs = held._codecs

            def fail():
                release.wait(10)
                raise error
            self.count_unpacking(held, fail)
            results = self.read_at_once(held, [0] * 4, release.set)
            self.assertEqual([type(result) for result in results], [expected] * 4)
            held._codecs = codecs
            self.assertEqual(held.hunk(0), (ISO['plain'][:2 * BLOCK], BLOCK))   # and is tried anew
            source.close()

    def test_file_is_closed_with_the_last_of_its_tracks(self):
        fmt, key = containers.identify(fixture('gdrom.chd'))
        container = fmt.open(key)
        game, low = container.open_track(candidates(container)[0]), \
            container.open_track(container.tracks[0])
        held = low.chd
        game.close()                                    # both of its tracks
        self.assertIsNotNone(held.fd)
        self.assertEqual(low.read(16 * BLOCK + 1, 5), b'CD001')
        low.close()
        self.assertIsNone(held.fd)

    def test_claims(self):
        for name in ('data and audio.chd', 'dvd.chd', 'cooked.chd'):
            self.assertEqual(containers.image_of(image('chd/' + name)), image('chd/' + name))
        self.assertEqual(containers.image_of(fixture('gdrom.chd')), fixture('gdrom.chd'))
        self.assertIsNone(containers.image_of(image('chd/audio only.chd')))
        self.assertIsNone(containers.image_of(image('chd/hard disk.chd')))   # not a disc at all
        with self.assertRaisesRegex(ImageError, 'does not look like a CD image'):
            open_image(image('chd/hard disk.chd'))

    def test_what_is_not_read_is_said(self):
        for name, message in (
                ('old.chd', 'version 4 of the CHD format.*chdman copy'),
                ('child.chd', 'differs from a parent image'),
                ('no tracks.chd', 'lists no tracks'),
                ('odd track.chd', 'lists a track that makes no sense'),
                ('audio only.chd', 'no data track'),
                ('short.chd', 'short.chd is damaged'),
                ('map.chd', 'the map of the image is damaged'),
                ('video.chd', 'cannot read video.chd: hunk 8 of the image cannot be read: '
                              'it is packed as avhu, which is not read')):
            with self.assertRaisesRegex((ImageError, OSError), message, msg=name):
                open_image(image('chd/' + name))
        _, _, source = self.open('chd/hunk.chd')          # the damage is in its first hunk only
        with self.assertRaisesRegex(OSError, 'hunk 0 of the image cannot be read'):
            source.read(0, BLOCK)
        self.assertEqual(source.read(16 * BLOCK, BLOCK), ISO['plain'][16 * BLOCK:17 * BLOCK])
        source.close()

    def test_codes_and_bits(self):
        bits = chdcodecs.Bits(b'\xa5\x0f')
        self.assertEqual((bits.read(1), bits.read(3), bits.peek(4), bits.read(8), bits.read(0)),
                         (1, 2, 5, 0x50, 0))
        self.assertEqual((bits.signed(4), bits.overran(), bits.read(16), bits.overran()),
                         (-1, False, 0, True))
        # codes of one, two, three and three bits: the longest are the lowest numbers
        table = chdcodecs.code_table([2, 1, 3, 3, 0], 3)
        self.assertEqual([entry >> 5 for entry in table], [2, 3, 0, 0, 1, 1, 1, 1])
        self.assertEqual([entry & 31 for entry in table], [3, 3, 2, 2, 1, 1, 1, 1])
        for lengths in ([1, 1, 1], [3, 3, 4]):          # too many codes, a code too long
            with self.assertRaises(chdcodecs.Damaged):
                chdcodecs.code_table(lengths, 3)


# --------------------------------------------------------------------------
# Filesystems, against the Volume contract
# --------------------------------------------------------------------------

class Iso9660Volumes(unittest.TestCase):

    def volume(self, name, address=0):
        volume = Iso9660().open(MemorySource(ISO[name]), track(address))
        self.assertIsInstance(volume, Volume)
        return volume

    def test_rock_ridge(self):
        volume = self.volume('rr')
        self.assertEqual((volume.naming, volume.label), ('Rock Ridge', 'RRTEST'))
        self.assertEqual(describe_volume(volume), describe_dir(os.path.join(T, 'rich')))
        self.assertEqual(volume.block_count * BLOCK, len(ISO['rr']))

    def test_rock_ridge_timestamps_and_modes(self):
        volume = self.volume('rr')
        root = volume.node(ROOT_INO)
        script = volume.lookup(root, b'run.sh')
        self.assertEqual(stat.S_IMODE(script.mode), 0o555)
        self.assertEqual(stat.S_IMODE(volume.lookup(root, b'empty').mode), 0o444)
        self.assertEqual(script.mtime, int(os.stat(os.path.join(T, 'rich/run.sh')).st_mtime))
        self.assertEqual(volume.lookup(root, b'link-abs').target, b'/etc/hostname')

    def test_joliet(self):
        volume = self.volume('joliet')
        self.assertEqual((volume.naming, volume.label), ('Joliet', 'JOLIET'))
        self.assertEqual(describe_volume(volume), describe_dir(os.path.join(T, 'names')))

    def test_plain_names_are_lower_case_without_version(self):
        volume = self.volume('plain')
        self.assertEqual(volume.naming, 'plain')
        self.assertEqual(describe_volume(volume), describe_dir(os.path.join(T, 'simple')))

    def test_block_numbers_counted_from_the_start_of_the_disc(self):
        volume = self.volume('session2', address=12000)
        self.assertEqual(volume.base, 12000)
        self.assertEqual(describe_volume(volume), describe_dir(os.path.join(T, 'rich')))
        # the volume itself tells where it starts, when the image has the address wrong
        self.assertEqual(self.volume('session2', address=0).base, 12000)
        self.assertEqual(self.volume('session2', address=600).base, 12000)

    def test_volume_is_found_across_a_gap_in_the_source(self):
        iso = ISO['session2']
        root = struct.unpack_from('<I', iso, 16 * BLOCK + 158)[0] - 12000
        for behind in (18, root):       # the root directory inside the next part, or its start
            parts = [(0, MemorySource(iso[:17 * BLOCK])),
                     (behind, MemorySource(iso[behind * BLOCK:]))]
            volume = Iso9660().open(SpanSource(parts), track(600))      # a wrong address
            self.assertEqual(volume.base, 12000)

    def test_directory_that_fails_half_way_leaves_nothing_behind(self):
        class Flaky(MemorySource):
            broken = False

            def read(self, pos, size):
                if self.broken and size < BLOCK:    # as the rest of a long name is read
                    raise OSError(errno.EIO, 'unreadable')
                return MemorySource.read(self, pos, size)

        source = Flaky(ISO['rr'])
        volume = Iso9660().open(source, track())
        root = volume.node(ROOT_INO)
        source.broken = True
        for attempt in range(3):
            with self.assertRaises(OSError):
                volume.children(root)
            self.assertEqual(volume.node_count(), 1)        # still only the root
        source.broken = False
        self.assertEqual(describe_volume(volume), describe_dir(os.path.join(T, 'rich')))

    def directory_of(self, names):
        """The plain image with its folder "sub" replaced by one holding
        empty files called `names` (as they are on the disc)."""
        iso = bytearray(ISO['plain'])
        blocks, block = [], b''
        for name in names:
            rec = bytearray(33 + len(name) + (1 - len(name) % 2))
            rec[0], rec[32], rec[33:33 + len(name)] = len(rec), len(name), name
            rec[18:25] = bytes([100, 1, 1, 0, 0, 0, 0])
            if len(block) + len(rec) > BLOCK:
                blocks.append(block.ljust(BLOCK, b'\0'))
                block = b''
            block += bytes(rec)
        data = b''.join(blocks) + block.ljust(BLOCK, b'\0')
        p = struct.unpack_from('<I', iso, 16 * BLOCK + 158)[0] * BLOCK      # the root directory
        while not iso[p + 33:p + 33 + iso[p + 32]].startswith(b'SUB'):
            p += iso[p]
        struct.pack_into('<I', iso, p + 2, len(iso) // BLOCK)
        struct.pack_into('<I', iso, p + 10, len(data))
        volume = Iso9660().open(MemorySource(bytes(iso) + data), track())
        return volume, volume.lookup(volume.node(ROOT_INO), b'sub')

    def test_names_that_repeat_are_told_apart(self):
        volume, sub = self.directory_of([b'A.TXT;1', b'A.TXT;1', b'A.TXT~2;1', b'B;1', b'A.TXT;1'])
        self.assertEqual([n.name for n in volume.children(sub)],
                         [b'a.txt', b'a.txt~2', b'a.txt~2~2', b'b', b'a.txt~3'])

    def test_one_name_many_times_does_not_take_forever(self):
        count = 15000           # took a search per name: 10 s on a fast machine, then 4 times
        volume, sub = self.directory_of([b'SAME.TXT;1'] * count)     # that for twice as many
        started = time.time()
        names = [n.name for n in volume.children(sub)]
        self.assertLess(time.time() - started, 5)
        self.assertEqual(names[:3] + names[-1:],
                         [b'same.txt', b'same.txt~2', b'same.txt~3', b'same.txt~%d' % count])
        self.assertEqual(len(set(names)), count)

    def test_slow_directory_does_not_keep_the_others_waiting(self):
        reading, release = threading.Event(), threading.Event()

        class Slow(MemorySource):
            slow_at = None

            def read(self, pos, size):
                if pos == self.slow_at:
                    reading.set()
                    release.wait(60)        # far longer than the other is given below
                return MemorySource.read(self, pos, size)

        source = Slow(ISO['rr'])
        volume = Iso9660().open(source, track())
        root = volume.node(ROOT_INO)
        slow, other = volume.lookup(root, b'big'), volume.lookup(root, b'Dir With Spaces')
        source.slow_at = slow.extents[0][0] * BLOCK
        first = threading.Thread(target=volume.children, args=(slow,))
        second = threading.Thread(target=volume.children, args=(other,))
        first.start()
        try:
            self.assertTrue(reading.wait(10))       # the first is in the middle of its read
            second.start()
            second.join(10)
            self.assertFalse(second.is_alive())
            self.assertEqual(len(volume.children(other)), 1)
        finally:
            release.set()
            first.join(10)
        self.assertEqual(len(volume.children(slow)), 43)

    def test_other_block_sizes_are_refused(self):
        iso = bytearray(ISO['plain'])
        struct.pack_into('<H', iso, 16 * BLOCK + 128, 512)
        with self.assertRaisesRegex(ImageError, '512-byte blocks'):
            Iso9660().open(MemorySource(bytes(iso)), track())

    def test_file_in_several_extents(self):
        iso = bytearray(ISO['plain'])
        root = struct.unpack_from('<I', iso, 16 * BLOCK + 158)[0] * BLOCK
        records, p = [], root
        while iso[p]:
            records.append(bytes(iso[p:p + iso[p]]))
            p += iso[p]
        out = []
        for rec in records:
            if rec[33:33 + rec[32]].startswith(b'DATA.BIN'):
                lba, size = struct.unpack_from('<I', rec, 2)[0], struct.unpack_from('<I', rec, 10)[0]
                first, second = bytearray(rec), bytearray(rec)
                struct.pack_into('<I', first, 10, 2 * BLOCK)
                first[25] |= 0x80                                   # "more extents follow"
                struct.pack_into('<I', second, 2, lba + 2)
                struct.pack_into('<I', second, 10, size - 2 * BLOCK)
                out += [bytes(first), bytes(second)]
            else:
                out.append(rec)
        iso[root:root + BLOCK] = b''.join(out).ljust(BLOCK, b'\0')

        volume = Iso9660().open(MemorySource(bytes(iso)), track())
        node = volume.lookup(volume.node(ROOT_INO), b'data.bin')
        with open(os.path.join(T, 'simple/data.bin'), 'rb') as f:
            expected = f.read()
        self.assertEqual(node.size, len(expected))
        self.assertEqual(volume.read(node, 0, node.size), expected)
        for offset, size in ((4090, 12), (4095, 2), (4096, 100), (9990, 50), (2047, 2050)):
            self.assertEqual(volume.read(node, offset, size), expected[offset:offset + size])
        self.assertEqual(describe_volume(volume), describe_dir(os.path.join(T, 'simple')))

        # with the end of the first extent lost, the second must not move up
        source = MemorySource(bytes(iso))
        volume = Iso9660().open(source, track())
        node = volume.lookup(volume.node(ROOT_INO), b'data.bin')
        (lba, length), second = node.extents
        node.extents = [(len(iso) // BLOCK - 1, length), second]
        self.assertEqual(volume.read(node, length, 100), expected[length:length + 100])
        with self.assertRaisesRegex(OSError, 'incomplete'):
            volume.read(node, 0, node.size)

    def rock_ridge_file(self, entries):
        """run.sh as it is with these Rock Ridge entries instead of its own."""
        iso = bytearray(ISO['rr'])
        name = iso.index(b'RUN.SH;1')
        record, area = name - 33, name + 8 + 1
        end = record + iso[record]
        here = struct.pack('<2sBB6I', b'CE', 28, 1, len(iso) // BLOCK, 0, 0, 0, len(entries), 0)
        iso[area:end] = here.ljust(end - area, b'\0')
        names = [node.name for node in self.volume('rr').children(self.volume('rr').node(ROOT_INO))]
        volume = Iso9660().open(MemorySource(bytes(iso) + entries), track())
        return volume.children(volume.node(ROOT_INO))[names.index(b'run.sh')]

    def test_name_longer_than_the_kernel_takes(self):
        for text, expected in (
                (b'n' * 1000, b'n' * 1000), (b'n' * 1001, b'n' * 1000),
                (b'n' * 50000, b'n' * 1000), (b'n' * 999 + 'ü'.encode() * 9, b'n' * 999),
                (b'n' * 998 + 'ü'.encode() * 9, b'n' * 998 + 'ü'.encode()),
                (b'\xbf' * 1100, b'\xbf' * 1000)):
            entries = b''.join(
                struct.pack('<2sBBB', b'NM', 5 + len(text[at:at + 250]), 1, 0) + text[at:at + 250]
                for at in range(0, len(text), 250))
            self.assertEqual(self.rock_ridge_file(entries).name, expected)

    def test_entries_that_go_on_and_on(self):
        def link(size):
            return struct.pack('<2sBB6I', b'CE', 28, 1, 7, 0, 0, 0, size, 0)

        for size, expected in ((100, 655), (2048, 32), (65536, 1), (65537, 0), (1 << 20, 0)):
            asked = []

            def blocks(lba, length, offset):
                asked.append(length)
                return link(size).ljust(length, b'\0')     # which leads back to itself

            self.assertEqual(list(rockridge.entries(link(size), 0, blocks)), [])
            self.assertEqual(asked, [size] * expected)

    def test_link_target_the_kernel_would_not_take(self):
        mode = struct.pack('<2sBB4sI24x', b'PX', 36, 1, struct.pack('<I', 0o120777), 0)
        for text, expected in (
                (b'a' * 4095, b'a' * 4095), (b'a' * 4096, None), (b'a' * 50000, None),
                (b'a\0b', b'ab'), (b'\0', None)):
            pieces = [text[at:at + 200] for at in range(0, len(text), 200)] or [b'']
            entries = mode + b''.join(
                struct.pack('<2s5B', b'SL', 7 + len(piece), 1, 0, piece is not pieces[-1],
                            len(piece)) + piece for piece in pieces)
            node = self.rock_ridge_file(entries)
            self.assertEqual((stat.S_ISLNK(node.mode), node.target),
                             (expected is not None, expected))

    def test_interleaved_file_is_an_error(self):
        data = bytearray(ISO['plain'])
        record = data.index(b'\nDATA.BIN;1') - 32
        self.assertEqual((data[record + 32], data[record + 26:record + 28]), (10, b'\0\0'))
        for unit, gap, read in ((1, 0, True), (0, 1, True), (1, 1, False), (255, 255, False)):
            data[record + 26:record + 28] = bytes((unit, gap))
            volume = Iso9660().open(MemorySource(bytes(data)), track())
            node = volume.lookup(volume.node(ROOT_INO), b'data.bin')
            if read:
                self.assertEqual(len(volume.read(node, 0, node.size)), node.size)
            else:
                with self.assertRaisesRegex(OSError, 'gaps'):
                    volume.read(node, 0, 1)

    def test_truncated_file_is_an_error(self):
        whole = self.volume('plain')
        node = whole.lookup(whole.node(ROOT_INO), b'data.bin')
        start = node.extents[0][0] * BLOCK
        volume = Iso9660().open(MemorySource(ISO['plain'][:start + 5000]), track())
        node = volume.lookup(volume.node(ROOT_INO), b'data.bin')
        self.assertEqual(volume.read(node, 0, 5000), ISO['plain'][start:start + 5000])
        self.assertEqual(volume.read(node, node.size, 10), b'')
        for offset, size in ((0, node.size), (4999, 2), (5000, 1), (9000, 10 ** 6)):
            with self.assertRaisesRegex(OSError, 'incomplete') as caught:
                volume.read(node, offset, size)
            self.assertEqual(caught.exception.errno, errno.EIO)

    def test_truncated_directory_is_an_error(self):
        volume, sub = self.directory_of([b'FILE%04d.TXT;1' % i for i in range(100)])
        self.assertEqual(len(volume.children(sub)), 100)
        source = MemorySource(volume.source.data[:-BLOCK])      # its last block is lost
        volume = Iso9660().open(source, track())
        root = volume.node(ROOT_INO)
        sub = volume.lookup(root, b'sub')
        for attempt in (volume.children, lambda node: volume.lookup(node, b'file0000.txt')):
            with self.assertRaisesRegex(OSError, 'incomplete') as caught:
                attempt(sub)
            self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertEqual(volume.node_count(), len(volume.children(root)) + 1)

    def test_directory_too_large_to_be_true(self):
        volume = Iso9660().open(MemorySource(ISO['rr']), track())
        big = volume.lookup(volume.node(ROOT_INO), b'big')
        with mock.patch.object(iso9660, 'MAX_DIR_BYTES', big.size - 1):
            with self.assertRaisesRegex(OSError, 'a directory of %d bytes' % big.size):
                volume.children(big)
        with mock.patch.object(iso9660, 'MAX_DIR_BYTES', big.size):
            self.assertEqual(len(volume.children(big)), 43)

    def test_truncated_root_directory_fails_only_when_listed(self):
        iso = bytearray(ISO['plain'])
        root = struct.unpack_from('<I', iso, 16 * BLOCK + 158)[0]
        struct.pack_into('<I', iso, 16 * BLOCK + 166, 3 * BLOCK)
        write(image('cutroot.iso'), bytes(iso[:(root + 1) * BLOCK]))    # one block of three
        opened = open_image(image('cutroot.iso'))
        self.assertEqual(opened.volume.label, 'PLAIN')
        with self.assertRaisesRegex(OSError, 'incomplete'):
            opened.volume.children(opened.volume.node(ROOT_INO))
        opened.source.close()

    def test_volume_contract(self):
        volume = self.volume('rr')
        root = volume.node(ROOT_INO)
        self.assertTrue(root.is_dir)
        self.assertEqual((root.ino, root.parent), (ROOT_INO, ROOT_INO))
        listing = volume.children(root)
        self.assertEqual([n.ino for n in listing], [n.ino for n in volume.children(root)])
        self.assertEqual(len({n.ino for n in listing}), len(listing))
        for node in listing:
            self.assertIs(volume.node(node.ino), node)
            self.assertIs(volume.lookup(root, node.name), node)
            self.assertEqual(node.parent, ROOT_INO)
            self.assertNotIn(b'/', node.name)
        self.assertIsNone(volume.lookup(root, b'no such name'))
        self.assertIsNone(volume.node(10 ** 9))
        self.assertGreaterEqual(volume.node_count(), len(listing) + 1)
        script = volume.lookup(root, b'run.sh')
        self.assertEqual(volume.read(script, script.size, 10), b'')
        self.assertEqual(volume.read(script, 2, 10 ** 6), b'/bin/sh\necho ok\n')

    def test_not_a_filesystem(self):
        self.assertIsNone(Iso9660().open(MemorySource(os.urandom(40 * BLOCK)), track()))
        self.assertIsNone(Iso9660().open(MemorySource(b''), track()))
        self.assertIsNone(filesystems.open_volume(MemorySource(bytes(40 * BLOCK)), track()))


def high_sierra(iso):
    """Rewrite a plain ISO 9660 image the way its predecessor laid things out.

    Volume descriptors start with their own block number and say CDROM, a
    directory record keeps its flags where ISO 9660 put the time zone, and
    times are therefore in GMT.
    """
    out = bytearray(iso)

    def u32(at):
        return struct.unpack_from('<I', iso, at)[0]

    def record(rec):
        rec = bytearray(rec)
        zone = struct.unpack_from('b', rec, 24)[0]
        if rec[19]:
            gmt = time.gmtime(calendar.timegm((rec[18] + 1900, *rec[19:24])) - zone * 900)
            rec[18:24] = bytes([gmt.tm_year - 1900, *gmt[1:6]])
        rec[24], rec[25] = rec[25], 0
        return bytes(rec)

    n = 16
    while iso[n * BLOCK + 1:n * BLOCK + 6] == b'CD001':
        old, vd = iso[n * BLOCK:(n + 1) * BLOCK], bytearray(BLOCK)
        vd[0:8] = struct.pack('<I', n) + struct.pack('>I', n)
        vd[8], vd[9:14], vd[14] = old[0], b'CDROM', 1
        if old[0] == 1:
            vd[16:80] = old[8:72]                   # system and volume names
            vd[88:96] = old[80:88]                  # size of the volume
            vd[128:152] = old[120:144]              # set, block and path table sizes
            vd[180:214] = record(old[156:190])      # root directory
        out[n * BLOCK:(n + 1) * BLOCK] = vd
        n += 1

    seen, todo = set(), [(u32(16 * BLOCK + 158), u32(16 * BLOCK + 166))]
    while todo:
        lba, size = todo.pop()
        if lba in seen:
            continue
        seen.add(lba)
        p, end = lba * BLOCK, lba * BLOCK + size
        while p < end:
            length = iso[p]
            if not length:
                p = (p // BLOCK + 1) * BLOCK
                continue
            rec = iso[p:p + length]
            out[p:p + length] = record(rec)
            if rec[25] & 2 and rec[33:33 + rec[32]] not in (b'\x00', b'\x01'):
                todo.append((u32(p + 2), u32(p + 10)))
            p += length
    return bytes(out)


@fixtures
def build_highsierra():
    ISO['hs'] = high_sierra(ISO['plain'])
    write(image('hs.iso'), ISO['hs'])
    write(image('hsraw.bin'), raw_sectors(ISO['hs'], 1))
    write(image('hsraw.cue'),
          'FILE "hsraw.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n')
    LAYOUTS.extend([('hs.iso', 'simple'), ('hsraw.cue', 'simple')])


class HighSierraVolumes(ContainerCase):

    def volume(self):
        volume = HighSierra().open(MemorySource(ISO['hs']), track())
        self.assertIsInstance(volume, Volume)
        return volume

    def test_same_tree_as_the_iso_9660_volume_it_was_made_from(self):
        volume = self.volume()
        self.assertEqual((volume.filesystem, volume.naming, volume.label),
                         ('High Sierra', 'plain', 'PLAIN'))
        self.assertEqual(volume.system_id,
                         Iso9660().open(MemorySource(ISO['plain']), track()).system_id)
        self.assertEqual(volume.block_count * BLOCK, len(ISO['hs']))
        self.assertEqual(describe_volume(volume), describe_dir(os.path.join(T, 'simple')))

    def test_times_have_no_time_zone(self):
        volume = self.volume()
        root = volume.node(ROOT_INO)
        for name in ('readme.txt', 'sub'):
            self.assertEqual(volume.lookup(root, name.encode()).mtime,
                             int(os.stat(os.path.join(T, 'simple', name)).st_mtime), name)
        self.assertGreater(root.mtime, 0)

    def test_each_reader_takes_only_its_own_format(self):
        hs, iso = MemorySource(ISO['hs']), MemorySource(ISO['plain'])
        self.assertIsNone(Iso9660().open(hs, track()))
        self.assertIsNone(HighSierra().open(iso, track()))
        self.assertEqual(filesystems.open_volume(hs, track()).filesystem, 'High Sierra')
        self.assertEqual(filesystems.open_volume(iso, track()).filesystem, 'ISO 9660')

    def test_no_rock_ridge_or_joliet_is_looked_for(self):
        # an ISO 9660 volume with both, re-labelled: the plain names must be used
        volume = HighSierra().open(MemorySource(high_sierra(ISO['rr'])), track())
        self.assertEqual(volume.naming, 'plain')
        self.assertIsNotNone(volume.lookup(volume.node(ROOT_INO), b'run.sh'))

    def test_bare_image_without_sector_headers_is_recognised(self):
        _, chosen, source = self.open('hs.iso')
        self.assertEqual((chosen.kind, source.layout),
                         ('raw image', '2048 bytes/sector, user data at +0'))
        self.check_source(source, ISO['hs'])

    def test_inside_raw_sectors(self):
        opened = open_image(image('hsraw.cue'), None)
        self.assertEqual(opened.volume.filesystem, 'High Sierra')
        self.assertEqual(describe_volume(opened.volume),
                         describe_dir(os.path.join(T, 'simple')))
        opened.source.close()


# --------------------------------------------------------------------------
# Mounting for real
# --------------------------------------------------------------------------

def run(*args, **kw):
    kw.setdefault('env', dict(os.environ, OMNIMOUNT_ROOT=os.path.join(T, 'discs')))
    kw.setdefault('text', True)
    return subprocess.run([OMNIMOUNT, *args], capture_output=True, **kw)


def listed(**kw):
    """What "omnimount list" says, but for what is mounted besides the tests."""
    return ''.join(line for line in run('list', **kw).stdout.splitlines(True)
                   if '\t' + T + os.sep in line)


def mounted(path):
    with open('/proc/self/mountinfo') as f:
        return any(line.split(' ')[4] == path for line in f)


def marks_stick():
    """Whether the folder the tests run in takes the mark omnimount puts on the
    mount points it makes (not every filesystem keeps extended attributes)."""
    try:
        os.setxattr(T, 'user.omnimount-test', b'1')
        return True
    except OSError:
        return False


def wait_until(condition, seconds=5):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


@unittest.skipUnless(shutil.which('fusermount3') and os.path.exists('/dev/fuse'),
                     'mounting needs fusermount3 and /dev/fuse')
class Mounting(unittest.TestCase):

    def tearDown(self):
        for line in listed().splitlines():
            subprocess.run(['fusermount3', '-u', '-z', line.split('\t')[1]])

    def mount(self, *args):
        result = run('mount', *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_mount_browse_unmount(self):
        mountpoint = self.mount(image('mode1.cue'))
        self.assertEqual(mountpoint, os.path.join(T, 'discs', 'mode1'))
        self.assertEqual(describe_dir(mountpoint), describe_dir(os.path.join(T, 'rich')))
        self.assertEqual(listed(), '%s\t%s\n' % (image('mode1.cue'), mountpoint))
        self.assertIn('mounted at:  ' + mountpoint, run('info', image('mode1.cue')).stdout)
        self.assertIn('filesystem:  ISO 9660\n', run('info', image('mode1.cue')).stdout)
        self.assertIn('filesystem:  High Sierra\n', run('info', image('hs.iso')).stdout)

        self.assertEqual(self.mount(image('mode1.bin')), mountpoint)   # already mounted
        self.assertEqual(len(listed().splitlines()), 1)

        with self.assertRaises(OSError):
            open(os.path.join(mountpoint, 'empty'), 'wb')

        busy = run('unmount', image('mode1.cue'), cwd=mountpoint)
        self.assertEqual(busy.returncode, 1)
        self.assertIn('in use', busy.stderr)

        self.assertEqual(run('unmount', image('mode1.bin')).returncode, 0)
        self.assertFalse(mounted(mountpoint))
        self.assertTrue(wait_until(lambda: not os.path.exists(os.path.join(T, 'discs'))))

    def test_every_layout_mounts(self):
        for name, tree in [('mode2.cue', 'rich'), ('bare.img', 'rich'), ('cooked.cue', 'simple'),
                           ('mixed, v1.cue', 'rich'), ('offset.cue', 'simple'),
                           ('audiofirst.cue', 'rich'), ('session2.cue', 'rich'),
                           ('bare.iso', 'simple')] + LAYOUTS:
            with self.subTest(name):
                mountpoint = self.mount(image(name))
                self.assertEqual(describe_dir(mountpoint), describe_dir(os.path.join(T, tree)))
                self.assertEqual(run('unmount', mountpoint).returncode, 0)

    def test_names_that_are_not_valid_text(self):
        name = os.fsdecode(b'Jos\xe9.cue')
        shutil.copy(image('cooked.cue'), image(name))
        mountpoint = os.path.join(T, 'discs', name[:-4])

        def output(*args, **env):
            result = run(*args, text=False, env=dict(
                os.environ, OMNIMOUNT_ROOT=os.path.join(T, 'discs'), **env))
            self.assertEqual((result.returncode, result.stderr), (0, b''))
            return result.stdout

        for env in ({}, {'PYTHONIOENCODING': 'ascii'}, {'PYTHONIOENCODING': 'latin-1'}):
            with self.subTest(env):
                self.assertEqual(output('mount', image(name), **env),
                                 os.fsencode(mountpoint) + b'\n')
                self.assertEqual(output('list', **env), os.fsencode(
                    '%s\t%s\n' % (image(name), mountpoint)))
                self.assertIn(b'mounted at:  ' + os.fsencode(mountpoint) + b'\n',
                              output('info', image(name), **env))
                self.assertEqual(output('unmount', image(name), **env), b'')

    def test_name_with_a_carriage_return(self):
        path = image('carriage\rreturn.cue')
        shutil.copy(image('cooked.cue'), path)
        place = os.path.join(T, 'discs', 'carriage\rreturn')
        self.assertEqual(run('mount', path, text=False).stdout, os.fsencode(place) + b'\n')
        try:
            self.assertEqual(run('list', text=False).stdout,
                             os.fsencode(path) + b'\t' + os.fsencode(place) + b'\n')
            self.assertEqual(run('unmount', path).returncode, 0)
        finally:
            subprocess.run(['fusermount3', '-u', '-z', place], stderr=subprocess.DEVNULL)

    def test_characters_the_terminal_does_not_have(self):
        shutil.copy(image('cooked.cue'), image('\u65e5\xe9.cue'))
        result = run('info', image('\u65e5\xe9.cue'), text=False,
                     env=dict(os.environ, PYTHONIOENCODING='latin-1'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'?\xe9.cue\n', result.stdout)

    def test_given_mount_point_is_kept(self):
        mountpoint = os.path.join(T, 'mnt')
        os.makedirs(mountpoint, exist_ok=True)
        self.assertEqual(self.mount(image('cooked.cue'), mountpoint), mountpoint)
        self.assertTrue(os.path.exists(os.path.join(mountpoint, 'readme.txt')))
        subprocess.run(['fusermount3', '-u', mountpoint], check=True)
        self.assertTrue(wait_until(lambda: not self.servers(image('cooked.cue'))))
        self.assertEqual(os.listdir(mountpoint), [])

    def servers(self, path):
        out = subprocess.run(['pgrep', '-f', 'omnimount mount ' + path],
                             capture_output=True, text=True).stdout.split()
        return [int(pid) for pid in out]

    def test_killed_server_leaves_nothing_behind(self):
        mountpoint = self.mount(image('mode1.cue'))
        pids = self.servers(image('mode1.cue'))
        self.assertEqual(len(pids), 2)                    # the guardian and the server
        os.kill(max(pids), signal.SIGKILL)                # the server was forked last
        self.assertTrue(wait_until(lambda: not mounted(mountpoint)))
        self.assertTrue(wait_until(lambda: not os.path.exists(os.path.join(T, 'discs'))))
        self.assertTrue(wait_until(lambda: not self.servers(image('mode1.cue'))))

    def test_killed_server_is_noticed_after_its_folder_was_looked_at(self):
        # What the kernel then remembers of the folder outlives the server.
        mountpoint = self.mount(image('mode1.cue'))
        self.assertTrue(os.listdir(mountpoint) and os.stat(mountpoint))
        os.kill(max(self.servers(image('mode1.cue'))), signal.SIGKILL)
        self.assertTrue(wait_until(lambda: not mounted(mountpoint)))
        self.assertTrue(wait_until(lambda: not os.path.exists(mountpoint)))

        mountpoint = self.mount(image('mode1.cue'))
        self.assertTrue(os.listdir(mountpoint) and os.stat(mountpoint))
        self.kill(image('mode1.cue'))                     # this time with nobody to tidy up
        self.assertIn('\tdead: ', listed())
        self.assertEqual(self.mount(image('mode1.cue')), mountpoint)
        self.assertEqual(listed(), '%s\t%s\n' % (image('mode1.cue'), mountpoint))
        self.assertEqual(describe_dir(mountpoint), describe_dir(os.path.join(T, 'rich')))

    def test_remount_outlives_a_server_that_was_detached_with_files_open(self):
        mountpoint = self.mount(image('mode1.cue'))
        with open(os.path.join(mountpoint, 'run.sh'), 'rb'):
            self.assertEqual(run('unmount', '-z', image('mode1.cue')).returncode, 0)
            self.assertEqual(self.mount(image('mode1.cue')), mountpoint)
            self.assertEqual(len(self.servers(image('mode1.cue'))), 4)
        # With the file closed the first server ends; the second mount is not its to tidy.
        self.assertTrue(wait_until(lambda: len(self.servers(image('mode1.cue'))) == 2))
        self.assertTrue(mounted(mountpoint))
        self.assertTrue(os.path.exists(os.path.join(mountpoint, 'run.sh')))

    def kill(self, path):
        """End the guardian and then the server of a mount, as a crash would."""
        for pid in sorted(self.servers(path)):
            os.kill(pid, signal.SIGKILL)
        self.assertTrue(wait_until(lambda: not self.servers(path)))

    def test_what_killed_processes_leave_behind_is_swept(self):
        if not marks_stick():
            self.skipTest('no extended attributes here')
        discs = os.path.join(T, 'discs')
        dead = self.mount(image('mode1.cue'))
        self.kill(image('mode1.cue'))
        self.assertEqual(listed().split('\t')[1:],    # nobody is left to tidy up
                         [dead, 'dead: its server is gone, unmount it\n'])
        with self.assertRaises(OSError):
            os.listdir(dead)

        alive = self.mount(image('cooked.cue'))                 # the next mount does it
        self.assertEqual(listed(), '%s\t%s\n' % (image('cooked.cue'), alive))
        self.assertEqual(os.listdir(discs), ['cooked'])

        self.kill(image('cooked.cue'))                          # and so does unmounting
        self.assertEqual(run('unmount', image('cooked.cue')).returncode, 0)
        self.assertFalse(os.path.exists(discs))

    def test_sweeping_spares_what_omnimount_did_not_make(self):
        discs = os.path.join(T, 'discs')
        own = os.path.join(discs, 'my own folder')
        os.makedirs(own)
        try:
            mountpoint = self.mount(image('cooked.cue'))
            self.assertEqual(run('unmount', mountpoint).returncode, 0)
            self.assertTrue(wait_until(lambda: os.listdir(discs) == ['my own folder']))
        finally:
            os.rmdir(own)
            os.rmdir(discs)

    def test_empty_folder_of_the_users_own_is_used_and_kept(self):
        own = os.path.join(T, 'discs', 'cooked')
        os.makedirs(own)
        try:
            self.assertEqual(self.mount(image('cooked.cue')), own)
            self.assertEqual(run('unmount', image('cooked.cue')).returncode, 0)
            self.assertTrue(wait_until(lambda: not self.servers(image('cooked.cue'))))
            self.assertEqual(os.listdir(own), [])
            self.assertEqual(self.mount(image('mode1.cue')), os.path.join(T, 'discs', 'mode1'))
            self.assertEqual(run('unmount', image('mode1.cue')).returncode, 0)
            self.assertTrue(wait_until(lambda: os.listdir(os.path.dirname(own)) == ['cooked']))
        finally:
            shutil.rmtree(os.path.join(T, 'discs'), ignore_errors=True)

    def test_folder_the_user_made_after_the_mount_point_was_removed_is_kept(self):
        mountpoint = self.mount(image('cooked.cue'))
        self.addCleanup(shutil.rmtree, os.path.join(T, 'discs'), ignore_errors=True)
        with open(os.path.join(mountpoint, 'readme.txt'), 'rb'):    # keeps the server going
            self.assertEqual(run('unmount', '-z', image('cooked.cue')).returncode, 0)
            self.assertTrue(wait_until(lambda: not os.path.exists(mountpoint)))
            os.makedirs(mountpoint)
        self.assertTrue(wait_until(lambda: not self.servers(image('cooked.cue'))))
        self.assertTrue(os.path.isdir(mountpoint))

    def test_image_name_that_leaves_no_room_for_more(self):
        name = 'ü' * 125 + 'x'                              # with .cue the 255 bytes a name can have
        shutil.copy(image('mode1.cue'), image(name + '.cue'))
        self.addCleanup(os.remove, image(name + '.cue'))
        taken = os.path.join(T, 'discs', name)
        write(os.path.join(taken, 'mine'))
        self.addCleanup(shutil.rmtree, os.path.join(T, 'discs'), ignore_errors=True)
        self.assertEqual(self.mount(image(name + '.cue')),
                         os.path.join(T, 'discs', name + ' (2)'))
        with mock.patch.dict(os.environ, OMNIMOUNT_ROOT=os.path.join(T, 'discs')):
            for size, end in ((251, ' (2)'), (252, ''), (255, ''), (300, '')):
                point = MountPoint.pick('/x/' + 'y' * size + '.iso', ' (track 99)' + end)
                self.addCleanup(point.folder.remove)
                self.assertTrue(os.path.basename(point.path).endswith('y (track 99)' + end))
                self.assertLessEqual(len(os.path.basename(point.path)), 255)

    def test_mount_root_of_the_users_own_is_kept(self):
        discs = os.path.join(T, 'discs')
        os.makedirs(discs)
        self.addCleanup(shutil.rmtree, discs, ignore_errors=True)
        self.mount(image('cooked.cue'))
        self.assertEqual(run('unmount', image('cooked.cue')).returncode, 0)
        self.assertTrue(wait_until(lambda: not self.servers(image('cooked.cue'))))
        self.assertEqual(os.listdir(discs), [])
        self.mount(image('cooked.cue'))                     # and now cleared away by a sweep
        self.kill(image('cooked.cue'))
        self.assertEqual(run('unmount', image('cooked.cue')).returncode, 0)
        self.assertEqual(os.listdir(discs), [])

    def test_server_that_stopped_answering_holds_nobody_up(self):
        self.mount(image('mode1.cue'))
        server = max(self.servers(image('mode1.cue')))
        os.kill(server, signal.SIGSTOP)
        try:
            again = run('mount', image('mode1.cue'), timeout=30)
            self.assertEqual(again.returncode, 1)
            self.assertIn('does not answer', again.stderr)
            self.assertTrue(listed(timeout=30).endswith('\tnot answering\n'))
            other = run('mount', image('cooked.cue'), timeout=30)
            self.assertEqual(other.stdout, os.path.join(T, 'discs', 'cooked') + '\n', other.stderr)
        finally:
            os.kill(server, signal.SIGCONT)

    def test_many_servers_that_stopped_answering_take_no_longer_than_one(self):
        servers = []
        for n in range(4):
            path = image('stopped%d.cue' % n)
            shutil.copy(image('cooked.cue'), path)
            self.mount(path)
            servers.append(max(self.servers(path)))
        for server in servers:
            os.kill(server, signal.SIGSTOP)
        try:
            began = time.time()
            self.assertEqual(listed(timeout=30).count('\tnot answering\n'), 4)
            self.assertLess(time.time() - began, 6)             # one after the other: 8
        finally:
            for server in servers:
                os.kill(server, signal.SIGCONT)

    def test_server_that_stopped_after_its_folder_was_looked_at_is_noticed(self):
        mountpoint = self.mount(image('mode1.cue'))
        self.assertTrue(os.listdir(mountpoint) and os.stat(mountpoint))
        server = max(self.servers(image('mode1.cue')))
        os.kill(server, signal.SIGSTOP)
        try:
            self.assertTrue(listed(timeout=30).endswith('\tnot answering\n'))
            self.assertIn('does not answer', run('mount', image('mode1.cue'), timeout=30).stderr)
        finally:
            os.kill(server, signal.SIGCONT)

    def test_server_that_stopped_answering_can_be_detached_by_mount_point(self):
        mountpoint = self.mount(image('mode1.cue'))
        relative = os.path.relpath(mountpoint, T)
        for target, cwd in ((mountpoint, None), (mountpoint + '/', None), (relative, T),
                            (os.path.basename(mountpoint), os.path.dirname(mountpoint))):
            with self.subTest(target):
                self.assertEqual(self.mount(image('mode1.cue')), mountpoint)
                stopped = self.servers(image('mode1.cue'))
                for pid in stopped:                         # nobody has looked at the folder yet
                    os.kill(pid, signal.SIGSTOP)
                try:
                    result = run('unmount', '-z', target, timeout=10, cwd=cwd)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse(mounted(mountpoint))
                finally:
                    for pid in stopped:
                        os.kill(pid, signal.SIGCONT)
                self.assertTrue(wait_until(lambda: not self.servers(image('mode1.cue'))))

    def test_mounting_twice_at_once_gives_one_mount(self):
        env = dict(os.environ, OMNIMOUNT_ROOT=os.path.join(T, 'discs'))
        procs = [subprocess.Popen([OMNIMOUNT, 'mount', image('cooked.cue')], env=env,
                                  stdout=subprocess.PIPE, text=True) for _ in range(5)]
        self.assertEqual({p.communicate()[0] for p in procs},
                         {os.path.join(T, 'discs', 'cooked') + '\n'})
        self.assertEqual(len(listed().splitlines()), 1)

    def test_tracks_of_one_image_mount_side_by_side(self):
        write(image('twodata.cue'),
              'FILE "cooked.iso" BINARY\n  TRACK 01 MODE1/2048\n    INDEX 01 00:00:00\n'
              'FILE "mode1.bin" BINARY\n  TRACK 02 MODE1/2352\n    INDEX 01 00:00:00\n')
        first = self.mount(image('twodata.cue'))
        second = self.mount('-t', '2', image('twodata.cue'))
        self.assertEqual((first, second), (os.path.join(T, 'discs', 'twodata'),
                                           os.path.join(T, 'discs', 'twodata (track 2)')))
        self.assertEqual(describe_dir(first), describe_dir(os.path.join(T, 'simple')))
        self.assertEqual(describe_dir(second), describe_dir(os.path.join(T, 'rich')))
        self.assertEqual(self.mount('-t', '1', image('twodata.cue')), first)   # the usual one
        self.assertIn('mounted at:  ' + second, run('info', '-t', '2', image('twodata.cue')).stdout)
        for left in (second, None):            # by image: the usual track, then what is left
            self.assertEqual(run('unmount', image('twodata.cue')).returncode, 0)
            self.assertEqual([line.split('\t')[1] for line in listed().splitlines()],
                             [left] if left else [])

    def test_disc_with_two_indexes_is_one_image(self):
        write(image('both/Disc.img'), raw_sectors(ISO['rr'], 1))
        write(image('both/Disc.cue'),
              'FILE "Disc.img" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n')
        write(image('both/Disc.ccd'),
              ccd_text([([(1, 4, 0, 1, None, 0)], len(ISO['rr']) // BLOCK)]))
        write(image('both/Disc 2.cue'),             # another disc with a like name
              'FILE "../cooked.iso" BINARY\n  TRACK 01 MODE1/2048\n    INDEX 01 00:00:00\n')
        names = [image('both/Disc.' + ending) for ending in ('ccd', 'cue', 'img')]
        for first in names:
            mountpoint = self.mount(first)
            for name in names:
                self.assertEqual(self.mount(name), mountpoint)
                self.assertIn('mounted at:  ' + mountpoint, run('info', name).stdout)
                if EXTENSION:
                    self.assertEqual(EXTENSION.image_state(name), (True, mountpoint))
            self.assertIn('not mounted', run('info', image('both/Disc 2.cue')).stdout)
            self.assertEqual(len(listed().splitlines()), 1)
            self.assertEqual(run('unmount', names[names.index(first) - 1]).returncode, 0)
            self.assertEqual(listed(), '')

    def test_given_mount_point_must_be_empty_and_stays_the_only_one(self):
        full, mountpoint = os.path.join(T, 'full'), os.path.join(T, 'mnt2')
        write(os.path.join(full, 'file'))
        os.makedirs(mountpoint, exist_ok=True)
        refused = run('mount', image('cooked.cue'), full)
        self.assertEqual((refused.returncode, 'not empty' in refused.stderr), (1, True))
        self.assertEqual(self.mount(image('cooked.cue'), mountpoint), mountpoint)
        again = run('mount', image('cooked.cue'), os.path.join(T, 'full'))
        self.assertEqual(again.returncode, 1)
        self.assertIn('already mounted at ' + mountpoint, again.stderr)

    def test_mount_root_given_as_a_relative_path(self):
        env = dict(os.environ, OMNIMOUNT_ROOT='relative discs')
        result = run('mount', image('cooked.cue'), env=env, cwd=T)
        self.assertEqual(result.stdout, os.path.join(T, 'relative discs', 'cooked') + '\n',
                         result.stderr)
        self.assertEqual(run('unmount', image('cooked.cue')).returncode, 0)
        self.assertTrue(wait_until(lambda: not os.path.exists(os.path.join(T, 'relative discs'))))

    def test_mount_root_that_is_a_link(self):
        # What is mounted there must be recognised, or looking at the folder of a
        # server that has stopped answering holds up every other mount.
        os.makedirs(os.path.join(T, 'linked'), exist_ok=True)
        os.symlink('linked', os.path.join(T, 'link'))
        self.addCleanup(os.remove, os.path.join(T, 'link'))
        env = dict(os.environ, OMNIMOUNT_ROOT=os.path.join(T, 'link'))
        first = run('mount', image('mode1.cue'), env=env)
        self.assertEqual(first.stdout, os.path.join(T, 'linked', 'mode1') + '\n', first.stderr)
        server = max(self.servers(image('mode1.cue')))
        os.kill(server, signal.SIGSTOP)
        try:
            other = run('mount', image('cooked.cue'), env=env, timeout=9)
            self.assertEqual(other.stdout, os.path.join(T, 'linked', 'cooked') + '\n',
                             other.stderr)
        finally:
            os.kill(server, signal.SIGCONT)

    def test_foreground_mount_ends_with_the_unmount(self):
        opened = os.path.join(T, 'opened')                      # a stand-in for xdg-open
        write(os.path.join(T, 'bin/xdg-open'), '#!/bin/sh\necho "$1" > "%s"\n' % opened)
        os.chmod(os.path.join(T, 'bin/xdg-open'), 0o755)
        env = dict(os.environ, OMNIMOUNT_ROOT=os.path.join(T, 'discs'),
                   PATH=os.path.join(T, 'bin') + os.pathsep + os.environ['PATH'])
        proc = subprocess.Popen([OMNIMOUNT, 'mount', '-f', '--open', image('cooked.cue')],
                                env=env, stdout=subprocess.PIPE, text=True)
        mountpoint = proc.stdout.readline().strip()            # printed once it is mounted
        self.assertTrue(os.path.exists(os.path.join(mountpoint, 'readme.txt')))
        self.assertTrue(wait_until(lambda: os.path.exists(opened)))
        with open(opened) as f:
            self.assertEqual(f.read(), mountpoint + '\n')
        states = subprocess.run(['ps', '-o', 'stat=', '--ppid', str(proc.pid)],
                                capture_output=True, text=True).stdout.split()
        self.assertFalse([state for state in states if state.startswith('Z')])   # no zombie
        self.assertEqual(run('unmount', mountpoint).returncode, 0)
        self.assertEqual(proc.wait(timeout=10), 0)
        proc.stdout.close()
        self.assertFalse(os.path.exists(os.path.join(T, 'discs')))

    def foreground(self, path, **env):
        """A mount in the foreground, as the leader of a process group like in a terminal."""
        proc = subprocess.Popen([OMNIMOUNT, 'mount', '-f', path], stdout=subprocess.PIPE,
                                text=True, start_new_session=True,
                                env=dict(os.environ, OMNIMOUNT_ROOT=os.path.join(T, 'discs'), **env))
        self.addCleanup(proc.stdout.close)
        return proc, proc.stdout.readline().rstrip('\n')

    def test_second_interrupt_ends_a_mount_with_files_open(self):
        proc, mountpoint = self.foreground(image('mode1.cue'))
        f = open(os.path.join(mountpoint, 'run.sh'), 'rb')
        os.killpg(proc.pid, signal.SIGINT)                      # what Ctrl-C does
        self.assertTrue(wait_until(lambda: not mounted(mountpoint)))
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.wait(0.5)
        self.assertEqual(f.read(), b'#!/bin/sh\necho ok\n')      # still served
        os.killpg(proc.pid, signal.SIGINT)
        self.assertEqual(proc.wait(5), 0)
        with self.assertRaisesRegex(OSError, 'not connected'):  # nobody is left to answer
            f.close()
        self.assertFalse(os.path.exists(os.path.join(T, 'discs')))

    def test_server_that_cannot_unmount_still_ends_when_told_to(self):
        broken = os.path.join(T, 'broken')
        write(os.path.join(broken, 'fusermount3'), '#!/bin/sh\n[ "$1" = -u ] && exit 1\n'
              'exec %s "$@"\n' % shutil.which('fusermount3'))
        os.chmod(os.path.join(broken, 'fusermount3'), 0o755)
        proc, _ = self.foreground(image('cooked.cue'),
                                  PATH=broken + os.pathsep + os.environ['PATH'])
        proc.terminate()
        self.assertEqual(proc.wait(10), 0)
        self.assertIn('\tdead: ', listed())                    # the next omnimount clears it
        self.assertEqual(run('unmount', image('cooked.cue')).returncode, 0)

    def test_failures_are_reported(self):
        for args, message in ((('mount', image('audioonly.cue')), 'no data track'),
                              (('mount', image('mode1.scram')), 'does not look like a CD image'),
                              (('mount', image('mode1.cue'), '/nonexistent'), 'not a directory'),
                              (('unmount', image('mode1.cue')), 'is not mounted')):
            result = run(*args)
            self.assertEqual(result.returncode, 1, args)
            self.assertIn(message, result.stderr)
        self.assertFalse(os.path.exists(os.path.join(T, 'discs')))


# --------------------------------------------------------------------------
# What the kernel is told when it introduces itself
# --------------------------------------------------------------------------

class Protocol(unittest.TestCase):

    def init(self, flags):
        server = FuseServer(None, -1)
        reply = server.op_init(0, struct.pack('<IIII', 7, 40, 131072, flags))
        self.assertEqual(len(reply), 64)
        return server, struct.unpack_from('<IIII', reply)

    def test_opening_is_left_to_a_kernel_that_can_do_without(self):
        able = fuse.FUSE_NO_OPEN_SUPPORT | fuse.FUSE_NO_OPENDIR_SUPPORT
        server, _ = self.init(able | fuse.FUSE_DO_READDIRPLUS)
        for opcode in (fuse.OPEN, fuse.RELEASE, fuse.OPENDIR, fuse.RELEASEDIR, fuse.FLUSH):
            self.assertNotIn(opcode, server.handlers)
        server, _ = self.init(fuse.FUSE_NO_OPEN_SUPPORT)        # before Linux 5.1
        self.assertNotIn(fuse.OPEN, server.handlers)
        self.assertIn(fuse.OPENDIR, server.handlers)
        server, _ = self.init(0)                                # before Linux 3.14
        for opcode in (fuse.OPEN, fuse.RELEASE, fuse.OPENDIR, fuse.RELEASEDIR):
            self.assertIn(opcode, server.handlers)

    def test_only_what_the_kernel_offers_is_asked_for(self):
        _, (major, minor, readahead, flags) = self.init(0xffffffff)
        self.assertEqual((major, minor, readahead), (7, fuse.PROTO_MINOR, 131072))
        self.assertTrue(flags & fuse.FUSE_DO_READDIRPLUS)
        self.assertFalse(flags & (1 << 14))                     # READDIRPLUS_AUTO
        self.assertEqual(self.init(0)[1][3], 0)


# --------------------------------------------------------------------------
# The Nemo extension's menu logic (not Nemo itself)
# --------------------------------------------------------------------------

def load_extension():
    try:
        import gi
        gi.require_version('Nemo', '3.0')
        from gi.repository import Nemo  # noqa: F401
    except (ImportError, ValueError):
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location('nemo_omnimount',
                                                  os.path.join(ROOT, 'nemo-omnimount.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FileInfo:
    """What Nemo hands an extension for a selected file, reduced to what is used."""

    def __init__(self, path, scheme='file'):
        self.path, self.scheme = path, scheme

    def get_uri_scheme(self):
        return self.scheme

    def is_directory(self):
        return os.path.isdir(self.path)

    def get_location(self):
        return self

    def get_path(self):
        return self.path


EXTENSION = load_extension()


@unittest.skipUnless(EXTENSION, "needs Nemo's Python bindings")
class NemoExtension(unittest.TestCase):

    def labels(self, *paths, **kw):
        items = EXTENSION.OmniMountExtension().get_file_items(None, [FileInfo(p, **kw) for p in paths])
        return [item.props.label for item in items]

    def test_uses_the_helper_from_this_tree(self):
        self.assertEqual(EXTENSION.find_helper(), OMNIMOUNT if 'OMNIMOUNT_BIN' not in os.environ
                         else os.path.join(ROOT, 'omnimount'))
        self.assertIsNotNone(EXTENSION.OMNIMOUNT)

    def test_menu_is_offered_for_images_only(self):
        self.assertEqual(self.labels(image('mode1.cue')), ['Mount Disc Image'])
        self.assertEqual(self.labels(image('mode1.bin')), ['Mount Disc Image'])
        self.assertEqual(self.labels(image('bare.img')), ['Mount Disc Image'])
        for other in ('bare.iso', 'mode1.scram', 'missing.cue.txt', 'audioonly.cue'):
            self.assertEqual(self.labels(image(other)), [], other)
        self.assertEqual(self.labels(os.path.join(T, 'img')), [])                   # a folder
        self.assertEqual(self.labels(image('mode1.cue'), image('mode2.cue')), [])   # two files
        self.assertEqual(self.labels(image('mode1.cue'), scheme='sftp'), [])

    def mount_from_the_menu(self, path):
        """What the extension opens after mounting `path`, and what it complains of."""
        from gi.repository import GLib
        loop, opened, errors = GLib.MainLoop(), [], []
        extension = EXTENSION.OmniMountExtension()
        launch = mock.Mock(side_effect=lambda uri, context: (opened.append(uri), loop.quit()))
        with mock.patch.dict(os.environ, OMNIMOUNT_ROOT=os.path.join(T, 'discs')), \
                mock.patch.object(EXTENSION.Gio.AppInfo, 'launch_default_for_uri', launch), \
                mock.patch.object(EXTENSION.OmniMountExtension, 'show_error',
                                  lambda self, *args: (errors.append(args), loop.quit())):
            extension.on_mount(None, None, path)
            timer = GLib.timeout_add_seconds(20, loop.quit)
            loop.run()
            GLib.source_remove(timer)
        self.addCleanup(run, 'unmount', path)
        return opened, errors

    @unittest.skipUnless(shutil.which('fusermount3') and os.path.exists('/dev/fuse'),
                         'mounting needs fusermount3 and /dev/fuse')
    def test_folder_whose_name_is_not_valid_text_is_opened(self):
        name = os.fsdecode(b'Jos\xe9.cue')
        shutil.copy(image('cooked.cue'), image(name))
        self.assertEqual(self.mount_from_the_menu(image(name)),
                         (['file://' + T + '/discs/Jos%E9'], []))

    @unittest.skipUnless(shutil.which('fusermount3') and os.path.exists('/dev/fuse'),
                         'mounting needs fusermount3 and /dev/fuse')
    def test_folder_whose_name_ends_in_a_space_is_opened(self):
        shutil.copy(image('cooked.cue'), image('spaced .cue'))
        self.assertEqual(self.mount_from_the_menu(image('spaced .cue')),
                         (['file://' + T + '/discs/spaced%20'], []))

    @unittest.skipUnless(shutil.which('fusermount3') and os.path.exists('/dev/fuse'),
                         'mounting needs fusermount3 and /dev/fuse')
    def test_menu_follows_the_mount_state(self):
        mountpoint = run('mount', image('mode1.cue')).stdout.strip()
        try:
            self.assertEqual(self.labels(image('mode1.cue')), ['Unmount Disc Image'])
            self.assertEqual(self.labels(image('mode1.bin')), ['Unmount Disc Image'])
            self.assertEqual(self.labels(image('mode2.cue')), ['Mount Disc Image'])
        finally:
            run('unmount', mountpoint)
        self.assertEqual(self.labels(image('mode1.cue')), ['Mount Disc Image'])


if __name__ == '__main__':
    unittest.main()
