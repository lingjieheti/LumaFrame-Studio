/* SPDX-License-Identifier: GPL-3.0-only */
#ifndef LUMAFRAME_LOAD_PAUSE_H
#define LUMAFRAME_LOAD_PAUSE_H

/* The three admission samples must all describe the running, already
   allocated helper. A good reading always resets the sequence. */
static int load_recovers(int (*available)(int), void (*wait_sample)(void)){
    for(int sample=0;sample<3;sample++){
        if(sample)wait_sample();
        if(available(0))return 1;
    }
    return 0;
}
#endif
