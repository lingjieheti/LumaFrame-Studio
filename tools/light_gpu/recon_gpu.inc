/* CUDA zimg-equivalent signal reconstruction from native decoder planes. */
static DPtr yuv[3],tmpu,tmpv,taph,tapv;
static size_t yc[3];
static CuObj horiz,vert,dev_unpack;
static int recon_ready;
static double recon_s,unpack_s;
static void recon_init(const size_t bytes[3]){
    CU(cuModuleGetFunction(&horiz,module,"recon_h"));CU(cuModuleGetFunction(&vert,module,"recon_rgb"));
    CU(cuModuleGetFunction(&dev_unpack,module,"unpack_p010"));
    for(int p=0;p<3;p++){yc[p]=bytes[p];CU(cuMemAlloc_v2(&yuv[p],bytes[p]));}
    CU(cuMemAlloc_v2(&tmpu,3840*1080*sizeof(float)));CU(cuMemAlloc_v2(&tmpv,3840*1080*sizeof(float)));
    CU(cuMemAlloc_v2(&taph,sizeof(recon_horizontal)));CU(cuMemcpyHtoD_v2(taph,recon_horizontal,sizeof(recon_horizontal)));
    CU(cuMemAlloc_v2(&tapv,sizeof(recon_vertical_left)));
    CU(cuMemcpyHtoD_v2(tapv,chroma==AVCHROMA_LOC_LEFT?recon_vertical_left:recon_vertical_topleft,sizeof(recon_vertical_left)));
    recon_ready=1;
}
static void recon_close(void){
    if(!recon_ready)return;
    for(int p=0;p<3;p++)CU(cuMemFree_v2(yuv[p]));
    CU(cuMemFree_v2(tmpu));CU(cuMemFree_v2(tmpv));CU(cuMemFree_v2(taph));CU(cuMemFree_v2(tapv));
    if(getenv("LUMAFRAME_LIGHT_TIMING"))fprintf(stderr,"recon_timing reconstruct=%.6f unpack=%.6f\n",recon_s,unpack_s);
}
static void reconstruct(const AVFrame *f,int hw){
    int ypitch=3840,cpitch=1920;
    if(!hw){
        MUST(f->format==AV_PIX_FMT_YUV420P10LE && f->linesize[0]>=7680 && f->linesize[1]>=3840 &&
         f->linesize[1]==f->linesize[2] && !(f->linesize[0]&1) && !(f->linesize[1]&1));
        ypitch=f->linesize[0]/2;cpitch=f->linesize[1]/2;
    }
    size_t ybytes=(size_t)(2159*ypitch+3840)*2,cbytes=(size_t)(1079*cpitch+1920)*2;
    size_t bytes[3]={ybytes,cbytes,cbytes};
    if(!recon_ready)recon_init(bytes);
    for(int p=0;p<3;p++)MUST(bytes[p]<=yc[p]);
    double t=now();
    if(hw){
        MUST(f->format==AV_PIX_FMT_CUDA && f->hw_frames_ctx && f->linesize[0]>=7680 && f->linesize[1]>=7680 &&
             !(f->linesize[0]&1) && !(f->linesize[1]&1) &&
             ((AVHWFramesContext*)f->hw_frames_ctx->data)->sw_format==AV_PIX_FMT_P010LE);
        DPtr input_y=(uintptr_t)f->data[0],uv=(uintptr_t)f->data[1];
        int py=f->linesize[0]/2,puv=f->linesize[1]/2;
        void *args[]={&input_y,&uv,&py,&puv,&yuv[0],&yuv[1],&yuv[2]};
        CU(cuLaunchKernel(dev_unpack,120,270,1,32,8,1,0,NULL,args,NULL));
        CU(cuCtxSynchronize());unpack_s+=now()-t;
    }else{
        for(int p=0;p<3;p++)CU(cuMemcpyHtoD_v2(yuv[p],f->data[p],bytes[p]));
        CU(cuCtxSynchronize());tick_h2d+=now()-t;
    }
    t=now();
    void *hargs[]={&yuv[1],&yuv[2],&cpitch,&tmpu,&tmpv,&taph};
    CU(cuLaunchKernel(horiz,120,135,1,32,8,1,0,NULL,hargs,NULL));
    void *vargs[]={&yuv[0],&ypitch,&tmpu,&tmpv,&planes[0],&planes[1],&planes[2],&tapv};
    CU(cuLaunchKernel(vert,120,270,1,32,8,1,0,NULL,vargs,NULL));
    CU(cuCtxSynchronize());recon_s+=now()-t;
}
