# Native runtime CI

The workflows in `.github/workflows` build the native programs from the
checked-out source. They add models that are pinned by SHA-256 and check the
Wheels. They keep the Wheels as an Actions artifact for one day.

| Workflow | Build host | Wheels |
| --- | --- | --- |
| `build-x86-runtime.yml` | x86-64 | x86-64 CPU |
| `build-armhf-runtime.yml` | x86-64, cross-build; checks under QEMU | ARM 32-bit CPU, one per board class |
| `build-gpu-aarch64-runtime.yml` | ARM64 | ARM 64-bit CPU, one per board class; AArch64 Vulkan |
| `build-gpu-x86-runtime.yml` | x86-64 | x86-64 Vulkan |
| `build-macos-runtime.yml` | Apple silicon | macOS ([details](macos-runtime.md)) |
| `build-rockchip-runtime.yml` | ARM64 for the CPU fallback; x86-64, cross-build in a pinned Ubuntu 20.04 container for the NPU program | RK3566, RK3576, RK3588: one program, three models |
| `build-a733-runtime.yml` | ARM64, pinned Ubuntu 20.04 container | A733 ([details](a733-ci.md)) |
| `build-t527-runtime.yml` | ARM64, pinned Ubuntu 20.04 container | T527 |
| `build-rdkx5-runtime.yml` | ARM64, Ubuntu 22.04 container | RDK X5 |

You can start each workflow by hand. Always use `--ref`: without it GitHub builds
the default branch. `build-runtime-release.yml` calls all nine and checks the 19
Wheels together. After a tag it also makes the draft release
([Releasing](releasing.md)). For the board classes see
[How a runtime is chosen](runtime-install-pipeline.md#the-runtimes).

## Models (`src/runtime/models.json`)

[`src/runtime/models.json`](../../src/runtime/models.json) lists the files that the
Wheel of each target ships: the model, its canvas and its SHA-256.
`src/runtime/models.py fetch` downloads them and checks each digest. The packagers
and `verify_runtime_wheel.py` check it again. A missing file or a wrong digest
stops the build. There are three sources, and none replaces another:

- **Hugging Face** is the default and the only source of a release. The builds take
  the commit `hf_revision` in `models.json`. An entry with `"hf_uploaded": false`
  is not there yet and stops the build. After an upload, change `models.json` in
  one commit. Set `hf_uploaded` for the new files, and set `hf_revision` to the new
  commit on Hugging Face. The files to upload are in
  `tools/model_export/hf_upload_manifest.json` of the development repository.
- **A release of the same repository** is only for the development repository, when
  the run names it. It holds the files under their names in `models.json`. A run
  with such a release makes no draft release. This command starts one:

  ```bash
  gh workflow run build-runtime-release.yml --ref BRANCH \
    -f version=1.1.2rc1 -f models_release=ci-models-20261227
  ```

- **A local folder** is for local builds, with `PINOZCAM_LOCAL_MODELS`
  ([`src/README.md`](../../src/README.md#local-builds)). CI refuses it.

Each Wheel ships exactly one CPU model, `nozcam-cpu.pte`. The two ARM CPU
workflows build one program and package it once per board class. They compare the
models of the same network: the standard one with `_a72`, and `_a53` with
`_lowmem`. The output must be the same byte for byte. The `wino8` model of the
`sdot` class is not bit-exact. It has its own profile in the picture check.

## The picture check (`src/runtime/frames34.py`)

A smoke test proves that a program runs a model. This check proves that it finds
the same failures as on the boards. It starts a CPU program as the plugin does and
runs the model over pictures.

- `frames34.json` lists the model digests that were checked on boards. It also
  lists the pictures that must alarm at each score.
- `frames34_reference.json` holds the scores, boxes and areas. A result must match
  them within a small tolerance for float differences between CPUs.

There are two sets of pictures:

- **CI** uses `--public`: five JPEG pictures of `assets/images`, three with a
  failure. Every CPU program runs them, also the fallback in the GPU, NPU and
  macOS Wheels.
- **The 34 calibration frames** are private print photos. They are in no
  repository and on no server, so CI cannot use them. The maintainer runs them on
  the finished Wheels before a release:

  ```bash
  export PINOZCAM_LOCAL_FRAMES=/path/to/the/archives
  python3 src/runtime/frames34.py fetch --dest frames
  python3 src/runtime/frames34.py run --frames frames \
    --daemon D --model M --out r.json
  python3 src/runtime/frames34.py check r.json
  ```

A model without a listed digest cannot pass. First check a new model with the 34
frames on boards. Then add its digest and a reference for both sets
(`frames34.py reference`, with `--public` for the second). The CoreML model has no
profile and gets only the smoke test.

## The camera's JPEG

Every program decodes the camera's JPEG itself with the static kit from
`src/pzcrop`. The build scripts stop without the kit. The x86-64 builds need
`nasm` for it.

Some steps need tools that only the development repository has: the comparison of
the result with Pillow, and the C++ tests. The public repository uses the same
workflow files and skips these steps. In the `gateway-ts` job it skips only the
tests. It always builds the two generated gateway files again and compares them.

The NPU programs need their board for the comparison. [NPU boards](../native-npu.md)
shows what was tested.

## Libraries of the vendors

The builds link the NPU programs against public files of the vendors. Each file is
pinned:

| Target | Source | Pinned by |
| --- | --- | --- |
| RK3566, RK3576, RK3588 | [`airockchip/rknn-toolkit2`](https://github.com/airockchip/rknn-toolkit2), Rockchip's own repository | tag and commit, in `src/rockchip/bootstrap_ci.sh` |
| A733, T527 | [`ZIFENG278/ai-sdk`](https://github.com/ZIFENG278/ai-sdk), which Radxa's documentation uses | commit; for the A733 also the SHA-256 of each file |
| RDK X5 | `hobot-dnn` and `hobot-multimedia` from D-Robotics' package archive | file name and SHA-256 |

No Wheel contains these libraries. The program uses the libraries of the board,
because they must fit its kernel driver. The builds also make sure that the program
records no library folder of the build machine. A program with such a folder works
in CI and fails on every board.

## What CI does not prove

CI stops at a wrong architecture, an executable stack, an unexpected library, a
too new glibc, a changed model and a wrong Wheel content. It runs the CPU
programs. It runs the Vulkan programs on a software driver (Mesa lavapipe).

GitHub's machines have no NPU and no GPU. Before a release, run the same Wheel on
the boards ([Releasing](releasing.md#4-test-on-boards)).

## Limits of GitHub

- **Storage in the development repository.** GitHub counts the artifacts of a
  private repository against the monthly storage of the account, by size and hour.
  The free plan has 500 MB, which is 372 GB-hours a month. A full build uses about
  24 of them, because it stores every file once and for one day. If the storage
  is full, uploads fail with "Artifact storage quota has been hit" until the next
  month. In a public repository artifacts are free, and the bundle of a tag
  stays there for 30 days.
- **Ubuntu 22.04.** GitHub removes these runners on 2027-04-17. Jobs on them fail
  for a day on 2027-03-23, 03-30, 04-06 and 04-13. Before that, move the jobs into
  an Ubuntu 22.04 container: the Vulkan Wheels need its glibc 2.35.
