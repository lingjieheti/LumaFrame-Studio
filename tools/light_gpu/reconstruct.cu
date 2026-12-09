// Exact reconstruction used by the calibrated UHD HEVC 10-bit PQ measurement path.
// The two passes run in the same horizontal/vertical order as the reference.
#include "recon_matrix.cuh"
struct ReconTap { int left; float w[6]; };

__device__ __forceinline__ float from_chroma(unsigned short v) {
    return __fmaf_rn((float)v,(float)(1.0/896.0),(float)(-512.0/896.0));
}

extern "C" __global__ void recon_h(const unsigned short *u, const unsigned short *v, int pitch,
        float *out_u, float *out_v, const ReconTap *taps) {
    int x=blockIdx.x*blockDim.x+threadIdx.x, y=blockIdx.y*blockDim.y+threadIdx.y;
    if(x>=3840 || y>=1080)return;
    ReconTap t=taps[x];
    int pos=y*pitch+t.left;
    float ua=0.f,ub=0.f,va=0.f,vb=0.f;
    #pragma unroll
    for (int j=0;j<6;j+=2) {
        ua=__fmaf_rn(t.w[j],from_chroma(u[pos+j]),ua);
        ub=__fmaf_rn(t.w[j+1],from_chroma(u[pos+j+1]),ub);
        va=__fmaf_rn(t.w[j],from_chroma(v[pos+j]),va);
        vb=__fmaf_rn(t.w[j+1],from_chroma(v[pos+j+1]),vb);
    }
    out_u[y*3840+x]=__fadd_rn(ua,ub);
    out_v[y*3840+x]=__fadd_rn(va,vb);
}

extern "C" __global__ void recon_rgb(const unsigned short *luma, int pitch, const float *u, const float *v,
        float *green,float *blue,float *red,const ReconTap *taps) {
    int x=blockIdx.x*blockDim.x+threadIdx.x, y=blockIdx.y*blockDim.y+threadIdx.y;
    if(x>=3840 || y>=2160)return;
    ReconTap t=taps[y];
    int pos=t.left*3840+x;
    float ua=0.f,ub=0.f,va=0.f,vb=0.f;
    #pragma unroll
    for(int j=0;j<6;j+=2) {
        ua=__fmaf_rn(t.w[j],u[pos+j*3840],ua);
        ub=__fmaf_rn(t.w[j+1],u[pos+(j+1)*3840],ub);
        va=__fmaf_rn(t.w[j],v[pos+j*3840],va);
        vb=__fmaf_rn(t.w[j+1],v[pos+(j+1)*3840],vb);
    }
    float cb=__fadd_rn(ua,ub), cr=__fadd_rn(va,vb);
    float yy=__fmaf_rn((float)luma[y*pitch+x],(float)(1.0/876.0),(float)(-64.0/876.0));
    float *dst[3]={green,blue,red};
    #pragma unroll
    for(int ch=0;ch<3;++ch) {
        int i=ch*3;
        dst[ch][y*3840+x]=__fmaf_rn(recon_matrix[i+2],cr,__fmaf_rn(recon_matrix[i+1],cb,__fmul_rn(recon_matrix[i],yy)));
    }
}
