#!/usr/bin/env python3
"""Per-platform runtime models: one manifest for local and CI builds.

src/runtime/models.json maps every packager target to the model files its
Wheel ships and pins each file by SHA-256. This module reads it for the
packagers and is also the command line the workflows use:

  models.py list   --target T
  models.py fetch  --target T --dest DIR [--release TAG] [--role F]
  models.py verify --target T --dir DIR
  models.py sums

fetch has three sources, and the caller names the one to use:

- the default is Hugging Face at the commit "hf_revision" of models.json;
- --release TAG is a release of the repository that the CI job runs in, with
  the manifest's model keys as asset names (GITHUB_REPOSITORY, GH_TOKEN);
- PINOZCAM_LOCAL_MODELS (or --local) is a local directory with the same file
  names, see "sums"; never in CI.

Each file is checked against its digest and written under its Wheel name
(nozcam-cpu.pte, ...). Fails closed, and never tries another source: an
unknown target, a missing file, a model not yet on Hugging Face, no pinned
commit or a digest mismatch all stop with an error.

Python 3.7+ and the standard library only (the Allwinner and RDK X5 jobs
run it in an Ubuntu 20.04 container; macOS has no sha256sum).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

MANIFEST = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "models.json")
LOCAL_ENV = "PINOZCAM_LOCAL_MODELS"
GITHUB_API = "https://api.github.com"
_SHA = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_RELEASE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ModelError(RuntimeError):
    """A model input that does not match the manifest."""


def load(path=MANIFEST):
    """Return the parsed manifest after checking its internal consistency."""
    with open(path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    if manifest.get("format") != 1:
        raise ModelError(f"{path}: unsupported format {manifest.get('format')!r}")
    models = manifest["models"]
    for key, entry in models.items():
        if os.path.basename(key) != key or not _SHA.match(entry["sha256"]):
            raise ModelError(f"{path}: bad model entry {key!r}")
    for target, roles in manifest["targets"].items():
        for role, key in roles.items():
            if key not in models:
                raise ModelError(
                    f"{path}: {target} {role} names unknown model {key!r}")
    revision = manifest["hf_revision"]
    if any(entry["hf_uploaded"] for entry in models.values()) \
            and not _COMMIT.match(revision or ""):
        raise ModelError(f"{path}: hf_revision {revision!r} is not a 40-hex "
                         "Hugging Face commit")
    return manifest


def target_models(target, manifest=None):
    """Return {Wheel file name: model entry with its "key"} for a target."""
    manifest = manifest or load()
    if target not in manifest["targets"]:
        raise ModelError(f"models.json has no target {target!r}")
    result = {}
    for role, key in sorted(manifest["targets"][target].items()):
        entry = dict(manifest["models"][key])
        entry["key"] = key
        result[role] = entry
    return result


# The custom operator that a CPU model needs in its daemon, by the "backend"
# of its models.json entry (src/executorch/winograd, src/executorch/wino8).
# The AArch64 and ARMHF daemons carry them; plain models need none.
CPU_OPERATORS = {
    "xnnpack": None,
    "xnnpack+winograd": "pinozcam::wino_conv3x3_int8_nhwc.out",
    "xnnpack+wino8": "pinozcam::wino8_conv3x3_nhwc.out",
}


def cpu_metadata(entry):
    """What a Wheel's manifest.json says of its CPU model."""
    if entry["backend"] not in CPU_OPERATORS:
        raise ModelError(f"{entry.get('key')}: {entry['backend']!r} is no CPU "
                         "model")
    operator = CPU_OPERATORS[entry["backend"]]
    metadata = {"backend": "xnnpack", "format": "pte", "quantization": "int8"}
    if operator:
        metadata["custom_ops"] = [operator]
    return metadata


def sha256(path):
    """Return the lowercase SHA-256 digest of one file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check(path, entry, label):
    """Raise ModelError unless path exists and has entry's digest."""
    if not os.path.isfile(path):
        raise ModelError(f"missing model {label}: {path}")
    actual = sha256(path)
    if actual != entry["sha256"]:
        raise ModelError(
            f"{label} ({path}) has SHA-256 {actual}, models.json pins "
            f"{entry['sha256']} ({entry['key']})")


def refuse_local_in_ci(directory, what=LOCAL_ENV):
    """Fail when a CI job (GITHUB_ACTIONS=true) names a local input.

    A local file cannot be traced to a pinned input, so a CI build must never
    take one, even with a matching digest.
    """
    if directory and os.environ.get("GITHUB_ACTIONS") == "true":
        raise ModelError(f"{what} / --local is for local builds, not for CI")


def local_dir(explicit=None):
    """The local model directory: explicit, else $PINOZCAM_LOCAL_MODELS."""
    directory = explicit or os.environ.get(LOCAL_ENV) or None
    refuse_local_in_ci(directory)
    if directory and not os.path.isdir(directory):
        raise ModelError(f"local model directory does not exist: {directory}")
    return directory


def local_source(directory, role, entry):
    """Return the verified path of one model in a local directory."""
    path = os.path.join(directory, entry["key"])
    check(path, entry, role)
    return path


def _curl_retry_flags():
    """--retry-all-errors only where curl has it (7.71+; 20.04 has 7.68)."""
    try:
        text = subprocess.run(["curl", "--help", "all"], check=False,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL).stdout
    except OSError:
        text = b""
    flags = ["--retry", "5"]
    if b"--retry-all-errors" in text:
        flags.append("--retry-all-errors")
    return flags


def _hf_download(repo, revision, entry, destination):
    """Download one pinned file from Hugging Face into destination."""
    if not entry.get("hf_uploaded"):
        raise ModelError(
            f"{entry['key']} is not on Hugging Face yet (hf_uploaded false "
            f"in models.json): upload it as {entry['hf_path']} and pin the "
            "resulting commit as hf_revision, or name another source "
            f"(--release TAG in CI, {LOCAL_ENV}=<directory> locally)")
    url = f"https://huggingface.co/{repo}/resolve/{revision}/{entry['hf_path']}"
    retry = _curl_retry_flags()
    # x-repo-commit is read without --location: only huggingface.co's own
    # redirect carries it, and it proves the path resolved at this commit.
    head = subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--head"] + retry
        + [url], check=True, stdout=subprocess.PIPE).stdout.decode(
            "latin-1")
    commit = None
    for line in head.replace("\r", "").splitlines():
        name, _, value = line.partition(":")
        if name.strip().lower() == "x-repo-commit":
            commit = value.strip()
    if commit != revision:
        raise ModelError(
            f"{entry['hf_path']} resolved to commit {commit!r}, expected "
            f"{revision}")
    subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--location"] + retry
        + ["--output", destination, url], check=True)


def _github_curl(url, accept, *options):
    """curl for the GitHub API. The token goes in on stdin, so that no
    process list shows it; curl does not send it on to the storage host that
    an asset redirects to."""
    token = os.environ.get("GH_TOKEN")
    if not token:
        raise ModelError("--release needs GH_TOKEN")
    return subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--location"]
        + _curl_retry_flags() + ["--config", "-", "--header",
                                 f"Accept: {accept}", *options, url],
        input=f'header = "Authorization: Bearer {token}"\n'.encode(),
        check=True, stdout=subprocess.PIPE).stdout


def _release_download(repo, tag, entry, destination):
    """Download one model from the release ``tag`` of a GitHub repository."""
    releases = f"{GITHUB_API}/repos/{repo}/releases"
    release = json.loads(_github_curl(
        f"{releases}/tags/{tag}", "application/vnd.github+json").decode())
    ids = [asset["id"] for asset in release["assets"]
           if asset["name"] == entry["key"]]
    if len(ids) != 1:
        raise ModelError(f"release {tag} of {repo} has no {entry['key']}")
    _github_curl(f"{releases}/assets/{ids[0]}", "application/octet-stream",
                 "--output", destination)


def fetch(target, dest, release=None, local=None, manifest=None, roles=None):
    """Write the target's models into dest under their Wheel names.

    ``release`` is the tag of the release that has the files; without it (and
    without a local directory) they come from Hugging Face. ``roles`` limits
    it to those Wheel file names (all when empty).
    """
    manifest = manifest or load()
    models = target_models(target, manifest)
    unknown = sorted(set(roles or ()) - set(models))
    if unknown:
        raise ModelError(f"{target} ships no {', '.join(unknown)}")
    if roles:
        models = {role: models[role] for role in sorted(set(roles))}
    directory = local_dir(local)
    if release and directory:
        raise ModelError("--release and a local model directory: name one")
    if release and not _RELEASE.match(release):
        raise ModelError(f"bad release tag {release!r}")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if release and not repo:
        raise ModelError("--release needs GITHUB_REPOSITORY")
    os.makedirs(dest, exist_ok=True)
    for role, entry in models.items():
        final = os.path.join(dest, role)
        if directory:
            shutil.copyfile(local_source(directory, role, entry), final)
            source = os.path.join(directory, entry["key"])
        else:
            handle, partial = tempfile.mkstemp(prefix=role + ".", dir=dest)
            os.close(handle)
            try:
                if release:
                    _release_download(repo, release, entry, partial)
                    source = f"release {release} of {repo}"
                else:
                    revision = manifest["hf_revision"]
                    _hf_download(manifest["hf_repo"], revision, entry, partial)
                    source = (f"{manifest['hf_repo']}@{revision}/"
                              f"{entry['hf_path']}")
                check(partial, entry, role)
                os.replace(partial, final)
            finally:
                if os.path.exists(partial):
                    os.remove(partial)
        check(final, entry, role)
        print(f"{entry['sha256']}  {role}  <- {source}  "
              f"({entry['canvas']}, {entry['network']})")


def verify(target, directory, manifest=None):
    """Check every model of the target in directory (Wheel names)."""
    for role, entry in target_models(target, manifest).items():
        check(os.path.join(directory, role), entry, role)
        print(f"{entry['sha256']}  {role}  ok ({entry['key']})")


def main(argv=None):
    """Command line for the workflows and local builds."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command")
    sub.required = True
    listing = sub.add_parser("list", help="print a target's models")
    listing.add_argument("--target", required=True)
    getter = sub.add_parser("fetch", help="fetch and verify a target's models")
    getter.add_argument("--target", required=True)
    getter.add_argument("--dest", required=True)
    getter.add_argument("--release", default="", metavar="TAG",
                        help="take the files from this release of "
                        "$GITHUB_REPOSITORY (empty: Hugging Face)")
    getter.add_argument("--local", help=f"local model directory "
                        f"(default: ${LOCAL_ENV})")
    getter.add_argument("--role", action="append", default=[],
                        help="only this Wheel file name (repeatable)")
    checker = sub.add_parser("verify", help="verify a target's models")
    checker.add_argument("--target", required=True)
    checker.add_argument("--dir", required=True)
    sub.add_parser("sums", help="SHA256SUMS of a local model directory")
    args = parser.parse_args(argv)
    try:
        manifest = load()
        if args.command == "list":
            for role, entry in target_models(args.target, manifest).items():
                print(f"{role}\t{entry['key']}\t{entry['sha256']}\t"
                      f"{entry['canvas']}\t{entry['network']}")
        elif args.command == "fetch":
            fetch(args.target, args.dest, args.release, args.local, manifest,
                  args.role)
        elif args.command == "verify":
            verify(args.target, args.dir, manifest)
        else:
            for key in sorted(manifest["models"]):
                print(f"{manifest['models'][key]['sha256']}  {key}")
    except (ModelError, subprocess.CalledProcessError, OSError) as exc:
        print(f"models.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
