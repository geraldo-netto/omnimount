# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""The host's mount machinery: what is mounted (/proc/self/mountinfo), and
mounting and unmounting through fusermount."""

import array
import errno
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict

from .api import ImageError

FSTYPE = 'omnimount'      # shows up as "fuse.omnimount" in /proc/mounts
ANSWER_WITHIN = 2.0       # seconds a mounted filesystem gets to answer


def fusermount():
    exe = shutil.which('fusermount3') or shutil.which('fusermount')
    if not exe:
        raise ImageError('fusermount3 not found; install the "fuse3" package')
    return exe


def _unescape(field):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), field)


def mount_table():
    """Yield (mount point, filesystem type, source, options) of every mount."""
    try:
        # Only a line feed ends a line: a carriage return may be part of a name.
        with open('/proc/self/mountinfo', encoding='utf-8', errors='surrogateescape',
                  newline='\n') as f:
            for line in f:
                left, _, right = line.rstrip('\n').partition(' - ')
                fields, tail = left.split(' '), right.split(' ')
                if len(fields) > 4 and len(tail) > 1:
                    yield (_unescape(fields[4]), tail[0], _unescape(tail[1]),
                           tail[2].split(',') if len(tail) > 2 else [])
    except OSError:
        pass


def mounted_images():
    """Return {name of the mounted image: mount point} for every omnimount
    filesystem this user has mounted, oldest first."""
    found = OrderedDict()
    mine = 'user_id=%d' % os.getuid()
    for mountpoint, fstype, source, options in mount_table():
        # Someone else's cannot be looked into or unmounted from here.
        theirs = any(o.startswith('user_id=') for o in options) and mine not in options
        if fstype == 'fuse.' + FSTYPE and not theirs:
            found[source] = mountpoint
    return found


def probe_all(mountpoints):
    """{mount point: how what is mounted there is doing}: 'alive', 'dead' for a
    FUSE filesystem whose server has gone, or 'stuck' when no answer comes in
    time.  All are asked at once, so that many that are stuck take no longer
    than one.

    The question is put from threads of their own, because a server that has
    stopped answering would otherwise hang whoever asks, for good.  It is about
    free space, because that always reaches the server: the kernel remembers
    what the folder itself looks like, and goes on giving that when the server
    is long gone.
    """
    answers = {}

    def ask(mountpoint):
        try:
            os.statvfs(mountpoint)
            answers[mountpoint] = 'alive'
        except OSError as e:
            answers[mountpoint] = 'dead' if e.errno == errno.ENOTCONN else 'alive'

    asking = [threading.Thread(target=ask, args=(mountpoint,), daemon=True)
              for mountpoint in mountpoints]
    deadline = time.monotonic() + ANSWER_WITHIN
    for thread in asking:
        thread.start()
    for thread in asking:
        thread.join(max(0, deadline - time.monotonic()))
    return OrderedDict((mountpoint, answers.get(mountpoint, 'stuck'))
                       for mountpoint in mountpoints)


def probe(mountpoint):
    """The same for one mount point."""
    return probe_all([mountpoint])[mountpoint]


def _receive_descriptor(sock):
    """The file descriptor sent over a Unix socket, or None when none came."""
    fds = array.array('i')
    try:
        _, ancillary, _, _ = sock.recvmsg(1, socket.CMSG_SPACE(fds.itemsize))
    except OSError:
        return None
    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            fds.frombytes(data[:len(data) - len(data) % fds.itemsize])
    return fds[0] if fds else None


def fuse_mount(mountpoint, name):
    """Have fusermount mount `mountpoint` and return the /dev/fuse descriptor.
    `name` is what the mount is listed under: see mounted_images()."""
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    source = name.replace('\\', '\\\\').replace(',', '\\,')
    options = 'ro,nosuid,nodev,subtype=%s,fsname=%s' % (FSTYPE, source)
    with ours, tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(
            [fusermount(), '-o', options, '--', mountpoint],
            env=dict(os.environ, _FUSE_COMMFD=str(theirs.fileno())),
            pass_fds=[theirs.fileno()], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=errors)
        theirs.close()
        fd = _receive_descriptor(ours)
        proc.wait()
        if fd is None:
            errors.seek(0)
            reason = errors.read().decode('utf-8', 'replace').strip()
            reason = reason or 'fusermount failed to mount %s' % mountpoint
            if 'permission denied' in reason.lower():
                reason += ('\nOn systems that confine fusermount with AppArmor the mount '
                           'point must be under your home directory, /tmp, /mnt or /media.')
            raise ImageError(reason)
    return fd


def unmount(mountpoint, lazy=False):
    """Unmount, refusing while files are open unless `lazy`.  Raises ImageError."""
    cmd = [fusermount(), '-u'] + (['-z'] if lazy else []) + ['--', mountpoint]
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    if result.returncode != 0:
        reason = result.stderr.decode('utf-8', 'replace').strip()
        if 'busy' in reason.lower():
            reason = '%s is in use; close the files and folders opened from it first' \
                % mountpoint
        raise ImageError(reason or 'could not unmount %s' % mountpoint)


def detach(mountpoint):
    """Unmount whatever is mounted there, open files or not.  Returns whether that worked."""
    try:
        unmount(mountpoint, lazy=True)
        return True
    except (ImageError, OSError):
        return False
