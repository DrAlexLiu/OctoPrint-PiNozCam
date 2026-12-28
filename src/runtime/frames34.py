#!/usr/bin/env python3
"""The 34-frame check: every CPU model of a runtime Wheel on its 34 frames.

The 34 calibration frames, letterboxed once to each model canvas with the
plugin's rule (raw RGB canvases, so every host feeds byte-identical input),
go through the production daemon over its pipe protocol, started as the
plugin starts it: argv "<model> 0 0 <score threshold> 0.04". The expected
results live in src/runtime/frames34.json (which frames alarm at which
threshold, per network) and src/runtime/frames34_reference.json (verified
scores, boxes and areas per frame).

  frames34.py fetch --dest DIR [--canvas WxH ...] [--local DIR]
  frames34.py run   --daemon D --model M (--frames DIR | --public)
                    --out RESULT.json [--launcher L ...] [--threshold T ...]
  frames34.py check [--public] RESULT.json [RESULT.json ...]
  frames34.py reference RESULT.json --profile NAME   (maintainer only)
  frames34.py pack --source DIR --canvas WxH --out TAR (maintainer only)

The 34 frames are the maintainer's own print photos. They are in no
repository and on no server: fetch unpacks the canvas archives of a local
directory (PINOZCAM_LOCAL_FRAMES) and verifies every digest, and CI never
runs them. CI runs --public instead: the same rules for the same profiles on
the documentation's pictures (assets/images, "public" in frames34.json),
sent as the JPEG files they are for the daemon to decode (INFER_JPEG).

run looks the model up by SHA-256: a model no profile lists cannot be run
without an explicit --threshold, and check rejects its result. So a new or
re-exported model cannot pass CI until its 34-frame result was verified on
boards and its digest added to frames34.json; the public pictures use the
same list.

check fails unless, for every result: the frame alarms are exactly the
profile's list at each threshold; every frame matches the verified
reference within the tolerance (same box count, |score|, |box| and |area|
differences under the limits, which absorb the 1-ulp float differences
between AArch64, ARMHF, x86-64 and macOS builds); and results of models that the
profile declares bit-identical (exact_group) are byte-for-byte equal to
each other.

Python 3.7+ and the standard library only (it runs on the CI host, also
under QEMU as the launcher of an ARMHF daemon).
"""

import argparse
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import models  # noqa: E402  (src/runtime/models.py: digests, CI guard)

MANIFEST = os.path.join(HERE, "frames34.json")
REFERENCE = os.path.join(HERE, "frames34_reference.json")
PICTURES = os.path.join(os.path.dirname(os.path.dirname(HERE)),
                        "assets", "images")
LOCAL_ENV = "PINOZCAM_LOCAL_FRAMES"
HEADER = struct.Struct("<II")
INFER_PREFIX = struct.Struct("<Iiiii")
JPEG_PREFIX = struct.Struct("<IQQIIII")
N_FRAMES = 34
PING, INFER, INFO, SHUTDOWN, INFER_JPEG = 1, 2, 3, 4, 5


class CheckError(RuntimeError):
    """A 34-frame input or result that does not match the manifest."""


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def thr_key(value):
    """Canonical text of a score threshold ("0.87")."""
    return "%.2f" % float(value)


def load(path=None, reference_path=None, public=False):
    """Return (manifest, reference) after checking that they agree.

    With ``public`` the profiles have the alarms and the reference of the
    public pictures; everything else in them stays.
    """
    path = path or MANIFEST
    reference_path = reference_path or REFERENCE
    with open(path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    with open(reference_path, encoding="utf-8") as handle:
        reference = json.load(handle)
    if manifest.get("format") != 1 or reference.get("format") != 1:
        raise CheckError("frames34: unsupported manifest format")
    if public:
        manifest["pictures"] = manifest["public"]["pictures"]
        reference = reference["public"]
        for name, alarms in manifest["public"]["alarms"].items():
            manifest["profiles"][name]["alarms"] = alarms
        manifest["profiles"] = {
            name: manifest["profiles"][name]
            for name in manifest["public"]["alarms"]}
    owner = {}
    for name, profile in manifest["profiles"].items():
        if profile["canvas"] not in manifest["frames"]:
            raise CheckError("profile %s: no frame set %s"
                             % (name, profile["canvas"]))
        for digest in profile["models"]:
            if digest in owner:
                raise CheckError("model %s is in profiles %s and %s"
                                 % (digest, owner[digest], name))
            owner[digest] = name
        ref = reference["profiles"].get(name)
        if ref is None:
            raise CheckError("profile %s has no reference" % name)
        if len(ref["frames"]) != count(manifest):
            raise CheckError("profile %s reference has %d frames"
                             % (name, len(ref["frames"])))
        for thr, frames in profile["alarms"].items():
            got = [f["idx"] for f in ref["frames"]
                   if f["area"][thr] > manifest["sensitivity"]]
            if got != frames:
                raise CheckError("profile %s: listed alarms at %s differ "
                                 "from its reference" % (name, thr))
    return manifest, reference


def count(manifest):
    """Number of pictures in the set that the manifest was loaded for."""
    return len(manifest["pictures"]) if "pictures" in manifest else N_FRAMES


def profile_of(manifest, model_sha):
    """(name, profile) of a model digest, or (None, None)."""
    for name, profile in manifest["profiles"].items():
        if model_sha in profile["models"]:
            return name, profile
    return None, None


def file_sha256(path):
    return models.sha256(path)


# --------------------------------------------------------------- fetch --

def _extract(archive, canvas, entry, dest):
    """Unpack one verified canvas archive into dest/<canvas>/."""
    final = os.path.join(dest, canvas)
    os.makedirs(final, exist_ok=True)
    wanted = {"index.json"} | {"%02d.rgb" % i for i in range(1, N_FRAMES + 1)}
    prefix = "frames34-%s/" % canvas
    seen = set()
    with tarfile.open(archive, "r:") as tar:
        for member in tar.getmembers():
            if member.isdir() and member.name.rstrip("/") + "/" == prefix:
                continue
            name = member.name[len(prefix):] \
                if member.name.startswith(prefix) else None
            if not member.isfile() or name not in wanted or name in seen:
                raise CheckError("%s: unexpected member %r"
                                 % (entry["file"], member.name))
            seen.add(name)
            data = tar.extractfile(member).read()
            with open(os.path.join(final, name), "wb") as handle:
                handle.write(data)
    if seen != wanted:
        raise CheckError("%s: missing %s" % (entry["file"],
                                             sorted(wanted - seen)))
    load_frames(dest, canvas, entry)  # checks every canvas digest
    print("%s  %s  -> %s" % (entry["sha256"], entry["file"], final))


def fetch(dest, canvases, local=None, manifest=None):
    """Verify and unpack the frame sets of the given canvases."""
    manifest = manifest or load()[0]
    canvases = canvases or sorted(manifest["frames"])
    unknown = sorted(set(canvases) - set(manifest["frames"]))
    if unknown:
        raise CheckError("no 34-frame set for canvas %s" % ", ".join(unknown))
    directory = local or os.environ.get(LOCAL_ENV) or None
    models.refuse_local_in_ci(directory, LOCAL_ENV)
    if directory is None:
        raise CheckError(
            "the 34 frames are private and only in the maintainer's own "
            "directory: name it with %s, or use --public" % LOCAL_ENV)
    os.makedirs(dest, exist_ok=True)
    for canvas in canvases:
        entry = dict(manifest["frames"][canvas], key=canvas)
        archive = os.path.join(directory, entry["file"])
        if not os.path.isfile(archive):
            raise CheckError("missing 34-frame archive %s" % archive)
        models.check(archive, entry, canvas)
        _extract(archive, canvas, entry, dest)


def load_frames(frames_dir, canvas, entry):
    """Return [(idx, rgb bytes, rect)] of a verified, unpacked frame set."""
    sub = os.path.join(frames_dir, canvas)
    with open(os.path.join(sub, "index.json"), "rb") as handle:
        raw = handle.read()
    if sha256_bytes(raw) != entry["index_sha256"]:
        raise CheckError("%s/index.json is not the pinned frame index" % sub)
    index = json.loads(raw.decode("utf-8"))
    width, height = (int(v) for v in canvas.split("x"))
    if index["canvas"] != [width, height] or len(index["frames"]) != N_FRAMES:
        raise CheckError("%s/index.json describes another frame set" % sub)
    frames = []
    for number, item in enumerate(index["frames"], 1):
        with open(os.path.join(sub, item["file"]), "rb") as handle:
            data = handle.read()
        if item["idx"] != number or len(data) != width * height * 3 \
                or sha256_bytes(data) != item["sha256"]:
            raise CheckError("%s/%s is not the pinned canvas"
                             % (sub, item["file"]))
        frames.append((number, data, tuple(item["rect"])))
    return frames


def load_pictures(pictures, directory=None):
    """Return [(idx, jpeg bytes, (width, height))] of the public set."""
    result = []
    for idx, item in enumerate(pictures, 1):
        path = os.path.join(directory or PICTURES, item["file"])
        with open(path, "rb") as handle:
            data = handle.read()
        if sha256_bytes(data) != item["sha256"]:
            raise CheckError("%s is not the pinned picture" % path)
        result.append((idx, data, tuple(item["size"])))
    return result


# ----------------------------------------------------------------- run --

class Daemon:
    """One daemon process spoken to over the production pipe protocol."""

    def __init__(self, argv, timeout):
        self.timeout = timeout
        self.timed_out = False
        self.process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, close_fds=True, bufsize=0)
        # A hung daemon blocks the pipe read; the timer kills it instead.
        self.timer = threading.Timer(timeout, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self):
        self.timed_out = True
        self.process.kill()

    def _read(self, size):
        data = b""
        while len(data) < size:
            chunk = self.process.stdout.read(size - len(data))
            if not chunk:
                self.process.wait()
                err = self.process.stderr.read().decode("utf-8", "replace")
                if self.timed_out:
                    raise CheckError("daemon killed after %.0f s: %s"
                                     % (self.timeout, err[-2000:]))
                raise CheckError("daemon closed stdout (exit %s): %s"
                                 % (self.process.returncode, err[-2000:]))
            data += chunk
        return data

    def call(self, command, payload=b""):
        self.process.stdin.write(HEADER.pack(command, len(payload)) + payload)
        self.process.stdin.flush()
        status, length = HEADER.unpack(self._read(HEADER.size))
        body = self._read(length) if length else b""
        if status != 0:
            raise CheckError("daemon status %d for command %d: %r"
                             % (status, command, body[:500]))
        return body

    def close(self):
        """SHUTDOWN, then require a clean exit; return stderr text."""
        bye = self.call(SHUTDOWN)
        self.process.stdin.close()
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.kill()
            raise CheckError(
                "daemon did not exit after SHUTDOWN") from None
        self.timer.cancel()
        err = self.process.stderr.read().decode("utf-8", "replace")
        if bye != b"bye" or self.process.returncode != 0:
            raise CheckError("unclean shutdown (%r, exit %s): %s"
                             % (bye, self.process.returncode, err[-2000:]))
        return err

    def kill(self):
        self.timer.cancel()
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()


def run_once(launcher, daemon, model, threshold, sensitivity, frames_dir,
             manifest, timeout):
    """One daemon start: PING, INFO, warm-up on frame 1, then all frames."""
    argv = list(launcher) + [daemon, model, "0", "0", threshold,
                             str(sensitivity)]
    proc = Daemon(argv, timeout)
    try:
        if proc.call(PING) != b"pong":
            raise CheckError("bad PING reply")
        info = json.loads(proc.call(INFO).decode("utf-8"))
        canvas = "%dx%d" % (info["proc_w"], info["proc_h"])
        if canvas not in manifest["frames"] or info.get("n_outputs") != 10:
            raise CheckError("daemon INFO has no checkable canvas: %r" % info)
        jpeg = "pictures" in manifest
        if jpeg:
            frames = load_pictures(manifest["pictures"])
        else:
            frames = load_frames(frames_dir, canvas,
                                 manifest["frames"][canvas])
        replies = []
        started = time.monotonic()
        # Frame 1 once first, discarded: the plugin also warms up.
        for req_id, (idx, data, rect) in enumerate(
                [frames[0]] + frames, 1):
            if jpeg:  # rect is the picture's size; no turn, no mask
                body = proc.call(INFER_JPEG, JPEG_PREFIX.pack(
                    req_id, 1, req_id, *rect, 0, len(data)) + data)
            else:
                body = proc.call(INFER,
                                 INFER_PREFIX.pack(req_id, *rect) + data)
            reply = json.loads(body.decode("utf-8"))
            if reply.get("req_id") != req_id \
                    or len(reply["scores"]) != len(reply["boxes"]):
                raise CheckError("bad INFER reply for frame %d" % idx)
            if req_id > 1:
                del reply["req_id"]
                reply["idx"] = idx
                replies.append(reply)
        seconds = time.monotonic() - started
        stderr = proc.close()
    except BaseException:
        proc.kill()
        raise
    return {"argv": argv, "info": info, "canvas": canvas,
            "seconds": round(seconds, 1), "stderr_tail": stderr[-1500:],
            "frames": replies}


def run(args):
    manifest, _ = load(public=args.public)
    model_sha = file_sha256(args.model)
    name, profile = profile_of(manifest, model_sha)
    thresholds = [thr_key(t) for t in args.threshold] if args.threshold \
        else (sorted(profile["alarms"]) if profile else None)
    if not thresholds:
        raise CheckError(
            "model %s (%s) is in no 34-frame profile of frames34.json; a "
            "model must pass the 34-frame check on boards before CI accepts "
            "it (pass --threshold to run it anyway)" % (args.model, model_sha))
    result = {"format": 1, "label": args.label or os.path.basename(args.model),
              "daemon": args.daemon, "daemon_sha256": file_sha256(args.daemon),
              "model": args.model, "model_sha256": model_sha,
              "profile": name, "launcher": args.launcher, "runs": {}}
    for threshold in thresholds:
        one = run_once(args.launcher, args.daemon, args.model, threshold,
                       manifest["sensitivity"], args.frames, manifest,
                       args.timeout)
        if profile and one["canvas"] != profile["canvas"]:
            raise CheckError("model canvas %s, profile %s expects %s"
                             % (one["canvas"], name, profile["canvas"]))
        result["runs"][threshold] = one
        alarms = [f["idx"] for f in one["frames"]
                  if f["percentage_area"] > manifest["sensitivity"]]
        print("%s: threshold %s, %d/%d alarms, %.1f s"
              % (result["label"], threshold, len(alarms), count(manifest),
                 one["seconds"]))
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1, sort_keys=True)
        handle.write("\n")
    print("%s -> %s (profile %s)" % (result["label"], args.out, name))


# --------------------------------------------------------------- check --

def output_digest(frames):
    """sha256 of the raw outputs (per frame: idx, scores, boxes)."""
    raw = json.dumps([[f["idx"], f["scores"], f["boxes"]] for f in frames],
                     separators=(",", ":"))
    return sha256_bytes(raw.encode("utf-8"))


def compare(frames, ref_frames, threshold, tolerance):
    """Differences of one run against the reference; (stats, problems)."""
    problems = []
    stats = {"identical": 0, "dscore": 0.0, "dbox": 0.0, "darea": 0.0}
    for got, want in zip(frames, ref_frames):
        idx = want["idx"]
        if got["idx"] != idx:
            problems.append("frame order differs at %d" % idx)
            continue
        if len(got["scores"]) != len(want["scores"]):
            problems.append("frame %d: %d boxes, reference %d"
                            % (idx, len(got["scores"]), len(want["scores"])))
            continue
        dscore = max([abs(a - b) for a, b in
                      zip(got["scores"], want["scores"])] or [0.0])
        dbox = max([abs(a - b) for ga, wa in zip(got["boxes"], want["boxes"])
                    for a, b in zip(ga, wa)] or [0.0])
        darea = abs(got["percentage_area"] - want["area"][threshold])
        stats["dscore"] = max(stats["dscore"], dscore)
        stats["dbox"] = max(stats["dbox"], dbox)
        stats["darea"] = max(stats["darea"], darea)
        if got["scores"] == want["scores"] and got["boxes"] == want["boxes"] \
                and darea == 0:
            stats["identical"] += 1
        if dscore > tolerance["score"] or dbox > tolerance["box_px"] \
                or darea > tolerance["area"]:
            problems.append(
                "frame %d differs from the reference: |dscore| %.3g, |dbox| "
                "%.3g px, |darea| %.3g" % (idx, dscore, dbox, darea))
    return stats, problems


def comparable(run):
    """The part of a run that bit-identical models must share."""
    return [[f["idx"], f["scores"], f["boxes"], f["percentage_area"],
             f["total_area"], f["severity"]] for f in run["frames"]]


def check(paths, manifest=None, reference=None, public=False):
    """Return the list of failures over all result files (empty = pass)."""
    if manifest is None:
        manifest, reference = load(public=public)
    total = count(manifest)
    failures = []
    groups = {}
    sens = manifest["sensitivity"]
    for path in paths:
        with open(path, encoding="utf-8") as handle:
            result = json.load(handle)
        label = "%s (%s)" % (result.get("label"), os.path.basename(path))
        name, profile = profile_of(manifest, result["model_sha256"])
        if profile is None:
            failures.append(
                "%s: model %s has no verified 34-frame profile in "
                "frames34.json" % (label, result["model_sha256"]))
            continue
        if sorted(result["runs"]) != sorted(profile["alarms"]):
            failures.append("%s: thresholds %s, profile %s needs %s"
                            % (label, sorted(result["runs"]), name,
                               sorted(profile["alarms"])))
            continue
        ref = reference["profiles"][name]["frames"]
        for threshold in sorted(profile["alarms"]):
            run = result["runs"][threshold]
            frames = run["frames"]
            if len(frames) != total or run["canvas"] != profile["canvas"]:
                failures.append("%s: %d frames at %s" % (label, len(frames),
                                                         run["canvas"]))
                continue
            alarms = [f["idx"] for f in frames if f["percentage_area"] > sens]
            want = profile["alarms"][threshold]
            stats, problems = compare(frames, ref, threshold,
                                      manifest["tolerance"])
            margin = max([f["percentage_area"] for f in frames
                          if f["idx"] not in want] or [0.0])
            print("%s: profile %s, threshold %s: alarms %d/%d (expected %d), "
                  "%d/%d identical to the reference, max |dscore| %.3g, "
                  "|dbox| %.3g px, |darea| %.3g; highest non-alarm area "
                  "%.4f (limit %s); outputs sha256 %s"
                  % (label, name, threshold, len(alarms), total, len(want),
                     stats["identical"], total, stats["dscore"],
                     stats["dbox"], stats["darea"], margin, sens,
                     output_digest(frames)))
            if alarms != want:
                failures.append(
                    "%s: alarms at %s are frames %s, expected %s (added %s, "
                    "lost %s)" % (label, threshold, alarms, want,
                                  sorted(set(alarms) - set(want)),
                                  sorted(set(want) - set(alarms))))
            failures.extend("%s: %s" % (label, p) for p in problems)
        if profile.get("exact_group"):
            groups.setdefault(name, []).append(
                (label, {t: comparable(result["runs"][t])
                         for t in sorted(result["runs"])}))
    for name, members in sorted(groups.items()):
        first_label, first = members[0]
        for label, other in members[1:]:
            if other != first:
                failures.append(
                    "%s and %s: profile %s models must give bit-identical "
                    "results, they differ" % (first_label, label, name))
            else:
                print("%s == %s (bit-identical, profile %s)"
                      % (first_label, label, name))
    return failures


# ----------------------------------------------------------- reference --

def make_reference(args):
    """Write a verified run as a profile's reference (maintainer only)."""
    with open(args.result, encoding="utf-8") as handle:
        result = json.load(handle)
    with open(REFERENCE, encoding="utf-8") as handle:
        reference = json.load(handle)
    runs = result["runs"]
    first = runs[sorted(runs)[0]]
    frames = []
    for i, frame in enumerate(first["frames"]):
        for threshold in runs:
            other = runs[threshold]["frames"][i]
            if (other["scores"], other["boxes"]) != (frame["scores"],
                                                     frame["boxes"]):
                raise CheckError("scores differ between thresholds")
        frames.append({"idx": frame["idx"], "scores": frame["scores"],
                       "boxes": frame["boxes"],
                       "area": {t: runs[t]["frames"][i]["percentage_area"]
                                for t in sorted(runs)}})
    where = reference["public"] if args.public else reference
    where["profiles"][args.profile] = {
        "source": {"daemon_sha256": result["daemon_sha256"],
                   "model_sha256": result["model_sha256"],
                   "host": args.host, "note": args.note},
        "outputs_sha256": output_digest(first["frames"]),
        "frames": frames}
    write_reference(reference)
    print("reference %s <- %s" % (args.profile, args.result))


def _profile_lines(profiles, indent):
    """The "profiles" object with one line per frame."""
    pad = " " * indent
    lines = [pad + '"profiles": {']
    names = sorted(profiles)
    for name in names:
        prof = profiles[name]
        frames = [json.dumps(f, sort_keys=True) for f in prof["frames"]]
        lines += [pad + ' %s: {' % json.dumps(name),
                  pad + '  "source": %s,' % json.dumps(prof["source"],
                                                       sort_keys=True),
                  pad + '  "outputs_sha256": %s,'
                  % json.dumps(prof["outputs_sha256"]),
                  pad + '  "frames": [',
                  ",\n".join(pad + "   " + f for f in frames),
                  pad + '  ]',
                  pad + ' }' + ("," if name != names[-1] else "")]
    return lines + [pad + '}']


def write_reference(reference, path=None):
    """frames34_reference.json with one line per frame (readable diffs)."""
    lines = ['{', ' "format": %d,' % reference["format"]]
    lines += _profile_lines(reference["profiles"], 1)
    if "public" in reference:
        lines[-1] += ","
        lines += [' "public": {']
        lines += _profile_lines(reference["public"]["profiles"], 2)
        lines += [' }']
    lines += ['}']
    with open(path or REFERENCE, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def pack(args):
    """Write one canvas archive from make_frames.py output (maintainer only).

    The archive holds index.json (idx, file, content rect and SHA-256 per
    canvas; no source file names) and the 34 raw RGB canvases, with fixed
    owner, mode and time, so the same canvases always give the same bytes.
    """
    width, height = (int(v) for v in args.canvas.split("x"))
    with open(os.path.join(args.source, "rects.json"), encoding="utf-8") as h:
        rects = json.load(h)
    if rects["canvas"] != [width, height] or len(rects["frames"]) != N_FRAMES:
        raise CheckError("%s is not a 34-frame %s set" % (args.source,
                                                         args.canvas))
    index = {"canvas": [width, height],
             "letterbox": "plugin NozcamBackend._fit_canvas, Pillow %s"
                          % rects["pillow"],
             "frames": []}
    blobs = []
    for number, item in enumerate(rects["frames"], 1):
        with open(os.path.join(args.source, item["file"]), "rb") as handle:
            data = handle.read()
        name = "%02d.rgb" % number
        if item["file"] != name or sha256_bytes(data) != item["sha256"] \
                or len(data) != width * height * 3:
            raise CheckError("%s/%s does not match rects.json"
                             % (args.source, item["file"]))
        index["frames"].append({"idx": number, "file": name,
                                "rect": item["rect"],
                                "sha256": item["sha256"]})
        blobs.append((name, data))
    raw = (json.dumps(index, indent=1, sort_keys=True) + "\n").encode()
    prefix = "frames34-%s/" % args.canvas
    with tarfile.open(args.out, "w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in [("index.json", raw)] + blobs:
            info = tarfile.TarInfo(prefix + name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    print("%s  %s  (%d bytes, index.json %s)"
          % (file_sha256(args.out), args.out, os.path.getsize(args.out),
             sha256_bytes(raw)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command")
    sub.required = True
    getter = sub.add_parser("fetch", help="fetch and unpack the frame sets")
    getter.add_argument("--dest", required=True)
    getter.add_argument("--canvas", action="append", default=[])
    getter.add_argument("--local", help="directory of the canvas archives "
                        "(default: $%s; refused in CI)" % LOCAL_ENV)
    runner = sub.add_parser("run", help="run one daemon + model")
    runner.add_argument("--daemon", required=True)
    runner.add_argument("--model", required=True)
    pictures = runner.add_mutually_exclusive_group(required=True)
    pictures.add_argument("--frames",
                          help="directory that fetch unpacked into")
    pictures.add_argument("--public", action="store_true",
                          help="the pictures of assets/images")
    runner.add_argument("--out", required=True)
    runner.add_argument("--launcher", action="append", default=[],
                        help="e.g. qemu-arm (repeatable)")
    runner.add_argument("--threshold", action="append", default=[],
                        help="override the profile's thresholds")
    runner.add_argument("--timeout", type=float, default=3600.0,
                        help="seconds per daemon start")
    runner.add_argument("--label")
    checker = sub.add_parser("check", help="check results")
    checker.add_argument("results", nargs="+")
    checker.add_argument("--public", action="store_true",
                         help="results of run --public")
    maker = sub.add_parser("reference", help="store a verified run")
    maker.add_argument("result")
    maker.add_argument("--profile", required=True)
    maker.add_argument("--host", required=True)
    maker.add_argument("--note", default="")
    maker.add_argument("--public", action="store_true",
                       help="a result of run --public")
    packer = sub.add_parser("pack", help="write one canvas archive")
    packer.add_argument("--source", required=True,
                        help="make_frames.py output directory of one canvas")
    packer.add_argument("--canvas", required=True)
    packer.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "fetch":
            fetch(args.dest, args.canvas, args.local)
        elif args.command == "run":
            run(args)
        elif args.command == "check":
            failures = check(args.results, public=args.public)
            for failure in failures:
                print("FAIL: " + failure, file=sys.stderr)
            if failures:
                return 1
            print("PASS: %d result(s) match their %s profiles"
                  % (len(args.results),
                     "public-picture" if args.public else "34-frame"))
        elif args.command == "pack":
            pack(args)
        else:
            make_reference(args)
    except (CheckError, models.ModelError, subprocess.CalledProcessError,
            OSError, ValueError, KeyError) as exc:
        print("frames34.py: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
