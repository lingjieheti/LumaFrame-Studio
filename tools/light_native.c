/* SPDX-License-Identifier: GPL-3.0-only
   LumaFrame Studio — standalone content light measurement.
   FFmpeg 8.1 software HEVC and full-raster zimg, with
   MaxRGB and the existing AVX2 PQ reducer fused into a direct frame read. */
#include <windows.h>
#include <immintrin.h>
#include <cpuid.h>
#include <errno.h>
#include <limits.h>
#include <stdlib.h>
#include <wchar.h>
#include <stdio.h>
#include <math.h>
#include <libavformat/avformat.h>
#include <libavfilter/buffersrc.h>
#include <libavfilter/buffersink.h>
#include <libavcodec/avcodec.h>
#define CHECK(x) do{int err_=(x);if(err_<0){fprintf(stderr,"line %d: %s\n",__LINE__,av_err2str(err_));exit(2);}}while(0)
#define MUST(x) do{if(!(x)){fprintf(stderr,"invalid stream at %d\n",__LINE__);exit(3);}}while(0)
/* Compile all code except measure() for baseline x86-64. OSXSAVE alone is
   insufficient: the OS must also preserve the XMM and YMM register state. */
__attribute__((target("xsave"), noinline))
static int ymm_enabled(void){
    return (_xgetbv(0) & 6) == 6;
}

static int has_avx2(void){
    unsigned int a,b,c,d;
    if (__get_cpuid_max(0, NULL) < 7) return 0;
    __cpuid(1,a,b,c,d);
    if ((c & (bit_AVX | bit_OSXSAVE)) != (bit_AVX | bit_OSXSAVE) || !ymm_enabled()) return 0;
    __cpuid_count(7,0,a,b,c,d);
    return (b & bit_AVX2) != 0;
}

static int number(const wchar_t *text){
    wchar_t *end;
    errno=0;
    long n=wcstol(text,&end,10);
    MUST(*text && !*end && !errno && n>=0 && n<=INT_MAX);
    return (int)n;
}

static enum AVChromaLocation chroma;
static float table[65537];
static int left,top,w,h,count,expected;
static AVFilterGraph *graph;
static AVFilterContext *src,*sink;
static AVFrame *rgb;
static void init_table(void){
    for (int i = 0; i <= 65535; i++) {
        double pq = pow(i / 65535.0, 32.0 / 2523.0);
        double linear = pow(fmax(0, pq - 3424.0 / 4096.0) /
                            (2413.0 / 128.0 - 2392.0 / 128.0 * pq), 16384.0 / 2610.0);
        char rounded[64];
        snprintf(rounded, sizeof rounded, "%.12g", linear);
        table[i] = (float)strtod(rounded, NULL);
    }
    table[65536] = table[65535];
}
__attribute__((target("avx2"), noinline))
static void measure(void){
    MUST(rgb->width==3840 && rgb->height==2160 && rgb->format==AV_PIX_FMT_GBRPF32LE);
    const __m256 zero=_mm256_setzero_ps(),full=_mm256_set1_ps(65535.f),nits=_mm256_set1_ps(10000.f);
    __m256 maxv=zero;
    __m256d sum0=_mm256_setzero_pd(),sum1=sum0;
    for(int y=top;y<top+h;y++){
        float *g=(float*)(rgb->data[0]+y*rgb->linesize[0])+left;
        float *b=(float*)(rgb->data[1]+y*rgb->linesize[1])+left;
        float *r=(float*)(rgb->data[2]+y*rgb->linesize[2])+left;
        for(int i=0;i<w;i+=8){
            __m256 pq=_mm256_max_ps(_mm256_loadu_ps(b+i),_mm256_max_ps(_mm256_loadu_ps(g+i),_mm256_loadu_ps(r+i)));
            __m256 x=_mm256_min_ps(full,_mm256_max_ps(zero,_mm256_mul_ps(pq,full)));
                __m256i idx = _mm256_cvttps_epi32(x);
                __m256 lo = _mm256_i32gather_ps(table, idx, 4);
                __m256 hi = _mm256_i32gather_ps(table+1, idx, 4);
                __m256 frac = _mm256_sub_ps(x, _mm256_cvtepi32_ps(idx));
                __m256 value = _mm256_mul_ps(nits, _mm256_add_ps(lo, _mm256_mul_ps(frac, _mm256_sub_ps(hi, lo))));
                maxv = _mm256_max_ps(maxv, value);
                sum0 = _mm256_add_pd(sum0, _mm256_cvtps_pd(_mm256_castps256_ps128(value)));
                sum1 = _mm256_add_pd(sum1, _mm256_cvtps_pd(_mm256_extractf128_ps(value, 1)));
            }
    }
    double sums[4];float peaks[8],peak=0;
    _mm256_storeu_pd(sums,_mm256_add_pd(sum0,sum1));
    _mm256_storeu_ps(peaks,maxv);
    for(int i=0;i<8;i++) if(peaks[i]>peak) peak=peaks[i];
    double mean=(sums[0]+sums[1]+sums[2]+sums[3])/(w*h);
    printf("%d %.6f %.6f\n",count++,peak,mean);
    if(count%16==0) fflush(stdout);
}
static void process(AVFrame *f){
    MUST(f->width==3840 && f->height==2160 && f->format==AV_PIX_FMT_YUV420P10LE &&
         f->colorspace==AVCOL_SPC_BT2020_NCL && f->color_range==AVCOL_RANGE_MPEG &&
         f->color_primaries==AVCOL_PRI_BT2020 && f->color_trc==AVCOL_TRC_SMPTE2084 &&
         (f->chroma_location==chroma ||
          (chroma==AVCHROMA_LOC_LEFT && f->chroma_location==AVCHROMA_LOC_UNSPECIFIED)) &&
         !f->decode_error_flags && !(f->flags&AV_FRAME_FLAG_CORRUPT) && count<expected);
    f->pts=count; f->sample_aspect_ratio=(AVRational){1,1};
    CHECK(av_buffersrc_add_frame(src,f));
    CHECK(av_buffersink_get_frame(sink,rgb));
    measure(); av_frame_unref(rgb);
}
int wmain(int argc,wchar_t **argv){
    if (!has_avx2()){
        fputs("AVX2 and OS YMM support required\n",stderr);
        return 4;
    }
    if (argc==2 && wcscmp(argv[1],L"--check-cpu")==0) return 0;
    if (argc!=8){
        fputs("Usage: light_native.exe INPUT.hevc FRAMES LEFT TOP WIDTH HEIGHT left|topleft\n",stderr);
        return 3;
    }
    char path[32768];
    MUST(WideCharToMultiByte(CP_UTF8,WC_ERR_INVALID_CHARS,argv[1],-1,path,sizeof(path),NULL,NULL));
    expected=number(argv[2]);left=number(argv[3]);top=number(argv[4]);w=number(argv[5]);h=number(argv[6]);
    MUST(expected>0 && w>0 && h>0 && !(w%8) && left<=3840-w && top<=2160-h);
    MUST(!wcscmp(argv[7],L"left") || !wcscmp(argv[7],L"topleft"));
    chroma=!wcscmp(argv[7],L"left") ? AVCHROMA_LOC_LEFT : AVCHROMA_LOC_TOPLEFT;
    av_log_set_level(AV_LOG_ERROR);init_table();
    AVFormatContext *fmt=NULL;
    const AVInputFormat *input=av_find_input_format("hevc");MUST(input);
    AVDictionary *options=NULL;
    CHECK(av_dict_set(&options,"protocol_whitelist","file",0));
    CHECK(avformat_open_input(&fmt,path,input,&options));
    av_dict_free(&options);
    CHECK(avformat_find_stream_info(fmt,NULL));
    MUST(fmt->nb_streams==1 && fmt->streams[0]->codecpar->codec_id==AV_CODEC_ID_HEVC);
    const AVCodec *codec=avcodec_find_decoder_by_name("hevc"); MUST(codec);
    AVCodecContext *ctx=avcodec_alloc_context3(codec); MUST(ctx);
    CHECK(avcodec_parameters_to_context(ctx,fmt->streams[0]->codecpar));
    ctx->thread_count=4; ctx->err_recognition|=AV_EF_EXPLODE;
    CHECK(avcodec_open2(ctx,codec,NULL));
    graph=avfilter_graph_alloc();MUST(graph);graph->nb_threads=1;
    avfilter_graph_set_auto_convert(graph,AVFILTER_AUTO_CONVERT_NONE);
    AVFilterContext *zs,*format;
    CHECK(avfilter_graph_create_filter(&src,avfilter_get_by_name("buffer"),"input",
        "video_size=3840x2160:pix_fmt=yuv420p10le:time_base=1/24:pixel_aspect=1/1:colorspace=bt2020nc:range=tv",NULL,graph));
    char filter[256];
    int len=snprintf(filter,sizeof(filter),
        "filter=spline36:chromalin=%s:min=2020_ncl:rin=limited:m=gbr:r=full:tin=smpte2084:t=smpte2084:agamma=0",
        chroma==AVCHROMA_LOC_LEFT ? "left" : "topleft");
    MUST(len>0 && (size_t)len<sizeof(filter));
    CHECK(avfilter_graph_create_filter(&zs,avfilter_get_by_name("zscale"),"zs",filter,NULL,graph));
    CHECK(avfilter_graph_create_filter(&format,avfilter_get_by_name("format"),"rgb","pix_fmts=gbrpf32le",NULL,graph));
    CHECK(avfilter_graph_create_filter(&sink,avfilter_get_by_name("buffersink"),"output",NULL,NULL,graph));
    CHECK(avfilter_link(src,0,zs,0));CHECK(avfilter_link(zs,0,format,0));CHECK(avfilter_link(format,0,sink,0));
    CHECK(avfilter_graph_config(graph,NULL));
    AVPacket *pkt=av_packet_alloc();AVFrame *f=av_frame_alloc();rgb=av_frame_alloc();MUST(f && rgb && pkt);
    for(;;){
        int rc=av_read_frame(fmt,pkt);
        if(rc!=AVERROR_EOF){CHECK(rc);MUST(!(pkt->flags&AV_PKT_FLAG_CORRUPT));}
        CHECK(avcodec_send_packet(ctx,rc==AVERROR_EOF?NULL:pkt));av_packet_unref(pkt);
        int status;
        while((status=avcodec_receive_frame(ctx,f))>=0){process(f);av_frame_unref(f);}
        if(rc==AVERROR_EOF){MUST(status==AVERROR_EOF);break;}
        MUST(status==AVERROR(EAGAIN));
    }
    MUST(count==expected && !fmt->pb->error);
    CHECK(av_buffersrc_add_frame(src,NULL));MUST(av_buffersink_get_frame(sink,rgb)==AVERROR_EOF);
    av_packet_free(&pkt);av_frame_free(&f);av_frame_free(&rgb);avcodec_free_context(&ctx);
    avfilter_graph_free(&graph);avformat_close_input(&fmt);
    return fflush(stdout)!=0;
}
