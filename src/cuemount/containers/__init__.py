"""Image formats.  To support a new one, implement cuemount.api.ContainerFormat
in a module here and add it to FORMATS."""

import os

from .ccd import CloneCdFormat
from .cue import CueSheetFormat
from .gdi import GdiFormat
from .mds import MdsFormat
from .nrg import NeroFormat
from .raw import RawImageFormat
from .toc import CdrdaoFormat

RAW = RawImageFormat()

# Asked in this order; the first to claim a file gets it.
FORMATS = (CueSheetFormat(), CloneCdFormat(), MdsFormat(), GdiFormat(), CdrdaoFormat(),
           NeroFormat(), RAW)


def identify(path):
    """Return (format, canonical image path) for the file at `path`.

    A file that no format claims is still tried as a bare image, so that
    opening it gives a proper error or, for a plain .iso, just works.
    """
    real = os.path.realpath(path)
    for fmt in FORMATS:
        key = fmt.claim(real)
        if key:
            return fmt, key
    return RAW, real


def image_of(path):
    """The canonical path of the image `path` belongs to, or None when it does
    not look like one.  For file managers deciding whether to offer mounting:
    cheap, never raises, and silent about plain .iso files that the desktop
    already knows how to mount."""
    real = os.path.realpath(path)
    lower = real.lower()
    for fmt in FORMATS:
        if lower.endswith(tuple(fmt.suffixes)):
            key = fmt.claim(real)
            if key:
                return key
    return None
