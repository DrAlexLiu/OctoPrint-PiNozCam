#!/usr/bin/env python3
"""Exercise one production daemon over its binary pipe protocol."""

import argparse
import json
import math
import struct
import subprocess

HEADER = struct.Struct("<II")
INFER_PREFIX = struct.Struct("<Iiiii")
# The default of --canvas.
WIDTH = 640
HEIGHT = 384


def _request(command, payload=b""):
    """Encode one little-endian daemon request frame."""
    return HEADER.pack(command, len(payload)) + payload


def _responses(data, expected):
    """Decode exactly the expected number of daemon response frames."""
    offset = 0
    result = []
    for _ in range(expected):
        if offset + HEADER.size > len(data):
            raise RuntimeError("truncated response header")
        status, length = HEADER.unpack_from(data, offset)
        offset += HEADER.size
        end = offset + length
        if end > len(data):
            raise RuntimeError("truncated response payload")
        result.append((status, data[offset:end]))
        offset = end
    if offset != len(data):
        raise RuntimeError(
            f"unexpected stdout bytes after protocol frames: "
            f"{len(data) - offset}"
        )
    return result


def _content_rect(width, height):
    """The content rectangle of the INFER request: full width, a bar of
    height // 32 rows at top and bottom (rows 12..371 at 640x384)."""
    pad = height // 32
    return 0, pad, width, height - 2 * pad


def _image_frame(path, width, height):
    """Return a width x height RGB frame with the picture fitted into the
    content rectangle.

    The content rectangle matches the INFER request below, so the daemon
    sees the same pixels on every platform for the same file.
    """
    from PIL import Image  # only needed for --image

    x, y, content_w, content_h = _content_rect(width, height)
    with Image.open(path) as image:
        content = image.convert("RGB").resize(
            (content_w, content_h), Image.BILINEAR)
    canvas = Image.new("RGB", (width, height))
    canvas.paste(content, (x, y))
    frame = canvas.tobytes()
    if len(frame) != width * height * 3:
        raise RuntimeError("fitted frame has the wrong size")
    return frame


def _parse_canvas(text):
    """--canvas: "model" (argv 0 0, the canvas comes from the model) or WxH."""
    if text == "model":
        return None
    try:
        width, height = (int(v) for v in text.lower().split("x"))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--canvas must be 'model' or WxH, not {text!r}") from None
    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError(f"bad canvas {text!r}")
    return width, height


def _model_canvas(args):
    """Ask a daemon started with 0 0 which canvas its model has."""
    process = subprocess.Popen(
        args.launcher + [args.daemon, args.model, "0", "0",
                         args.score_threshold, "0.05"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, close_fds=True, bufsize=0)
    stdout, stderr = process.communicate(
        _request(1) + _request(3) + _request(4), timeout=args.timeout)
    if process.returncode != 0:
        raise RuntimeError(
            f"daemon exited {process.returncode}: "
            f"{stderr.decode('utf-8', 'replace')}")
    ping, info_frame, _bye = _responses(stdout, 3)
    if ping != (0, b"pong") or info_frame[0] != 0:
        raise RuntimeError(f"bad PING/INFO: {ping!r} {info_frame!r}")
    info = json.loads(info_frame[1].decode("utf-8"))
    width, height = info.get("proc_w"), info.get("proc_h")
    if not (isinstance(width, int) and isinstance(height, int)
            and width > 0 and height > 0):
        raise RuntimeError(f"INFO has no usable canvas: {info!r}")
    return width, height


def main():
    """Run PING, INFO, one inference, and a clean shutdown."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--daemon", required=True)
    parser.add_argument("--launcher", action="append", default=[])
    parser.add_argument("--model", required=True)
    parser.add_argument("--timeout", type=float, default=300.0)
    # A low threshold makes the synthetic frame produce boxes, so comparing
    # two models' results (--json-out, then cmp) checks real detections.
    parser.add_argument("--score-threshold", default="0.5")
    parser.add_argument("--json-out",
                        help="write the daemon's exact INFER result here")
    # A real photo (needs Pillow) instead of the synthetic byte ramp, which
    # never reaches the decode threshold and so yields no boxes at all.
    parser.add_argument("--image",
                        help="infer this picture, fitted to the content "
                             "rectangle (640x360 at 640x384)")
    # "model" starts the daemon with 0 0, as the plugin does, and sizes the
    # frame from INFO; WxH passes that canvas, which the daemon checks
    # against its model.
    parser.add_argument("--canvas", type=_parse_canvas,
                        default=(WIDTH, HEIGHT),
                        help="'model' or WxH (default 640x384)")
    args = parser.parse_args()

    if args.canvas is None:
        width, height = _model_canvas(args)
        argv_canvas = ["0", "0"]
    else:
        width, height = args.canvas
        argv_canvas = [str(width), str(height)]
    frame_bytes = width * height * 3

    request_id = 0x51A7C0DE
    if args.image:
        frame = _image_frame(args.image, width, height)
    else:
        frame = (bytes(range(256)) * (frame_bytes // 256 + 1))[:frame_bytes]
    infer_payload = INFER_PREFIX.pack(
        request_id, *_content_rect(width, height)
    ) + frame
    wire = b"".join(
        (
            _request(1),
            _request(3),
            _request(2, infer_payload),
            _request(4),
        )
    )

    process = subprocess.Popen(
        args.launcher
        + [args.daemon, args.model] + argv_canvas
        + [args.score_threshold, "0.05"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
        bufsize=0,
    )
    stdout, stderr = process.communicate(wire, timeout=args.timeout)
    if process.returncode != 0:
        raise RuntimeError(
            f"daemon exited {process.returncode}: "
            f"{stderr.decode('utf-8', 'replace')}"
        )

    ping, info_frame, infer_frame, shutdown = _responses(stdout, 4)
    if ping != (0, b"pong"):
        raise RuntimeError(f"bad PING response: {ping!r}")
    if shutdown != (0, b"bye"):
        raise RuntimeError(f"bad SHUTDOWN response: {shutdown!r}")

    if info_frame[0] != 0:
        raise RuntimeError(f"INFO failed: {info_frame!r}")
    info = json.loads(info_frame[1].decode("utf-8"))
    if info["proc_w"] != width or info["proc_h"] != height:
        raise RuntimeError(f"wrong input geometry: {info!r}")
    if info.get("in_bytes") != frame_bytes:
        raise RuntimeError(f"wrong input size: {info!r}")
    if info["n_outputs"] != 10:
        raise RuntimeError(f"wrong output count: {info!r}")

    if infer_frame[0] != 0:
        raise RuntimeError(f"INFER failed: {infer_frame!r}")
    result = json.loads(infer_frame[1].decode("utf-8"))
    if result["req_id"] != request_id:
        raise RuntimeError("request ID was not preserved")
    if not math.isfinite(float(result["severity"])):
        raise RuntimeError("severity is not finite")
    if not 0.0 <= float(result["severity"]) <= 1.0:
        raise RuntimeError("severity is outside 0..1")
    if len(result["scores"]) != len(result["boxes"]):
        raise RuntimeError("score/box counts differ")

    if args.json_out:
        with open(args.json_out, "wb") as handle:
            handle.write(infer_frame[1])

    print(
        f"PASS: PING/INFO/INFER/SHUTDOWN at {width}x{height}; "
        f"{len(result['boxes'])} boxes; "
        f"severity {float(result['severity']):.6f}"
    )


if __name__ == "__main__":
    main()
