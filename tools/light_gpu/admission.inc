/* SPDX-License-Identifier: GPL-3.0-only
   Gate the measured NVDEC path on this process's WDDM class, one physical GPU,
   its public hardware model/driver, available memory, and current workload. */
typedef struct { unsigned gpu, memory; } Utilization;
typedef struct { unsigned long long total, free, used; } Memory;
static CuObj telemetry_device;
static int (WINAPI *rates)(CuObj,Utilization*);
static int (WINAPI *meminfo)(CuObj,Memory*);
static int (WINAPI *enc)(CuObj,unsigned*,unsigned*);
static int (WINAPI *dec)(CuObj,unsigned*,unsigned*);
static double next_poll;

static void temporarily_busy(void){
    fputs("LUMAFRAME_GPU_BUSY\n",stderr);
    fflush(stderr);
    exit(75);
}

static void take_slot(void){
    HANDLE slot=CreateMutexW(NULL,FALSE,L"Local\\LumaFrameStudio.StaticLight.1");
    MUST(slot);
    DWORD state=WaitForSingleObject(slot,0);
    if(state==WAIT_TIMEOUT)temporarily_busy();
    MUST(state==WAIT_OBJECT_0 || state==WAIT_ABANDONED);
    if(GetPriorityClass(GetCurrentProcess())!=IDLE_PRIORITY_CLASS)
        MUST(SetPriorityClass(GetCurrentProcess(),BELOW_NORMAL_PRIORITY_CLASS));
    /* The kernel releases this process-lifetime slot on cancel/crash as well. */
}

static int capacity(int starting){
    Utilization utilization={0}; Memory memory={0};
    unsigned encoder=0,decoder=0,period=0;
    MUST(!rates(telemetry_device,&utilization) && !meminfo(telemetry_device,&memory) &&
         !enc(telemetry_device,&encoder,&period) && !dec(telemetry_device,&decoder,&period));
    MUST(memory.total>=3328ULL*1024*1024 && memory.free<=memory.total);
    return utilization.gpu<(starting?65:94) && utilization.memory<(starting?70:93) &&
           encoder<(starting?75:92) && decoder<(starting?65:95) &&
           memory.free>=(unsigned long long)(starting?3328:2048)*1024*1024;
}

#include "load_pause.h"
static void wait_for_sample(void){Sleep(5000);}

static void guard_load(void){
    if(!telemetry_device || now()<next_poll)return;
    /* Keep this decoded frame and reducer state alive while yielding to the
       desktop. No decode or kernel submission during either wait. A sustained
       overload still relinquishes the device on the third high reading. */
    if(!load_recovers(capacity,wait_for_sample))temporarily_busy();
    next_poll=now()+5.;
}

static void recognize_device(HMODULE driver,int device){
    unsigned int a,b,c,d;__cpuid(0,a,b,c,d);
    MUST(b==0x68747541u && d==0x69746e65u && c==0x444d4163u);
    __cpuid(1,a,b,c,d);
    MUST(((a>>8)&15)==15 && ((a>>20)&255)==11 && (((a>>4)&15)|((a>>12)&240))==68);
    char cpu[49]={0};
    MUST(__get_cpuid_max(0x80000000u,NULL)>=0x80000004u);
    for(unsigned j=0;j<3;j++){
        unsigned brand[4];__cpuid(0x80000002u+j,brand[0],brand[1],brand[2],brand[3]);
        memcpy(cpu+16*j,brand,16);
    }
    MUST(strstr(cpu,"AMD Ryzen 7 9800X3D ")!=NULL);
    int (WINAPI *count_cuda)(int*)=(void*)GetProcAddress(driver,"cuDeviceGetCount");
    int (WINAPI *name_cuda)(char*,int,int)=(void*)GetProcAddress(driver,"cuDeviceGetName");
    int n=0;char gpu_name[96]={0};
    MUST(count_cuda && name_cuda && count_cuda(&n)==0 && n==1 && name_cuda(gpu_name,sizeof(gpu_name),device)==0);
    MUST(!strcmp(gpu_name,"NVIDIA GeForce RTX 5080"));
    HMODULE nv=LoadLibraryExW(L"nvml.dll",NULL,LOAD_LIBRARY_SEARCH_SYSTEM32);MUST(nv);
    int (WINAPI *init)(void)=(void*)GetProcAddress(nv,"nvmlInit_v2");
    int (WINAPI *version)(char*,unsigned)=(void*)GetProcAddress(nv,"nvmlSystemGetDriverVersion");
    int (WINAPI *count_nv)(unsigned*)=(void*)GetProcAddress(nv,"nvmlDeviceGetCount_v2");
    int (WINAPI *by_index)(unsigned,CuObj*)=(void*)GetProcAddress(nv,"nvmlDeviceGetHandleByIndex_v2");
    rates=(void*)GetProcAddress(nv,"nvmlDeviceGetUtilizationRates");
    meminfo=(void*)GetProcAddress(nv,"nvmlDeviceGetMemoryInfo");
    enc=(void*)GetProcAddress(nv,"nvmlDeviceGetEncoderUtilization");
    dec=(void*)GetProcAddress(nv,"nvmlDeviceGetDecoderUtilization");
    char ver[96]={0};unsigned count=0;
    MUST(init && version && count_nv && by_index && enc && dec && rates && meminfo && init()==0 &&
         version(ver,sizeof(ver))==0 && !strcmp(ver,"621.47") && count_nv(&count)==0 && count==1 &&
         by_index(0,&telemetry_device)==0);
}

static void qualify_device(HMODULE driver,int device){
    recognize_device(driver,device);
    if(!capacity(1))temporarily_busy();
    next_poll=now()+5.;
}

static void probe_device(void){
    HMODULE driver=LoadLibraryExW(L"nvcuda.dll",NULL,LOAD_LIBRARY_SEARCH_SYSTEM32);
    int device=0;
    MUST(driver);LOAD(cuInit);LOAD(cuDeviceGet);
    CU(cuInit(0));CU(cuDeviceGet(&device,0));recognize_device(driver,device);
    (void)capacity(1); /* Require working telemetry and enough total VRAM, not idle engines. */
}
