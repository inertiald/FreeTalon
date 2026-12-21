"""Pure-stdlib QR Code encoder for the install pathway.

The mobile bootstrap QR (see docs/install-pathway-design.md) must be
renderable by any FreeTalon instance with zero new dependencies: the
approved-dependency baseline has no QR library and the install front
door cannot assume one. This module encodes **byte mode, error
correction level M, versions 1-9** (up to 180 payload bytes — a LAN
bootstrap URL is ~60), which is everything the pathway needs.

Correctness is not asserted by this file's confidence: the matrices
it produces are pinned as fixtures in
``tests/test_installpath_qr.py`` against an independent QR
implementation, and any change here that alters a matrix fails the
suite.

Matrices are ``list[list[bool]]`` (True = dark module), WITHOUT the
quiet zone; renderers add it.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Galois field GF(256) with primitive polynomial 0x11D (QR standard).
# ---------------------------------------------------------------------------

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(nsym: int) -> list[int]:
    gen = [1]
    for i in range(nsym):
        gen = _poly_mul(gen, [1, _EXP[i]])
    return gen


def _poly_mul(p: list[int], q: list[int]) -> list[int]:
    out = [0] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        for j, b in enumerate(q):
            out[i + j] ^= _gf_mul(a, b)
    return out


def _rs_encode(data: list[int], nsym: int) -> list[int]:
    gen = _rs_generator(nsym)
    out = list(data) + [0] * nsym
    for i in range(len(data)):
        coef = out[i]
        if coef:
            for j, g in enumerate(gen):
                out[i + j] ^= _gf_mul(g, coef)
    return out[len(data):]


# ---------------------------------------------------------------------------
# Capacity / block structure, EC level M, versions 1-9.
# version -> (ec codewords per block, [(blocks, data codewords per block)])
# ---------------------------------------------------------------------------

_BLOCKS_M = {
    1: (10, [(1, 16)]),
    2: (16, [(1, 28)]),
    3: (26, [(1, 44)]),
    4: (18, [(2, 32)]),
    5: (24, [(2, 43)]),
    6: (16, [(4, 27)]),
    7: (18, [(4, 31)]),
    8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]),
}

_ALIGNMENT = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
}

_REMAINDER_BITS = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0}

MAX_PAYLOAD = 180  # version 9-M byte-mode capacity, in bytes


class PayloadTooLarge(ValueError):
    """The payload does not fit in a version 9-M QR code."""


def _data_codewords(version: int) -> int:
    return sum(count * per for count, per in _BLOCKS_M[version][1])


def _encode_data(data: bytes, version: int) -> list[int]:
    """Mode + length + payload + terminator + padding -> data codewords."""
    total = _data_codewords(version)
    bits: list[int] = []

    def put(value: int, width: int) -> None:
        for i in range(width - 1, -1, -1):
            bits.append((value >> i) & 1)

    put(0b0100, 4)  # byte mode
    put(len(data), 8)  # versions 1-9 use an 8-bit byte-mode length
    for byte in data:
        put(byte, 8)
    capacity = total * 8
    if len(bits) > capacity:
        raise PayloadTooLarge(
            f"{len(data)} bytes do not fit in version {version}-M"
        )
    bits.extend([0] * min(4, capacity - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    pads = (0xEC, 0x11)
    i = 0
    while len(bits) < capacity:
        put(pads[i % 2], 8)
        i += 1
    return [
        sum(bits[j + k] << (7 - k) for k in range(8))
        for j in range(0, capacity, 8)
    ]


def _interleave(data: bytes, version: int) -> list[int]:
    ec_per_block, groups = _BLOCKS_M[version]
    codewords = _encode_data(data, version)
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for count, per in groups:
        for _ in range(count):
            block = codewords[pos:pos + per]
            pos += per
            blocks.append(block)
            ec_blocks.append(_rs_encode(block, ec_per_block))
    out: list[int] = []
    for i in range(max(len(b) for b in blocks)):
        for block in blocks:
            if i < len(block):
                out.append(block[i])
    for i in range(ec_per_block):
        for ec in ec_blocks:
            out.append(ec[i])
    return out


# ---------------------------------------------------------------------------
# Matrix assembly
# ---------------------------------------------------------------------------


def _format_bits(mask: int) -> int:
    """15-bit format information for EC level M (indicator 00) + mask."""
    data = (0b00 << 3) | mask
    d = data << 10
    g = 0b10100110111
    while d.bit_length() >= 11:
        d ^= g << (d.bit_length() - 11)
    return ((data << 10) | d) ^ 0b101010000010010


def _version_bits(version: int) -> int:
    """18-bit version information (versions >= 7)."""
    d = version << 12
    g = 0x1F25
    while d.bit_length() > 12:
        d ^= g << (d.bit_length() - 13)
    return (version << 12) | d


def _base_matrix(version: int):
    """Function patterns placed; returns (matrix, is_function) grids."""
    size = 17 + 4 * version
    m = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            m[r][c] = dark
            fn[r][c] = True

    def finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                dark = (
                    0 <= dr <= 6
                    and 0 <= dc <= 6
                    and (dc in (0, 6) or dr in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                )
                set_fn(r, c, dark)

    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)

    centers = _ALIGNMENT[version]
    for r in centers:
        for c in centers:
            if fn[r][c]:
                continue  # overlaps a finder pattern
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_fn(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)

    for i in range(size):
        if not fn[6][i]:
            set_fn(6, i, i % 2 == 0)
        if not fn[i][6]:
            set_fn(i, 6, i % 2 == 0)

    # Dark module + reserved format areas (values written per-mask later).
    set_fn(4 * version + 9, 8, True)
    for i in range(9):
        if i != 6:
            fn[8][i] = True
            fn[i][8] = True
    for i in range(8):
        fn[8][size - 1 - i] = True
        fn[size - 1 - i][8] = True

    if version >= 7:
        vbits = _version_bits(version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            set_fn(i // 3, size - 11 + i % 3, bit)
            set_fn(size - 11 + i % 3, i // 3, bit)
    return m, fn


def _place_data(m, fn, bits: list[int]) -> None:
    size = len(m)
    i = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not fn[r][c]:
                    m[r][c] = bool(bits[i]) if i < len(bits) else False
                    i += 1
        upward = not upward
        col -= 2


_MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


def _apply_mask(m, fn, mask: int):
    out = [row[:] for row in m]
    size = len(m)
    cond = _MASKS[mask]
    for r in range(size):
        for c in range(size):
            if not fn[r][c] and cond(r, c):
                out[r][c] = not out[r][c]
    # Format information.
    fbits = _format_bits(mask)
    size = len(out)
    coords_a = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    coords_b = (
        [(size - 1 - i, 8) for i in range(7)]
        + [(8, size - 8 + i) for i in range(8)]
    )
    for i in range(15):
        bit = bool((fbits >> (14 - i)) & 1)  # MSB first along both runs
        ra, ca = coords_a[i]
        rb, cb = coords_b[i]
        out[ra][ca] = bit
        out[rb][cb] = bit
    out[size - 8][8] = True  # dark module (part of format area B run)
    return out


def _penalty(m) -> int:
    size = len(m)
    score = 0
    lines = list(m) + [[m[r][c] for r in range(size)] for c in range(size)]
    # Rule 1: runs of >= 5.
    for line in lines:
        run_color = line[0]
        run = 1
        for cell in line[1:]:
            if cell == run_color:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run_color = cell
                run = 1
        if run >= 5:
            score += run - 2
    # Rule 2: 2x2 blocks.
    for r in range(size - 1):
        for c in range(size - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    # Rule 3: finder-like patterns with a 4-module light guard.
    pattern = [True, False, True, True, True, False, True]
    for line in lines:
        for i in range(len(line) - 6):
            if line[i:i + 7] == pattern:
                before = i >= 4 and not any(line[i - 4:i])
                after = i + 11 <= len(line) and not any(line[i + 7:i + 11])
                if before or after:
                    score += 40
    # Rule 4: dark-module proportion.
    dark = sum(sum(row) for row in m)
    total = size * size
    k = abs(dark * 20 - total * 10) // total
    score += k * 10
    return score


def encode_matrix(data) -> list[list[bool]]:
    """Encode bytes (or str, UTF-8) as a QR matrix, EC level M."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    if len(data) > MAX_PAYLOAD:
        raise PayloadTooLarge(
            f"{len(data)} bytes exceed the version 9-M capacity of "
            f"{MAX_PAYLOAD}"
        )
    version = next(
        v for v in range(1, 10)
        if 4 + 8 + 8 * len(data) <= _data_codewords(v) * 8
    )
    codewords = _interleave(data, version)
    bits: list[int] = []
    for cw in codewords:
        for i in range(7, -1, -1):
            bits.append((cw >> i) & 1)
    bits.extend([0] * _REMAINDER_BITS[version])
    base, fn = _base_matrix(version)
    _place_data(base, fn, bits)
    best, best_score = None, None
    for mask in range(8):
        candidate = _apply_mask(base, fn, mask)
        score = _penalty(candidate)
        if best_score is None or score < best_score:
            best, best_score = candidate, score
    return best


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------


def render_svg(matrix, *, module: int = 8, border: int = 4) -> str:
    """Render the matrix as a standalone SVG string (quiet zone added)."""
    size = len(matrix)
    dim = (size + 2 * border) * module
    rects = []
    for r, row in enumerate(matrix):
        for c, dark in enumerate(row):
            if dark:
                rects.append(
                    f'<rect x="{(c + border) * module}" '
                    f'y="{(r + border) * module}" '
                    f'width="{module}" height="{module}"/>'
                )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<g fill="#000000">{"".join(rects)}</g></svg>'
    )


def render_text(matrix, *, border: int = 2) -> str:
    """Render the matrix as terminal text using half-block characters.

    Two matrix rows per text row, so the code stays roughly square on
    a monospace terminal.
    """
    size = len(matrix)

    def dark(r: int, c: int) -> bool:
        if 0 <= r < size and 0 <= c < size:
            return matrix[r][c]
        return False

    lines = []
    for r in range(-border, size + border, 2):
        chars = []
        for c in range(-border, size + border):
            top, bottom = dark(r, c), dark(r + 1, c)
            chars.append(
                "█" if top and bottom else "▀" if top else "▄" if bottom else " "
            )
        lines.append("".join(chars))
    return "\n".join(lines)
