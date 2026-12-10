import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from mel import layers


class TestMelRpu(unittest.TestCase):
    def test_extract_reads_the_base_once_and_edits_the_extracted_rpu(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            base, original, output = (folder / name for name in ("base.mkv", "original.rpu", "mel.rpu"))
            calls = []

            def invoke(args):
                calls.append(args)
                if args[1] == "extract-rpu":
                    self.assertEqual(args, [layers.DT, "extract-rpu", base, "-o", original])
                    original.write_bytes(b"extracted")
                else:
                    self.assertEqual(args[:4], [layers.DT, "editor", "-i", original])
                    self.assertEqual(original.read_bytes(), b"extracted")
                    self.assertEqual(args[4], "-j")
                    self.assertEqual(json.loads(args[5].read_bytes()), {"mode": 1})
                    self.assertEqual(args[6:], ["-o", output])

            with patch.object(layers, "run", side_effect=invoke):
                layers.extract_mel_rpu(base, original, output)
            self.assertEqual(len(calls), 2)
            self.assertFalse(calls[1][5].exists())

    def test_failed_extraction_never_starts_editor(self):
        with tempfile.TemporaryDirectory() as td, patch.object(layers, "run", side_effect=RuntimeError("bad RPU")) as run:
            root = Path(td)
            with self.assertRaisesRegex(RuntimeError, "bad RPU"):
                layers.extract_mel_rpu(root / "input", root / "original", root / "mel")
            self.assertEqual(run.call_count, 1)

    def test_native_mode1_matches_old_extraction_and_roundtrips(self):
        tool = layers.DT if layers.DT.is_file() else shutil.which("dovi_tool")
        ffmpeg = layers.FF if layers.FF.is_file() else shutil.which("ffmpeg")
        if not tool or not ffmpeg:
            self.skipTest("Native dovi_tool and FFmpeg are required for the synthetic stream test")
        with tempfile.TemporaryDirectory() as td, patch.object(layers, "DT", tool):
            folder = Path(td)
            picture = folder / "picture.hevc"
            layers.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=gray:size=64x64:rate=24",
                        "-frames:v", "4", "-pix_fmt", "yuv420p10le", "-c:v", "libx265",
                        "-threads", "1", "-x265-params", "pools=none:frame-threads=1:keyint=4", picture])
            for cm_version in ("V29", "V40"):
                with self.subTest(cm_version=cm_version):
                    work = folder / cm_version
                    work.mkdir()
                    blocks = [{"Level1": {"min_pq": 1, "avg_pq": 400, "max_pq": 1400}}]
                    if cm_version == "V40":
                        blocks.append({"Level8": {"length": 10, "target_display_index": 1,
                                      "trim_slope": 1950, "trim_offset": 2048, "trim_power": 2020,
                                      "trim_chroma_weight": 2048, "trim_saturation_gain": 2000, "ms_weight": 2048}})
                    cfg = {"cm_version": cm_version, "profile": "8.1", "length": 4,
                           "shots": [{"start": 0, "duration": 4, "metadata_blocks": blocks}]}
                    config = work / "config.json"
                    config.write_text(json.dumps(cfg), encoding="ascii")
                    rpu, source, original, mel, reference, converted, reverse = [work / name for name in
                        ("source.rpu", "source.hevc", "original.rpu", "mel.rpu", "reference.rpu", "mel.hevc", "reverse.rpu")]
                    layers.run([tool, "generate", "-j", config, "-o", rpu])
                    layers.run([tool, "inject-rpu", picture, "-r", rpu, "-o", source])
                    layers.run([tool, "-m", "1", "extract-rpu", source, "-o", reference])
                    layers.extract_mel_rpu(source, original, mel)
                    self.assertEqual(mel.read_bytes(), reference.read_bytes())
                    self.assertEqual(original.read_bytes(), rpu.read_bytes())
                    layers.run([tool, "inject-rpu", picture, "-r", mel, "-o", converted])
                    layers.run([tool, "-m", "2", "extract-rpu", converted, "-o", reverse])
                    self.assertEqual(reverse.read_bytes(), rpu.read_bytes())
                    report = work / "frames.json"
                    layers.run([tool, "export", "-i", mel, "-d", f"all={report}"])
                    frames = json.loads(report.read_bytes())
                    self.assertEqual(len(frames), 4)
                    if cm_version == "V40":
                        for frame in frames:
                            metadata = frame["vdr_dm_data"]["cmv40_metadata"]["ext_metadata_blocks"]
                            self.assertIn(blocks[1], metadata)
