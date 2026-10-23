/* Exercise the real callback against slot reuse without a display or GPU.
 * Force the scheduler window between publication and slot_clear restoring the
 * owner, then stress ordinary reuse. Build unoptimized as well. */
#define _GNU_SOURCE
#include <gtk/gtk.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <string.h>

static void *watched_slot;
static volatile gint *watched_busy;
static atomic_int force_race, published, cleared, finished;
static _Thread_local bool releasing;
static void interleaved_store(volatile gint *target, gint value) {
    __atomic_store_n(target, value, __ATOMIC_SEQ_CST);
    if (releasing && atomic_load(&force_race) && target == watched_busy && !value) {
        atomic_store(&published, 1);
        while (!atomic_load(&cleared))
            sched_yield();
    }
}
static void *interleaved_memset(void *target, int value, size_t size) {
    void *result = (memset)(target, value, size);
    if (atomic_load(&force_race) && target == watched_slot) {
        atomic_store(&cleared, 1);
        while (!atomic_load(&finished))
            sched_yield();
    }
    return result;
}
/* Instrument scheduling at the atomic store and memset without modifying the
 * production callback or its slot-reuse implementation. */
#undef g_atomic_int_set
#define g_atomic_int_set(target, value) interleaved_store((target), (value))
#define memset(target, value, size) interleaved_memset((target), (value), (size))
#define main ncu_preview_main
#include "../src/preview.c"
#undef main
#undef memset

#define ITERATIONS 1000000
static gpointer forced_release(gpointer data) {
    releasing = true;
    texture_released(data);
    atomic_store(&finished, 1);
    return NULL;
}
static gpointer release_textures(gpointer data) {
    struct slot *slot = data;
    for (unsigned i = 0; i < ITERATIONS; i++) {
        while (!g_atomic_int_get(&slot->busy))
            sched_yield();
        texture_released(slot);
    }
    return NULL;
}
int main(void) {
    struct viewer *owner = viewer_new();
    struct slot *slot = &owner->slots[0];
    watched_slot = slot;
    watched_busy = &slot->busy;
    atomic_store(&force_race, 1);
    g_atomic_int_inc(&owner->refs);
    g_atomic_int_set(&slot->busy, 1);
    GThread *renderer = g_thread_new("forced-release", forced_release, slot);
    while (!atomic_load(&published))
        sched_yield();
    slot_clear(slot);
    g_thread_join(renderer);
    g_assert_true(slot->owner == owner);
    g_assert_cmpint(g_atomic_int_get(&owner->refs), ==, 1);
    atomic_store(&force_race, 0);

    renderer = g_thread_new("texture-release", release_textures, slot);
    for (unsigned i = 0; i < ITERATIONS; i++) {
        while (g_atomic_int_get(&slot->busy))
            sched_yield();
        slot_clear(slot);
        g_atomic_int_inc(&owner->refs);
        g_atomic_int_set(&slot->busy, 1);
    }
    g_thread_join(renderer);
    g_assert_cmpint(g_atomic_int_get(&owner->refs), ==, 1);
    viewer_unref(owner);
    puts("PASS: forced texture-release interleaving and one million unoptimized slot reuses");
    return 0;
}
