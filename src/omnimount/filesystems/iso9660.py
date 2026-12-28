# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""ISO 9660, with the Joliet and Rock Ridge extensions.

The few places where its predecessor High Sierra differs are class attributes
of IsoVolume, so that filesystems/highsierra.py only has to change those.
"""

import errno
import re
import stat
import struct
import threading

from ..api import BLOCK, ROOT_INO, FilesystemFormat, ImageError, Node, Volume
from . import rockridge
from .fields import long_time, short_time, u32

MAX_DIR_BYTES = 64 << 20      # refuse absurd directories in broken images
SEARCH_BLOCKS = 4096          # how far past the volume descriptors a root directory is sought
FILE_TYPES = (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK, stat.S_IFCHR, stat.S_IFBLK,
              stat.S_IFIFO, stat.S_IFSOCK)


class IsoNode(Node):
    __slots__ = ('extents', 'children', 'listing')

    def __init__(self, ino, parent, name, mode):
        super().__init__(ino, parent, name, mode)
        self.extents = []      # [(first block, length in bytes)]
        self.children = None   # {name: IsoNode}, filled on first use
        self.listing = ()      # the same nodes, in directory order


class IsoVolume(Volume):
    """An ISO 9660 volume whose block number `base` is block 0 of the source.

    `base` is 0 for an ordinary disc.  A filesystem written for a later
    session numbers its blocks from the start of the disc, not of its track;
    find_base() works out which it is.
    """

    filesystem = 'ISO 9660'
    SIGNATURE = b'CD001'
    SIGNATURE_AT = 1        # in a volume descriptor; its type is the byte before,
                            # the system and volume names follow at fixed distances
    ROOT_RECORD_AT = 156    # the root directory's record in the primary descriptor
    CREATED_AT = 813        # the volume's creation time there, or None
    FLAGS_AT = 25           # in a directory record
    DATE_BYTES = 7          # length of a directory record's timestamp
    EXTENSIONS = True       # whether Joliet and Rock Ridge can occur

    def __init__(self, source, base=0):
        self.source = source
        self.base = base
        self._lock = threading.Lock()
        self._nodes = {}
        self._next_ino = ROOT_INO + 1

        primary = joliet = None
        sig, root_at = self.SIGNATURE_AT, self.ROOT_RECORD_AT
        for n in range(16, 16 + 64):
            vd = self._blocks(base + n, BLOCK)
            if len(vd) < BLOCK or vd[sig:sig + 5] != self.SIGNATURE or vd[sig - 1] == 255:
                break
            if vd[sig - 1] == 1 and primary is None:
                primary = vd
            elif vd[sig - 1] == 2 and self.EXTENSIONS and joliet is None and \
                    bytes(vd[88:91]) in (b'%/@', b'%/C', b'%/E'):
                joliet = vd
        if primary is None:
            raise ImageError('no %s primary volume descriptor' % self.filesystem)

        block_size = struct.unpack_from('<H', primary, sig + 127)[0]
        if block_size in (512, 1024):
            raise ImageError('%s volumes with %d-byte blocks are not supported'
                             % (self.filesystem, block_size))
        self.label = bytes(primary[sig + 39:sig + 71]).decode('latin-1').strip(' \0')
        self.system_id = bytes(primary[sig + 7:sig + 39]).decode('latin-1').strip(' \0')
        self.block_count = u32(primary, sig + 79)
        self._rr_skip = self._detect_rock_ridge(primary) if self.EXTENSIONS else None
        self.rock_ridge = self._rr_skip is not None
        self.joliet = joliet is not None and not self.rock_ridge
        if self.joliet:
            self.label = bytes(joliet[40:72]).decode('utf-16-be', 'replace') \
                .strip(' \0') or self.label
        self.naming = 'Rock Ridge' if self.rock_ridge else 'Joliet' if self.joliet else 'plain'
        vd = joliet if self.joliet else primary

        root = IsoNode(ROOT_INO, ROOT_INO, b'', stat.S_IFDIR | 0o555)
        root.extents = [(u32(vd, root_at + 2) + vd[root_at + 1], u32(vd, root_at + 10))]
        root.size = root.extents[0][1]
        root.mtime = short_time(vd[root_at + 18:root_at + 18 + self.DATE_BYTES])
        if not root.mtime and self.CREATED_AT:
            root.mtime = long_time(vd[self.CREATED_AT:self.CREATED_AT + 17])
        self._nodes[ROOT_INO] = root

    def _blocks(self, lba, size, offset=0):
        """Read `size` bytes starting `offset` bytes into block `lba`."""
        if lba < self.base:
            if self.source.earlier is None:
                raise OSError(errno.EIO, 'block before the start of the track')
            return self.source.earlier.read(lba * BLOCK + offset, size)
        return self.source.read((lba - self.base) * BLOCK + offset, size)

    def _extent(self, lba, size, offset=0):
        """The same for part of a file or directory, which must all be there:
        a truncated image must not pass for a shorter file."""
        data = self._blocks(lba, size, offset)
        if len(data) < size:
            raise OSError(errno.EIO, 'the image is incomplete: it holds %d of the %d bytes '
                                     'wanted from block %d' % (len(data), size, lba))
        return data

    # -- the Volume contract ------------------------------------------------

    def node(self, ino):
        return self._nodes.get(ino)

    def node_count(self):
        return len(self._nodes)

    def lookup(self, directory, name):
        if directory.children is None:
            self._load(directory)
        return directory.children.get(name)

    def children(self, directory):
        if directory.children is None:
            self._load(directory)
        return directory.listing

    def read(self, node, offset, size):
        if offset >= node.size:
            return b''
        size = min(size, node.size - offset)
        parts = []
        for lba, length in node.extents:
            if offset >= length:
                offset -= length
                continue
            n = min(size, length - offset)
            parts.append(self._extent(lba, n, offset))
            size -= n
            offset = 0
            if not size:
                break
        return parts[0] if len(parts) == 1 else b''.join(parts)

    def _detect_rock_ridge(self, pvd):
        root_at = self.ROOT_RECORD_AT
        try:
            rec = self._blocks(u32(pvd, root_at + 2) + pvd[root_at + 1], BLOCK)
        except OSError:
            return None
        return rockridge.detect(rec, self._blocks)

    # -- directories --------------------------------------------------------

    def _plain_name(self, raw):
        if self.joliet:
            name = bytes(raw).decode('utf-16-be', 'replace')
            name = re.sub(r';\d+$', '', name)
            return (name.rstrip('.') or name).encode('utf-8')
        name = bytes(raw).decode('latin-1')
        name = re.sub(r';\d+$', '', name)
        return (name.rstrip('.') or name).lower().encode('utf-8')

    def _load(self, node):
        """Parse a directory once and remember its children."""
        # Read before taking the lock: on a slow disc that is where the time
        # goes, and the directories other threads want must not wait for it.
        blocks = self._read_directory(node)
        with self._lock:
            if node.children is None:
                self._parse(node, blocks)

    def _read_directory(self, node):
        return [self._extent(lba, min(length, MAX_DIR_BYTES)) for lba, length in node.extents]

    def _parse(self, node, blocks=None):
        """Take in every record of a directory, whose contents are `blocks`
        (read here when not given).  Call with the lock held."""
        if blocks is None:
            blocks = self._read_directory(node)
        ancestors = set()
        up = node
        while True:
            ancestors.update(lba for lba, _ in up.extents)
            if up.ino == ROOT_INO:
                break
            up = self._nodes[up.parent]

        children, listing = {}, []
        repeats = {}             # name that came more than once -> last number given out
        pending = None           # file whose extents continue in the next record
        for data in blocks:
            p = 0
            while p < len(data):
                ln = data[p]
                if ln == 0:                      # records never span blocks
                    p = (p // BLOCK + 1) * BLOCK
                    continue
                if ln < 34 or p + ln > len(data):
                    break
                rec = data[p:p + ln]
                p += ln
                namelen = rec[32]
                raw_name = rec[33:33 + namelen]
                if bytes(raw_name) in (b'\x00', b'\x01'):
                    continue
                flags = rec[self.FLAGS_AT]
                extent = (u32(rec, 2) + rec[1], u32(rec, 10))

                if pending is not None:
                    pending.extents.append(extent)
                    pending.size += extent[1]
                    if not flags & 0x80:
                        pending = None
                    continue
                if flags & 4:                    # associated file
                    continue

                info = {'mtime': short_time(rec[18:18 + self.DATE_BYTES])}
                if self.rock_ridge:
                    rockridge.describe(rec[33 + namelen + (1 - namelen % 2):], self._rr_skip,
                                       self._blocks, info)
                    if info.get('relocated'):
                        continue
                is_dir = bool(flags & 2)
                if 'child_link' in info:         # deep directory moved elsewhere
                    dot = self._blocks(info['child_link'], 34)
                    if len(dot) < 34:
                        continue
                    extent = (u32(dot, 2) + dot[1], u32(dot, 10))
                    is_dir = True
                    info.pop('mode', None)

                name = info.get('name') or self._plain_name(raw_name)
                name = name.replace(b'/', b'_').replace(b'\0', b'')
                if name in (b'', b'.', b'..'):
                    continue
                if name in children:
                    # Carrying on from the last number keeps a directory full
                    # of one name from taking a search for each of them.
                    n, plain = repeats.get(name, 1), name
                    while name in children:
                        n += 1
                        name = plain + b'~%d' % n
                    repeats[plain] = n

                mode = info.get('mode')
                if mode is not None and stat.S_IFMT(mode) not in FILE_TYPES:
                    mode = None                  # nonsense: go by the directory record
                if mode is None or (is_dir and not stat.S_ISDIR(mode)):
                    mode = stat.S_IFDIR | 0o555 if is_dir else stat.S_IFREG | 0o444
                elif stat.S_ISDIR(mode):
                    mode = stat.S_IFDIR | (mode & 0o555) | 0o555
                else:
                    mode = stat.S_IFMT(mode) | (mode & 0o555) | 0o444
                if stat.S_ISLNK(mode) and 'target' not in info:
                    mode = stat.S_IFREG | 0o444
                if stat.S_ISDIR(mode) and extent[0] in ancestors:
                    continue                     # a loop would never end

                child = IsoNode(self._next_ino + len(listing), node.ino, name, mode)
                child.mtime = info['mtime']
                child.extents = [extent]
                child.size = extent[1]
                if stat.S_ISLNK(mode):
                    child.target = info['target']
                    child.size = len(child.target)
                elif not stat.S_ISDIR(mode):
                    child.nlink = info.get('nlink') or 1
                    if flags & 0x80:
                        pending = child
                children[name] = child
                listing.append(child)

        # Only a directory read to its end takes inode numbers: one that fails
        # half way is read again later and must not leave its nodes behind.
        self._next_ino += len(listing)
        for child in listing:
            self._nodes[child.ino] = child

        if self.rock_ridge and node.ino == ROOT_INO:
            # mkisofs parks over-deep directories in /rr_moved; they are shown
            # where they belong, so the parking lot itself is just clutter.
            for name in (b'rr_moved', b'.rr_moved'):
                lot = children.get(name)
                if lot is not None and lot.is_dir:
                    try:
                        self._parse(lot)
                    except OSError:
                        continue                 # unreadable: leave it to be seen
                    if not lot.children:
                        del children[name]
                        listing.remove(lot)

        node.listing = tuple(listing)
        node.children = children

    @classmethod
    def find_base(cls, source, guesses):
        """The block number that block 0 of `source` has in the volume stored
        on it, or None when there is no volume.

        A volume gives every position as a block number counted from the
        start of the disc, and an image does not always say where on the disc
        a track begins: the gap between two sessions is usually left out.  The
        root directory settles it, because its first record repeats the block
        number the volume descriptor gives for it.  It is looked for where
        each of `guesses` would put it and then in the blocks that follow the
        volume descriptors.
        """
        sig, root_at = cls.SIGNATURE_AT, cls.ROOT_RECORD_AT
        try:
            pvd = source.read(16 * BLOCK, BLOCK)
            if len(pvd) < BLOCK or pvd[sig:sig + 5] != cls.SIGNATURE or \
                    not u32(pvd, root_at + 10):
                return None
            extent = u32(pvd, root_at + 2)
            first = extent + pvd[root_at + 1]       # the root directory's first block

            def is_root(record, exactly=True):
                return len(record) >= 34 and record[0] >= 34 and record[32] == 1 and \
                    record[33] == 0 and (not exactly or u32(record, 2) == extent)

            def guessed(exactly):
                for base in guesses:
                    if 0 <= base <= first and \
                            is_root(source.read((first - base) * BLOCK, 34), exactly):
                        return base
                return None

            base = guessed(True)
            if base is not None:
                return base
            start, end = 17, 17 + SEARCH_BLOCKS
            while start < end:
                data = source.read(start * BLOCK, min(256, end - start) * BLOCK)
                for at in range(0, len(data) - 33, BLOCK):
                    block = start + at // BLOCK
                    if block <= first and is_root(data[at:at + 34]):
                        return first - block
                # A short read may be a gap with more behind it: feel the way across.
                start += max(1, -(-len(data) // BLOCK))
            # Nothing names itself: settle for anything shaped like a root directory.
            return guessed(False)
        except OSError:
            return None


class Iso9660(FilesystemFormat):
    name = 'ISO 9660'
    volume_class = IsoVolume

    def open(self, source, track):
        guesses = [0] + ([track.address] if track.address else [])
        base = self.volume_class.find_base(source, guesses)
        return None if base is None else self.volume_class(source, base)
