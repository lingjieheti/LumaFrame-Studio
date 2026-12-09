# SPDX-License-Identifier: GPL-3.0-only
"""Build the CUDA light executable from audited PTX (installation needs no CUDA SDK)."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess

from .tables import header


HERE = Path(__file__).resolve().parent
DEVICE_FILES = ("reconstruct.cu", "recon_matrix.cuh", "unpack.cu", "reduce.cu")


def device_source():
    geom = (HERE / "reconstruct.cu").read_text("ascii").replace(
        '#include "recon_matrix.cuh"', (HERE / "recon_matrix.cuh").read_text("ascii"))
    return "\n".join((geom, *( (HERE / name).read_text("ascii") for name in ("unpack.cu","reduce.cu") ))).encode("ascii")


def generate_ptx(nvrtc):
    """Explicit developer operation using NVRTC 12.8.93, without redistributing the compiler."""
    with os.add_dll_directory(str(nvrtc.resolve().parent)):
        builtins = ctypes.WinDLL(str(nvrtc.resolve().with_name("nvrtc-builtins64_128.dll")))
        api = ctypes.WinDLL(str(nvrtc.resolve()))
        program = ctypes.c_void_p()
        def check(value):
            if value:
                raise RuntimeError(f"NVRTC returned {value}")
        check(api.nvrtcCreateProgram(ctypes.byref(program), device_source(), b"reduce.cu", 0, None, None))
        try:
            options = [b"--gpu-architecture=compute_86", b"--std=c++17", b"--fmad=false", b"--ftz=false"]
            values = (ctypes.c_char_p * len(options))(*options)
            if api.nvrtcCompileProgram(program, len(options), values):
                length = ctypes.c_size_t()
                check(api.nvrtcGetProgramLogSize(program,ctypes.byref(length)))
                log = ctypes.create_string_buffer(length.value)
                check(api.nvrtcGetProgramLog(program,log))
                raise ValueError(log.value.decode("utf-8","replace"))
            length = ctypes.c_size_t()
            check(api.nvrtcGetPTXSize(program,ctypes.byref(length)))
            result = ctypes.create_string_buffer(length.value)
            check(api.nvrtcGetPTX(program,result))
            return result.value
        finally:
            api.nvrtcDestroyProgram(ctypes.byref(program))


def build(gcc, flags, sdk, work, output):
    header(work / "recon_tables.h")
    instructions = (HERE / "kernels.ptx").read_text("ascii")
    (work / "reduce_ptx.h").write_text("static const char reduction_ptx[]=\n" +
        "\n".join(json.dumps(line) for line in instructions.splitlines(keepends=True)) + ";\n",encoding="ascii")
    expected = json.loads((HERE / "device.json").read_text("ascii"))
    digest = lambda b: hashlib.sha256(b).hexdigest()
    if expected != {"device_source":digest(device_source()),"ptx":digest(instructions.encode("ascii"))}:
        raise ValueError("GPU device source/PTX manifest mismatch")
    subprocess.run([gcc,*flags,"-I",work,"-I",sdk/"include","-L",sdk/"lib",HERE/"light_gpu.c","-o",output,
                    "-lavformat","-lavcodec","-lavfilter","-lavutil","-lm"],check=True)
