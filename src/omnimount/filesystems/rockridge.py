# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""Rock Ridge: names, permissions, links and the like of Unix files, kept in the
part of a directory record that ISO 9660 leaves to the system (SUSP)."""

from .fields import long_time, short_time, u32

MAX_ENTRIES = 64 << 10  # bytes of entries read for one record; all of a real one fit in a block
MAX_TARGET = 4095       # bytes the kernel takes as what a symbolic link points to


def detect(rec, blocks):
    """How many bytes to skip in the system-use area of every record, or None when
    `rec`, the first record of the root directory, does not announce Rock Ridge.
    `blocks` is a function that reads (block, size, offset in it)."""
    try:
        if len(rec) < 34 or rec[0] < 34:
            return None
        su = rec[34:rec[0]]
        for start in (0, 14):          # 14: after a CD-ROM XA attribute record
            if bytes(su[start:start + 2]) == b'SP' and len(su) >= start + 7 and \
                    bytes(su[start + 4:start + 6]) == b'\xbe\xef':
                skip = su[start + 6]
                for sig, body in entries(su, start, blocks):
                    if sig in (b'PX', b'RR', b'NM') or (sig == b'ER' and (
                            b'RRIP' in bytes(body) or b'IEEE_' in bytes(body))):
                        return skip
    except OSError:
        pass
    return None


def entries(area, skip, blocks):
    """Yield (signature, body) of each system-use entry, following CE links."""
    area = area[skip:]
    left = MAX_ENTRIES
    while area is not None:
        p, more = 0, None
        while p + 4 <= len(area):
            sig, ln = bytes(area[p:p + 2]), area[p + 2]
            if ln < 4 or p + ln > len(area):
                break
            body = area[p + 4:p + ln]
            if sig == b'CE' and len(body) >= 24:
                more = (u32(body, 0), u32(body, 8), u32(body, 16))
            elif sig == b'ST':
                break
            else:
                yield sig, body
            p += ln
        area = None
        if more and 0 < more[2] <= left:
            left -= more[2]
            area = blocks(more[0], more[2], more[1])


def describe(su, skip, blocks, info):
    """Fill `info` from the Rock Ridge entries of one directory record."""
    name = b''
    link, joining = [], False
    for sig, body in entries(su, skip, blocks):
        if sig == b'NM' and len(body) >= 1:
            if not body[0] & 6:
                name += bytes(body[1:])
        elif sig == b'PX' and len(body) >= 12:
            info['mode'] = u32(body, 0)
            info['nlink'] = u32(body, 8)
        elif sig == b'TF' and len(body) >= 1:
            flags, p = body[0], 1
            width = 17 if flags & 0x80 else 7
            for bit in range(7):
                if flags & (1 << bit):
                    if bit == 1 and p + width <= len(body):
                        stamp = body[p:p + width]
                        info['mtime'] = long_time(stamp) if width == 17 \
                            else short_time(stamp)
                    p += width
        elif sig == b'SL' and len(body) >= 1:
            p = 1
            while p + 2 <= len(body):
                cflags, clen = body[p], body[p + 1]
                text = bytes(body[p + 2:p + 2 + clen])
                p += 2 + clen
                if cflags & 8:
                    link, joining = [b''], False
                    continue
                if cflags & 2:
                    text = b'.'
                elif cflags & 4:
                    text = b'..'
                if joining and link:
                    link[-1] += text
                else:
                    link.append(text)
                joining = bool(cflags & 1)
        elif sig == b'CL' and len(body) >= 4:
            info['child_link'] = u32(body, 0)
        elif sig == b'RE':
            info['relocated'] = True
    if name:
        info['name'] = name
    if link:
        target = (b'/' if link == [b''] else b'/'.join(link)).replace(b'\0', b'')
        if 0 < len(target) <= MAX_TARGET:
            info['target'] = target
