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
from .mounts import lazy_unmount, mount_table, mounted_images, probe

MARK = 'user.omnimount'   # extended attribute on the mount points made here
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
    pick_mountpoint() made and nothing is mounted on.  Returns the mount
    points that did not answer.  Call with the Lock held."""
    stuck = []
    for mountpoint in list(mounted_images().values()):
        state = probe(mountpoint)
        if state == 'dead':
            lazy_unmount(mountpoint)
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
    if removed:
        rmdir_quietly(root)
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


def pick_mountpoint(key, suffix=''):
    """Create ~/Discs/<image name><suffix>, or take it when it is there and empty.
    Returns (path, the root directory), with None for the latter when the folder
    is not one made here and so must stay.  Call with the Lock held."""
    root = mount_root()
    os.makedirs(root, exist_ok=True)
    base = (os.path.splitext(os.path.basename(key))[0].lstrip('.') or 'disc') + suffix
    taken = set(mountpoint for mountpoint, _, _, _ in mount_table())
    for n in range(1, 100):
        path = os.path.join(root, base if n == 1 else '%s (%d)' % (base, n))
        try:
            os.mkdir(path)
        except FileExistsError:
            try:
                if path in taken or os.listdir(path):
                    continue
            except OSError:
                continue
            # A leftover of ours carries the mark; without it, it is the user's.
            return path, root if _marked(path) else None
        _mark(path)
        return path, root
    raise ImageError('no free mount point under %s' % root)


def rmdir_quietly(path, tries=1):
    for attempt in range(tries):
        try:
            os.rmdir(path)
            return
        except OSError as e:
            if e.errno != errno.EBUSY or attempt == tries - 1:
                return
            time.sleep(0.1)
