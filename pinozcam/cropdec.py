"""Which crop of a camera frame is scored for sharpness, and Pillow's score.

The sampler ranks camera frames by the sharpness of one SHARPNESS_SIZE crop.
A full Pillow decode of a 720p frame costs 89 ms on a Zero 2 W, so the daemon
scores the frames (native_sampler.py). Its scorer (src/pzcrop) decodes only the
crop of the camera's JPEG with libjpeg-turbo: rows above it are entropy decoded
and skipped, the rest of the frame is never read. It computes the same score
that measure_sharpness computes on the same crop of the decoded, turned frame,
bit for bit, in 16 ms on the same board.

Pillow decodes and scores, at most once per Sampling Interval, only a
frame the daemon cannot read (progressive, CMYK, arithmetic coded, not a JPEG,
a decoded PIL picture), and every frame where the daemon has failed or is
older (NozcamBackend.native_problem).

Everything here is pure and thread-safe.
"""
from collections import deque

# Edge of the square sharpness crop, in pixels of the turned frame (clipped
# to smaller frames). 256 is the smallest one that still picks the sharpest
# frame: it agrees with the full frame on 0.96-0.99 of the windows, 128 only
# on 0.88-0.91. The boards with only Cortex-A53 cores use it. Every other
# board has room for the larger square, which picks the sharpest frame of a
# nozzle camera more often (nozcam_backend.board_sharpness_size).
SHARPNESS_SIZE = 256
SHARPNESS_SIZE_FAST = 384

# The Undetect Zone is a MASK_GRID x MASK_GRID grid of excluded background.
# With at least this share of cells still unmasked, the frame centre is used.
ROI_MIN_MASKED_SHARE = 0.10

# How far self_check() lets a score be from Pillow's, as a share of it. The
# numbers are the same where Pillow decodes with the daemon's libjpeg-turbo.
# Another JPEG library, or an older or newer one, moves a score by up to 3 %
# (0.25 % on the check's pictures), which changes no choice that matters and
# is no reason to leave the daemon; a scorer that is broken is far off.
SELF_CHECK_TOLERANCE = 0.05

# Results of a crop score (src/pzcrop/pzcrop.h).
OK = 0
DECODE_ERROR = -1
UNSUPPORTED = -2

_SOF_BASELINE = (0xC0, 0xC1)
_SOF_OTHER = frozenset(range(0xC2, 0xD0)) - {0xC4, 0xC8, 0xCC}
# Pillow's JPEG plugin reads an APP2 segment starting with this as the MP
# index and may then open the file as MPO (JpegImagePlugin.jpeg_factory).
_MPF = b"MPF\0"


def jpeg_size(data):
    """(width, height) of a baseline/extended sequential Huffman JPEG.

    None for anything the daemon must not score: not a JPEG, a truncated
    header, progressive, lossless or arithmetic coding, or a multi-picture
    file (APP2 "MPF": MPO, Ultra HDR). Pillow may open the last as format
    MPO, which the detector's decode refuses, so the Pillow path decides
    about it. Reads the marker segments up to the first scan header only.
    """
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None
    size = None
    i = 2
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            return None
        length = (data[i] << 8) | data[i + 1]
        if length < 2 or i + length > n:
            return None
        if marker in _SOF_BASELINE:
            if length < 8 or size is not None:
                return None
            height = (data[i + 3] << 8) | data[i + 4]
            width = (data[i + 5] << 8) | data[i + 6]
            if width <= 0 or height <= 0:
                return None
            size = (width, height)
        elif marker in _SOF_OTHER:
            return None
        elif marker == 0xE2 and data[i + 2:i + 6] == _MPF:
            return None
        elif marker == 0xDA:
            return size
        i += length
    return None


def roi_centre(matrix):
    """(column, row) centre in grid cells of the largest unmasked region.

    `matrix` is the Undetect Zone as rows of booleans (True = masked). None
    when the frame centre applies: no matrix, nothing masked, at least
    90 % of the cells unmasked, or no unmasked cell at all. The region is
    4-connected; ties keep the first found in row-major order. The centre
    is the region's centroid, or, when that falls outside the region (a
    ring or a U around a masked hole), the centre of the region's cell
    nearest to it (ties: lowest row, then column).
    """
    if not matrix:
        return None
    rows = len(matrix)
    cols = len(matrix[0]) if rows else 0
    if not cols:
        return None
    masked = sum(sum(1 for cell in row if cell) for row in matrix)
    if masked == 0 or masked <= ROI_MIN_MASKED_SHARE * rows * cols:
        return None
    seen = [[False] * cols for _ in range(rows)]
    best = []
    for r0 in range(rows):
        row0 = matrix[r0]
        for c0 in range(cols):
            if seen[r0][c0] or row0[c0]:
                continue
            component = []
            queue = deque([(r0, c0)])
            seen[r0][c0] = True
            while queue:
                r, c = queue.popleft()
                component.append((r, c))
                for rr, cc in ((r + 1, c), (r - 1, c), (r, c + 1), (r, c - 1)):
                    if (0 <= rr < rows and 0 <= cc < cols
                            and not seen[rr][cc] and not matrix[rr][cc]):
                        seen[rr][cc] = True
                        queue.append((rr, cc))
            if len(component) > len(best):
                best = component
    if not best:
        return None
    count = float(len(best))
    cx = sum(c for _, c in best) / count + 0.5
    cy = sum(r for r, _ in best) / count + 0.5
    inside = (min(rows - 1, int(cy)), min(cols - 1, int(cx)))
    if inside not in set(best):
        _, r, c = min(((c + 0.5 - cx) ** 2 + (r + 0.5 - cy) ** 2, r, c)
                      for r, c in best)
        cx, cy = c + 0.5, r + 0.5
    return (cx, cy, cols, rows)


def sharpness_box(width, height, centre=None, size=SHARPNESS_SIZE):
    """(left, top, w, h) of the sharpness crop in a turned frame.

    `centre` is roi_centre()'s answer for the frame's Undetect Zone, or None
    for the frame centre. The square is clipped to the frame and kept inside
    it.
    """
    cw, ch = min(width, size), min(height, size)
    if centre is None:
        return ((width - cw) // 2, (height - ch) // 2, cw, ch)
    cx_cells, cy_cells, cols, rows = centre
    cx = cx_cells * width / float(cols)
    cy = cy_cells * height / float(rows)
    left = int(max(0, min(width - cw, round(cx - cw / 2.0))))
    top = int(max(0, min(height - ch, round(cy - ch / 2.0))))
    return (left, top, cw, ch)


def source_rect(width, height, box, flip_h, flip_v, rotate90):
    """Map a box of the turned frame to the source JPEG's pixels.

    The turn is the plugin's (transform_image): mirror left-right, mirror
    top-bottom, then rotate(90, expand=True), counter-clockwise. `width` and
    `height` are the source's. Returns (x, y, w, h) in the source.
    """
    left, top, cw, ch = box
    if rotate90:
        x, y, w, h = width - (top + ch), left, ch, cw
    else:
        x, y, w, h = left, top, cw, ch
    if flip_h:
        x = width - x - w
    if flip_v:
        y = height - y - h
    return (x, y, w, h)


def pillow_sharpness(image, box):
    """The plugin's sharpness score of `box` (left, top, w, h) of `image`.

    crop -> convert("L") -> GaussianBlur(1) -> mean |L - blurred|. The
    reference that the daemon's scorer reproduces bit for bit.
    """
    from PIL import ImageChops, ImageFilter, ImageStat
    left, top, cw, ch = box
    # Crop before conversion to avoid processing unused pixels.
    grey = image.crop((left, top, left + cw, top + ch)).convert("L")
    blurred = grey.filter(ImageFilter.GaussianBlur(1))
    return ImageStat.Stat(ImageChops.difference(grey, blurred)).mean[0]


def _self_check_images():
    """Small deterministic JPEGs in the layouts cameras send."""
    from io import BytesIO

    from PIL import Image
    width, height = 96, 72
    seed = 12345
    pixels = []
    for y in range(height):
        for x in range(width):
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            noise = seed >> 24
            pixels.append(((x * 5 + noise) & 255, (y * 7 + noise // 2) & 255,
                           ((x + y) * 3) & 255))
    image = Image.new("RGB", (width, height))
    image.putdata(pixels)
    encoded = []
    for mode, options in (("RGB", {"subsampling": 1}),    # 4:2:2 (MJPEG)
                          ("RGB", {"subsampling": 2}),    # 4:2:0
                          ("RGB", {"subsampling": 2, "restart_marker_rows": 1}),
                          ("L", {})):
        stream = BytesIO()
        # A Pillow too old for restart_marker_rows ignores it and writes
        # plain 4:2:0 again, which is still a valid check.
        image.convert(mode).save(stream, "JPEG", quality=90, **options)
        encoded.append(stream.getvalue())
    return encoded


def self_check(scorer):
    """None when `scorer` works on this machine, else the reason.

    `scorer` has score(data, rect, vfirst) -> (OK, DECODE_ERROR or
    UNSUPPORTED, score), for the source rectangle `rect` of a JPEG.

    Its vector code may never have run on this CPU, so it has to give
    Pillow's score, within SELF_CHECK_TOLERANCE, in every orientation.
    """
    from io import BytesIO

    from PIL import Image
    for data in _self_check_images():
        width, height = jpeg_size(data)
        decoded = Image.open(BytesIO(data))
        decoded.load()
        decoded = decoded.convert("RGB")
        for flip_h, flip_v, rotate90 in ((False, False, False),
                                         (True, False, True),
                                         (False, True, False),
                                         (True, True, True)):
            turned = decoded
            if flip_h:
                turned = turned.transpose(Image.FLIP_LEFT_RIGHT)
            if flip_v:
                turned = turned.transpose(Image.FLIP_TOP_BOTTOM)
            if rotate90:
                turned = turned.rotate(90, expand=True)
            box = (13, 9, 40, 34)
            want = pillow_sharpness(turned, box)
            status, got = scorer.score(
                data, source_rect(width, height, box, flip_h, flip_v,
                                  rotate90), rotate90)
            if status != OK:
                return "status %d on a %dx%d test JPEG" % (status, width,
                                                            height)
            if not abs(got - want) <= SELF_CHECK_TOLERANCE * want:
                return "score %r, Pillow %r" % (got, want)
    return None
