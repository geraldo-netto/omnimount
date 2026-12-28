# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""The folders that images are mounted on: choosing them, telling those made
here from the user's own, and clearing them away."""

import errno
import fcntl
import os
import tempfile
import time

from .api import ImageError
from .mounts import detach, mount_table, mounted_images, probe, probe_all
from .names import cut

MARK = 'user.omnimount'   # extended attribute on the folders made here
LOCK_WITHIN = 10.0        # seconds to wait for another omnimount to finish


def _mark(path):
    try:
        os.setxattr(path, MARK, b'1')
    except (OSError, AttributeError):   # not every filesystem can; then nothing is swept
        pass


def _marked(path):
    try:
        os.getxattr(path, MARK, follow_symlinks=False)
        return True
    except (OSError, AttributeError):
        return False


def sweep():
    """Clear away what killed processes left behind: detach this user's
    mounts whose server has gone, and remove the empty mount points that
    MountPoint.pick() made and nothing is mounted on.  Returns the mount
    points that did not answer.  Call with the Lock held."""
    stuck = []
    for mountpoint, state in probe_all(list(mounted_images().values())).items():
        if state == 'dead':
            detach(mountpoint)
        elif state == 'stuck':
            stuck.append(mountpoint)
    root = mount_root()
    taken = set(mountpoint for mountpoint, _, _, _ in mount_table())
    removed = False
    try:
        for name in os.listdir(root):
            path = os.path.join(root, name)
            if path not in taken and _marked(path):
                try:
                    os.rmdir(path)              # only works on an empty one
                    removed = True
                except OSError:
                    pass
    except OSError:
        return stuck
    if removed and _marked(root):
        _rmdir_quietly(root)
    return stuck


class Lock:
    """Held while a mount point is chosen and mounted on, or tidied away, so
    that two omnimount processes neither pick the same one nor remove what the
    other has just picked.  Let go by release(), or when the process ends;
    processes forked meanwhile do not hold it.  Whoever cannot get it in
    reasonable time goes ahead without: an omnimount that hangs must not stop
    all the others."""

    def __init__(self):
        self.fd = None
        folder = os.environ.get('XDG_RUNTIME_DIR') or '/run/user/%d' % os.getuid()
        if not os.path.isdir(folder):
            folder = tempfile.gettempdir()
        path = os.path.join(folder, 'omnimount-%d.lock' % os.getuid())
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
                              0o600)
            deadline = time.monotonic() + LOCK_WITHIN
            while True:
                try:
                    fcntl.lockf(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as e:
                    if e.errno not in (errno.EACCES, errno.EAGAIN) or \
                            time.monotonic() > deadline:
                        raise
                    time.sleep(0.02)
        except OSError:
            self.release()          # better to mount without the lock than not at all

    def descriptors(self):
        return () if self.fd is None else (self.fd,)

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def mount_root():
    root = os.environ.get('OMNIMOUNT_ROOT') or os.path.join('~', 'Discs')
    # With links resolved, as the kernel lists what is mounted by its real path.
    return os.path.realpath(os.path.expanduser(root))


def _rmdir_quietly(path, tries=1):
    for attempt in range(tries):
        try:
            os.rmdir(path)
            return
        except OSError as e:
            if e.errno != errno.EBUSY or attempt == tries - 1:
                return
            time.sleep(0.1)


def _joined(name, end, longest):
    """`name` with `end` after it, in at most `longest` bytes: an image's own
    name may be as long as any, and leave no room for the end."""
    return os.fsdecode(cut(os.fsencode(name), longest - len(os.fsencode(end)))) + end


class _MadeHere:
    """A folder omnimount made.  It is known again by a descriptor kept open on
    it, not by its name: the folder may be gone by the time it is to be
    removed, and the user may have made another one in its place."""

    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)

    def remove(self, tries=1):
        try:
            there = os.path.samestat(os.fstat(self.fd), os.lstat(self.path))
        except OSError:
            return
        if there:
            _rmdir_quietly(self.path, tries)


class MountPoint:
    """The folder an image is mounted on, and whether it is omnimount's to remove."""

    def __init__(self, path, made_here=False, root=None):
        self.path = path
        self.folder = _MadeHere(path) if made_here else None    # None: it is the user's own
        self.root = root                    # the _MadeHere around it, when it was made for it

    @classmethod
    def given(cls, path):
        """The folder the user named, which must be there and empty."""
        place = os.path.realpath(path)
        if not os.path.isdir(place):
            raise ImageError('mount point is not a directory: %s' % path)
        if os.listdir(place):
            raise ImageError('mount point is not empty: %s' % path)
        return cls(place)

    @classmethod
    def pick(cls, key, suffix=''):
        """Create ~/Discs/<image name><suffix>, or take it when it is there and
        empty.  Call with the Lock held."""
        root, root_made = mount_root(), None
        if not os.path.isdir(root):
            os.makedirs(root)
            _mark(root)                     # for whoever is the last to leave it
            root_made = _MadeHere(root)
        name = os.path.splitext(os.path.basename(key))[0].lstrip('.') or 'disc'
        longest = os.pathconf(root, 'PC_NAME_MAX')
        taken = set(mountpoint for mountpoint, _, _, _ in mount_table())
        for n in range(1, 100):
            end = suffix if n == 1 else '%s (%d)' % (suffix, n)
            path = os.path.join(root, _joined(name, end, longest))
            try:
                os.mkdir(path)
            except FileExistsError:
                try:
                    if path in taken or os.listdir(path):
                        continue
                except OSError:
                    continue
                # A leftover of ours carries the mark; without it, it is the user's.
                return cls(path, _marked(path), root_made)
            _mark(path)
            return cls(path, True, root_made)
        raise ImageError('no free mount point under %s' % root)

    def tidy(self):
        """Detach what a server that has ended left mounted here, and remove
        the folder if pick() made it.  Call with the Lock held.

        Only a dead mount is detached: by the time a server ends that was
        unmounted while files were open, another image may be mounted in the
        same place."""
        if probe(self.path) == 'dead':
            detach(self.path)
        if self.folder and not any(self.path == path for path, _, _, _ in mount_table()):
            self.folder.remove(tries=30)
            if self.root:
                self.root.remove()
            elif _marked(os.path.dirname(self.path)):
                _rmdir_quietly(os.path.dirname(self.path))
