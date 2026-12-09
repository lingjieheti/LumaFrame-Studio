# SPDX-License-Identifier: GPL-3.0-only
"""Build or verify the standalone Windows x64 HDR light measurement helper."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.request import Request, urlopen


from light_gpu import build_gpu

HERE = Path(__file__).resolve().parent
SRC = HERE / "light_native.c"
PACKAGE = "ffmpeg-8.1-full_build-shared"
URL = f"https://github.com/GyanD/codexffmpeg/releases/download/8.1/{PACKAGE}.7z"
ARCHIVE_SHA256 = "e57f02cea8b22b7ff81fb0b2ec9f6d7edb6144e84e3c0026cea0fe6dfb28e03d"
GPL_SHA256 = "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903"
DLLS = {
    "avcodec-62.dll": "ae026c3a7109f641a3da0ec22a1ba0ed0b31eb1120258e95288bc1d04f3ec445",
    "avfilter-11.dll": "0af186b8a600a1a75ff2201b41edae88b8d49650b871fcb619077d2df6bc5acb",
    "avformat-62.dll": "188e9272fbb48c08c74d9be27d4682dc0b47338645c8286ba4501dd6032b4427",
    "avutil-60.dll": "6c9948e475319c71dbd849618f4fc30189052d3cdf6c6d65812301f8e9b4cff0",
    "swresample-6.dll": "f9e2021e32915432b109a1e0625290bff6f81248165856d952a5f50646530440",
    "swscale-9.dll": "8f657c4ea22a6ccb870a5e4db266f690181100253d8be99c024ea85a6442de64",
}
EXE = "light_native.exe"
GPU = "light_gpu.exe"
MANIFEST = "build.json"
FLAGS = ["-std=c11", "-O3", "-march=x86-64", "-ffp-contract=off", "-municode", "-static-libgcc",
         "-s", "-Wl,--no-insert-timestamp"]


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require(test, reason):
    if not test:
        raise ValueError(reason)


def check_file(path, expected):
    require(path.is_file() and not path.is_symlink() and sha(path) == expected, f"SHA-256 mismatch: {path}")


def archive(args):
    if args.archive:
        path = args.archive.resolve(strict=True)
    else:
        cache = (args.cache or args.dest / ".tools-cache").resolve()
        cache.mkdir(parents=True, exist_ok=True)
        path = cache / f"{ARCHIVE_SHA256[:12]}-{PACKAGE}.7z"
        if not path.exists():
            with tempfile.TemporaryDirectory(dir=cache) as td:
                tmp = Path(td) / "download.7z"
                request = Request(URL, headers={"User-Agent": "LumaFrameStudio-light-builder"})
                print(f"Downloading {URL}", flush=True)
                with urlopen(request, timeout=120) as response, tmp.open("xb") as output:
                    shutil.copyfileobj(response, output, 1024 * 1024)
                check_file(tmp, ARCHIVE_SHA256)
                os.replace(tmp, path)
    check_file(path, ARCHIVE_SHA256)
    return path


def compiler(option):
    if option:
        exe = shutil.which(option)
        require(exe, f"GCC not found: {option}")
    else:
        paths = [Path(p) / "gcc.exe" for p in os.get_exec_path() if (Path(p) / "gcc.exe").is_file()]
        require(paths, "Install WinLibs x64 UCRT GCC or specify --gcc.")
        exe = next((p for p in paths if "winlibs" in str(p).lower()), paths[0])
    target = subprocess.check_output([exe, "-dumpmachine"], text=True).strip()
    require(target == "x86_64-w64-mingw32", f"Requires x64 MinGW-w64 GCC, got {target}")
    return str(exe)


def inputs():
    return {"gpu_sources": {p.name: sha(p) for p in sorted(build_gpu.HERE.iterdir()) if p.is_file()},
            "source_sha256": sha(SRC), "build_script_sha256": sha(Path(__file__)),
            "archive_sha256": ARCHIVE_SHA256, "dll_sha256": DLLS, "flags": FLAGS}


def verify(folder):
    expected = {EXE, GPU, MANIFEST, *DLLS}
    require({p.name for p in folder.iterdir()} == expected, f"Unexpected or incomplete light runtime: {folder}")
    data = json.loads((folder / MANIFEST).read_bytes())
    require(data["inputs"] == inputs(), "Source, settings or dependencies changed. Rebuild the light helper.")
    for name, checksum in DLLS.items():
        check_file(folder / name, checksum)
    check_file(folder / EXE, data["exe_sha256"])
    check_file(folder / GPU, data["gpu_sha256"])
    result = subprocess.run([folder / EXE, "--check-cpu"], capture_output=True)
    require(result.returncode in (0, 4), f"Unable to start the light helper, status {result.returncode}")
    print(f"Verified {folder / EXE}: {data['exe_sha256']}, CPU status {result.returncode}")


def build(args, folder):
    seven = args.seven_zip or shutil.which("7z") or str(Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
                                                       / "7-Zip" / "7z.exe")
    require(shutil.which(seven) or Path(seven).is_file(), "Install 7-Zip or specify --seven-zip.")
    gcc = compiler(args.gcc)
    package = archive(args)
    folder.parent.mkdir(parents=True, exist_ok=True)
    if folder.exists():
        require(not folder.is_symlink() and not folder.is_junction() and
                all(p.name in {EXE, GPU, MANIFEST, *DLLS} and p.is_file() and not p.is_symlink()
                    for p in folder.iterdir()), f"Unexpected files in {folder}, refusing to overwrite")
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".light-build-") as td:
        work = Path(td)
        upstream = work / PACKAGE
        stage = work / "runtime"
        stage.mkdir()
        members = ["LICENSE", "include", "lib", *(f"bin/{name}" for name in DLLS)]
        subprocess.run([seven, "x", "-y", "-bso0", f"-o{work}", package,
                        *(str(Path(PACKAGE) / member) for member in members)], check=True)
        check_file(upstream / "LICENSE", GPL_SHA256)
        for name, checksum in DLLS.items():
            src = upstream / "bin" / name
            check_file(src, checksum)
            os.replace(src, stage / name)
        subprocess.run([gcc, *FLAGS, "-I", upstream / "include", "-L", upstream / "lib",
                        SRC, "-o", stage / EXE, "-lavformat", "-lavcodec", "-lavfilter", "-lavutil", "-lm"],
                       check=True)
        build_gpu.build(gcc, FLAGS, upstream, work, stage / GPU)
        version = subprocess.check_output([gcc, "--version"], text=True).splitlines()[0]
        metadata = {"inputs": inputs(), "compiler": version, "exe_sha256": sha(stage / EXE), "gpu_sha256": sha(stage / GPU)}
        (stage / MANIFEST).write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        verify(stage)
        folder.mkdir(exist_ok=True)
        for name in [*DLLS, EXE, GPU, MANIFEST]:
            candidate, target = stage / name, folder / name
            if not target.is_file() or sha(target) != sha(candidate):
                os.replace(candidate, target)
    verify(folder)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--verify", action="store_true", help="Verify existing helper and dependencies without downloads")
    group.add_argument("--ensure", action="store_true", help="Build only if the helper has not been built yet")
    parser.add_argument("--archive", type=Path, help="Local copy of the pinned upstream shared 7z archive")
    parser.add_argument("--cache", type=Path, help="Download cache (defaults to .tools-cache under --dest)")
    parser.add_argument("--dest", type=Path, default=HERE.parent, help="Root receiving bin/light")
    parser.add_argument("--gcc", help="Absolute path to WinLibs x86_64 GCC")
    parser.add_argument("--seven-zip", help="Path to 7z.exe")
    parser.add_argument("--check-ptx", type=Path, metavar="NVRTC_DLL", help="Recompile the CUDA source and compare shipped PTX")
    args = parser.parse_args()
    if args.check_ptx:
        rebuilt = build_gpu.generate_ptx(args.check_ptx)
        require(rebuilt.decode("ascii").splitlines() == (build_gpu.HERE / "kernels.ptx").read_text("ascii").splitlines(), "NVRTC output differs")
        print("Recompiled PTX is identical.")
        return
    folder = args.dest.resolve() / "bin" / "light"
    if args.verify or (args.ensure and (folder / MANIFEST).exists()):
        verify(folder)
    else:
        build(args, folder)


if __name__ == "__main__":
    main()
