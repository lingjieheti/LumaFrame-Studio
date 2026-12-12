/* Compile with a C11 compiler. Use a virtual clock to exercise the production
   decision without changing or saturating the user's GPU. */
#include <assert.h>
#include "../tools/light_gpu/load_pause.h"
static unsigned mask,probes,waits;
static int available(int starting){
    assert(!starting && probes==waits && probes<3);
    return (mask>>probes++)&1;
}
static void tick(void){assert(probes==waits+1);waits++;}
int main(void){
    for(unsigned sequence=0;sequence<8;sequence++){
        mask=sequence;
        waits=probes=0;
        int result=load_recovers(available,tick);
        assert(result==(mask!=0));
        assert(probes==(mask&1?1:mask&2?2:3) && waits+1==probes);
    }
    return 0;
}
