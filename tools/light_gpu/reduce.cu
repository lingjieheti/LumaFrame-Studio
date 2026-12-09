/* Static-light reduction from the pinned FFmpeg/zimg float planes. */
extern "C" __global__ void scene_light(const float *g,const float *b,const float *r,
        const float *lut,float *pixels,double *sums,float *peaks,int pitch,int x0,int y0,int w,int h) {
    __shared__ double ss[256];
    __shared__ float pp[256];
    const int me=threadIdx.x;
    double s=0;
    float peak=0;
    for(int i=blockIdx.x*blockDim.x+me;i<w*h;i+=blockDim.x*gridDim.x) {
        int q=(i/w+y0)*pitch+(i%w+x0);
        float pq=fmaxf(b[q],fmaxf(g[q],r[q]));
        float x=fminf(65535.f,fmaxf(0.f,__fmul_rn(pq,65535.f)));
        int idx=__float2int_rz(x);
        float lo=lut[idx],hi=lut[idx+1];
        float frac=__fsub_rn(x,__int2float_rn(idx));
        float nits=__fmul_rn(10000.f,__fadd_rn(lo,__fmul_rn(frac,__fsub_rn(hi,lo))));
        pixels[i]=nits;
        s=__dadd_rn(s,(double)nits);
        peak=fmaxf(peak,nits);
    }
    ss[me]=s;pp[me]=peak;__syncthreads();
    for(int step=128;step;step>>=1) {
        if(me<step){ss[me]=__dadd_rn(ss[me],ss[me+step]);pp[me]=fmaxf(pp[me],pp[me+step]);}
        __syncthreads();
    }
    if(!me){sums[blockIdx.x]=ss[0];peaks[blockIdx.x]=pp[0];}
}

/* The reference AVX2 reduction maintains eight ordered binary64 lanes. */
extern "C" __global__ void ordered_lanes(const float *pixels,int n,double *sums) {
    int lane=threadIdx.x;
    if(lane>=8)return;
    double s=0;
    for(int i=lane;i<n;i+=8) s=__dadd_rn(s,(double)pixels[i]);
    sums[lane]=s;
}
