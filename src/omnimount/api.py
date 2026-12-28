# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""The contracts between the layers of omnimount.

Mounting an image is a chain of three translations.  Each step sits behind one
of the interfaces defined here, so a new image format or filesystem is a new
implementation of an interface and nothing else has to change:

    file on disk
        |   ContainerFormat.open()          omnimount.containers
        v
    Container  -- its Tracks -->  BlockSource
        |   FilesystemFormat.open()         omnimount.filesystems
        v
    Volume  -- a tree of Nodes -->  the FUSE server  (omnimount.fuse)

This module holds only definitions: it does no I/O and imports nothing from
the rest of the package.
"""

import stat
from abc import ABC, abstractmethod
from typing import Optional, Sequence

BLOCK = 2048        # size of a logical block: the user data of one CD sector
ROOT_INO = 1        # inode number of every Volume's root directory


class ImageError(Exception):
    """The image cannot be used.  The message is shown to the user as it is."""


# --------------------------------------------------------------------------
# Containers: how an image file stores the tracks of a disc
# --------------------------------------------------------------------------

class Track:
    """One track of a disc image: a value that is made with every field named,
    never changes afterwards, and equals any track with the same fields.
    Formats may subclass it to carry more, by adding to FIELDS."""

    FIELDS = (
        'number',     # int: as numbered on the disc, starting at 1
        'kind',       # str: for people, e.g. "MODE1/2352" or "AUDIO"
        'is_data',    # bool: False for audio and anything else without user data blocks
        'file',       # str: the file that holds the track's data
        'address',    # int: block address of the track's first block on the disc (best guess)
    )

    def __init__(self, **fields):
        if sorted(fields) != sorted(self.FIELDS):
            raise TypeError('%s needs exactly the fields %s'
                            % (type(self).__name__, ', '.join(self.FIELDS)))
        self.__dict__.update(fields)

    def __setattr__(self, name, value):
        raise AttributeError('a track cannot be changed')

    @property
    def files(self):
        """All files that hold some of the track."""
        return (self.file,)

    def _values(self):
        return tuple(getattr(self, name) for name in self.FIELDS)

    def __eq__(self, other):
        return type(other) is type(self) and other._values() == self._values()

    def __hash__(self):
        return hash(self._values())

    def __repr__(self):
        return '%s(%s)' % (type(self).__name__, ', '.join(
            '%s=%r' % (name, getattr(self, name)) for name in self.FIELDS))


class BlockSource(ABC):
    """The user data of one data track: 2048-byte blocks, the first being block 0.

    Sector headers, error correction, compression and the like are the
    implementation's business; callers only ever see user data.
    """

    # For a track of a later session: a BlockSource with the data of the sessions
    # before it, whose block 0 is that of the disc, or None.  The filesystem
    # written last also lists the files of those, by where they are on the disc.
    earlier = None

    @property
    @abstractmethod
    def layout(self) -> str:
        """How the data is stored, for people: "2352 bytes/sector, user data at +16"."""

    @abstractmethod
    def read(self, pos: int, size: int) -> bytes:
        """Return `size` bytes starting `pos` bytes into the track.

        Fewer bytes (possibly none) are returned only where the image holds no
        more: at its end, or at a gap in it (see SpanSource).  What is missing
        is never made up, so that callers can tell.  Raises OSError when the
        data cannot be read.  Must be safe to call from several threads at once.
        """

    def close(self) -> None:
        """Release the files held open.  The source is not used afterwards."""


class Container(ABC):
    """An opened disc image."""

    # Attributes every container has:
    #   path     str: canonical path identifying the image
    #   tracks   sequence of Track, in disc order

    @abstractmethod
    def open_track(self, track: Track) -> BlockSource:
        """Open one of `self.tracks` for reading.  Raises ImageError."""

    def main_tracks(self) -> Sequence[Track]:
        """The tracks to look for a filesystem on when the user does not choose
        one, in this order.  By default that is the first data track."""
        return [track for track in self.tracks if track.is_data][:1]


class ContainerFormat(ABC):
    """A kind of disc image, such as "cue sheet with .bin files"."""

    # Attributes every format has:
    #   name       str: what the format is called, for people
    #   suffixes   sequence of str: lower-case endings of the file names such an
    #              image is made of, index and data files alike; used to rule
    #              other files out without looking at them

    @abstractmethod
    def claim(self, path: str) -> Optional[str]:
        """Say whether the file at `path` belongs to an image of this format.

        Returns the canonical path of that image, or None.  The image may be a
        different file from the one asked about: a .bin belongs to the cue
        sheet that names it.  This is called before anything is opened and for
        files that are not images at all, so it must be cheap and must not raise.
        """

    @abstractmethod
    def open(self, path: str) -> Container:
        """Open the image whose canonical path is `path`.  Raises ImageError."""


# --------------------------------------------------------------------------
# Filesystems: what the blocks of a track mean
# --------------------------------------------------------------------------

class Node:
    """A file, directory or symbolic link in a Volume."""

    __slots__ = ('ino', 'parent', 'name', 'mode', 'nlink', 'size', 'mtime', 'target')

    def __init__(self, ino: int, parent: int, name: bytes, mode: int):
        self.ino = ino                        # unique within the volume, never reused
        self.parent = parent                  # ino of the containing directory
        self.name = name                      # no "/" or NUL; never "." or ".."
        self.mode = mode                      # st_mode: file type and permissions
        self.nlink = 1
        self.size = 0                         # in bytes
        self.mtime = 0                        # seconds since the Unix epoch
        self.target = None                    # bytes: where a symbolic link points

    @property
    def is_dir(self) -> bool:
        return stat.S_ISDIR(self.mode)


class Volume(ABC):
    """A read-only filesystem.  Every method must be safe to call from several threads."""

    # Attributes every volume has:
    #   filesystem    str: what kind of filesystem this is, for people: "ISO 9660"
    #   label         str: volume name, may be empty
    #   system_id     str: what the disc says it was made for, may be empty
    #   block_count   int: size of the filesystem in 2048-byte blocks
    #   naming        str: where file names come from, for people: "Joliet"

    @abstractmethod
    def node(self, ino: int) -> Optional[Node]:
        """The node with that inode number, if it has been handed out.  The
        root directory always exists and has inode number ROOT_INO."""

    @abstractmethod
    def lookup(self, directory: Node, name: bytes) -> Optional[Node]:
        """The entry called `name` in `directory`, or None."""

    @abstractmethod
    def children(self, directory: Node) -> Sequence[Node]:
        """The entries of `directory`, always in the same order.  Raises
        OSError, as lookup() does, when they cannot all be read."""

    @abstractmethod
    def read(self, node: Node, offset: int, size: int) -> bytes:
        """Up to `size` bytes of a file's contents; fewer only at its end.
        Raises OSError when the image does not hold all of them."""

    def node_count(self) -> int:
        """How many nodes are known so far (reported by statfs)."""
        return 0


class FilesystemFormat(ABC):
    """A kind of filesystem, such as ISO 9660."""

    # Attribute every format has:
    #   name   str: what the filesystem is called, for people

    @abstractmethod
    def open(self, source: BlockSource, track: Track) -> Optional[Volume]:
        """Return the Volume stored on `source`, or None when the track does
        not hold this filesystem.  `track` describes where `source` came from."""
