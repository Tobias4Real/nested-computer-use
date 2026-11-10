/* Included by preview.c so both entry points share the native viewer. Registry
 * I/O is asynchronous and never runs on the capture/input path. */
static const char *manager_cli;
static GtkWidget *session_list, *manager_message, *stop_button, *resize_button;
static GtkWidget *desktop_width, *desktop_height, *reconnect;
static GtkWidget *session_details;
static GtkWidget *stop_toast, *stop_toast_label;
static guint stop_toast_timeout;
enum { DETAIL_NAME, DETAIL_STATE, DETAIL_CONTROL, DETAIL_OWNER, DETAIL_TASK,
       DETAIL_WINDOWS, DETAIL_ATTENTION, DETAIL_ERROR, DETAIL_COUNT };
static GtkWidget *detail_keys[DETAIL_COUNT], *detail_values[DETAIL_COUNT];
static GHashTable *session_rows;
static bool refreshing;

static gboolean manager_hide_stop_toast(gpointer data) {
    gtk_revealer_set_reveal_child(GTK_REVEALER(stop_toast), FALSE);
    stop_toast_timeout = 0;
    return G_SOURCE_REMOVE;
}
static void manager_show_stop_toast(const char *message) {
    if (stop_toast_timeout)
        g_source_remove(stop_toast_timeout);
    gtk_label_set_text(GTK_LABEL(stop_toast_label), message);
    gtk_revealer_set_reveal_child(GTK_REVEALER(stop_toast), TRUE);
    stop_toast_timeout = g_timeout_add(5000, manager_hide_stop_toast, NULL);
}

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
/* Show one actionable state; retain all underlying fields in the details. */
static const char *manager_session_state(struct json_object *session, const char **style) {
    const char *state = json_string(session, "state");
    *style = NULL;
    if (!strcmp(state, "failed")) {
        *style = "error";
        return "Failed";
    }
    if (json_member(session, "attention")) {
        *style = "attention";
        return "Needs you";
    }
    if (!strcmp(state, "stopped") || !strcmp(state, "cleaned"))
        return "Stopped";
    if (!strcmp(state, "starting"))
        return "Starting";
    if (!strcmp(state, "stopping"))
        return "Stopping";
    if (!strcmp(state, "running")) {
        if (!strcmp(json_string(session, "mode"), "agent"))
            return "Agent control";
        if (!strcmp(json_string(session, "mode"), "manual"))
            return "Manual control";
    }
    *style = "error";
    return "Unavailable";
}
static void manager_detail(int field, const char *value) {
    bool visible = value && *value;
    gtk_widget_set_visible(detail_keys[field], visible);
    gtk_widget_set_visible(detail_values[field], visible);
    if (g_strcmp0(gtk_label_get_text(GTK_LABEL(detail_values[field])), value ? value : ""))
        gtk_label_set_text(GTK_LABEL(detail_values[field]), value ? value : "");
}
static void manager_update_details(struct json_object *session) {
    const char *state = json_string(session, "state");
    bool running = !strcmp(state, "running");
    const char *state_text = !strcmp(state, "stopped") || !strcmp(state, "cleaned") ? "Stopped"
                           : running ? "Running"
                           : !strcmp(state, "starting") ? "Starting"
                           : !strcmp(state, "stopping") ? "Stopping"
                           : !strcmp(state, "failed") ? "Failed" : "Unavailable";
    const char *mode = json_string(session, "mode");
    manager_detail(DETAIL_NAME, json_string(session, "name"));
    manager_detail(DETAIL_STATE, state_text);
    manager_detail(DETAIL_CONTROL, running ? (!strcmp(mode, "agent") ? "Agent control"
                                            : !strcmp(mode, "manual") ? "Manual control"
                                            : "Unavailable") : "");
    manager_detail(DETAIL_OWNER, running ? json_string(session, "owner") : "");
    manager_detail(DETAIL_TASK, json_string(session, "task"));
    GString *windows_text = g_string_new(NULL);
    struct json_object *windows = json_member(session, "windows");
    for (size_t i = 0; i < array_length(windows); i++) {
        const char *title = json_string(json_object_array_get_idx(windows, i), "title");
        if (*title)
            g_string_append_printf(windows_text, "%s%s", windows_text->len ? ", " : "", title);
    }
    struct json_object *apps = json_member(json_member(session, "applications"), "applications");
    bool has_windows = windows_text->len > 0;
    if (!has_windows)
        for (size_t i = 0; i < array_length(apps); i++) {
            struct json_object *app = json_object_array_get_idx(apps, i);
            struct json_object *argv = json_member(app, "argv");
            if (!json_member(app, "returncode") && array_length(argv))
                g_string_append_printf(windows_text, "%s%s", windows_text->len ? ", " : "",
                                       json_object_get_string(json_object_array_get_idx(argv, 0)));
        }
    gtk_label_set_text(GTK_LABEL(detail_keys[DETAIL_WINDOWS]), has_windows ? "Windows" : "Applications");
    manager_detail(DETAIL_WINDOWS, windows_text->str);
    g_string_free(windows_text, TRUE);
    manager_detail(DETAIL_ATTENTION, json_string(json_member(session, "attention"), "message"));
    /* Registry errors can outlive the failed probe, including after a normal stop. */
    gtk_label_set_text(GTK_LABEL(detail_keys[DETAIL_ERROR]),
                       !strcmp(state, "failed") ? "Error" : "Last diagnostic");
    manager_detail(DETAIL_ERROR, json_string(session, "error"));
}
static void manager_update_selection(void) {
    GtkWidget *row = selected_id ? g_hash_table_lookup(session_rows, selected_id) : NULL;
    struct json_object *session = row ? g_object_get_data(G_OBJECT(row), "session") : NULL;
    const char *state = json_string(session, "state");
    bool running = !strcmp(state, "running");
    gtk_widget_set_visible(session_details, session != NULL);
    if (session)
        manager_update_details(session);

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
        GString *stopped = g_string_new(NULL);
        size_t count = array_length(sessions);
        for (size_t i = 0; i < count; i++) {
            struct json_object *session = json_object_array_get_idx(sessions, i);
            const char *state = json_string(session, "state");
            const char *id = json_string(session, "session_id");
            /* Retain terminal records for diagnosis, outside the active list. */
            if (!strcmp(state, "stopped") || !strcmp(state, "cleaned")) {
                if (g_hash_table_contains(session_rows, id)) {
                    const char *actor = json_string(session, "stopped_by");
                    const char *suffix = !strcmp(actor, "agent") ? " (by agent)" : "";
                    g_string_append_printf(stopped, "%sSession %s stopped%s",
                                           stopped->len ? "\n" : "", json_string(session, "name"), suffix);
                }
                continue;
            }
            g_hash_table_add(seen, (gpointer)id);
            GtkWidget *row = g_hash_table_lookup(session_rows, id);
            if (!row) {
                row = gtk_list_box_row_new();
                GtkWidget *content = gtk_box_new(GTK_ORIENTATION_HORIZONTAL, 12);
                gtk_widget_set_size_request(content, -1, 44);
                gtk_widget_set_margin_start(content, 12);
                gtk_widget_set_margin_end(content, 12);
                GtkWidget *name = gtk_label_new("");
                gtk_label_set_xalign(GTK_LABEL(name), 0);
                gtk_label_set_ellipsize(GTK_LABEL(name), PANGO_ELLIPSIZE_END);
                gtk_label_set_width_chars(GTK_LABEL(name), 1);
                gtk_widget_set_hexpand(name, TRUE);
                gtk_widget_add_css_class(name, "ncu-session-name");
                GtkWidget *state_label = gtk_label_new("");
                gtk_widget_add_css_class(state_label, "ncu-session-state");
                gtk_box_append(GTK_BOX(content), name);
                gtk_box_append(GTK_BOX(content), state_label);
                gtk_list_box_row_set_child(GTK_LIST_BOX_ROW(row), content);
                g_object_set_data_full(G_OBJECT(row), "session-id", g_strdup(id), g_free);
                g_object_set_data(G_OBJECT(row), "name", name);
                g_object_set_data(G_OBJECT(row), "state-label", state_label);
                g_hash_table_insert(session_rows, g_strdup(id), row);
                gtk_list_box_append(GTK_LIST_BOX(session_list), row);
            }
            GtkWidget *name = g_object_get_data(G_OBJECT(row), "name");
            GtkWidget *state_label = g_object_get_data(G_OBJECT(row), "state-label");
            gtk_label_set_text(GTK_LABEL(name), json_string(session, "name"));
            gtk_widget_set_tooltip_text(name, json_string(session, "name"));
            const char *style;
            gtk_label_set_text(GTK_LABEL(state_label), manager_session_state(session, &style));
            gtk_widget_remove_css_class(state_label, "error");
            gtk_widget_remove_css_class(state_label, "attention");
            if (style)
                gtk_widget_add_css_class(state_label, style);
            g_object_set_data_full(G_OBJECT(row), "session", json_object_get(session), json_destroy);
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
        manager_set_message("");
        g_hash_table_unref(seen);
        if (stopped->len)
            manager_show_stop_toast(stopped->str);
        g_string_free(stopped, TRUE);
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
    struct json_object *q = json_object_new_object();
    json_object_object_add(q, "op", json_object_new_string("stop_session"));
    json_object_object_add(q, "session_id", json_object_new_string(selected_id));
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
        ".ncu-session-list > row { border-radius: 7px; margin-bottom: 6px;"
        " padding: 0; border: 1px solid alpha(@theme_fg_color, 0.18); background: transparent; }"
        ".ncu-session-list > row:hover { background-color: alpha(currentColor, 0.07); }"
        ".ncu-session-list > row:selected { background-color: alpha(@theme_selected_bg_color, 0.12);"
        " border-color: alpha(@theme_selected_bg_color, 0.4); color: @theme_fg_color;"
        " box-shadow: none; }"
        ".ncu-session-name { font-weight: 600; }"
        ".ncu-session-state { font-size: 0.85em; color: alpha(@theme_fg_color, 0.65); }"
        ".ncu-session-state.attention { color: @warning_color; }"
        ".ncu-session-state.error { color: @error_color; }"
        ".ncu-session-toast { background-color: @theme_base_color; color: @theme_fg_color;"
        " border: 1px solid alpha(currentColor, 0.2); border-radius: 10px; padding: 12px 20px;"
        " box-shadow: 0 2px 8px alpha(black, 0.2); }");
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
    gtk_widget_set_size_request(scroll, 300, -1);
    gtk_widget_set_vexpand(scroll, TRUE);
    gtk_box_append(GTK_BOX(sidebar), scroll);
    gtk_paned_set_start_child(GTK_PANED(pane), sidebar);
    gtk_paned_set_resize_start_child(GTK_PANED(pane), FALSE);
    gtk_paned_set_shrink_start_child(GTK_PANED(pane), FALSE);
    GtkWidget *desktop = gtk_box_new(GTK_ORIENTATION_VERTICAL, 0);
    gtk_box_append(GTK_BOX(desktop), bar);
    gtk_box_append(GTK_BOX(desktop), picture);
    session_details = gtk_expander_new("Session details");
    GtkWidget *details_grid = gtk_grid_new();
    gtk_grid_set_column_spacing(GTK_GRID(details_grid), 16);
    gtk_grid_set_row_spacing(GTK_GRID(details_grid), 8);
    gtk_widget_set_margin_top(details_grid, 12);
    const char *keys[DETAIL_COUNT] = {
        "Name", "State", "Control", "Owner", "Task", "Windows", "Attention", "Error"
    };
    for (int i = 0; i < DETAIL_COUNT; i++) {
        detail_keys[i] = gtk_label_new(keys[i]);
        gtk_label_set_xalign(GTK_LABEL(detail_keys[i]), 0);
        gtk_widget_set_valign(detail_keys[i], GTK_ALIGN_START);
        gtk_widget_add_css_class(detail_keys[i], "dim-label");
        detail_values[i] = gtk_label_new("");
        gtk_label_set_xalign(GTK_LABEL(detail_values[i]), 0);
        gtk_label_set_wrap(GTK_LABEL(detail_values[i]), TRUE);
        gtk_label_set_wrap_mode(GTK_LABEL(detail_values[i]), PANGO_WRAP_WORD_CHAR);
        gtk_label_set_selectable(GTK_LABEL(detail_values[i]), TRUE);
        gtk_widget_set_hexpand(detail_values[i], TRUE);
        gtk_widget_set_valign(detail_values[i], GTK_ALIGN_START);
        gtk_grid_attach(GTK_GRID(details_grid), detail_keys[i], 0, i, 1, 1);
        gtk_grid_attach(GTK_GRID(details_grid), detail_values[i], 1, i, 1, 1);
    }
    gtk_widget_add_css_class(detail_values[DETAIL_NAME], "heading");
    /* Bound wrapped details independently of the paned window's minimum size.
     * Otherwise GTK can measure the grid at a very narrow width and require
     * hundreds of pixels of height during hover/style size negotiation. */
    GtkWidget *details_scroll = gtk_scrolled_window_new();
    gtk_scrolled_window_set_policy(GTK_SCROLLED_WINDOW(details_scroll),
                                   GTK_POLICY_NEVER, GTK_POLICY_AUTOMATIC);
    gtk_scrolled_window_set_propagate_natural_height(GTK_SCROLLED_WINDOW(details_scroll), TRUE);
    gtk_scrolled_window_set_max_content_height(GTK_SCROLLED_WINDOW(details_scroll), 240);
    gtk_scrolled_window_set_child(GTK_SCROLLED_WINDOW(details_scroll), details_grid);
    gtk_expander_set_child(GTK_EXPANDER(session_details), details_scroll);
    gtk_widget_set_margin_start(session_details, 12);
    gtk_widget_set_margin_end(session_details, 12);
    gtk_widget_set_margin_top(session_details, 8);
    gtk_widget_set_margin_bottom(session_details, 8);
    gtk_box_append(GTK_BOX(desktop), session_details);
    gtk_paned_set_end_child(GTK_PANED(pane), desktop);
    gtk_widget_set_vexpand(pane, TRUE);
    GtkWidget *overlay = gtk_overlay_new();
    gtk_overlay_set_child(GTK_OVERLAY(overlay), pane);
    stop_toast = gtk_revealer_new();
    gtk_revealer_set_transition_type(GTK_REVEALER(stop_toast), GTK_REVEALER_TRANSITION_TYPE_SLIDE_UP);
    gtk_widget_set_halign(stop_toast, GTK_ALIGN_CENTER);
    gtk_widget_set_valign(stop_toast, GTK_ALIGN_END);
    gtk_widget_set_margin_start(stop_toast, 16);
    gtk_widget_set_margin_end(stop_toast, 16);
    gtk_widget_set_margin_bottom(stop_toast, 16);
    stop_toast_label = gtk_label_new("");
    gtk_label_set_wrap(GTK_LABEL(stop_toast_label), TRUE);
    gtk_label_set_wrap_mode(GTK_LABEL(stop_toast_label), PANGO_WRAP_WORD_CHAR);
    gtk_widget_add_css_class(stop_toast_label, "ncu-session-toast");
    gtk_revealer_set_child(GTK_REVEALER(stop_toast), stop_toast_label);
    gtk_overlay_add_overlay(GTK_OVERLAY(overlay), stop_toast);
    gtk_box_append(GTK_BOX(box), overlay);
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
