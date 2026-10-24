/* Included by preview.c so both entry points share the native viewer. Registry
 * I/O is asynchronous and never runs on the capture/input path. */
static const char *manager_cli;
static GtkWidget *session_list, *manager_message, *stop_button, *resize_button;
static GtkWidget *desktop_width, *desktop_height, *reconnect;
static GHashTable *session_rows;
static bool refreshing;

static void manager_set_message(const char *message) {
    gtk_label_set_text(GTK_LABEL(manager_message), message);
    gtk_widget_set_visible(manager_message, message && *message);
}

static size_t array_length(struct json_object *value) {
    return value && json_object_is_type(value, json_type_array) ? json_object_array_length(value) : 0;
}
static const char *json_string(struct json_object *o, const char *key) {
    struct json_object *value = NULL;
    return json_object_object_get_ex(o, key, &value) && value ? json_object_get_string(value) : "";
}
static struct json_object *json_member(struct json_object *o, const char *key) {
    struct json_object *value = NULL;
    if (o)
        json_object_object_get_ex(o, key, &value);
    return value;
}
static bool session_viewable(struct json_object *session) {
    const char *state = json_string(session, "state");
    return !strcmp(state, "running") ||
           (!strcmp(state, "failed") && json_object_get_boolean(json_member(session, "viewable")));
}
static void manager_update_selection(void) {
    GtkWidget *row = selected_id ? g_hash_table_lookup(session_rows, selected_id) : NULL;
    struct json_object *session = row ? g_object_get_data(G_OBJECT(row), "session") : NULL;
    const char *state = json_string(session, "state");
    bool running = !strcmp(state, "running");
    gtk_widget_set_sensitive(stop_button, running || !strcmp(state, "failed"));
    gtk_widget_set_sensitive(resize_button, running);
    gtk_widget_set_sensitive(desktop_width, running);
    gtk_widget_set_sensitive(desktop_height, running);
    gtk_widget_set_sensitive(reconnect, session_viewable(session));
    gtk_widget_set_visible(label, session != NULL);
    if (!session)
        gtk_label_set_text(GTK_LABEL(label), "");
    else if (!strcmp(state, "stopped"))
        gtk_label_set_text(GTK_LABEL(label), "Session stopped. Create a new session to continue.");
    else if (!session_viewable(session))
        gtk_label_set_text(GTK_LABEL(label), "Session unavailable. Inspect its status before continuing.");
}
static void manager_connect_selected(void) {
    viewer_disconnect();
    if (!selected_id)
        return;
    GtkWidget *row = g_hash_table_lookup(session_rows, selected_id);
    struct json_object *session = row ? g_object_get_data(G_OBJECT(row), "session") : NULL;
    if (!session_viewable(session)) {
        gtk_label_set_text(GTK_LABEL(label), "Session stopped or failed; its desktop will not be replaced.");
        return;
    }
    const char *path = json_string(session, "manifest");
    char *contents = NULL;
    if (!g_file_get_contents(path, &contents, NULL, NULL)) {
        gtk_label_set_text(GTK_LABEL(label), "Cannot read session manifest");
        return;
    }
    struct json_object *manifest = json_tokener_parse(contents);
    g_free(contents);
    if (manifest) {
        viewer_connect(json_string(manifest, "preview_socket"), selected_id,
                       json_string(manifest, "render_node"));
        json_object_put(manifest);
    }
}
static void manager_selected(GtkListBox *list, GtkListBoxRow *row, gpointer data) {
    const char *id = row ? g_object_get_data(G_OBJECT(row), "session-id") : NULL;
    if (g_strcmp0(selected_id, id) == 0)
        return;
    /* Disconnect disarms and clears held manual input. It never sets agent mode. */
    g_free(selected_id);
    selected_id = g_strdup(id);
    manager_connect_selected();
    manager_update_selection();
}
static void reconnect_viewer(GtkButton *button, gpointer data) {
    manager_connect_selected();
}
static void json_destroy(gpointer value) {
    json_object_put(value);
}
static gboolean manager_refresh(gpointer data);
static void manager_reply(GObject *source, GAsyncResult *res, gpointer data) {
    bool listing = GPOINTER_TO_INT(data);
    char *stdout_text = NULL, *stderr_text = NULL;
    GError *error = NULL;
    bool ok = g_subprocess_communicate_utf8_finish(G_SUBPROCESS(source), res, &stdout_text, &stderr_text, &error);
    struct json_object *reply = ok && stdout_text ? json_tokener_parse(stdout_text) : NULL;
    struct json_object *sessions = json_member(json_member(reply, "structuredContent"), "sessions");
    if (!ok || !reply || json_member(reply, "error") || json_object_get_boolean(json_member(reply, "isError"))) {
        manager_set_message(error ? error->message :
                           (stderr_text && *stderr_text ? stderr_text : stdout_text ? stdout_text : "Broker request failed"));
    } else if (listing && sessions) {
        GHashTable *seen = g_hash_table_new(g_str_hash, g_str_equal);
        size_t count = array_length(sessions);
        for (size_t i = 0; i < count; i++) {
            struct json_object *session = json_object_array_get_idx(sessions, i);
            const char *id = json_string(session, "session_id");
            g_hash_table_add(seen, (gpointer)id);
            GtkWidget *row = g_hash_table_lookup(session_rows, id);
            GtkWidget *text;
            if (!row) {
                row = gtk_list_box_row_new();
                text = gtk_label_new("");
                gtk_label_set_xalign(GTK_LABEL(text), 0);
                gtk_label_set_wrap(GTK_LABEL(text), TRUE);
                gtk_widget_set_margin_start(text, 12);
                gtk_widget_set_margin_end(text, 12);
                gtk_widget_set_margin_top(text, 10);
                gtk_widget_set_margin_bottom(text, 10);
                gtk_list_box_row_set_child(GTK_LIST_BOX_ROW(row), text);
                g_object_set_data_full(G_OBJECT(row), "session-id", g_strdup(id), g_free);
                g_object_set_data(G_OBJECT(row), "text", text);
                g_hash_table_insert(session_rows, g_strdup(id), row);
                gtk_list_box_append(GTK_LIST_BOX(session_list), row);
            } else
                text = g_object_get_data(G_OBJECT(row), "text");
            g_object_set_data_full(G_OBJECT(row), "session", json_object_get(session), json_destroy);
            GString *details = g_string_new(NULL);
            const char *status = json_string(session, "status");
            const char *health = json_string(session, "health");
            const char *state = json_string(session, "state");
            const char *mode = json_string(session, "mode");
            g_string_append_printf(details, "%s\n%s", json_string(session, "name"), status);
            if (*health && strcmp(status, health))
                g_string_append_printf(details, " · %s", health);
            const char *ownership = !strcmp(state, "stopped") ? "No active desktop"
                                    : !strcmp(mode, "agent") ? "Agent control"
                                    : !strcmp(mode, "manual") ? "Manual / paused"
                                                             : "Control unavailable";
            if (!strcmp(state, "stopped"))
                g_string_append_printf(details, "\n%s\nOwner: %s\n", ownership, json_string(session, "owner"));
            else
                g_string_append_printf(details, "\n%s · %s\n", ownership, json_string(session, "owner"));
            if (*json_string(session, "task"))
                g_string_append_printf(details, "%s\n", json_string(session, "task"));
            struct json_object *windows = json_member(session, "windows");
            for (size_t j = 0; j < array_length(windows); j++) {
                struct json_object *w = json_object_array_get_idx(windows, j);
                g_string_append_printf(details, "%s%s", j ? ", " : "", json_string(w, "title"));
            }
            struct json_object *apps = json_member(json_member(session, "applications"), "applications");
            if (!array_length(windows))
                for (size_t j = 0; j < array_length(apps); j++) {
                    struct json_object *app = json_object_array_get_idx(apps, j);
                    if (json_member(app, "returncode"))
                        continue;
                    struct json_object *argv = json_member(app, "argv");
                    if (array_length(argv))
                        g_string_append_printf(details, "%s ", json_object_get_string(json_object_array_get_idx(argv, 0)));
                }
            const char *message = json_string(json_member(session, "attention"), "message");
            if (*message)
                g_string_append_printf(details, "\nNeeds attention: %s", message);
            gtk_label_set_text(GTK_LABEL(text), details->str);
            g_string_free(details, TRUE);
            if (!g_strcmp0(selected_id, id) && !session_viewable(session) && v->session_id) {
                viewer_disconnect();
            }
            if (!g_strcmp0(selected_id, id))
                manager_update_selection();
        }
        GHashTableIter it;
        gpointer key, value;
        g_hash_table_iter_init(&it, session_rows);
        while (g_hash_table_iter_next(&it, &key, &value))
            if (!g_hash_table_contains(seen, key)) {
                gtk_list_box_remove(GTK_LIST_BOX(session_list), value);
                g_hash_table_iter_remove(&it);
            }
        g_hash_table_unref(seen);
        manager_set_message(count ? "" : "No sessions. Agent-created desktops will appear here.");
    } else if (!listing) {
        manager_set_message("Done");
    }
    if (listing)
        refreshing = false;
    if (reply)
        json_object_put(reply);
    g_clear_error(&error);
    g_free(stdout_text);
    g_free(stderr_text);
    g_object_unref(source);
}
static void manager_rpc(struct json_object *q, bool listing) {
    GError *error = NULL;
    GSubprocess *proc = g_subprocess_new(G_SUBPROCESS_FLAGS_STDOUT_PIPE | G_SUBPROCESS_FLAGS_STDERR_PIPE,
                                      &error, manager_cli, "_manager-rpc", json_object_to_json_string_ext(q, JSON_C_TO_STRING_PLAIN), NULL);
    if (!proc) {
        manager_set_message(error->message);
        g_error_free(error);
        if (listing)
            refreshing = false;
    } else
        g_subprocess_communicate_utf8_async(proc, NULL, NULL, manager_reply, GINT_TO_POINTER(listing));
    json_object_put(q);
}
static gboolean manager_refresh(gpointer data) {
    if (!refreshing) {
        refreshing = true;
        struct json_object *q = json_object_new_object();
        json_object_object_add(q, "op", json_object_new_string("call"));
        json_object_object_add(q, "name", json_object_new_string("list_sessions"));
        json_object_object_add(q, "arguments", json_object_new_object());
        manager_rpc(q, true);
    }
    return G_SOURCE_CONTINUE;
}
static void manager_stop(GtkButton *button, gpointer data) {
    if (!selected_id)
        return;
    struct json_object *q = json_object_new_object(), *args = json_object_new_object();
    json_object_object_add(q, "op", json_object_new_string("call"));
    json_object_object_add(q, "name", json_object_new_string("stop_session"));
    json_object_object_add(args, "session_id", json_object_new_string(selected_id));
    json_object_object_add(q, "arguments", args);
    manager_rpc(q, false);
}
static void manager_clear_attention(GtkListBox *list, GtkListBoxRow *row, gpointer data) {
    const char *id = g_object_get_data(G_OBJECT(row), "session-id");
    struct json_object *session = g_object_get_data(G_OBJECT(row), "session");
    if (!id || !json_member(session, "attention"))
        return;
    struct json_object *q = json_object_new_object();
    json_object_object_add(q, "op", json_object_new_string("attention_clear"));
    json_object_object_add(q, "session_id", json_object_new_string(id));
    manager_rpc(q, false);
}
static void manager_resize(GtkButton *button, gpointer data) {
    if (!selected_id)
        return;
    struct json_object *q = json_object_new_object(), *payload = json_object_new_object();
    json_object_object_add(q, "op", json_object_new_string("route"));
    json_object_object_add(q, "session_id", json_object_new_string(selected_id));
    json_object_object_add(payload, "op", json_object_new_string("resize"));
    json_object_object_add(payload, "width", json_object_new_int(gtk_spin_button_get_value_as_int(GTK_SPIN_BUTTON(desktop_width))));
    json_object_object_add(payload, "height", json_object_new_int(gtk_spin_button_get_value_as_int(GTK_SPIN_BUTTON(desktop_height))));
    json_object_object_add(q, "payload", payload);
    manager_rpc(q, false);
}
static void manager_build(GtkWidget *box, GtkWidget *bar, const char *cli) {
    manager_cli = cli;
    session_rows = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, NULL);
    GtkWidget *pane = gtk_paned_new(GTK_ORIENTATION_HORIZONTAL);
    gtk_widget_add_css_class(pane, "ncu-session-pane");
    gtk_widget_set_margin_start(pane, 8);
    gtk_widget_set_margin_end(pane, 8);
    gtk_widget_set_margin_top(pane, 8);
    GtkWidget *sidebar = gtk_box_new(GTK_ORIENTATION_VERTICAL, 0);
    gtk_widget_add_css_class(sidebar, "ncu-session-sidebar");
    gtk_widget_set_overflow(sidebar, GTK_OVERFLOW_HIDDEN);
    GtkCssProvider *css = gtk_css_provider_new();
    gtk_css_provider_load_from_string(css,
        ".ncu-session-pane > separator { background: transparent;"
        " min-width: 8px; margin: 0; padding: 0; border: none; box-shadow: none; }"
        ".ncu-session-sidebar { background-color: @theme_base_color;"
        " border: 1px solid alpha(currentColor, 0.15); border-radius: 10px; }"
        ".ncu-session-list { background: transparent; padding: 8px; }"
        ".ncu-session-list > row { border-radius: 8px; margin-bottom: 8px;"
        " border: 1px solid alpha(currentColor, 0.12);"
        " background-color: alpha(currentColor, 0.035); }"
        ".ncu-session-list > row:hover { background-color: alpha(currentColor, 0.07); }"
        ".ncu-session-list > row:selected { background-color: @theme_selected_bg_color;"
        " color: @theme_selected_fg_color; }");
    gtk_style_context_add_provider_for_display(gtk_widget_get_display(box),
        GTK_STYLE_PROVIDER(css), GTK_STYLE_PROVIDER_PRIORITY_APPLICATION);
    g_object_unref(css);
    GtkWidget *heading = gtk_label_new("Sessions");
    gtk_label_set_xalign(GTK_LABEL(heading), 0);
    gtk_widget_add_css_class(heading, "heading");
    gtk_widget_set_margin_start(heading, 12);
    gtk_widget_set_margin_end(heading, 12);
    gtk_widget_set_margin_top(heading, 12);
    gtk_widget_set_margin_bottom(heading, 2);
    gtk_box_append(GTK_BOX(sidebar), heading);
    session_list = gtk_list_box_new();
    gtk_widget_add_css_class(session_list, "ncu-session-list");
    gtk_list_box_set_selection_mode(GTK_LIST_BOX(session_list), GTK_SELECTION_SINGLE);
    gtk_list_box_set_activate_on_single_click(GTK_LIST_BOX(session_list), TRUE);
    GtkWidget *scroll = gtk_scrolled_window_new();
    gtk_scrolled_window_set_child(GTK_SCROLLED_WINDOW(scroll), session_list);
    gtk_widget_set_size_request(scroll, 260, -1);
    gtk_widget_set_vexpand(scroll, TRUE);
    gtk_box_append(GTK_BOX(sidebar), scroll);
    gtk_paned_set_start_child(GTK_PANED(pane), sidebar);
    gtk_paned_set_resize_start_child(GTK_PANED(pane), FALSE);
    GtkWidget *desktop = gtk_box_new(GTK_ORIENTATION_VERTICAL, 0);
    gtk_box_append(GTK_BOX(desktop), bar);
    gtk_box_append(GTK_BOX(desktop), picture);
    gtk_paned_set_end_child(GTK_PANED(pane), desktop);
    gtk_widget_set_vexpand(pane, TRUE);
    gtk_box_append(GTK_BOX(box), pane);
    GtkWidget *options = gtk_box_new(GTK_ORIENTATION_HORIZONTAL, 8);
    gtk_widget_set_valign(options, GTK_ALIGN_CENTER);
    gtk_widget_set_margin_start(options, 8);
    gtk_widget_set_margin_end(options, 8);
    gtk_widget_set_margin_top(options, 8);
    gtk_widget_set_margin_bottom(options, 8);
    gtk_box_append(GTK_BOX(box), options);
    reconnect = gtk_button_new_with_label("Reconnect viewer");
    stop_button = gtk_button_new_with_label("Stop session");
    gtk_widget_set_tooltip_text(stop_button, "Terminates this desktop and all its launched applications");
    gtk_widget_add_css_class(stop_button, "destructive-action");
    gtk_box_append(GTK_BOX(options), reconnect);
    desktop_width = gtk_spin_button_new_with_range(320, 7680, 16);
    desktop_height = gtk_spin_button_new_with_range(240, 4320, 16);
    gtk_spin_button_set_value(GTK_SPIN_BUTTON(desktop_width), 1280);
    gtk_spin_button_set_value(GTK_SPIN_BUTTON(desktop_height), 800);
    gtk_box_append(GTK_BOX(options), desktop_width);
    gtk_box_append(GTK_BOX(options), desktop_height);
    resize_button = gtk_button_new_with_label("Set desktop size");
    gtk_widget_set_tooltip_text(resize_button, "Changes output resolution and invalidates agent observations");
    gtk_box_append(GTK_BOX(options), resize_button);
    gtk_box_append(GTK_BOX(options), stop_button);
    for (GtkWidget *child = gtk_widget_get_first_child(options); child;
         child = gtk_widget_get_next_sibling(child))
        gtk_widget_set_valign(child, GTK_ALIGN_CENTER);
    manager_message = gtk_label_new("Loading sessions…");
    gtk_label_set_wrap(GTK_LABEL(manager_message), TRUE);
    gtk_box_append(GTK_BOX(box), manager_message);
    gtk_widget_set_sensitive(take, FALSE);
    gtk_widget_set_sensitive(resume, FALSE);
    manager_update_selection();
    g_signal_connect(session_list, "row-selected", G_CALLBACK(manager_selected), NULL);
    g_signal_connect(session_list, "row-activated", G_CALLBACK(manager_clear_attention), NULL);
    g_signal_connect(reconnect, "clicked", G_CALLBACK(reconnect_viewer), NULL);
    g_signal_connect(stop_button, "clicked", G_CALLBACK(manager_stop), NULL);
    g_signal_connect(resize_button, "clicked", G_CALLBACK(manager_resize), NULL);
    manager_refresh(NULL);
    g_timeout_add(1000, manager_refresh, NULL);
}
