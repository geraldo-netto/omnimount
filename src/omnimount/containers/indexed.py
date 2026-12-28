# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Formats made of an index file that names the data files (.cue, .ccd, .mds ...).

Such a format only has to say how its index is parsed; recognising the index,
finding the index a data file belongs to, and reading the tracks are the same
for all of them.
"""

import os
import threading
from abc import abstractmethod
from contextlib import contextmanager

from ..api import ContainerFormat, ImageError

DATA_SUFFIXES = ('.bin', '.img', '.iso', '.raw')


def decode_text(raw):
    """Text whose encoding nobody states: UTF-16 when it says or looks so,
    else UTF-8, else Latin-1 (which accepts anything)."""
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return raw.decode('utf-16', 'replace')
    head = raw[:256]
    if len(head) >= 8:      # UTF-16 without a mark: every other byte of ASCII is NUL
        for encoding, zeros in (('utf-16-le', head[1::2]), ('utf-16-be', head[0::2])):
            if zeros.count(0) > len(zeros) // 2:
                return raw.decode(encoding, 'replace')
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('latin-1')


def read_text(path, limit=1 << 20):
    """The contents of a text index, whatever its encoding."""
    try:
        with open(path, 'rb') as f:
            return decode_text(f.read(limit))
    except OSError as e:
        raise ImageError('cannot open %s: %s' % (path, e.strerror))


def peek_text(path, limit):
    """The start of a file as text, for telling whether it is an index; empty
    when it cannot be read."""
    try:
        return read_text(path, limit)
    except ImageError:
        return ''


def frames(minutes, seconds, frame):
    """A MM:SS:FF position as a number of sectors."""
    return (int(minutes) * 60 + int(seconds)) * 75 + int(frame)


_memory = threading.local()


@contextmanager
def remembering():
    """While this is in force, what remembered() is asked for again is not
    worked out again.  Each format looks beside a file for its index, and an
    index is read once to see what it names and once to open the image."""
    if getattr(_memory, 'known', None) is not None:     # in force already
        yield
        return
    _memory.known = {}
    try:
        yield
    finally:
        _memory.known = None


def remembered(key, work_out):
    """What `work_out` returns, or has returned for the same `key` before."""
    known = getattr(_memory, 'known', None)
    if known is None:
        return work_out()
    if key not in known:
        known[key] = work_out()
    return known[key]


def names_in(folder):
    """The names in `folder`, with each in lower case: (lower, name) pairs.
    Empty when the folder cannot be read."""
    def list_it():
        try:
            return tuple((name.lower(), name) for name in os.listdir(folder))
        except OSError:
            return ()
    return remembered(('names', folder), list_it)


def _descend(folder, steps):
    """The existing path that `steps` lead to from `folder`, each taken
    whatever its case, or None."""
    for step in steps:
        path = os.path.join(folder, step)
        if not os.path.exists(path):
            same = [name for lower, name in names_in(folder) if lower == step.lower()]
            if not same:
                return None
            path = os.path.join(folder, same[0])
        folder = path
    return os.path.normpath(folder)


def find_data_file(index_path, name):
    """Where the data file an index calls `name` is, existing or not.

    Indexes are often written on case-insensitive systems or carry the path the
    image had when it was made.  So a name is tried as it is written (when it
    is relative, from the index's folder), then beside the index, each time
    ignoring case; a full path is only believed when nothing is beside the index.
    """
    steps = [step for step in name.replace('\\', '/').split('/') if step not in ('', '.')]
    if not steps or '\0' in name:
        raise ImageError('%s does not name its data file' % os.path.basename(index_path))
    folder = os.path.dirname(index_path)
    if os.path.isabs(name):
        tries = [(folder, steps[-1:]), (os.sep, steps)]
    else:
        tries = [(folder, steps), (folder, steps[-1:])]
    for start, path in tries:
        found = _descend(start, path)
        if found:
            return found
    return os.path.join(folder, steps[-1])


class IndexFormat(ContainerFormat):
    """A format whose images are an index file plus the data files it names."""

    index_suffix = None             # str, lower case, with the dot: '.cue'
    data_suffixes = DATA_SUFFIXES   # what the data files are usually called

    @property
    def suffixes(self):
        return (self.index_suffix,) + tuple(self.data_suffixes)

    @abstractmethod
    def parse(self, path):
        """Return the Container an index describes, its tracks in disc order.
        Opens none of the files it names.  Raises ImageError."""

    def is_index(self, path):
        """Whether `path` is an index of this format.  Formats whose suffix
        other programs also use look at the contents too."""
        return path.lower().endswith(self.index_suffix)

    def indexes_near(self, path):
        """The index files that might name the data file at `path`: by default
        those in its folder that its own name starts with, whatever the case,
        as "Game.cue" for "game (track 2).bin".  The closest name comes first."""
        folder, base = os.path.split(path)
        stem = os.path.splitext(base)[0].lower()
        suffix = self.index_suffix
        near = [name for lower, name in names_in(folder)
                if lower.endswith(suffix) and stem.startswith(lower[:-len(suffix)])]
        near.sort(key=lambda name: (-len(name), name))
        return [os.path.join(folder, name) for name in near]

    def indexes_of(self, path):
        """The indexes that name the data file at `path`, the closest first."""
        for index in self.indexes_near(path):
            if os.path.isfile(index) and self.is_index(index) and self._names(index, path):
                yield os.path.realpath(index)

    def claim(self, path):
        if self.is_index(path):
            return path
        return next(self.indexes_of(path), None)

    def _names(self, index, path):
        try:
            return any(os.path.samefile(name, path) for t in self.open(index).tracks
                       for name in t.files if os.path.exists(name))
        except Exception:       # a broken index names nothing, and claim() must not raise
            return False

    def open(self, path):
        return remembered((self.name, path), lambda: self.parse(path))
