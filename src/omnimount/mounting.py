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
from .mountpoints import Lock
from .mounts import detach, fuse_mount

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
        # The first time the mount is detached, and whoever has files open can
        # finish.  When that does not work, or on being told again, that is it:
        # the kernel gives them errors, and the guardian tidies up.
        again = bool(stopping)
        stopping.append(signum)
        if again or not detach(mountpoint):
            os._exit(0)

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
    The server is in a process group of its own, so that Ctrl-C in a terminal
    reaches it that way only, and counts once.  It reports to `status_fd` as
    _serve() describes, and closes the descriptors in `unused`.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)       # none may get lost in between
    child = os.fork()
    if child == 0:
        code = 1
        try:
            os.setpgid(0, 0)
            for sig in SIGNALS:                     # until it is mounted there is nothing to undo
                signal.signal(sig, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)
            _close(unused)
            code = _serve(image.volume, name, mountpoint, status_fd)
        except BaseException:
            _syslog(traceback.format_exc())
        finally:
            os._exit(code)

    def forward(signum, frame):
        try:
            os.kill(child, signal.SIGTERM)
        except OSError:
            pass

    for sig in SIGNALS:
        signal.signal(sig, forward)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)
    os.close(status_fd)
    image.source.close()
    return child


def _guard(child, mountpoint):
    """Wait for the server to end and tidy up after it; returns its exit status.

    However the server ends, even killed outright, its mount is detached and
    the mount point removed instead of being left behind as a dead "Transport
    endpoint is not connected" folder.
    """
    _, status = os.waitpid(child, 0)
    for sig in SIGNALS:                     # the pid may soon be someone else's
        signal.signal(sig, signal.SIG_IGN)
    with Lock():
        mountpoint.tidy()
    return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1


def run_mount(image, name, mountpoint, mounted, unused=()):
    """Serve `image` at `mountpoint`, a MountPoint, until it is unmounted;
    returns the exit status of the server, which is a child process that this
    one guards.

    `name` is what the mount is listed under.  `mounted` is called when the
    outcome is known: with None once the image is mounted, with the reason
    when it could not be.  `unused` are descriptors of this process that the
    server has no use for.
    """
    rd, wr = os.pipe()
    child = _start(image, name, mountpoint.path, wr, tuple(unused) + (rd,))
    try:
        mounted(_outcome(rd))
    finally:
        code = _guard(child, mountpoint)
    return code


def run_mount_detached(image, name, mountpoint, unused=()):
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
            child = _start(image, name, mountpoint.path, wr, ())
            code = _guard(child, mountpoint)
        except BaseException:
            _syslog(traceback.format_exc())
        finally:
            os._exit(code)

    os.close(wr)
    error = _outcome(rd)
    if error:
        raise ImageError(error)
