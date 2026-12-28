# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Image formats.  To support a new one, implement omnimount.api.ContainerFormat
in a module here and add it to FORMATS."""

import os

from ..api import ImageError
from .ccd import CloneCdFormat
from .chd import ChdFormat
from .cso import CsoFormat
from .cue import CueSheetFormat
from .gdi import GdiFormat
from .indexed import IndexFormat, remembering
from .mds import MdsFormat
from .nrg import NeroFormat
from .raw import RawImageFormat
from .toc import CdrdaoFormat

RAW = RawImageFormat()

# Asked in this order; the first to claim a file gets it.
FORMATS = (CueSheetFormat(), CloneCdFormat(), MdsFormat(), GdiFormat(), CdrdaoFormat(),
           NeroFormat(), ChdFormat(), CsoFormat(), RAW)


# Every ending a file that is part of an image can have.
SUFFIXES = tuple(sorted(set(suffix for fmt in FORMATS for suffix in fmt.suffixes)))


def _claim(real):
    """(format, canonical image path) of the first format to claim a file, or
    None.  Nothing but a regular file is an image, and reading a pipe would hang."""
    if os.path.isfile(real):
        with remembering():
            for fmt in FORMATS:
                key = fmt.claim(real)
                if key:
                    return fmt, key
    return None


def identify(path):
    """Return (format, canonical image path) for the file at `path`.

    A file that no format claims is still tried as a bare image, so that
    opening it gives a proper error or, for a plain .iso, just works.
    """
    real = os.path.realpath(path)
    return _claim(real) or (RAW, real)


def image_of(path):
    """The canonical path of the image `path` belongs to, or None when it does
    not look like one that can be mounted.  For file managers deciding whether
    to offer mounting: cheap, never raises, and silent about plain .iso files
    that the desktop already knows how to mount, and about images with nothing
    but audio on them.  The path is the one identify() gives."""
    try:
        real = os.path.realpath(path)
        with remembering():
            claimed = _claim(real) if real.lower().endswith(SUFFIXES) else None
            return claimed[1] if claimed and _has_data(*claimed) else None
    except Exception:
        return None


def same_images(key):
    """The canonical paths of other images that are the same disc as that of
    `key`: a .cue and a .ccd, say, that both describe one .img.  Such an image
    can be mounted under either name."""
    found = []
    try:
        with remembering():
            tracks = _data_tracks(key)
            for name in set(track[1] for track in tracks):
                for fmt in FORMATS:
                    if isinstance(fmt, IndexFormat):
                        found += [index for index in fmt.indexes_of(name)
                                  if index != key and index not in found and
                                  _data_tracks(index) == tracks]
    except (ImageError, OSError):       # what cannot be read is the same as nothing
        pass
    return found


def _data_tracks(key):
    """What is where in an image, for comparing it with another one."""
    fmt, key = identify(key)
    return [(track.number, os.path.realpath(name), getattr(track, 'offset', None))
            for track in fmt.open(key).tracks if track.is_data for name in track.files]


def _has_data(fmt, key):
    try:
        return any(track.is_data for track in fmt.open(key).tracks)
    except ImageError:
        return True                 # offer it all the same: mounting will say what is wrong
