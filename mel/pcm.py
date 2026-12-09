"""Compare packed linear PCM in its native sample representation and native packet clock."""
from array import array
from dataclasses import dataclass, field
from fractions import Fraction
from math import lcm
from pathlib import Path
import re
import subprocess


_PACKED = re.compile(r"pcm_(?:[su]8|[su](?:16|24|32|64)(?:le|be)|f(?:32|64)(?:le|be))\Z")


def eligible(track):
    return track.get("codec_type") == "audio" and bool(_PACKED.fullmatch(track.get("codec_name", "")))


def identity(path):
    stat = Path(path).stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@dataclass
class Track:
    codec: str
    rate: int
    channels: int
    layout: str
    storage_bits: int
    valid_bits: int
    clock: Fraction
    positions: array = field(default_factory=lambda: array("q"))
    timestamps: array = field(default_factory=lambda: array("q"))
    decode_times: array = field(default_factory=lambda: array("q"))
    trims: list = field(default_factory=list)
    samples: int = 0
    digest: str = ""
    pending_tail: tuple | None = None
    inferred_tail: dict | None = None
    audio_ordinal: int | None = None
    last_pos: int | None = None

    @classmethod
    def from_stream(cls, stream, audio_ordinal=None):
        codec = stream["codec_name"]
        bits = int(re.search(r"\d+", codec)[0])
        raw = int(stream.get("bits_per_raw_sample") or 0)
        coded = int(stream.get("bits_per_sample") or bits)
        result = cls(codec, int(stream["sample_rate"]), int(stream["channels"]),
                     stream.get("channel_layout") or "unknown", bits, raw or coded,
                     Fraction(stream["time_base"]), audio_ordinal=audio_ordinal)
        if not (result.rate > 0 and result.channels > 0 and result.clock > 0
                and 0 < result.valid_bits <= coded <= bits):
            raise ValueError("Invalid PCM format or time base")
        return result

    def add(self, packet):
        if self.pending_tail is not None:
            raise ValueError("Interior PCM packet duration disagrees with its sample count")
        pts, dts = packet.get("pts", "N/A"), packet.get("dts", "N/A")
        if pts == dts == "N/A" or "C" in packet.get("flags", ""):
            raise ValueError("PCM packet is corrupt or has no recoverable sample time")
        # Plain PCM has no decoding reordering. If only one native clock is
        # recorded it defines the sample time. Preserve both when both exist.
        pts, dts = int(dts if pts == "N/A" else pts), int(pts if dts == "N/A" else dts)
        count, remainder = divmod(int(packet["size"]), self.channels * (self.storage_bits // 8))
        if count <= 0 or remainder:
            raise ValueError("PCM packet does not contain complete interleaved samples")
        if "D" in packet.get("flags", ""):
            self.trims.append(("discard_packet", self.samples, self.samples + count, 0))
        if "side_data_type" in packet:
            if packet["side_data_type"] != "Skip Samples":
                raise ValueError(f"Unverified PCM packet side data: {packet['side_data_type']}")
            if any(k not in packet for k in ("skip_samples", "discard_padding", "skip_reason", "discard_reason")):
                raise ValueError("Incomplete PCM skip/discard sample evidence")
            skip, discard = int(packet["skip_samples"]), int(packet["discard_padding"])
            if skip < 0 or not 0 <= discard <= count:
                raise ValueError("Invalid PCM skip/discard sample range")
            if skip:
                self.trims.append(("skip", self.samples, self.samples + skip, int(packet["skip_reason"])))
            if discard:
                end = self.samples + count
                self.trims.append(("padding", end - discard, end, int(packet["discard_reason"])))
        if packet.get("duration", "N/A") != "N/A":
            ticks = int(packet["duration"])
            # Packet durations can be truncated to the container tick. If a duration is
            # representable exactly, changing it by one tick must fail.
            tick = self.clock.numerator * self.rate
            if ticks < 0:
                raise ValueError("Invalid negative PCM duration")
            if abs(ticks * tick - count * self.clock.denominator) >= tick:
                # A partial last SimpleBlock may inherit the full frame's DefaultDuration.
                # Defer only this possible short tail; another packet immediately rejects it.
                if (not self.positions or packet.get("pos", "N/A") == "N/A"
                        or count >= self.samples - self.positions[-1]):
                    raise ValueError("PCM packet duration disagrees with its sample count")
                self.pending_tail = (int(packet["pos"]), int(packet["size"]), count, ticks,
                                     self.samples - self.positions[-1], self.last_pos)
        self.positions.append(self.samples)
        self.timestamps.append(pts)
        self.decode_times.append(dts)
        self.samples += count
        self.last_pos = None if packet.get("pos", "N/A") == "N/A" else int(packet["pos"])

    def finish(self, path):
        if self.pending_tail is None:
            return
        pos, size, count, ticks, previous, previous_pos = self.pending_tail
        # Import the structural reader only for a genuinely discrepant terminal packet.
        if __package__:
            from .pcm_tail import default_duration
        else:
            from pcm_tail import default_duration
        ns = default_duration(Path(path), pos, previous_pos, size, self.codec, self.audio_ordinal,
                              self.timestamps[-1] * self.clock)
        if (abs(ns * self.rate - previous * 1_000_000_000) > self.rate
                or ticks != (ns * self.clock.denominator) // (1_000_000_000 * self.clock.numerator)):
            raise ValueError("PCM tail duration is not the preceding full block's Matroska default")
        self.inferred_tail = dict(samples=count, default_ns=ns, packet_duration_ticks=ticks)
        self.pending_tail = None


def _run(command, receive):
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        try:
            for line in process.stdout:
                receive(line.strip())
            if process.wait():
                raise ValueError(f"{Path(command[0]).name} could not read PCM evidence")
        finally:
            if process.poll() is None:
                process.kill()
            process.stdout.close()


def read(path, streams, ffmpeg, runner=None):
    """Hash all selected PCM tracks once, with no decode/filter/sample-width conversion."""
    audio = (s for s in streams if s["codec_type"] == "audio")
    tracks = {s["index"]: Track.from_stream(s, i) for i, s in enumerate(audio) if eligible(s)}
    if not tracks:
        return None
    original = identity(path)
    def run(command, receive):
        if runner is None:
            _run(command, receive)
        else:
            runner(command, receive, collect=False)

    def packet(line):
        if not line:
            return
        if not line.startswith("stream_index="):
            raise ValueError(f"Unable to read native PCM timestamps: {line[:180]}")
        pairs = [part.split("=", 1) for part in line.split("|") if "=" in part]
        # FFprobe 8.1 qualifies nested keys as "side_datum/skip_samples:discard_padding".
        # Prior versions emit the same keys unqualified under a side_data section.
        fields = {key.rsplit(":", 1)[-1]: value for key, value in pairs}
        track = tracks.get(int(fields["stream_index"]))
        if track is not None:
            if len(fields) != len(pairs):
                raise ValueError("Multiple PCM side-data entries cannot be verified")
            if any(key.startswith("side_") for key, _ in pairs) and "side_data_type" not in fields:
                raise ValueError("Unrecognized native PCM side-data record")
            track.add(fields)

    ffmpeg = Path(ffmpeg)
    probe = ffmpeg.with_name("ffprobe" + ffmpeg.suffix)
    # Native integer timestamps avoid muxer changes to nonmonotonic or negative input PTS.
    # This reads only packet headers/sizes, with no payload dump or secondary payload hash.
    selection = str(next(iter(tracks))) if len(tracks) == 1 else "a"
    run([str(probe), "-v", "error", "-select_streams", selection, "-show_packets", "-show_entries",
         "packet=stream_index,pts,dts,duration,size,pos,flags:"
         "packet_side_data=side_data_type,skip_samples,discard_padding,skip_reason,discard_reason",
         "-of", "compact=p=0:nk=0", str(path)], packet)
    if any(not track.samples for track in tracks.values()):
        raise ValueError("PCM track has no sample or timestamp evidence")
    for track in tracks.values():
        track.finish(path)
    if any(end > track.samples for track in tracks.values() for _, _, end, _ in track.trims):
        raise ValueError("PCM skip samples extend past the end of the track")
    ordered = list(tracks.values())
    hashed_packets = [0] * len(ordered)
    def hashed(line):
        if not line or line.startswith("#"):
            return
        # tee delivers the very same packet to both muxers. Check every number
        # of bytes that reached the hash against native packet evidence as well.
        if "SHA256=" not in line:
            fields = line.split(",", 5)
            if len(fields) != 6 or not fields[0].strip().isdigit():
                raise ValueError(f"Invalid PCM hash packet evidence: {line[:180]}")
            index = int(fields[0])
            track = ordered[index]
            pos = hashed_packets[index]
            if pos >= len(track.positions):
                raise ValueError("Additional PCM packet supplied to sample hash")
            end = track.positions[pos+1] if pos+1 < len(track.positions) else track.samples
            if int(fields[4]) != (end - track.positions[pos]) * track.channels * (track.storage_bits // 8):
                raise ValueError("PCM hash input packet size changed")
            hashed_packets[index] += 1
            return
        match = re.fullmatch(r"(\d+),a,SHA256=([a-fA-F0-9]{64})", line)
        if not match or int(match[1]) >= len(ordered) or ordered[int(match[1])].digest:
            raise ValueError(f"Invalid PCM sample hash result: {line[:180]}")
        ordered[int(match[1])].digest = match[2].lower()

    maps = [v for index in tracks for v in ("-map", f"0:{index}")]
    run([str(ffmpeg), "-v", "error", "-xerror", "-nostdin", "-copyts", "-i", str(path),
         *maps, "-c", "copy", "-f", "tee", "[f=streamhash:hash=sha256]pipe:1|[f=framecrc]pipe:1"], hashed)
    if (not all(track.digest and count == len(track.positions) for track, count in zip(ordered, hashed_packets))
            or identity(path) != original):
        raise ValueError("PCM sample proof missing or source changed during verification")
    return original, tracks


def compare(a, b):
    if a.pending_tail is not None or b.pending_tail is not None:
        raise ValueError("Unverified terminal PCM duration")
    for key in ("codec", "rate", "channels", "layout", "storage_bits", "valid_bits"):
        if getattr(a, key) != getattr(b, key):
            raise ValueError(f"PCM {key} changed")
    if not a.digest or a.digest != b.digest or a.samples != b.samples or not a.samples:
        raise ValueError("PCM sample content, order or count changed")
    if a.trims != b.trims:
        raise ValueError("PCM sample trimming or padding changed")
    scale = lcm(a.rate, a.clock.denominator, b.clock.denominator)
    sample = scale // a.rate
    tick_a = scale * a.clock.numerator // a.clock.denominator
    tick_b = scale * b.clock.numerator // b.clock.denominator
    # A clock that can represent every sample needs no rounding allowance.
    twice_limit = (tick_a if sample % tick_a else 0) + (tick_b if sample % tick_b else 0)
    clocks = ((a.timestamps, b.timestamps), (a.decode_times, b.decode_times))
    for first, second in clocks:
        start_a, start_b = first[0] * tick_a, second[0] * tick_b
        if (start_a % tick_b == 0 and start_a != start_b) or 2 * abs(start_a - start_b) > tick_b:
            raise ValueError("PCM starting presentation or decode time changed")
    # Between packet boundaries each track advances exactly one sample at a time.
    # Both piecewise clocks must therefore agree at the union of their boundaries.
    i = j = max_delta = 0
    while i < len(a.positions) and j < len(b.positions):
        pos_delta = (a.positions[i] - b.positions[j]) * sample
        delta = max(abs(first[i] * tick_a - second[j] * tick_b - pos_delta) for first, second in clocks)
        if 2 * delta > twice_limit or (
                a.positions[i] == b.positions[j] and tick_a == tick_b and delta):
            raise ValueError(f"PCM presentation timeline changed at sample {max(a.positions[i], b.positions[j])}")
        max_delta = max(max_delta, delta)
        next_a = a.positions[i+1] if i+1 < len(a.positions) else a.samples
        next_b = b.positions[j+1] if j+1 < len(b.positions) else b.samples
        if next_a <= next_b:
            i += 1
        if next_b <= next_a:
            j += 1
    result = dict(type="audio", codec=a.codec, output_codec=b.codec, verification="packed_pcm_samples_v1",
                sha256=a.digest, sample_rate=a.rate, channels=a.channels, channel_layout=a.layout,
                bits_per_sample=a.storage_bits, valid_bits=a.valid_bits, samples_per_channel=a.samples,
                events=len(a.positions), output_packets=len(b.positions),
                sample_trim_events=len(a.trims),
                source_time_base=str(a.clock), output_time_base=str(b.clock),
                max_time_delta_us=round(Fraction(max_delta * 1_000_000, scale)))
    if a.inferred_tail or b.inferred_tail:
        result["matroska_default_tail"] = {"source": a.inferred_tail, "output": b.inferred_tail}
    return result
