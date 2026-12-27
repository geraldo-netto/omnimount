"""Cue sheets: a text file naming one or more data files and the tracks in them."""

import os
import re
from dataclasses import dataclass
from typing import Optional

from ..api import Container, ContainerFormat, ImageError, Track
from .sectors import SectorFileSource, header_data_offset, open_readonly

# cue TRACK mode -> (bytes per sector in the file, offset of the user data).
# None means the track holds no user data blocks (audio and the like).
MODES = {
    'MODE1/2048': (2048, 0),
    'MODE1/2352': (2352, 16),
    'MODE2/2048': (2048, 0),
    'MODE2/2336': (2336, 8),
    'MODE2/2352': (2352, 24),
    'CDI/2336': (2336, 8),
    'CDI/2352': (2352, 24),
    'MODE2/2324': (2324, None),
    'AUDIO': (2352, None),
    'CDG': (2448, None),
}


@dataclass(frozen=True)
class CueTrack(Track):
    sector_size: int
    data_offset: Optional[int]    # None: no user data
    offset: int                   # byte offset of INDEX 01 inside the file
    blocks: Optional[int]         # sectors up to the next track; None: to the end of the file


class _Entry:
    """A TRACK being read from the cue sheet."""

    def __init__(self, number, mode, path):
        self.number, self.mode, self.path = number, mode, path
        self.sector_size, self.data_offset = MODES.get(mode, (2352, None))
        self.indexes = {}
        self.pregap = 0
        self.start = 0            # byte offset where the track's part of the file begins
        self.offset = 0
        self.address = 0
        self.blocks = None


def _find_case_insensitive(path):
    """Return `path`, or a sibling whose name differs only by case, or None."""
    if os.path.exists(path):
        return path
    folder, name = os.path.split(path)
    try:
        for entry in os.listdir(folder or '.'):
            if entry.lower() == name.lower():
                return os.path.join(folder, entry)
    except OSError:
        pass
    return None


def parse(cue_path):
    """Return the CueTracks described by a cue sheet, in disc order."""
    try:
        with open(cue_path, 'rb') as f:
            raw = f.read(1 << 20)
    except OSError as e:
        raise ImageError('cannot open %s: %s' % (cue_path, e.strerror))
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('latin-1')

    folder = os.path.dirname(cue_path)
    entries, cur_file, cur = [], None, None
    for line in text.splitlines():
        m = re.match(r'\s*FILE\s+(?:"([^"]*)"|(\S+))', line, re.I)
        if m:
            name = (m.group(1) or m.group(2)).replace('\\', '/')
            found = _find_case_insensitive(os.path.join(folder, os.path.basename(name)))
            if not found and os.path.isabs(name):
                found = _find_case_insensitive(name)
            cur_file = found or os.path.join(folder, os.path.basename(name))
            continue
        m = re.match(r'\s*TRACK\s+(\d+)\s+(\S+)', line, re.I)
        if m:
            if cur_file is None:
                raise ImageError('cue sheet has a TRACK before any FILE')
            cur = _Entry(int(m.group(1)), m.group(2).upper(), cur_file)
            entries.append(cur)
            continue
        m = re.match(r'\s*(INDEX\s+(\d+)|PREGAP)\s+(\d+):(\d+):(\d+)', line, re.I)
        if m and cur is not None:
            frames = (int(m.group(3)) * 60 + int(m.group(4))) * 75 + int(m.group(5))
            if m.group(2) is None:
                cur.pregap = frames
            else:
                cur.indexes[int(m.group(2))] = frames
    if not entries:
        raise ImageError('cue sheet lists no tracks')

    # A cue gives positions in frames; turn them into byte offsets, allowing
    # for tracks with different sector sizes sharing one file.
    disc_address = 0
    by_file = {}
    for e in entries:
        by_file.setdefault(e.path, []).append(e)
    for path, group in by_file.items():
        try:
            file_size = os.path.getsize(path)
        except OSError:
            file_size = 0
        pos_bytes = pos_frames = 0
        prev = None
        for e in group:
            first = min(e.indexes.values()) if e.indexes else 0
            index1 = e.indexes.get(1, first)
            size = prev.sector_size if prev else e.sector_size
            pos_bytes += (first - pos_frames) * size
            pos_frames = first
            e.start = pos_bytes
            e.offset = pos_bytes + (index1 - first) * e.sector_size
            if prev:
                prev.blocks = max(0, e.start - prev.offset) // prev.sector_size
            disc_address += e.pregap
            e.address = disc_address + index1
            prev = e
        tail = max(0, file_size - pos_bytes) // (prev.sector_size if prev else 2352)
        disc_address += pos_frames + tail

    return [CueTrack(number=e.number, kind=e.mode, is_data=e.data_offset is not None,
                     file=e.path, address=e.address, sector_size=e.sector_size,
                     data_offset=e.data_offset, offset=e.offset, blocks=e.blocks)
            for e in entries]


def sibling_cue(path):
    """The cue sheet next to a data file that shares its name and refers to it."""
    stem = os.path.splitext(path)[0]
    for ext in ('.cue', '.CUE', '.Cue'):
        cue = stem + ext
        if os.path.isfile(cue):
            try:
                if any(os.path.samefile(t.file, path) for t in parse(cue)
                       if os.path.exists(t.file)):
                    return cue
            except (ImageError, OSError):
                pass
    return None


class CueSheet(Container):

    def __init__(self, path):
        self.path = path
        self.tracks = parse(path)

    def open_track(self, track):
        if track.data_offset is None:
            raise ImageError('track %d is %s, not a data track' % (track.number, track.kind))
        fd = open_readonly(track.file)
        data_offset = track.data_offset
        try:
            if track.sector_size == 2352:
                # The sector header knows better than the cue sheet whether the
                # user data starts after 16 bytes (mode 1) or 24 (mode 2 XA).
                data_offset = header_data_offset(fd, track.offset) or data_offset
        except OSError as e:
            os.close(fd)
            raise ImageError('cannot read %s: %s' % (track.file, e.strerror))
        return SectorFileSource(fd, track.offset, track.sector_size, data_offset, track.blocks)


class CueSheetFormat(ContainerFormat):
    name = 'cue sheet'

    def claim(self, path):
        if path.lower().endswith('.cue'):
            return path
        if os.path.isfile(path):
            cue = sibling_cue(path)
            if cue:
                return os.path.realpath(cue)
        return None

    def open(self, path):
        return CueSheet(path)
