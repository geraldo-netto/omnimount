# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Mount points and the processes behind them: everything that touches the
host system's mount machinery (fusermount, /proc/self/mountinfo)."""

import array
import errno
import fcntl
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import OrderedDict

from .api import ImageError
from .fuse import FuseServer

FSTYPE = 'omnimount'      # shows up as "fuse.omnimount" in /proc/mounts
MARK = 'user.omnimount'   # extended attribute on the mount points made here
ANSWER_WITHIN = 2.0       # seconds a mounted filesystem gets to answer
LOCK_WITHIN = 10.0        # seconds to wait for another omnimount to finish
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def fusermount():
    exe = shutil.which('fusermount3') or shutil.which('fusermount')
    if not exe:
        raise ImageError('fusermount3 not found; install the "fuse3" package')
    return exe


def _unescape(field):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), field)


def _mounts():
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
    for mountpoint, fstype, source, options in _mounts():
        # Someone else's cannot be looked into or unmounted from here.
        theirs = any(o.startswith('user_id=') for o in options) and mine not in options
        if fstype == 'fuse.' + FSTYPE and not theirs:
            found[source] = mountpoint
    return found


def probe(mountpoint):
    """How what is mounted there is doing: 'alive', 'dead' for a FUSE
    filesystem whose server has gone, or 'stuck' when no answer comes in time.

    The question is put from a thread of its own, because a server that has
    stopped answering would otherwise hang whoever asks, for good.  It is about
    free space, because that always reaches the server: the kernel remembers
    what the folder itself looks like, and goes on giving that when the server
    is long gone.
    """
    answer = []

    def ask():
        try:
            os.statvfs(mountpoint)
            answer.append('alive')
        except OSError as e:
            answer.append('dead' if e.errno == errno.ENOTCONN else 'alive')

    asking = threading.Thread(target=ask)
    asking.daemon = True
    asking.start()
    asking.join(ANSWER_WITHIN)
    return answer[0] if answer else 'stuck'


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
    taken = set(mountpoint for mountpoint, _, _, _ in _mounts())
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
    taken = set(mountpoint for mountpoint, _, _, _ in _mounts())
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


def lazy_unmount(mountpoint):
    """Detach whatever is mounted there, open files or not; failing is not an error."""
    try:
        subprocess.run([fusermount(), '-u', '-z', '--', mountpoint],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    except (ImageError, OSError):
        pass


def unmount(mountpoint, lazy=False):
    """Unmount, refusing while files are open unless `lazy`.  Raises ImageError."""
    cmd = [fusermount(), '-u'] + (['-z'] if lazy else []) + ['--', mountpoint]
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode != 0:
        reason = result.stderr.decode('utf-8', 'replace').strip()
        if 'busy' in reason.lower():
            reason = '%s is in use; close the files and folders opened from it first' \
                % mountpoint
        raise ImageError(reason or 'could not unmount %s' % mountpoint)


def _rmdir_quietly(path, tries=1):
    for attempt in range(tries):
        try:
            os.rmdir(path)
            return
        except OSError as e:
            if e.errno != errno.EBUSY or attempt == tries - 1:
                return
            time.sleep(0.1)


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
        if created_root and not any(mountpoint == m for m, _, _, _ in _mounts()):
            _rmdir_quietly(mountpoint, tries=30)
            _rmdir_quietly(created_root)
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
