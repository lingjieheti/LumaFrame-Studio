"""Create and verify the full 4K PQ base using a fixed closed GOP."""
from __future__ import annotations

from contextlib import ExitStack
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
from copy import deepcopy

import ai
import dovi
import engine
import gpu_static
import hdr
import hdr10
import rtx_backend
import sdr_scale
from . import auxiliary as aux_tracks, dynamic_hdr
from .frame_pipe import run_pair
from hdr10 import measure_content_light

FIXED_GOP = ["--chromaloc", "2", "--level", "5.1", "--tier", "high", "--gop-len", "24",
             "--strict-gop", "--bframes", "3", "--bref-mode", "middle", "--no-i-adapt", "--no-b-adapt"]

CANVAS = (3840, 2160)
LIVE_SCALER_VERSION = "1.9.0-p7-g24-spline36-v1"
SDR_MASTER = "G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,1)"
P7_RGB = ("zscale=filter=spline36:matrixin=gbr:rangein=full:matrix=2020_ncl:range=limited:"
          "chromal=topleft:dither=ordered,format=yuv420p10le")


def require(value, message):
    if not value:
        raise ValueError(message)


def geometry(video):
    w,h = video["width"],video["height"]
    sar = Fraction((video.get("sample_aspect_ratio") or "1:1").replace(":", "/"))
    aspect = Fraction(w,h)*sar
    width = min(3840, 2*round(1080*aspect))
    height = min(2160, 2*round(1920/aspect))
    left,top = 2*((3840-width)//4),2*((2160-height)//4)
    offsets = (left,3840-width-left,top,2160-height-top)
    return width,height,offsets


def dynamic_metadata(source, video, cancel=None):
    """Stream-copy the entire video through the NAL filter, retaining only SEI/RPU bytes."""
    dv = next((x for x in video.get("side_data_list",[]) if "dv_profile" in x),None)
    kind = video["codec_name"]
    if kind not in ("hevc","h264"):
        return bool(dv),False
    hevc = kind == "hevc"
    bsf = "hevc_mp4toannexb,filter_units=pass_types=39|40|62" if hevc else "h264_mp4toannexb,filter_units=pass_types=6"
    cmd = [engine._tool("ffmpeg"),"-nostdin","-v","error","-xerror","-i",source,"-map",f"0:{video['index']}",
           "-c:v","copy","-bsf:v",bsf,"-f",kind,"pipe:1"]
    with tempfile.TemporaryFile() as errors, subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        try:
            with process.stdout as stream:
                result = _detect_metadata(hdr10._units(stream, cancel), hevc, bool(dv))
            if process.wait():
                errors.seek(0)
                raise ValueError(errors.read(4096).decode("utf-8", "replace") or "无法读取动态元数据。")
            return result
        finally:
            if process.poll() is None:
                process.kill()


def _detect_metadata(units, hevc, dv):
    h10 = False
    for _, nalu in units:
        if not nalu:
            continue
        if hevc and ((nalu[0] >> 1) & 63) == 62:
            dv = True
            continue
        rbsp = nalu[2 if hevc else 1:].replace(b"\x00\x00\x03",b"\x00\x00")
        i=0
        while i+1 < len(rbsp):
            code=0
            while i<len(rbsp) and rbsp[i]==255:
                code+=255
                i+=1
            if i>=len(rbsp): break
            code+=rbsp[i]; i+=1
            length=0
            while i<len(rbsp) and rbsp[i]==255:
                length+=255
                i+=1
            if i>=len(rbsp): break
            length+=rbsp[i]; i+=1
            if code==4 and rbsp[i:i+6]==b"\xb5\x00\x3c\x00\x01\x04":
                h10=True
            i+=length
    return bool(dv),h10


def fixed_encoder(raw, master, cll):
    cmd=ai.nvenc_command("-",raw,*CANVAS,None,mode="_scaled",quality=15,max_bitrate=120000,
                         mastering=master,max_cll=cll)
    cmd[-2:-2]=FIXED_GOP
    return cmd


def select_live_scaler(source, cancel):
    """Classify a user-marked live-action source once, before any encoder checkpoint."""
    runner = engine._Runner(cancel)
    data = engine._probe(source, runner)
    video = engine._video(data)
    info = engine._describe(source, data)
    scores = []
    if (info.get("can_sdr_live") and info["source_type"] == "sdr"
            and video.get("field_order") == "progressive" and video.get("color_range") == "tv"
            and all(video.get(k) == "bt709" for k in ("color_space", "color_transfer", "color_primaries"))
            and geometry(video) == (3840, 2160, (0, 0, 0, 0))):
        scores = sdr_scale.select(source, video, engine._tool("ffmpeg"), runner, info["duration"])
    scaler = "vulkan_spline36" if sdr_scale.use_vulkan(scores) else "rtx"
    return {"picture_scaler": scaler, "sample_median_qp": scores, "scaler_version": LIVE_SCALER_VERSION}


def encode(payload):
    source,raw,w,h,aw,ah,offsets,kind,master,cll,full,index,scaler = payload
    if scaler == "vulkan_spline36":
        require(kind == "sdr" and not full and (w,h,aw,ah) == (1920,1080,3840,2160)
                and not any(offsets), "Compressed SDR scaling requires a full 1080p SDR picture")
        return sdr_scale.encode(source, index, fixed_encoder(raw, master, cll), chroma="topleft")
    left,right,top,bottom=offsets
    pad=f",pad=3840:2160:{left}:{top}:color=black,setsar=1"
    if w<aw or h<ah:
        return rtx_backend.run_worker(dict(source=source,output=raw,width=aw,height=ah,rpu=None,
                                      quality=15,max_bitrate=120000,mastering=master,max_cll=cll,
                                      sdr_to_hdr=kind=="sdr",sdr_mapping="expand",speed="fast",mel_padding=[left,top]))
    if kind=="sdr":
        init,graph=hdr.sdr_filter(w,h,aw,ah,"reference",mapping="expand",output_rgb=True)
        graph=(f"setparams=range={'full' if full else 'limited'}:colorspace=bt709:color_primaries=bt709:color_trc=bt709,"
               +graph+","+P7_RGB)
    else:
        init=[]
        graph=(f"zscale=w={aw}:h={ah}:filter=spline36:matrixin=2020_ncl:rangein=limited:matrix=2020_ncl:"
               "range=limited:chromal=topleft:dither=ordered,format=yuv420p10le")
    decoder=[engine._tool("ffmpeg"),"-hide_banner","-nostdin","-v","error","-progress","pipe:2",*init,
             "-noautorotate","-i",source,"-map",f"0:{index}","-an","-sn","-dn","-vf",graph+pad,
             "-fps_mode","passthrough","-strict","-1","-f","yuv4mpegpipe","pipe:1"]
    run_pair(decoder,fixed_encoder(raw,master,cll))
    return 0


def picture(source,raw,video,kind,master,cll,run,progress,total,scaler):
    aw,ah,offsets=geometry(video)
    full=video.get("color_range")=="pc" or video["pix_fmt"].startswith("yuvj")
    payload=[str(source),str(raw),video["width"],video["height"],aw,ah,offsets,kind,master,cll,full,video["index"],scaler]
    stage=engine._Stage(progress,"encode","Author 4K PQ base","frames",7,37)
    stage(0,total)
    def update(line):
        match=re.fullmatch(r"(?:progress_frame|frame)\s*=\s*(\d+)",line)
        if match:
            stage(int(match[1]),total)
    prefix = [sys.executable]
    if not getattr(sys, "frozen", False):
        prefix += ["-B", str(Path(__file__).resolve().parents[1] / "main.py")]
    run([*prefix,"--mel-picture",json.dumps(payload)],update,collect=False)
    stage(total,total)


def prepared_rpu(source,video,aw,ah,offsets,scratch,rpu,run):
    scaled=scratch/"scaled.rpu"
    proof=dovi.prepare_rpu(source,scaled,video["width"],video["height"],aw,ah,scratch,run)
    if not any(offsets):
        scaled.rename(rpu)
        return proof
    old=dovi._export_area(scaled,scratch/"scaled-area.json",run)
    for preset in old["presets"]:
        for axis,padding in zip(("left","right","top","bottom"),offsets):
            preset[axis]+=padding
    old["crop"]=False
    expected=dovi._area_intervals(old,*CANVAS,proof["frame_count"])
    editor=scratch/"padded-editor.json"
    editor.write_text(json.dumps({"active_area":old}),encoding="utf-8")
    dovi._run(run,"editor","-i",scaled,"-j",editor,"-o",rpu)
    after=dovi._export_area(rpu,scratch/"padded-area.json",run)
    require(dovi._area_intervals(after,*CANVAS,proof["frame_count"])==expected,"RPU padding mismatch")
    return proof


def subtitle_mux_runner(original, runner):
    """Keep the source's auxiliary track order and SubRip whitespace on MKV remux."""
    if original["container"]["type"] != "Matroska":
        return runner

    # engine._mux supplies the replacement HEVC as file 0, then the original
    # container without video as file 1. mkvmerge otherwise sorts audio ahead
    # of subtitles, which changes subtitle-first masters.
    order = ["0:0", *(f"1:{t['id']}" for t in original["tracks"] if t["type"] != "video")]

    def preserve_tracks(command, *args, **kwargs):
        if Path(command[0]).stem.lower() == "mkvmerge":
            command = [command[0], "--engage", "keep_whitespaces_in_text_subtitles",
                       "--track-order", ",".join(order), *command[1:]]
        return runner(command, *args, **kwargs)

    return preserve_tracks


def build(source, dest, progress, cancel, picture_stage, live_scaler=None):
    sourcesig=(source.stat().st_size, source.stat().st_mtime_ns)
    runner=engine._Runner(cancel)
    runner.gpu_light_policy = True
    data=engine._probe(source,runner)
    video=engine._video(data)
    original=engine._mkv_inventory(source,runner)
    require(original["container"]["type"] in ("Matroska","MP4/QuickTime"),"Expected an MKV or MP4 source")
    aw,ah,offsets=geometry(video)
    require(source != dest and not dest.exists(), "Choose a new base output")
    progress(1,"核验完整视频动态元数据")
    dv,plus=dynamic_metadata(source,video,cancel)
    if video["width"]>=3840 or video["height"]>=2160:
        require(not (dv or plus),"Skip existing 4K HDR10+ or Dolby Vision")
    info=engine._describe(source,data)
    require(info["supported"],info["reason"])
    kind=info["source_type"]
    require(not dv or kind=="dv","Unexpected in-band Dolby Vision without a compatible container profile")
    require(not plus or kind in ("hdr10","dv"),"Dynamic HDR10+ conflicts with picture signaling")
    static=engine._static_hdr(source,video,runner)
    if kind=="sdr":
        require(not any(static),"Existing HDR mastering conflicts with SDR classification")
    if kind=="hdr10":
        require(static[0],"Static HDR10 requires known mastering primaries and luminance")
    progress(3,"读取原片时间轴")
    pgs=engine._pgs_tracks(data)
    scan = engine._Stage(progress, "timeline", "读取原片时间轴", "bytes", 3, 6)
    def scanned(position):
        scan(position, sourcesig[0])
    times,end=engine._times(source,video["index"],runner,with_end=True,pgs=pgs,on_position=scanned)
    n=len(times)
    with tempfile.TemporaryDirectory(prefix=".base-",dir=dest.parent) as folder:
        scratch=Path(folder)
        source_pcm = aux_tracks.prepare_pcm(source, data, engine._tool("ffmpeg"), runner)
        picture_src,picture_v=source,video
        if kind=="dv" and info["dv_profile"] not in (8,):
            # The bundled engine first reconstructs P5 or the full original P7 BL/EL
            # into a supported HDR10-compatible picture and migrates that source RPU.
            picture_src=scratch/"reconstructed-p81.mkv"
            engine.render(str(source),str(picture_src),"rtx",progress,cancel,target="preserve",speed="fast")
            picture_v=engine._video(engine._probe(picture_src,runner))
            static=engine._static_hdr(picture_src,picture_v,runner)
        master,cll=(SDR_MASTER,None) if kind=="sdr" else static
        progress(7, "制作固定 GOP 的 4K HDR 基础画面")
        def encode_into(folder, out):
            scaler = live_scaler["picture_scaler"] if live_scaler else None
            picture(picture_src, out, picture_v, kind, master, cll, runner, progress, n, scaler)
            return {"frames": n, **(live_scaler or {})}
        encoded_picture, recorded = picture_stage(encode_into)
        require(recorded["frames"] == n, "Cached picture count differs from the source")
        if live_scaler:
            require(all(recorded.get(k) == v for k,v in live_scaler.items()), "Cached picture scaler differs")
        raw = encoded_picture
        keep_hdrplus=None
        if plus:
            keep_hdrplus=dynamic_hdr.ensure_hdr10plus(source,raw,None,scratch/"hdr10plus",expected_frames=n)
            raw=Path(keep_hdrplus["path"])
        rpu=scratch/"p81.rpu"
        if kind=="dv":
            note=prepared_rpu(picture_src,picture_v,aw,ah,offsets,scratch,rpu,runner)
        else:
            if kind=="sdr" or not cll or (aw,ah)!=(video["width"],video["height"]):
                runner.gpu_light_required = gpu_static.required(runner)
                light=engine._Stage(progress,"light","测量有效画面峰值和平均亮度","frames",37,59)
                refine=engine._Stage(progress,"light_refine","复核亮度边界帧","frames",59,60)
                gpu_labels={"gpu_light": ("GPU 逐帧测光", 59),
                            "gpu_light_wait": ("等待显卡测光资源", 37)}
                gpu_stage = None

                def report_light(done, total, key):
                    nonlocal gpu_stage
                    if key in gpu_labels:
                        if gpu_stage is None or gpu_stage.key != key:
                            label, end = gpu_labels[key]
                            gpu_stage = engine._Stage(progress, key, label, "frames", 37, end)
                        gpu_stage(done, total)
                    else:
                        (refine if key == "light_refine" else light)(done, total)

                with ExitStack() as locks:
                    if raw == encoded_picture and recorded.get("_gpu_picture_sha256"):
                        runner.gpu_picture = (encoded_picture, recorded["_gpu_picture_sha256"])
                        runner.gpu_picture_lease = recorded.get("_gpu_picture_lease")
                    elif raw != encoded_picture and runner.gpu_light_required and os.name == "nt":
                        stat = raw.stat()
                        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
                        check = engine._Stage(progress, "checkpoint_hevc", "校验重建的 HDR10+ 画面", "bytes", 37, 37)
                        check(0, stat.st_size)
                        lease = locks.enter_context(gpu_static.checkpoint_lease(
                            raw, identity, cancel, lambda done: check(done, stat.st_size)))
                        runner.gpu_picture = (raw, lease.sha256)
                        runner.gpu_picture_lease = lease
                    if not runner.gpu_light_required:
                        light(0,n)
                    levels=measure_content_light(raw,CANVAS,offsets,n,scratch,runner,progress=report_light)
                measured=scratch/"light.hevc"
                hdr10.write_content_light(raw,measured,levels)
                if raw != encoded_picture:
                    raw.unlink()
                raw=measured
            else:
                levels=tuple(int(x) for x in cll.split(","))
            lum=re.search(r"L\((\d+),(\d+)\)$",master)
            require(lum,"Missing HDR10 mastering luminance")
            scene=engine._Stage(progress,"scenes","测量杜比视界逐镜亮度","frames",61,76)
            scene(0,n)
            shots=hdr.measure_output(raw,scratch,runner,active_area=offsets,expected_frames=n,
                   progress=lambda i,total,key:scene(i,total))
            note=dovi.generate_rpu_from_measurements(shots,rpu,scratch,runner,max_cll=levels[0],max_fall=levels[1],
                       mastering_max=round(int(lum[1])/10000),mastering_min=int(lum[2]),
                       active_area=offsets,canvas=CANVAS)
        require(note["frame_count"]==n,"RPU frame count changed")
        single=scratch/"single.hevc"
        dovi.inject_rpu(raw,rpu,single,runner)
        if raw != encoded_picture:
            raw.unlink()
        timing=scratch/"timecodes.txt"
        with timing.open("w",encoding="ascii",newline="\n") as out:
            out.write("# timestamp format v2\n")
            for t in times: out.write(f"{t/1000:.3f}\n")
            if end is not None: out.write(f"{end/1000:.3f}\n")
        output=scratch/"base.mkv"
        progress(81,"按原片时间轴封装音轨、字幕和章节")
        chapter_streams=engine._chapter_streams(source,data)
        chapter_file=None
        if len(chapter_streams)==1 and all("end" in ch for ch in data["chapters"]):
            chapter_file=scratch/"chapters.xml"
            language=chapter_streams[0].get("tags",{}).get("language") or "und"
            engine._chapter_xml(chapter_file,data["chapters"],language)
        engine._mux(source,single,output,dict(target_width=3840,target_height=2160,fps=info["fps"]),
                    timing,original,subtitle_mux_runner(original,runner),engine._audio_starts(source,data,runner),chapter_file)
        single.unlink()
        outdata=engine._probe(output,runner)
        auxiliary=aux_tracks.verify(source,output,data,outdata,scratch,engine._tool("ffmpeg"),
                                   source_pcm=source_pcm,runner=runner)
        proof=dovi.verify_rpu(rpu,output,scratch,runner,**({"active_area":offsets,"canvas":CANVAS} if kind!="dv" else {}))
        require(proof["frame_count"]==n,"Final metadata count changed")
        ov=engine._video(outdata)
        fields=("width","height","pix_fmt","color_primaries","color_transfer","color_space","color_range","chroma_location")
        require(tuple(ov.get(k) for k in fields)==(3840,2160,"yuv420p10le","bt2020","smpte2084","bt2020nc","tv","topleft"),
                "P7-compatible PQ geometry or color signaling changed")
        opgs=engine._pgs_tracks(outdata)
        nt,ne=engine._times(output,ov["index"],runner,with_end=True,pgs=opgs)
        require(len(nt)==n and max(abs(a-b) for a,b in zip(nt,times))<=1200,"Video timestamp changed")
        if end is not None and ne is not None: require(abs(end-ne)<=1200,"Video end changed")
        # Subtitle stream.start_time can be a video-derived default for sparse tracks.
        # Compare actual subtitle cues and payloads, including empty tracks, below.
        stream_data=deepcopy(data)
        for s in stream_data["streams"]:
            if s["codec_type"]=="subtitle":
                s.pop("start_time",None)
        engine._verify_other(stream_data,outdata,original,engine._mkv_inventory(output,runner),chapter_streams,
                             original["container"]["type"]=="Matroska" or chapter_file is not None,source,output,runner,
                             pgs_packets=(pgs,opgs))
        if plus:
            check=dynamic_hdr.ensure_hdr10plus(source,output,None,scratch/"final-hdr10plus",expected_frames=n)
            require(not check["repaired"] and check["sha256"]==keep_hdrplus["sha256"],"Final HDR10+ changed")
        require((source.stat().st_size,source.stat().st_mtime_ns)==sourcesig,"Source changed")
        facts=dict(verified=True,width=3840,height=2160,frame_count=n,rpu_sha256=proof["rpu_sha256"],
                   source=str(source),path=str(dest),base_signal={k:ov.get(k) for k in fields},auxiliary=auxiliary,
                   audio_count=info["audio_count"],subtitle_count=info["subtitle_count"],
                   chapters=len(outdata.get("chapters",[])),source_type=kind,source_profile=info["profile"],
                   source_assumptions=info["assumptions"],active_width=aw,active_height=ah,padding=offsets,
                   rpu_source="original" if kind=="dv" else "measured",rgba_upscaler="RTX" if
                   video["width"]<aw or video["height"]<ah else "native",timestamp_count=n)
        if getattr(runner, "light_backend", None):
            facts["static_light_first_pass"] = runner.light_backend
        if plus: facts["hdr10plus"]={k:v for k,v in keep_hdrplus.items() if k!="path"}
        if live_scaler:
            facts.update(live_scaler)
            facts["rgba_upscaler"] = live_scaler["picture_scaler"]
        engine._check_cancel(cancel)
        if os.name == "nt":
            os.rename(output, dest)
        else:
            os.link(output, dest)
        return facts
