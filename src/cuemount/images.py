"""Opening an image: picks the container format, the track and the filesystem."""

import os
from dataclasses import dataclass

from . import containers, filesystems
from .api import BlockSource, ImageError, Track, Volume


@dataclass
class OpenedImage:
    key: str                # canonical path identifying the image
    track: Track
    source: BlockSource
    volume: Volume


def image_key(path):
    """The canonical path of the image that the file at `path` belongs to."""
    return containers.identify(path)[1]


def select_track(container, number=None):
    """The data track to mount: the one asked for, or else the first."""
    if number is not None:
        chosen = [t for t in container.tracks if t.number == number]
        if not chosen:
            raise ImageError('the image has no track %d' % number)
        if not chosen[0].is_data:
            raise ImageError('track %d is %s, not a data track' % (number, chosen[0].kind))
        return chosen[0]
    main = container.main_track()
    if main is not None:
        return main
    for track in container.tracks:
        if track.is_data:
            return track
    raise ImageError('the image has no data track (audio only?)')


def open_image(path, track_number=None):
    """Open the image at `path` down to its filesystem.  Raises ImageError."""
    fmt, key = containers.identify(path)
    if not os.path.isfile(key):
        raise ImageError('no such file: %s' % path)
    container = fmt.open(key)
    track = select_track(container, track_number)
    source = container.open_track(track)
    try:
        volume = filesystems.open_volume(source, track)
        if volume is None:
            known = ', '.join(f.name for f in filesystems.FORMATS)
            raise ImageError('no filesystem found in %s (track %d, %s); supported: %s'
                             % (os.path.basename(track.file), track.number, track.kind, known))
    except BaseException:
        source.close()
        raise
    return OpenedImage(key, track, source, volume)
