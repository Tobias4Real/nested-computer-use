/* Transitional, same-process viewer boundary. All calls run on GTK's thread.
 * One instance per process. Widget getters are borrowed until destroy; callers
 * may retain GObject references. Strings are copied by connect, never retained.
 * Destroy disconnects input/capture, but renderer-held buffers outlive it. */
#pragma once
#include <gtk/gtk.h>
typedef struct NcuViewer NcuViewer;
NcuViewer *ncu_viewer_new(GtkWindow *window, gboolean shm);
GtkWidget *ncu_viewer_picture(NcuViewer *self);
GtkWidget *ncu_viewer_label(NcuViewer *self);
GtkWidget *ncu_viewer_take(NcuViewer *self);
GtkWidget *ncu_viewer_return(NcuViewer *self);
gboolean ncu_viewer_connect(NcuViewer *self, const char *endpoint,
                            const char *session, const char *render_node);
void ncu_viewer_disconnect(NcuViewer *self);
gboolean ncu_viewer_ready(NcuViewer *self);
void ncu_viewer_destroy(NcuViewer *self);
