# Third-Party Notices

SkyNet itself is licensed under the MIT License (`LICENSE`). The `skynet` Arch
package ships locked Rust binaries, a private Python runtime under
`/usr/lib/skynet/agent/`, and Wayland protocol XML notices. Exact locked
versions are recorded in `Cargo.lock` and `uv.lock` in this directory.

## Rust workspace dependencies (`Cargo.lock`, 152 external crates)

All external crates declare permissive licenses (`MIT`, `Apache-2.0`,
`BSL-1.0`, `Unlicense`, `Zlib`, `Unicode-3.0`, or `Apache-2.0 WITH LLVM-exception`),
except `r-efi 6.0.0`, which is multi-licensed `MIT OR Apache-2.0 OR LGPL-2.1-or-later`.
No crate is missing license metadata.

## Bundled Python runtime (`uv.lock`)

Most bundled wheels include their own license files under
`/usr/lib/skynet/agent/*.dist-info/licenses/`. Notable licenses:

- **MPL-2.0:** `certifi 2026.11.20`, `tqdm 4.70.2` (`MPL-2.0 AND MIT`).
- **MIT-CMU:** `pillow 13.0.0`.
- **PSF-2.0:** `typing_extensions 4.16.0`.
- **Apache-2.0 / MIT / BSD-3-Clause / 0BSD / Zlib / CC0-1.0:** remaining runtime wheels
  (including `skynet-agent 0.1.0` `MIT`, `numpy 2.5.5`, `pydantic 2.14.4`, `httpx 0.29.0`,
  `faster-whisper 1.2.1`, `huggingface_hub 2.8.0`, `sherpa-onnx 2.0.4` and
  `sherpa-onnx-core 2.0.4` under `Apache-2.0`).
- **Upstream wheels omitting embedded `licenses/` directories:** `ctranslate2 4.9.4` (`MIT`),
  `onnxruntime 1.32.0` (`MIT`), `tokenizers 0.23.3` (`Apache-2.0`).

### Important notice for `av 19.1.0` (`av.libs/`)

The binary `av 19.1.0` manylinux wheel installed by `faster-whisper` bundles
native codec libraries under `/usr/lib/skynet/agent/av.libs/`, including:

- FFmpeg libraries (`libavcodec`, `libavdevice`, `libavfilter`, `libavformat`,
  `libavutil`, `libswresample`, `libswscale`) built with `--enable-version3` (`LGPL-3.0`).
- `libx264` and `libx265` (the `libx265` binary embeds GPL notices), plus
  `libgnutls`, `libgmp`, `libnettle`, `libhogweed`, `libopus`, `libvpx`, `libdav1d`,
  `libSvtAv1Enc`, and supporting libraries.

PyAV's own `LICENSE.txt` covers only the Python bindings (`BSD-3-Clause`). If you
redistribute the built `skynet` binary package, review the license obligations of
the bundled `av.libs/` libraries (source-offer/notice obligations for LGPL/GPL
codecs) alongside SkyNet's MIT license.

## Wayland protocol XMLs

Notices for vendored protocol definitions live alongside this file:
`LICENSE-hyprland-protocols.txt` and `LICENSE-wayland-rs.txt`.

## Separately downloaded model weights (not included in package)

- `config/models.lock`: `gui-owl-1.5-4b-instruct` (`MIT`),
  `jedi-3b-1080p` (`Apache-2.0`), `qwen3-vl-4b-instruct` (`Apache-2.0`),
  runtime `llama.cpp` (`MIT`, user-built separately).
- `config/voice.lock`: `faster-whisper-base.en` (`MIT`).
- `config/voice.lock`: `streaming-zipformer-en-2023-06-26` (`Apache-2.0`).
