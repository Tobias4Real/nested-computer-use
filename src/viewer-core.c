/* Retain the proven buffer/input implementation while migrating the shell.
 * No Rust callbacks, borrowed native handles, or cross-thread protocol calls.
 * GTK owns dispatch of its host display; only the private session connection
 * gets a GLib fd source. The host registry uses GDK's existing event queue. */
#define NCU_VIEWER_CORE
#include "preview.c"
#include "viewer-core.h"

struct NcuViewer {
    struct wl_registry *host_registry;
    guint tick;
    gulong active_signal;
    gulong realize_signal;
    GtkEventController *toggle;
};
static NcuViewer *instance;
static void host_realized(GtkWidget *widget, gpointer data) {
    GdkSurface *surface = gtk_native_get_surface(GTK_NATIVE(widget));
    if (GDK_IS_WAYLAND_TOPLEVEL(surface))
        gdk_wayland_toplevel_set_application_id(GDK_TOPLEVEL(surface), "ncu-preview");
}

NcuViewer *ncu_viewer_new(GtkWindow *host_window, gboolean shm) {
    g_return_val_if_fail(!instance, NULL);
    g_return_val_if_fail(GDK_IS_WAYLAND_DISPLAY(gtk_widget_get_display(GTK_WIDGET(host_window))), NULL);
    NcuViewer *self = g_new0(NcuViewer, 1);
    instance = self;
    manager_mode = true; /* Errors disconnect asynchronously; Rust owns the UI. */
    force_shm = shm;
    stats_path = getenv("NCU_PREVIEW_STATS");
    window = g_object_ref(GTK_WIDGET(host_window));
    v = viewer_new();
    picture = g_object_ref_sink(gtk_picture_new());
    label = g_object_ref_sink(gtk_label_new("Connecting…"));
    take = g_object_ref_sink(gtk_button_new_with_label("Take control"));
    resume = g_object_ref_sink(gtk_button_new_with_label("Return to agent"));
    gtk_picture_set_content_fit(GTK_PICTURE(picture), GTK_CONTENT_FIT_CONTAIN);
    gtk_picture_set_can_shrink(GTK_PICTURE(picture), TRUE);
    gtk_widget_set_hexpand(picture, TRUE);
    gtk_widget_set_vexpand(picture, TRUE);
    gtk_widget_set_focusable(picture, TRUE);
    gtk_widget_set_sensitive(take, FALSE);
    gtk_widget_set_sensitive(resume, FALSE);
    g_signal_connect(take, "clicked", G_CALLBACK(take_control), NULL);
    g_signal_connect(resume, "clicked", G_CALLBACK(return_control), NULL);
    GtkEventController *input = gtk_event_controller_legacy_new();
    gtk_event_controller_set_propagation_phase(input, GTK_PHASE_CAPTURE);
    g_signal_connect(input, "event", G_CALLBACK(input_event), NULL);
    gtk_widget_add_controller(picture, input);
    GtkEventController *motion = gtk_event_controller_motion_new();
    g_signal_connect(motion, "leave", G_CALLBACK(pointer_leave), NULL);
    gtk_widget_add_controller(picture, motion);
    GtkEventController *focus = gtk_event_controller_focus_new();
    g_signal_connect(focus, "leave", G_CALLBACK(picture_focus_leave), NULL);
    gtk_widget_add_controller(picture, focus);
    self->active_signal = g_signal_connect(window, "notify::is-active", G_CALLBACK(focus_changed), NULL);
    /* GtkApplication applies its ID when mapping, after realization. Preserve
     * the existing externally visible window app_id after that default handler. */
    self->realize_signal = g_signal_connect_after(window, "map", G_CALLBACK(host_realized), NULL);
    self->toggle = gtk_event_controller_key_new();
    gtk_event_controller_set_propagation_phase(self->toggle, GTK_PHASE_CAPTURE);
    g_signal_connect(self->toggle, "key-pressed", G_CALLBACK(toggle_key), NULL);
    g_signal_connect(self->toggle, "key-released", G_CALLBACK(toggle_release), NULL);
    gtk_widget_add_controller(window, self->toggle);
    struct wl_display *host = gdk_wayland_display_get_wl_display(gtk_widget_get_display(window));
    self->host_registry = wl_display_get_registry(host);
    wl_registry_add_listener(self->host_registry, &host_registry_listener, NULL);
    wl_display_flush(host); /* Never roundtrip/dispatch GDK's borrowed display. */
    self->tick = gtk_widget_add_tick_callback(picture, tick, NULL, NULL);
    return self;
}
GtkWidget *ncu_viewer_picture(NcuViewer *self) { return picture; }
GtkWidget *ncu_viewer_label(NcuViewer *self) { return label; }
GtkWidget *ncu_viewer_take(NcuViewer *self) { return take; }
GtkWidget *ncu_viewer_return(NcuViewer *self) { return resume; }
gboolean ncu_viewer_connect(NcuViewer *self, const char *endpoint, const char *id, const char *node) {
    return viewer_connect(endpoint, id, node);
}
void ncu_viewer_disconnect(NcuViewer *self) { viewer_disconnect(); }
gboolean ncu_viewer_ready(NcuViewer *self) {
    /* The status page can unmap the picture. Keep diagnostics progressing even
     * then, without scheduling capture for a hidden/minimized desktop. */
    int64_t now = g_get_monotonic_time();
    if (now - v->report_time > 1000000) {
        write_stats();
        v->report_time = now;
    }
    return v->ready && !v->stopped;
}
void ncu_viewer_destroy(NcuViewer *self) {
    g_return_if_fail(self == instance);
    write_stats();
    viewer_disconnect();
    gtk_widget_remove_tick_callback(picture, self->tick);
    g_signal_handler_disconnect(window, self->active_signal);
    g_signal_handler_disconnect(window, self->realize_signal);
    gtk_widget_remove_controller(window, self->toggle);
    /* Disconnect controller/button callbacks even if Rust retains widgets. */
    GtkWidget *widgets[] = {picture, take, resume};
    for (unsigned i = 0; i < G_N_ELEMENTS(widgets); i++) {
        g_signal_handlers_disconnect_by_data(widgets[i], NULL);
        GListModel *controllers = gtk_widget_observe_controllers(widgets[i]);
        while (g_list_model_get_n_items(controllers)) {
            GtkEventController *controller = g_list_model_get_item(controllers, 0);
            gtk_widget_remove_controller(widgets[i], controller);
            g_object_unref(controller);
        }
        g_object_unref(controllers);
    }
    wl_registry_destroy(self->host_registry);
    if (host_relative_manager) zwp_relative_pointer_manager_v1_destroy(host_relative_manager);
    if (host_constraints) zwp_pointer_constraints_v1_destroy(host_constraints);
    host_relative_manager = NULL;
    host_constraints = NULL;
    viewer_unref(v);
    v = NULL;
    g_object_unref(picture);
    g_object_unref(label);
    g_object_unref(take);
    g_object_unref(resume);
    g_object_unref(window);
    instance = NULL;
    g_free(self);
}
