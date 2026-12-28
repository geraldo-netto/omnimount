# Copyright (C) 2026 Geraldo Netto
# SPDX-License-Identifier: GPL-2.0-or-later

"""File names that have to fit."""


def cut(name, size):
    """The first `size` bytes of `name`, a byte string, or a little less so as
    not to end in the middle of a UTF-8 character."""
    if len(name) <= size:
        return name
    end = size
    while end > max(size - 4, 0) and name[end] & 0xc0 == 0x80:
        end -= 1
    return name[:end if name[end] & 0xc0 != 0x80 else size]
