# Releasing PiNozCam

A release is one Git tag and one GitHub Release with the same version. The tag
archive holds the plugin and the source of the native programs. The release
holds the runtime Wheels (a native program with its model) and
`CHECKSUMS.txt`.

A tag and its files never change. Do not move a tag and do not replace a file. If
something is wrong, fix it and make the next release candidate or version.

See also [how a runtime is chosen](runtime-install-pipeline.md) and
[what the build workflows do](runtime-ci.md).

## What a release contains

19 runtime Wheels:

| Distribution | Wheels | Platform tags | pip gets it from |
| --- | ---: | --- | --- |
| `pinozcam-runtime` | 4 | `manylinux2014_armv7l`, `manylinux2014_aarch64`, `manylinux2014_x86_64`, `macosx_14_0_arm64` | PyPI |
| `pinozcam-runtime-gpu` | 2 | `manylinux_2_35_aarch64`, `manylinux_2_35_x86_64` | PyPI |
| `pinozcam-runtime-a72` | 2 | `manylinux2014_armv7l`, `manylinux2014_aarch64` | GitHub Release |
| `pinozcam-runtime-a53` | 2 | `manylinux2014_armv7l`, `manylinux2014_aarch64` | GitHub Release |
| `pinozcam-runtime-lowmem` | 2 | `manylinux2014_armv7l`, `manylinux2014_aarch64` | GitHub Release |
| `pinozcam-runtime-sdot` | 1 | `manylinux2014_aarch64` | GitHub Release |
| `pinozcam-runtime-rknn3566`, `-rknn3576`, `-rknn3588` | 3 | `linux_aarch64` | GitHub Release |
| `pinozcam-runtime-a733`, `-t527`, `-rdkx5` | 3 | `linux_aarch64` | GitHub Release |

The list is `TARGETS` in
[`src/runtime/assemble_release.py`](../../src/runtime/assemble_release.py). A new
target also needs a build job in `build-runtime-release.yml`. Add it in three
places: the jobs that `bundle` needs, its downloads, and the number of Wheels
that `draft-release` expects.

Rules for every Wheel:

- It holds exactly one CPU model. In the GPU, NPU and macOS Wheels this is the
  fallback, beside the model of the accelerator.
- An NPU program needs libraries of the board. Its Wheel does not contain them
  and has the tag `linux_aarch64`. PyPI does not accept this tag, so these Wheels
  are only on GitHub.
- The CPU and Vulkan Wheels for Linux must pass `auditwheel show`
  ([`check_manylinux.py`](../../src/runtime/check_manylinux.py)). A manylinux file
  name proves nothing.
- `setup.py` names one exact dependency: `==version` for PyPI, or the address of
  one file in the GitHub Release. Never `latest`, never a branch.

## Rules of this repository

Every installed copy looks at the GitHub Releases of this repository and gives
`archive/<tag>.zip` to pip. The installed copies cannot change this address. So
these rules are permanent:

- **`setup.py` and `pyproject.toml` stay at the top of the repository**, with
  `pinozcam/` and `octoprint_pinozcam/` beside them. If they move, no installed
  copy can update any more.
- **The tag of a stable release is a plain version number**, such as `1.1.3`. The
  number is the same for all platforms. One stable release with a tag such as
  `moonraker-0.1.0` or `models-2027` stops the update check of every copy with an
  error.
- **Another product has no GitHub Release here, not even a pre-release.** Its
  releases are in its own repository. OctoPrint offers a `2.0.0` of another
  product as an update of PiNozCam. Copies of a release candidate also read
  pre-releases.
- **A new platform is a folder beside the two packages**: `moonraker_pinozcam/`,
  `prusalink_pinozcam/`. `.gitattributes` keeps these folders, the documentation
  and the tools out of the zip. A new folder at the top needs a line there.
  `git archive TAG folder` also leaves out such a folder, without a message.
- **Klipper installs from a sparse git clone** (`git clone --filter=blob:none
  --sparse`) that has only the folders it needs. In Moonraker's update manager
  this is `type: git_repo`. Do not use `type: zip`. After a rollback, or when a
  release has no zip for Klipper, Moonraker takes the first file of the release.
  Here this is a runtime Wheel, and it replaces the whole installation.

- **Never rewrite the history of the Hugging Face repository**: no
  `super_squash_history`, no force push, no deleted repository. Each released
  version loads its models from a fixed commit.
- The page of the models on Hugging Face is `tools/model_export/hf/README.md`,
  with its pictures in `assets/`. Change it here first.

## 1. Prepare

1. Set the version. `publish-pypi.yml` stops when the tag and `plugin_version` in
    `setup.py` differ.

    ```bash
    old=1.1.2rc2
    new=1.1.2rc6
    grep -rl "$old" setup.py README.md .github/workflows \
      remote_gateway/worker/src/version.ts | xargs sed -i "s/$old/$new/g"
    npm run build        # development repository: the gateway has this version too
    git diff
    ```

    Make sure that the tag patterns at the top of `build-runtime-release.yml` match
    the new tag. If not, the tag starts no build.

2. Look at `src/runtime/models.json`. Make sure that no model of a Wheel has
    `"hf_uploaded": false`. `hf_revision` must be the commit with those files. If
    not, the builds stop when they fetch the models.
3. After a change of the package metadata, compare the classifiers with the list
    of PyPI. PyPI refuses an unknown one only at the upload, when the Wheels are
    already in a release:

    ```bash
    curl -sL "https://pypi.org/pypi?:action=list_classifiers" > trove.txt
    grep -h ' :: ' src/runtime/package_*_runtime.py | sed 's/.*"\(.*\)".*/\1/' \
      | sort -u | while read -r c; do
          grep -qxF "$c" trove.txt || echo "INVALID: $c"
        done
    ```

4. Build the documentation: `sh docs/prepare.sh && mkdocs build --strict`.

## 2. Tag

```bash
git tag -a 1.1.2rc6 -m "PiNozCam 1.1.2rc6"
git push origin 1.1.2rc6
```

Push this one tag by its name. Never use `git push --tags`: it makes every tag of
your clone public. GitHub also starts no build when more than three tags arrive
at once.

`build-runtime-release.yml` builds all Wheels from this tag. It checks names,
metadata, source commit and digests. Then it makes a **draft** release with the
Wheels and `CHECKSUMS.txt`. A tag with `rc` becomes a pre-release. If the tag
already has a release, the job stops and changes nothing.

If a job failed because GitHub had no free machine, run the failed jobs again:
`gh run rerun RUN --failed`. A new run that you start by hand makes no draft, also
not with a tag: `publish-pypi.yml` takes the Wheels only from the run of the pushed
tag. Use such a run to try a build:
`gh workflow run build-runtime-release.yml --ref refs/tags/1.1.2 -f version=1.1.2`.
Without `--ref` GitHub builds the default branch. Every checksum then differs,
because the Wheels record their source commit.

## 3. Publish the files

1. Download the files of the draft into an empty folder and run
   `sha256sum -c CHECKSUMS.txt`. Run the 34 calibration frames on the CPU Wheels
   ([the picture check](runtime-ci.md#the-picture-check-srcruntimeframes34py)).
2. Run `publish-pypi.yml` twice, for `cpu` and for `gpu`, while the release is
   still a draft. It takes the Wheels from the build of the tag. GitHub keeps them
   for 30 days. A release candidate needs this step too. Without it, a board with
   a PyPI runtime cannot install the version.
3. Wait 10 minutes after the last upload. PyPI lets its servers keep the old list
   of files for that long: 5 minutes after the upload of 1.1.2rc1, pip did not find
   the new version on one of our machines.
4. Publish the draft. pip cannot download from a draft.

## 4. Test on boards

Test the published files, not a local build. On each target:

1. Make sure that the printer does not print. Stop OctoPrint.
2. Remove the plugin and its runtime
   ([command](../octoprint/install.md#remove)). The settings stay.
3. Install the tag archive and keep the output of pip. It must name the runtime
   of this board.
4. Start OctoPrint. Look at the version and the backend on the PiNozCam tab.
5. Run **Speed Test**. It must finish without a backend error.
6. Make sure that the settings did not change.

The targets are:

- ARM 32-bit in every board class, also with a 64-bit kernel
- ARM 64-bit in every board class
- x86-64 CPU and macOS
- Vulkan on Jetson Orin and on NVIDIA and AMD cards
- RK3566, RK3576, RK3588, A733, T527 and RDK X5

GitHub's machines have none of these NPUs, so only a board test runs the NPU
program. Name the boards that you did not test in the release notes.

## 5. The stable version

Do not rename the release candidate. Set the version without `rc`, merge to
`master`, and keep this order:

1. Tag that commit ([Tag](#2-tag)). Wait for the draft release with its 19 Wheels.
2. Download the files of the draft and run `sha256sum -c CHECKSUMS.txt`.
3. Run `publish-pypi.yml` for `cpu` and for `gpu`.
4. Make sure that PyPI has the files. This must print four files, then two:

    ```bash
    for p in pinozcam-runtime pinozcam-runtime-gpu; do
      curl -fsSL "https://pypi.org/simple/$p/" | grep -o '>[^<]*-1\.1\.2-[^<]*\.whl<'
    done
    ```

5. Wait 10 minutes (see [Publish the files](#3-publish-the-files)). Only then
    publish the draft. OctoPrint then offers the version to every stable
    copy. If PyPI does not have exactly this version, the update fails for many
    users. These are all PCs and Macs, each Jetson with a GPU runtime and each
    ARM board of the standard class.
6. Test on boards again ([Test on boards](#4-test-on-boards)).

## 6. The documentation site

[pinozcam.readthedocs.io](https://pinozcam.readthedocs.io/) has two versions.
Read the Docs builds `latest` from `master` and `stable` from the newest tag
without `rc`. After a release, look at the
[list of builds](https://app.readthedocs.org/projects/pinozcam/builds/). Both
builds must pass. An error in `stable` stays until the next version, because the
tag does not change.
