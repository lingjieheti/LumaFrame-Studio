/* 64-bit Windows CUDA Driver API. All symbols are resolved from the system driver. */
#include <float.h>
#include <stdint.h>
#include "reduce_ptx.h"
typedef uint64_t DPtr;
typedef void *CuObj;
#define API(name,args) static int (WINAPI *name) args
API(cuInit,(unsigned)); API(cuDeviceGet,(int*,int)); API(cuDevicePrimaryCtxRetain,(CuObj*,int));
API(cuCtxSetCurrent,(CuObj)); API(cuModuleLoadData,(CuObj*,const void*));
API(cuModuleGetFunction,(CuObj*,CuObj,const char*)); API(cuMemAlloc_v2,(DPtr*,size_t));
API(cuMemcpyHtoD_v2,(DPtr,const void*,size_t)); API(cuMemcpyDtoH_v2,(void*,DPtr,size_t));
API(cuLaunchKernel,(CuObj,unsigned,unsigned,unsigned,unsigned,unsigned,unsigned,unsigned,CuObj,void**,void**));
API(cuCtxSynchronize,(void)); API(cuMemFree_v2,(DPtr)); API(cuModuleUnload,(CuObj));
API(cuDevicePrimaryCtxRelease_v2,(int));
#define LOAD(name) do{*(FARPROC*)&name=GetProcAddress(driver,#name); MUST(name);}while(0)
#define CU(call) do{int code=(call);if(code){fprintf(stderr,"%s: CUDA code %d\n",#call,code);exit(5);}}while(0)
enum {BLOCKS=512};
static DPtr planes[3],lut,pixels,totals,peaksdev;
static CuObj module,context,kernel,ordered;
static int dev,initialized,exact,ambiguous;
static size_t plane_cap;
static double tick_init,tick_h2d,tick_k,tick_d2h,tick_order;
static double now(void) {
    LARGE_INTEGER f,c;QueryPerformanceFrequency(&f); QueryPerformanceCounter(&c);return (double)c.QuadPart/f.QuadPart;
}

/* Per-process WDDM class, never raise an existing idle assignment. */
static int scheduling_class;
static void background_gpu(void){
    HMODULE gdi=LoadLibraryExW(L"gdi32.dll",NULL,LOAD_LIBRARY_SEARCH_SYSTEM32);MUST(gdi);
    LONG (WINAPI *get)(HANDLE,int*)=(void*)GetProcAddress(gdi,"D3DKMTGetProcessSchedulingPriorityClass");
    LONG (WINAPI *set)(HANDLE,int)=(void*)GetProcAddress(gdi,"D3DKMTSetProcessSchedulingPriorityClass");
    HANDLE self=GetCurrentProcess();
    int old=-1,seen=-1;MUST(get && set && get(self,&old)==0 && old>=0 && old<=5);
    int requested=old==0?0:1; /* IDLE=0, BELOW_NORMAL=1 in d3dkmthk.h */
    MUST(set(self,requested)==0 && get(self,&seen)==0 && seen==requested);
    scheduling_class=seen;
    if(getenv("LUMAFRAME_LIGHT_TIMING"))fprintf(stderr,"wddm_timing priority=%d\n",seen);
    FreeLibrary(gdi);
}
#include "admission.inc"
static void gpu_init(size_t bytes){
    double start=now();
    HMODULE driver=LoadLibraryExW(L"nvcuda.dll",NULL,LOAD_LIBRARY_SEARCH_SYSTEM32);MUST(driver);
    LOAD(cuInit);LOAD(cuDeviceGet);LOAD(cuDevicePrimaryCtxRetain);LOAD(cuCtxSetCurrent);
    LOAD(cuModuleLoadData);LOAD(cuModuleGetFunction);LOAD(cuMemAlloc_v2);LOAD(cuMemcpyHtoD_v2);
    LOAD(cuMemcpyDtoH_v2);LOAD(cuLaunchKernel);LOAD(cuCtxSynchronize);LOAD(cuMemFree_v2);
    LOAD(cuModuleUnload);LOAD(cuDevicePrimaryCtxRelease_v2);
    CU(cuInit(0));CU(cuDeviceGet(&dev,0));qualify_device(driver,dev);CU(cuDevicePrimaryCtxRetain(&context,dev));CU(cuCtxSetCurrent(context));
    CU(cuModuleLoadData(&module,reduction_ptx));CU(cuModuleGetFunction(&kernel,module,"scene_light"));
    CU(cuModuleGetFunction(&ordered,module,"ordered_lanes"));
    for(int p=0;p<3;p++) CU(cuMemAlloc_v2(&planes[p],bytes));
    plane_cap=bytes;
    CU(cuMemAlloc_v2(&lut,sizeof(table)));CU(cuMemcpyHtoD_v2(lut,table,sizeof(table)));
    CU(cuMemAlloc_v2(&pixels,(size_t)w*h*sizeof(float)));
    CU(cuMemAlloc_v2(&totals,BLOCKS*sizeof(double)));CU(cuMemAlloc_v2(&peaksdev,BLOCKS*sizeof(float)));
    exact=0;
    initialized=1;tick_init=now()-start;
}
static void gpu_close(void){
    if(!initialized)return;
    for(int p=0;p<3;p++) CU(cuMemFree_v2(planes[p]));
    CU(cuMemFree_v2(lut));CU(cuMemFree_v2(pixels));CU(cuMemFree_v2(totals));CU(cuMemFree_v2(peaksdev));
    CU(cuModuleUnload(module));CU(cuDevicePrimaryCtxRelease_v2(dev));
    if(getenv("LUMAFRAME_LIGHT_TIMING")) fprintf(stderr,"gpu_timing frames=%d init=%.6f h2d=%.6f kernels=%.6f d2h=%.6f ordered=%.6f exact_frames=%d\n",
        count,tick_init,tick_h2d,tick_k,tick_d2h,tick_order,ambiguous);
}
#include "recon_tables.h"
_Static_assert(sizeof(ReconTap)==28, "Tap ABI mismatch");
#include "recon_gpu.inc"
static void fused_measure(AVFrame *f, int hw){
    int pitch=3840,n=w*h;
    if(!initialized)gpu_init(3840u*2160u*sizeof(float));
    reconstruct(f,hw);
    double start=now();
    void *args[]={&planes[0],&planes[1],&planes[2],&lut,&pixels,&totals,&peaksdev,&pitch,&left,&top,&w,&h};
    CU(cuLaunchKernel(kernel,BLOCKS,1,1,256,1,1,0,NULL,args,NULL));
    CU(cuCtxSynchronize());tick_k+=now()-start;start=now();
    float peaks[BLOCKS],peak=0; double partial[BLOCKS],total=0;
    CU(cuMemcpyDtoH_v2(peaks,peaksdev,sizeof(peaks)));CU(cuMemcpyDtoH_v2(partial,totals,sizeof(partial)));
    for(int b=0;b<BLOCKS;b++){if(peaks[b]>peak)peak=peaks[b];total+=partial[b];}
    double mean=total/n;
    tick_d2h+=now()-start;
    /* For finite nonnegative binary32 terms, the reference's longest binary64
       add chain is n/8+4. The parallel chain is ceil(n/(BLOCKS*256))+8+BLOCKS.
       DBL_EPSILON is twice unit roundoff. This bounds both rounded means,
       including the final divisions. Compare the two bounding printf values. */
    double e=(n/8+BLOCKS+320)*DBL_EPSILON*fmax(1e-30,mean);
    char low[64],high[64];
    snprintf(low,sizeof(low),"%.6f",nextafter(mean-e,-INFINITY));
    snprintf(high,sizeof(high),"%.6f",nextafter(mean+e,INFINITY));
    if(exact || strcmp(low,high)!=0) {
        start=now();
        void *params[]={&pixels,&n,&totals};
        CU(cuLaunchKernel(ordered,1,1,1,8,1,1,0,NULL,params,NULL));
        double lane[8];CU(cuMemcpyDtoH_v2(lane,totals,sizeof(lane)));
        double a=lane[0]+lane[4],b=lane[1]+lane[5],c=lane[2]+lane[6],d=lane[3]+lane[7];
        mean=(a+b+c+d)/n;
        ambiguous++;tick_order+=now()-start;
    }
    printf("%d %.6f %.6f\n",count++,peak,mean);
    if(count%16==0)fflush(stdout);
}
