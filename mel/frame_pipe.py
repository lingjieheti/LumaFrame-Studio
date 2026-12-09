"""Feed an existing FFmpeg converter to NVEncC through LumaFrame's buffered Windows pipe."""
from contextlib import ExitStack
import subprocess

from rtx_backend import _frame_pipe


def run_pair(decoder_argv, encoder_argv):
    with ExitStack() as stack:
        reader, writer = _frame_pipe(stack)
        encoder = stack.enter_context(subprocess.Popen(encoder_argv, stdin=reader))
        reader.close()
        try:
            decoder = stack.enter_context(subprocess.Popen(decoder_argv, stdout=writer))
        finally:
            writer.close()
        decode_status = decoder.wait()
        encode_status = encoder.wait()
    if decode_status or encode_status:
        raise RuntimeError(f"Picture conversion failed: decoder={decode_status}, encoder={encode_status}")
