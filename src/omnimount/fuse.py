# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Presents an omnimount.api.Volume as a mounted directory.

Speaks the FUSE kernel protocol directly on /dev/fuse, so no FUSE library is
needed.  Knows nothing about image formats or filesystems: everything it
serves comes through the Volume contract.
"""

import errno
import os
import stat
import struct
import threading
import traceback

from .api import BLOCK

(LOOKUP, FORGET, GETATTR, READLINK, OPEN, READ, STATFS, RELEASE, FSYNC, FLUSH, INIT,
 OPENDIR, READDIR, RELEASEDIR, FSYNCDIR, INTERRUPT, DESTROY, BATCH_FORGET,
 READDIRPLUS) = (1, 2, 3, 5, 14, 15, 17, 18, 20, 25, 26, 27, 28, 29, 30, 36, 38, 42, 44)

FUSE_ASYNC_READ = 1 << 0
FUSE_DO_READDIRPLUS = 1 << 13
FUSE_NO_OPEN_SUPPORT = 1 << 17
FUSE_PARALLEL_DIROPS = 1 << 18
FUSE_MAX_PAGES = 1 << 22
FUSE_CACHE_SYMLINKS = 1 << 23
FUSE_NO_OPENDIR_SUPPORT = 1 << 24
FOPEN_KEEP_CACHE = 1 << 1
FOPEN_CACHE_DIR = 1 << 3

PROTO_MINOR = 31          # newest protocol revision this file was written against
TTL = 3600                # the image never changes, so let the kernel cache freely
REQUEST_BUFFER = 1 << 16
NO_REPLY = object()
DT_DIR = stat.S_IFDIR >> 12


class FuseError(Exception):
    def __init__(self, err):
        super().__init__(os.strerror(err))
        self.errno = err


class FuseServer:
    """Answers the kernel's requests on `fd` from `volume` until unmounted."""

    def __init__(self, volume, fd, log=None):
        self.volume, self.fd, self.log = volume, fd, log
        self.uid, self.gid = os.getuid(), os.getgid()
        self.done = threading.Event()      # set once the filesystem is unmounted
        self.handlers = {
            INIT: self.op_init, LOOKUP: self.op_lookup, GETATTR: self.op_getattr,
            READLINK: self.op_readlink, OPEN: self.op_open, READ: self.op_read,
            OPENDIR: self.op_opendir, READDIR: self.op_readdir,
            READDIRPLUS: self.op_readdirplus, STATFS: self.op_statfs,
            RELEASE: self.op_ok, RELEASEDIR: self.op_ok,
            FSYNC: self.op_ok, FSYNCDIR: self.op_ok, DESTROY: self.op_ok,
            FORGET: self.op_forget, BATCH_FORGET: self.op_forget,
        }
        # Anything else, FLUSH included, is answered "not implemented"; the
        # kernel takes that well and does not send the like again.

    def serve(self, threads=4):
        for _ in range(threads):
            threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        buf = bytearray(REQUEST_BUFFER)
        view = memoryview(buf)
        try:
            while True:
                try:
                    n = os.readv(self.fd, [buf])
                except OSError as e:
                    if e.errno in (errno.EINTR, errno.EAGAIN, errno.ENOENT):
                        continue
                    if e.errno != errno.ENODEV and self.log:   # ENODEV: unmounted
                        self.log('reading /dev/fuse failed: %s' % e)
                    return
                if n < 40:
                    continue
                _, opcode, unique, nodeid = struct.unpack_from('<IIQQ', buf)
                err, out = 0, b''
                try:
                    handler = self.handlers.get(opcode)
                    if handler is None:
                        raise FuseError(errno.ENOSYS)
                    out = handler(nodeid, view[40:n])
                    if out is NO_REPLY:
                        continue
                except FuseError as e:
                    err = e.errno
                except OSError as e:
                    err = e.errno or errno.EIO
                except Exception:
                    err = errno.EIO
                    if self.log:
                        self.log(traceback.format_exc())
                if err:
                    out = b''
                try:
                    os.writev(self.fd, [struct.pack('<IiQ', 16 + len(out), -err, unique), out])
                except OSError as e:
                    # ENOENT: the caller gave up waiting; nothing to do.
                    if e.errno not in (errno.ENOENT, errno.EINTR) and self.log:
                        self.log('replying on /dev/fuse failed: %s' % e)
                    if e.errno == errno.ENODEV:
                        return
        finally:
            self.done.set()

    # -- helpers ------------------------------------------------------------

    def _node(self, nodeid):
        node = self.volume.node(nodeid)
        if node is None:
            raise FuseError(errno.ESTALE)
        return node

    def _directory(self, nodeid):
        node = self._node(nodeid)
        if not node.is_dir:
            raise FuseError(errno.ENOTDIR)
        return node

    def _attr(self, n):
        return struct.pack('<QQQQQQIIIIIIIIII', n.ino, n.size, (n.size + 511) // 512,
                           n.mtime, n.mtime, n.mtime, 0, 0, 0,
                           n.mode, n.nlink, self.uid, self.gid, 0, BLOCK, 0)

    def _entry(self, n):
        return struct.pack('<QQQQII', n.ino, 0, TTL, TTL, 0, 0) + self._attr(n)

    # -- operations ---------------------------------------------------------

    def op_init(self, nodeid, body):
        major, minor, readahead, flags = struct.unpack_from('<IIII', body)
        if major != 7:
            raise FuseError(errno.EPROTO)
        # Opening and closing need nothing from here.  A kernel that says it
        # can do without is told "not implemented" the first time it asks and
        # then stops asking, which saves two round trips for every file read
        # (the cache flags it then assumes are the ones op_open would give).
        # No other request comes before this one is answered, so the table
        # of handlers can still change.
        if flags & FUSE_NO_OPEN_SUPPORT:
            del self.handlers[OPEN], self.handlers[RELEASE]
        if flags & FUSE_NO_OPENDIR_SUPPORT:
            del self.handlers[OPENDIR], self.handlers[RELEASEDIR]
        # Entries always come with their attributes (no READDIRPLUS_AUTO): they
        # cost nothing to give, and whoever lists a folder to show it asks for
        # each one's next, in a round trip of its own.
        flags &= (FUSE_ASYNC_READ | FUSE_DO_READDIRPLUS |
                  FUSE_PARALLEL_DIROPS | FUSE_MAX_PAGES | FUSE_CACHE_SYMLINKS)
        return struct.pack('<IIIIHHIIHHII24x', 7, min(minor, PROTO_MINOR), readahead,
                           flags, 16, 12, 4096, 1, 256, 0, 0, 0)

    def op_ok(self, nodeid, body):
        return b''

    def op_forget(self, nodeid, body):
        return NO_REPLY

    def op_lookup(self, nodeid, body):
        parent = self._directory(nodeid)
        child = self.volume.lookup(parent, bytes(body).split(b'\0', 1)[0])
        if child is None:
            # nodeid 0 lets the kernel remember that the name does not exist
            return struct.pack('<QQQQII', 0, 0, TTL, 0, 0, 0) + bytes(88)
        return self._entry(child)

    def op_getattr(self, nodeid, body):
        return struct.pack('<QII', TTL, 0, 0) + self._attr(self._node(nodeid))

    def op_readlink(self, nodeid, body):
        node = self._node(nodeid)
        if node.target is None:
            raise FuseError(errno.EINVAL)
        return node.target

    def op_open(self, nodeid, body):
        node = self._node(nodeid)
        if node.is_dir:
            raise FuseError(errno.EISDIR)
        if struct.unpack_from('<I', body)[0] & os.O_ACCMODE != os.O_RDONLY:
            raise FuseError(errno.EROFS)
        return struct.pack('<QII', 0, FOPEN_KEEP_CACHE, 0)

    def op_read(self, nodeid, body):
        _, offset, size = struct.unpack_from('<QQI', body)
        node = self._node(nodeid)
        if node.is_dir:
            raise FuseError(errno.EISDIR)
        return self.volume.read(node, offset, size)

    def op_opendir(self, nodeid, body):
        self.volume.children(self._directory(nodeid))
        return struct.pack('<QII', 0, FOPEN_KEEP_CACHE | FOPEN_CACHE_DIR, 0)

    def _readdir(self, nodeid, body, plus):
        _, offset, size = struct.unpack_from('<QQI', body)
        node = self._directory(nodeid)
        children = self.volume.children(node)
        out, used = [], 0
        # Positions 0 and 1 are "." and ".."; the children follow.
        for i in range(offset, len(children) + 2):
            if i == 0:
                name, ino, dtype, head = b'.', node.ino, DT_DIR, bytes(128)
            elif i == 1:
                name, ino, dtype, head = b'..', node.parent, DT_DIR, bytes(128)
            else:
                child = children[i - 2]
                name, ino, dtype = child.name, child.ino, child.mode >> 12
                head = self._entry(child) if plus else b''
            ent = (head if plus else b'') + struct.pack('<QQII', ino, i + 1, len(name), dtype) + name
            ent += bytes(-len(ent) % 8)
            if used + len(ent) > size:
                break
            out.append(ent)
            used += len(ent)
        return b''.join(out)

    def op_readdir(self, nodeid, body):
        return self._readdir(nodeid, body, False)

    def op_readdirplus(self, nodeid, body):
        return self._readdir(nodeid, body, True)

    def op_statfs(self, nodeid, body):
        return struct.pack('<QQQQQIIII24x', self.volume.block_count, 0, 0,
                           self.volume.node_count(), 0, BLOCK, 255, BLOCK, 0)
