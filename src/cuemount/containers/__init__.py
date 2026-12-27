"""Image formats.  To support a new one, implement cuemount.api.ContainerFormat
in a module here and add it to FORMATS."""

import os

from ..api import ImageError
from .cue import CueSheetFormat
from .raw import RawImageFormat

# Asked in this order; the first to claim a file gets it.  RawImageFormat
# claims everything, so it stays last.
FORMATS = (CueSheetFormat(), RawImageFormat())


def identify(path):
    """Return (format, canonical image path) for the file at `path`."""
    real = os.path.realpath(path)
    for fmt in FORMATS:
        key = fmt.claim(real)
        if key:
            return fmt, key
    raise ImageError('%s is not a disc image' % path)
