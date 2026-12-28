# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""The processes behind a mount: a server that answers the kernel, and its
guardian, which tidies up however the server ends."""

import os
import signal
import sys
import traceback

from .api import ImageError
from .fuse import FuseServer
from .mountpoints import Lock, rmdir_quietly
from .mounts import fuse_mount, lazy_unmount, mount_table, probe

SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def inherited_descriptors():
    """The descriptors open right now, apart from the standard three.  Asked
    as the program starts, that is what its caller happened to leave open;
    a process that stays in the background must not hold on to those."""
    found = []
    try:
        for name in os.listdir('/proc/self/fd'):
            fd = int(name)
            if fd > 2:
                try:
                    os.fstat(fd)        # the one used for this listing is gone again
                    found.append(fd)
                except OSError:
                    pass
    except (OSError, ValueError):
        pass
    return tuple(found)


def _close(descriptors):
    for fd in descriptors:
        if fd > 2:
            try:
                os.close(fd)
            except OSError:
                pass


def _syslog(message):
    try:
        import syslog
        syslog.syslog(syslog.LOG_WARNING, 'omnimount: ' + message)
    except Exception:
        pass


def _serve(volume, name, mountpoint, status_fd):
    """Mount and answer requests until unmounted.  Runs in its own process.
    The outcome of mounting is written to `status_fd`: a NUL when it worked,
    else the reason why not."""
    def announce(outcome):
        os.write(status_fd, outcome)
        os.close(status_fd)

    try:
        fd = fuse_mount(mountpoint, name)
    except (ImageError, OSError) as e:
        announce((str(e) or 'could not mount').encode('utf-8', 'replace'))
        return 1
    server = FuseServer(volume, fd, _syslog)
    stopping = []

    def stop(signum, frame):
        if not stopping:
            stopping.append(signum)
            lazy_unmount(mountpoint)

    for sig in SIGNALS:
        signal.signal(sig, stop)
    server.serve()
    announce(b'\0')
    server.done.wait()
    return 0


def _outcome(status_fd):
    """What a server reported about mounting: None when it worked, else why not."""
    with os.fdopen(status_fd, 'rb') as pipe:
        status = pipe.read()
    if status == b'\0':
        return None
    return status.decode('utf-8', 'replace') or 'the mount helper died'


def _start(image, name, mountpoint, status_fd, unused):
    """Fork the process that serves `image` at `mountpoint`; returns its pid.

    The caller becomes its guardian, who must go on to _guard() it: from now
    on the signals that would end the guardian are passed on to the server.
    The server reports to `status_fd` as _serve() describes, and closes the
    descriptors in `unused`.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    child = os.fork()
    if child == 0:
        code = 1
        try:
            _close(unused)
            code = _serve(image.volume, name, mountpoint, status_fd)
        except BaseException:
            _syslog(traceback.format_exc())
        finally:
            os._exit(code)

    os.close(status_fd)
    image.source.close()

    def forward(signum, frame):
        try:
            os.kill(child, signal.SIGTERM)
        except OSError:
            pass

    for sig in SIGNALS:
        signal.signal(sig, forward)
    return child


def _guard(child, mountpoint, created_root):
    """Wait for the server to end and tidy up after it; returns its exit status.

    However the server ends, even killed outright, its mount is detached and
    the mount point removed instead of being left behind as a dead "Transport
    endpoint is not connected" folder.  Only a dead mount is detached: by the
    time a server ends that was unmounted while files were open, another
    image may be mounted in the same place.
    """
    _, status = os.waitpid(child, 0)
    for sig in SIGNALS:                     # the pid may soon be someone else's
        signal.signal(sig, signal.SIG_IGN)
    with Lock():
        if probe(mountpoint) == 'dead':
            lazy_unmount(mountpoint)
        if created_root and not any(mountpoint == m for m, _, _, _ in mount_table()):
            rmdir_quietly(mountpoint, tries=30)
            rmdir_quietly(created_root)
    return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1


def run_mount(image, name, mountpoint, created_root, mounted, unused=()):
    """Serve `image` at `mountpoint` until it is unmounted; returns the exit
    status of the server, which is a child process that this one guards.

    `name` is what the mount is listed under.  `created_root` is the directory
    that pick_mountpoint() made the mount point in, to be removed with it, or
    None to leave a mount point of the user's own alone.  `mounted` is called
    when the outcome is known: with None once the image is mounted, with the
    reason when it could not be.  `unused` are descriptors of this process
    that the server has no use for.
    """
    rd, wr = os.pipe()
    child = _start(image, name, mountpoint, wr, tuple(unused) + (rd,))
    try:
        mounted(_outcome(rd))
    finally:
        code = _guard(child, mountpoint, created_root)
    return code


def run_mount_detached(image, name, mountpoint, created_root, unused=()):
    """Like run_mount, but in the background.  Returns once the image is
    mounted; raises ImageError if it could not be."""
    rd, wr = os.pipe()
    sys.stdout.flush()
    sys.stderr.flush()
    if os.fork() == 0:
        code = 1
        try:
            os.setsid()
            os.chdir('/')
            null = os.open(os.devnull, os.O_RDWR)
            for std in (0, 1, 2):
                os.dup2(null, std)
            _close(tuple(unused) + (rd, null))
            child = _start(image, name, mountpoint, wr, ())
            code = _guard(child, mountpoint, created_root)
        except BaseException:
            _syslog(traceback.format_exc())
        finally:
            os._exit(code)

    os.close(wr)
    error = _outcome(rd)
    if error:
        raise ImageError(error)
