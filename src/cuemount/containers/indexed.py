"""Formats made of an index file that names the data files (.cue, .ccd, .mds ...).

Such a format only has to say how its index is parsed; recognising the index,
finding the index a data file belongs to, and reading the tracks are the same
for all of them.
"""

import os
from abc import abstractmethod

from ..api import ContainerFormat, ImageError
from .sectors import SectorContainer

DATA_SUFFIXES = ('.bin', '.img', '.iso', '.raw')


def read_text(path, limit=1 << 20):
    """The contents of a text index, whatever its encoding."""
    try:
        with open(path, 'rb') as f:
            raw = f.read(limit)
    except OSError as e:
        raise ImageError('cannot open %s: %s' % (path, e.strerror))
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('latin-1')


def frames(minutes, seconds, frame):
    """A MM:SS:FF position as a number of sectors."""
    return (int(minutes) * 60 + int(seconds)) * 75 + int(frame)


def find_data_file(index_path, name):
    """Where the data file an index calls `name` is, existing or not.

    Indexes are often written on case-insensitive systems or carry the path the
    image had when it was made, so look beside the index, ignoring case, first.
    """
    name = name.replace('\\', '/')
    beside = os.path.join(os.path.dirname(index_path), os.path.basename(name))
    for candidate in (beside, name if os.path.isabs(name) else None):
        if not candidate:
            continue
        if os.path.exists(candidate):
            return candidate
        folder, base = os.path.split(candidate)
        try:
            for entry in os.listdir(folder or '.'):
                if entry.lower() == base.lower():
                    return os.path.join(folder, entry)
        except OSError:
            pass
    return beside


class IndexFormat(ContainerFormat):
    """A format whose images are an index file plus the data files it names."""

    index_suffix: str               # lower case, with the dot: '.cue'
    data_suffixes = DATA_SUFFIXES   # what the data files are usually called

    @property
    def suffixes(self):
        return (self.index_suffix,) + tuple(self.data_suffixes)

    @abstractmethod
    def parse(self, path):
        """Return the SectorTracks an index describes, in disc order.
        Raises ImageError."""

    def is_index(self, path):
        """Whether `path` is an index of this format.  Formats whose suffix
        other programs also use look at the contents too."""
        return path.lower().endswith(self.index_suffix)

    def indexes_near(self, path):
        """The index files that might name the data file at `path`: by default
        those sharing its name."""
        stem = os.path.splitext(path)[0]
        suffix = self.index_suffix
        return [stem + s for s in (suffix, suffix.upper(), suffix.capitalize())]

    def claim(self, path):
        if self.is_index(path):
            return path
        if os.path.isfile(path):
            for index in self.indexes_near(path):
                if os.path.isfile(index) and self.is_index(index) and self._names(index, path):
                    return os.path.realpath(index)
        return None

    def _names(self, index, path):
        try:
            return any(os.path.samefile(t.file, path) for t in self.parse(index)
                       if os.path.exists(t.file))
        except (ImageError, OSError):
            return False

    def open(self, path):
        return SectorContainer(path, self.parse(path))
