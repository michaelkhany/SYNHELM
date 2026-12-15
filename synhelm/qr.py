"""A small QR code encoder (standard library only), enough for sharing a URL.

Byte mode, error-correction level L, versions 1-5 (up to 106 bytes). Those five
versions use a single Reed-Solomon block, which keeps this short.
"""
from __future__ import annotations

# version -> (data codewords, error-correction codewords) at level L
_SPEC = {1: (19, 7), 2: (34, 10), 3: (55, 15), 4: (80, 20), 5: (108, 26)}
MAX_BYTES = _SPEC[5][0] - 2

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


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _ecc(data: list, n: int) -> list:
    gen = [1]
    for i in range(n):                       # multiply by (x - a^i)
        nxt = [0] * (len(gen) + 1)
        for j, g in enumerate(gen):
            nxt[j] ^= g
            nxt[j + 1] ^= _mul(g, _EXP[i])
        gen = nxt
    rem = [0] * n
    for d in data:
        f = d ^ rem[0]
        rem = rem[1:] + [0]
        for j in range(n):
            rem[j] ^= _mul(gen[j + 1], f)
    return rem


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


def _penalty(m: list) -> int:
    n, score = len(m), 0
    lines = m + [[m[r][c] for r in range(n)] for c in range(n)]
    for line in lines:
        run = 1
        for i in range(1, n + 1):
            if i < n and line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        for i in range(n - 10):
            w = line[i:i + 11]
            if w == [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0] or w == [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]:
                score += 40
    for r in range(n - 1):
        for c in range(n - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    dark = sum(map(sum, m))
    return score + 10 * (abs(dark * 20 - n * n * 10) // (n * n))


def matrix(text: str, mask: int = -1) -> list:
    """Return the QR code as rows of 0/1 (1 = dark), without the quiet zone."""
    data = text.encode("utf-8")
    version = next((v for v in sorted(_SPEC) if len(data) <= _SPEC[v][0] - 2), 0)
    if not data or not version:
        raise ValueError("Text must be 1 to %d bytes long for a QR code." % MAX_BYTES)
    n_data, n_ecc = _SPEC[version]

    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in range(7, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, n_data * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0
    while len(words) < n_data:
        words.append((0xEC, 0x11)[pad % 2])
        pad += 1
    words += _ecc(words, n_ecc)
    stream = [(w >> i) & 1 for w in words for i in range(7, -1, -1)]

    n = 17 + 4 * version
    m = [[0] * n for _ in range(n)]
    fixed = [[False] * n for _ in range(n)]

    def put(r, c, v):
        if 0 <= r < n and 0 <= c < n:
            m[r][c] = 1 if v else 0
            fixed[r][c] = True

    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):            # finder patterns and separators
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                inside = 0 <= dr <= 6 and 0 <= dc <= 6
                ring = inside and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                put(r0 + dr, c0 + dc, ring)
    for i in range(8, n - 8):                                  # timing patterns
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    if version >= 2:                                           # one alignment pattern, bottom right
        a = n - 7
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                put(a + dr, a + dc, max(abs(dr), abs(dc)) != 1)
    for i in range(9):                                         # reserve the format areas
        for r, c in ((8, i), (i, 8)):
            if not fixed[r][c]:
                put(r, c, 0)
    for i in range(8):
        put(8, n - 1 - i, 0)
        put(n - 1 - i, 8, 0)
    put(n - 8, 8, 1)                                           # the always-dark module

    k, up, c = 0, True, n - 1                                  # zigzag data placement
    while c > 0:
        if c == 6:
            c -= 1
        for r in (range(n - 1, -1, -1) if up else range(n)):
            for cc in (c, c - 1):
                if not fixed[r][cc]:
                    m[r][cc] = stream[k] if k < len(stream) else 0
                    k += 1
        up = not up
        c -= 2

    def finish(mk: int) -> list:
        out = [[m[r][c] ^ (1 if not fixed[r][c] and _MASKS[mk](r, c) else 0) for c in range(n)] for r in range(n)]
        fmt = (0b01 << 3) | mk                                 # level L + mask, then BCH(15,5)
        rem = fmt
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        code = ((fmt << 10) | rem) ^ 0x5412
        bit = lambda i: (code >> i) & 1
        for i in range(6):
            out[i][8] = bit(i)
        out[7][8], out[8][8], out[8][7] = bit(6), bit(7), bit(8)
        for i in range(9, 15):
            out[8][14 - i] = bit(i)
        for i in range(8):
            out[8][n - 1 - i] = bit(i)
        for i in range(8, 15):
            out[n - 15 + i][8] = bit(i)
        out[n - 8][8] = 1
        return out

    if 0 <= mask <= 7:
        return finish(mask)
    return min((finish(mk) for mk in range(8)), key=_penalty)


def svg(text: str, scale: int = 8, border: int = 4) -> str:
    """The QR code as a standalone SVG: black on white with the required quiet zone."""
    m = matrix(text)
    n = len(m) + 2 * border
    path = "".join("M%d %dh1v1h-1z" % (c + border, r + border)
                   for r, row in enumerate(m) for c, v in enumerate(row) if v)
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d" '
            'shape-rendering="crispEdges" role="img" aria-label="QR code"><rect width="100%%" height="100%%" fill="#fff"/>'
            '<path d="%s" fill="#000"/></svg>' % (n, n, n * scale, n * scale, path))
