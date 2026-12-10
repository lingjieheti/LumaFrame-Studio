/* SPDX-License-Identifier: GPL-3.0-only
   Calibrated CUDA/NVDEC HDR static light measurement. */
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
#include <libavutil/hwcontext.h>
#include "fused_gpu.inc"
static const int use_dec=1;
static enum AVPixelFormat choose_cuda(struct AVCodecContext *ctx,const enum AVPixelFormat *choices){
    (void)ctx;
    for(const enum AVPixelFormat *p=choices;*p!=AV_PIX_FMT_NONE;p++)if(*p==AV_PIX_FMT_CUDA)return *p;
    return AV_PIX_FMT_NONE;
}
static void configure_hw(AVCodecContext *ctx,const AVCodec *codec){

    int found=0;
    for(int i=0;;i++){
        const AVCodecHWConfig *c=avcodec_get_hw_config(codec,i);
        if(!c)break;
        if(c->pix_fmt==AV_PIX_FMT_CUDA && c->device_type==AV_HWDEVICE_TYPE_CUDA &&
                c->methods&AV_CODEC_HW_CONFIG_METHOD_HW_DEVICE_CTX){found=1;break;}
    }
    MUST(found);
    AVDictionary *opts=NULL;CHECK(av_dict_set(&opts,"primary_ctx","1",0));
    CHECK(av_hwdevice_ctx_create(&ctx->hw_device_ctx,AV_HWDEVICE_TYPE_CUDA,"0",opts,0));
    av_dict_free(&opts);
    ctx->get_format=choose_cuda;
}
static void process(AVFrame *f){
    /* NVENC pads UHD to 34 CTUs vertically. This specific bottom window
       discards padding only: every visible plane starts at the original base. */
    if(f->width==3840 && f->height==2176 && !f->crop_left && !f->crop_top &&
            !f->crop_right && f->crop_bottom==16){f->height=2160;f->crop_bottom=0;}
    MUST(f->width==3840 && f->height==2160 && f->format==(use_dec?AV_PIX_FMT_CUDA:AV_PIX_FMT_YUV420P10LE) &&
         !(f->flags&AV_FRAME_FLAG_INTERLACED) &&
         !f->crop_left && !f->crop_top && !f->crop_right && !f->crop_bottom &&
         f->colorspace==AVCOL_SPC_BT2020_NCL && f->color_range==AVCOL_RANGE_MPEG &&
         f->color_primaries==AVCOL_PRI_BT2020 && f->color_trc==AVCOL_TRC_SMPTE2084 &&
         (f->chroma_location==chroma ||
          (chroma==AVCHROMA_LOC_LEFT && f->chroma_location==AVCHROMA_LOC_UNSPECIFIED)) &&
         !f->decode_error_flags && !(f->flags&AV_FRAME_FLAG_CORRUPT) && count<expected);
    guard_load();
    fused_measure(f,use_dec);
}
int wmain(int argc,wchar_t **argv){
    if (!has_avx2()){
        fputs("AVX2 and OS YMM support required\n",stderr);
        return 4;
    }
    if (argc==2 && wcscmp(argv[1],L"--check-cpu")==0) return 0;
    background_gpu();
    if(argc==2 && !wcscmp(argv[1],L"--check-gpu-device")){
        probe_device();puts("cuda-static-light-qualified-v1");return 0;
    }
    take_slot();
    if(argc==2 && !wcscmp(argv[1],L"--check-gpu")){
        w=8;h=1;gpu_init(32);
        CuObj x;CU(cuModuleGetFunction(&x,module,"recon_h"));CU(cuModuleGetFunction(&x,module,"recon_rgb"));
        CU(cuModuleGetFunction(&x,module,"unpack_p010"));gpu_close();puts("cuda-static-light");return 0;
    }
    if(argc!=8){fputs("Expected INPUT FRAMES LEFT TOP WIDTH HEIGHT topleft\n",stderr);return 3;}
    char path[32768];
    MUST(WideCharToMultiByte(CP_UTF8,WC_ERR_INVALID_CHARS,argv[1],-1,path,sizeof(path),NULL,NULL));
    expected=number(argv[2]);left=number(argv[3]);top=number(argv[4]);w=number(argv[5]);h=number(argv[6]);
    MUST(expected>0 && w>0 && h>0 && !(w%8) && left<=3840-w && top<=2160-h);
    MUST(!wcscmp(argv[7],L"topleft") && top==0 && h==2160 && ((left==0 && w==3840) || (left==480 && w==2880)));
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
    ctx->apply_cropping=0;
    configure_hw(ctx,codec);
    CHECK(avcodec_open2(ctx,codec,NULL));
    AVPacket *pkt=av_packet_alloc();AVFrame *f=av_frame_alloc();MUST(f && pkt);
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
    recon_close();gpu_close();
    av_packet_free(&pkt);av_frame_free(&f);avcodec_free_context(&ctx);
    avformat_close_input(&fmt);
    return fflush(stdout)!=0;
}
