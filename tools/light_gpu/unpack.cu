extern "C" __global__ void unpack_p010(const unsigned short *src_y,const unsigned short *src_uv,
        int pitch_y,int pitch_uv,unsigned short *y,unsigned short *u,unsigned short *v){
    int x=blockIdx.x*blockDim.x+threadIdx.x, row=blockIdx.y*blockDim.y+threadIdx.y;
    if(x<3840 && row<2160)y[row*3840+x]=src_y[row*pitch_y+x]>>6;
    if(x<1920 && row<1080){u[row*1920+x]=src_uv[row*pitch_uv+x*2]>>6;v[row*1920+x]=src_uv[row*pitch_uv+x*2+1]>>6;}
}
