# Headless DXF-to-DWG conversion (GNU LibreDWG)

`oabm.drawings.sheet_dwg` provides a permanent, reproducible DXF-to-DWG
conversion helper and CLI (`oabm-dxf2dwg`) backed by **GNU LibreDWG**
(`dxf2dwg`, `dwgread`, `dwg2dxf`).

## Why GNU LibreDWG (vs. ODA File Converter)

| Option | License | Headless Linux / Docker | Notes |
| --- | --- | --- | --- |
| **GNU LibreDWG** (`dxf2dwg`) | GPLv3 (open source) | Native CLI, zero GUI/X11/Qt deps | Builds cleanly on `amd64` and `arm64`, redistributable in Docker/CI, emits real binary `AC1024`/`AC1027`/`AC1032` DWG files |
| **ODA File Converter** | Proprietary (non-redistributable) | Requires Qt + `xvfb-run` | Higher fidelity on obscure AutoCAD objects, but cannot be bundled in OSS images and has fragile Linux/ARM64 packaging |

Because OfficeAdmin runs headless on Linux (`x86_64` and `arm64`) and produces
bounded DXF geometry (lines, polylines, circles, text, layers), **GNU LibreDWG**
is the cleanest permanent default.

## Container build

```sh
docker build -f docker/libredwg.Dockerfile -t officeadmin-libredwg:0.15.9622 .
```

Convert a DXF directly via Docker:

```sh
docker run --rm -v "$PWD:/work" officeadmin-libredwg:0.15.9622 \
  --as r2010 -y -o /work/out.dwg /work/in.dxf
```

## Python / CLI usage

When `dxf2dwg` (and optionally `dwgread` and `dwg2dxf`) are on `PATH` or in
`$LIBREDWG_BIN_DIR`:

```sh
oabm-dxf2dwg input.dxf -o output.dwg --version AC1024 --manifest output.dwg.json
```

```python
from oabm.drawings.sheet_dwg import dxf_file_to_dwg, verify_dwg_bytes

dwg_path, artifact = dxf_file_to_dwg("input.dxf", "output.dwg", version="AC1024")
assert verify_dwg_bytes(artifact.dwg, expected_version="AC1024") == "AC1024"
```

## Verification contract

Every conversion enforces:

1. Non-empty binary output.
2. Valid ASCII DWG header magic (`AC1015`, `AC1018`, `AC1021`, `AC1024`,
   `AC1027`, or `AC1032`) matching the requested target version.
3. Optional (on by default) `dwgread` parse check and `dwg2dxf` round-trip check
   when those binaries are installed alongside `dxf2dwg`.
4. SHA-256 digests of both the source DXF and generated DWG in the JSON
   companion manifest.

This module is strictly a format-conversion wrapper over derived DXF output. It
does not modify canonical models or claim engineering/permit approval.
