"""Compare audio, subtitle and attached-picture content with container timing in mind."""
from collections import defaultdict
from array import array
from fractions import Fraction
from pathlib import Path
import hashlib
import json
import re
import subprocess
import tempfile
from . import pcm


# A windowed worker has no console. Do not create a transient console that
# can be closed in the middle of a packet hash or cover read.
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def streams(data):
    return [s for s in data["streams"] if s["codec_type"] in ("audio","subtitle")]


def scan(ffmpeg,path,tracks,convert,scratch):
    maps=[val for s in tracks for val in ("-map",f"0:{s['index']}")]
    codecs=[val for i in convert for val in (f"-c:{i}","srt",f"-enc_time_base:{i}","1:1000000")]
    cmd=[ffmpeg,"-nostdin","-v","error","-copyts","-i",path,*maps,"-c","copy",*codecs,
         "-copytb","1","-avoid_negative_ts","disabled","-f","framehash","-hash","sha256","pipe:1"]
    with tempfile.TemporaryFile(dir=scratch) as f:
        subprocess.run(cmd,stdout=f,check=True,creationflags=HIDDEN)
        f.seek(0)
        ticks,hashes,times={},defaultdict(hashlib.sha256),defaultdict(lambda:array("q"))
        for row in f:
            if row.startswith(b"#"):
                m=re.fullmatch(rb"#tb (\d+): (\S+)\s*",row)
                if m: ticks[int(m[1])]=Fraction(m[2].decode())*1_000_000
                continue
            fields=row.split(b",")
            idx,dts,pts,duration,size=map(int,fields[:5])
            h=bytes.fromhex(fields[5].strip().decode())
            hashes[idx].update(size.to_bytes(8,"big")+h)
            times[idx].extend(round(k*ticks[idx]) for k in (dts,pts,duration))
    return [(hashes[i].hexdigest(),times[i],ticks[i]) for i in range(len(tracks))]


def prepare_pcm(source, data, ffmpeg, runner=None):
    return pcm.read(source, streams(data), ffmpeg, runner)


def verify(source, dest, before, after, scratch, ffmpeg, *, source_pcm=None, runner=None):
    a,b=streams(before),streams(after)
    if len(a)!=len(b): raise ValueError("Audio/subtitle count changed")
    converted=[i for i,(s,t) in enumerate(zip(a,b)) if s["codec_name"]=="mov_text" and t["codec_name"]=="subrip"]
    if [pcm.eligible(s) for s in a] != [pcm.eligible(s) for s in b]:
        raise ValueError("PCM track codec or order changed")
    packet_ids = [i for i, track in enumerate(a) if not pcm.eligible(track)]
    converted_packets = [n for n, i in enumerate(packet_ids) if i in converted]
    old = scan(ffmpeg, source, [a[i] for i in packet_ids], converted_packets, scratch) if packet_ids else []
    new = scan(ffmpeg, dest, [b[i] for i in packet_ids], converted_packets, scratch) if packet_ids else []
    packets = dict(zip(packet_ids, zip(old, new, strict=True), strict=True))
    old_pcm = source_pcm if source_pcm is not None else prepare_pcm(source, before, ffmpeg, runner)
    if old_pcm is not None and old_pcm[0] != pcm.identity(source):
        raise ValueError("Source changed after initial PCM verification")
    new_pcm = prepare_pcm(dest, after, ffmpeg, runner)
    proof=[]
    for i, track in enumerate(a):
        if pcm.eligible(track):
            proof.append(pcm.compare(old_pcm[1][track["index"]], new_pcm[1][b[i]["index"]]))
            continue
        (ash,ats,atb),(bsh,bts,btb) = packets[i]
        if ash!=bsh or len(ats)!=len(bts):
            raise ValueError(f"Audio/subtitle packet content or cue count changed on track {i} ({a[i]['codec_name']})")
        delta=max((abs(x-y) for x,y in zip(ats,bts)),default=0)
        limit=3000 if i in converted else min(2100,round(2*atb+btb)) if a[i]["codec_type"]=="audio" else min(1100,round(atb+btb))
        if delta>limit: raise ValueError(f"Audio/subtitle {i} moved {delta} µs (limit {limit} µs)")
        proof.append(dict(type=a[i]["codec_type"],codec=a[i]["codec_name"],output_codec=b[i]["codec_name"],
                          events=len(ats)//3,sha256=ash,max_time_delta_us=delta))
    def covers(path,data):
        result=[]
        ids={s["index"] for s in data["streams"] if s.get("disposition",{}).get("attached_pic")}
        if not ids:return []
        # A Matroska cover is normally provided before the first movie packet.
        # Read all initial streams together so a sparse cover cannot force a
        # second pass through the entire movie. Fall back to image2pipe if absent.
        if Path(path).suffix.lower()==".mkv":
            try:
                probe=Path(ffmpeg).with_name("ffprobe.exe")
                packets=json.loads(subprocess.check_output([probe,"-v","error","-read_intervals",
                    f"%+#{len(ids)+8}","-show_packets","-show_entries","packet=stream_index,size,data_hash",
                    "-show_data_hash","SHA256","-of","json",path],timeout=15,creationflags=HIDDEN))["packets"]
                covers=[p for p in packets if p["stream_index"] in ids]
                if (len(covers)==len(ids) and {p["stream_index"] for p in covers}==ids and
                    all(int(p["size"])>0 and re.fullmatch("SHA256:[0-9a-f]{64}",p["data_hash"]) for p in covers)):
                    return sorted(p["data_hash"].split(":")[1] for p in covers)
            except (OSError,KeyError,ValueError,subprocess.SubprocessError):
                pass
        for s in data["streams"]:
            if s.get("disposition",{}).get("attached_pic"):
                packet=subprocess.check_output([ffmpeg,"-v","error","-nostdin","-i",path,"-map",f"0:{s['index']}",
                       "-frames:v","1","-c","copy","-f","image2pipe","pipe:1"],creationflags=HIDDEN)
                if not packet: raise ValueError("Empty cover attachment")
                result.append(hashlib.sha256(packet).hexdigest())
        return sorted(result)
    original,final=covers(source,before),covers(dest,after)
    if original!=final: raise ValueError("Cover picture changed")
    return {"streams":proof,"cover_sha256":final}
