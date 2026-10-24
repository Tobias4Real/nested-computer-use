/* Use the actual manager predicate without creating a window or display. */
#define main ncu_preview_main
#include "../src/preview.c"
#undef main

int main(void) {
    g_assert_false(session_viewable(NULL));
    const struct {
        const char *state;
        bool eligible[2]; /* viewable=false, viewable=true */
    } cases[] = {
        {"running", {true, true}},
        {"failed", {false, true}},
        {"stopped", {false, false}},
        {"cleaned", {false, false}},
        {"starting", {false, false}},
        {"stopping", {false, false}},
        {"unknown", {false, false}},
    };
    for (unsigned i = 0; i < G_N_ELEMENTS(cases); i++) {
        for (int flag = 0; flag <= 1; flag++) {
            struct json_object *session = json_object_new_object();
            json_object_object_add(session, "state", json_object_new_string(cases[i].state));
            json_object_object_add(session, "viewable", json_object_new_boolean(flag));
            g_assert_cmpint(session_viewable(session), ==, cases[i].eligible[flag]);
            json_object_put(session);
        }
    }
    puts("PASS: reconnect eligibility excludes terminal sessions even with stale viewable flags");
    return 0;
}
