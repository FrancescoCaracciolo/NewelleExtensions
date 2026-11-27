"""API Request Logs — a Newelle user extension.

A viewer for the NDJSON request log written by the built-in OpenAI-compatible
API server (``APIInterface``). The UI is two-pane:
  • left: a selector listing each logged chat-completion request;
  • right: the request's messages rendered as a chat transcript, plus the
    assistant response that came back.

New requests appear in the selector in real time; selecting one shows its
chat-format view.

------------------------------------------------------------------------
Installation
------------------------------------------------------------------------
Either:
  • Settings → Extensions → "Install extension from file…" and pick this file,
OR
  • Copy this file into your extensions directory:
      native:  ~/.config/newelle/extensions/
      flatpak: ~/.var/app/io.github.qwersyk.Newelle/config/newelle/extensions/

Then enable it from Settings → Extensions and open it from the "+" new-tab menu.
------------------------------------------------------------------------

This file is intentionally self-contained: it contains both the extension
class and the mini-app widget it hosts. A user extension is loaded by
``ExtensionLoader.load_extensions`` via ``importlib`` under a synthetic module
name, so it has no real package context — that's why all imports below are
absolute (``newelle.…``), not relative.
"""

import gettext
import json
import os
import re

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from newelle.extensions import NewelleExtension
from newelle.handlers import TabButtonDescription
from newelle.handlers.interfaces.api_handler import APIInterface

_ = gettext.gettext

# Poll the log file this often (ms) for new appended lines.
_POLL_INTERVAL_MS = 1500
# Cap the number of request groups kept in memory (the file is the source of
# truth; we just don't want an unbounded in-memory list).
_MAX_REQUESTS = 500
# Extracts the completion id embedded in response/stream stage strings.
_ID_RE = re.compile(r"id=(chatcmpl-[0-9a-f]+)")


def _default_log_file_path() -> str:
    """Resolve the default log path, mirroring APIInterface."""
    return APIInterface._default_log_file_path()


class RequestLogsExtension(NewelleExtension):
    id = "request-logs"
    name = "Request Logs"

    @property
    def controller(self):
        return self.ui_controller.window.controller

    def add_tab_menu_entries(self) -> list:
        return [
            TabButtonDescription(
                _("API Request Logs"),
                "text-x-generic-symbolic",
                self._open_request_logs,
            )
        ]

    def _open_request_logs(self, _tabview=None, _file=None):
        mini_app = RequestLogsMiniApp(self.controller)
        tab = self.ui_controller.add_tab(mini_app)
        tab.set_title(_("API Request Logs"))
        tab.set_icon(Gio.ThemedIcon(name="text-x-generic-symbolic"))
        return tab


class RequestLogsMiniApp(Gtk.Box):
    """Two-pane viewer for ``api_logs.jsonl``.

    The left pane is a selector of logged chat-completion requests; the right
    pane renders the selected request's ``messages`` array as a chat
    transcript and appends the assistant response. New requests are picked up
    by polling the log file.
    """

    def __init__(self, controller, **kwargs):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.controller = controller

        # Tail state
        self._poll_source_id = None
        self._file_offset = 0  # byte offset already consumed
        # Request groups, newest-last. Each group is a dict:
        #   {timestamp, flavor ("v1"/"v2"), model, messages, response,
        #    response_stage, status, completion_id, notes}
        self._requests = []
        self._selected_index = None
        self._auto_select_latest = True
        # Whether the chat pane is currently scrolled to the bottom (so we can
        # auto-scroll only when the user isn't reading history).
        self._chat_at_bottom = True
        # Filled in _build_ui with the row-selected signal handler id, so
        # programmatic selection can block it.
        self._row_selected_handler = None

        self._log_path = self._resolve_log_path()

        self._build_ui()
        self._apply_css()

        # Track widget lifecycle so we stop polling when the tab is closed /
        # detached, mirroring the skill editor mini-app.
        self.connect("notify::root", self._on_root_changed)
        # Read the whole file once so the selector shows past requests, then
        # keep polling for appends.
        self._load_full_file()
        self._refresh_selector()
        self._start_polling()

    # ── UI construction ──────────────────────────────────────────────────

    def _build_ui(self):
        # Toolbar
        toolbar = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            margin_start=12,
            margin_end=12,
            margin_top=8,
            margin_bottom=8,
        )

        path_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        toolbar.append(Gtk.Label(
            label=os.path.basename(self._log_path) if self._log_path else _("(no path)"),
            xalign=0,
            ellipsize=True,
            tooltip_text=self._log_path,
            css_classes=["heading"],
        ))
        toolbar.append(Gtk.Label(
            label=self._log_path or _("Log file path not configured"),
            xalign=0,
            ellipsize=True,
            css_classes=["caption"],
        ))
        self.count_label = Gtk.Label(
            label=_("0 requests"),
            css_classes=["caption", "dim-label"],
        )
        toolbar.append(self.count_label)

        self.pause_button = Gtk.ToggleButton(
            icon_name="media-playback-pause-symbolic",
            tooltip_text=_("Pause live updates"),
        )
        self.pause_button.connect("toggled", self._on_pause_toggled)
        toolbar.append(self.pause_button)

        clear_button = Gtk.Button(
            icon_name="edit-clear-all-symbolic",
            tooltip_text=_("Clear displayed entries"),
            css_classes=["flat"],
        )
        clear_button.connect("clicked", self._on_clear_clicked)
        toolbar.append(clear_button)

        open_folder_button = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=_("Reveal log file"),
            css_classes=["flat"],
        )
        open_folder_button.connect("clicked", self._on_reveal_clicked)
        toolbar.append(open_folder_button)

        self.append(toolbar)
        self.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Two-pane content. We use an Adw.OverlaySplitView so the sidebar can
        # collapse on narrow widths (e.g. detached tab).
        self.split = Adw.OverlaySplitView(
            sidebar_position=Gtk.PackType.START,
            min_sidebar_width=220,
            sidebar_width_fraction=0.32,
            vexpand=True,
        )

        # ── Left pane: request selector ──
        sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.request_list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.SINGLE,
            activate_on_single_click=True,
            css_classes=["navigation-sidebar"],
        )
        self._row_selected_handler = self.request_list.connect(
            "row-selected", self._on_request_selected
        )
        list_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            vexpand=True,
        )
        list_scroll.set_child(self.request_list)
        sidebar_box.append(list_scroll)
        # Sidebar empty state.
        self.sidebar_empty = Adw.StatusPage(
            icon_name="text-x-generic-symbolic",
            title=_("No requests"),
            description=_(
                "Enable “Save API logs to a JSON file” in the API interface "
                "settings, then send a request."
            ),
            vexpand=True,
        )
        sidebar_box.append(self.sidebar_empty)
        self.split.set_sidebar(sidebar_box)

        # ── Right pane: chat view ──
        self.chat_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            vexpand=True,
        )
        vadj = self.chat_scroll.get_vadjustment()
        vadj.connect("value-changed", self._on_chat_scroll_changed)
        vadj.connect("changed", self._on_chat_scroll_changed)
        # The chat content is wrapped in an Adw.Clamp for readable line width.
        self.chat_clamp = Adw.Clamp(
            maximum_size=900,
            tightening_threshold=600,
            margin_start=12,
            margin_end=12,
            margin_top=12,
            margin_bottom=12,
        )
        self.chat_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.chat_clamp.set_child(self.chat_box)
        self.chat_scroll.set_child(self.chat_clamp)
        # Right-pane empty state (nothing selected yet).
        self.chat_empty = Adw.StatusPage(
            icon_name="go-previous-symbolic",
            title=_("Select a request"),
            description=_("Pick a request on the left to see its messages."),
            vexpand=True,
        )
        # Stack to swap between chat content and the "select a request" page.
        self.content_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.content_stack.add_named(self.chat_scroll, "chat")
        self.content_stack.add_named(self.chat_empty, "empty")
        self.content_stack.set_visible_child(self.chat_empty)
        self.split.set_content(self.content_stack)

        self.append(self.split)

    def _apply_css(self):
        css = """
        .rl-msg {
            padding: 8px 12px;
            border-radius: 12px;
        }
        .rl-msg-user {
            background-color: @blue_3;
            margin-left: 40px;
        }
        .rl-msg-assistant {
            background-color: @green_3;
            margin-right: 40px;
        }
        .rl-msg-system {
            background-color: alpha(@theme_fg_color, 0.08);
            margin-left: 24px;
            margin-right: 24px;
        }
        .rl-msg-tool {
            background-color: @yellow_3;
            margin-left: 24px;
            margin-right: 24px;
        }
        .rl-msg-error {
            background-color: @red_3;
            margin-left: 24px;
            margin-right: 24px;
        }
        .rl-msg-meta {
            background-color: alpha(@theme_fg_color, 0.05);
            margin-left: 24px;
            margin-right: 24px;
        }
        .rl-text {
            font-family: monospace;
        }
        .rl-role {
            font-weight: bold;
            font-size: 9pt;
        }
        .rl-row-title {
            font-weight: bold;
        }
        .rl-request-row {
            padding: 6px 10px;
        }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css.encode())
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    # ── Log path resolution ──────────────────────────────────────────────

    def _resolve_log_path(self) -> str:
        """Find the log path the API interface will actually write to.

        The API interface stores its settings in its own handler-settings
        store (not the app GSettings schema), reachable only through the
        interface instance. We mirror the interface's own default resolution
        instead — which is what an unconfigured ``log_file_path`` setting
        falls back to anyway — so the viewer and the writer agree on the
        common case.
        """
        return _default_log_file_path()

    # ── File reading ─────────────────────────────────────────────────────

    def _load_full_file(self):
        """Read the whole log from the start and reset the tail offset to EOF."""
        self._requests = []
        if not self._log_path or not os.path.isfile(self._log_path):
            self._file_offset = 0
            return
        try:
            with open(self._log_path, "r", encoding="utf-8") as f:
                for line in f:
                    self._ingest_line(line)
                self._file_offset = f.tell()
        except OSError:
            self._file_offset = 0

    def _poll_new_lines(self):
        if not self._log_path or not os.path.isfile(self._log_path):
            return
        try:
            size = os.path.getsize(self._log_path)
        except OSError:
            return
        # Truncation/rotation: file shrank → re-read from the start.
        if size < self._file_offset:
            self._load_full_file()
            self._refresh_selector()
            return
        if size == self._file_offset:
            return
        try:
            with open(self._log_path, "r", encoding="utf-8") as f:
                f.seek(self._file_offset)
                chunk = f.read()
                self._file_offset = f.tell()
        except OSError:
            return
        if not chunk:
            return
        changed = False
        for line in chunk.splitlines():
            if self._ingest_line(line):
                changed = True
        if changed:
            self._refresh_selector()

    def _ingest_line(self, raw_line: str) -> bool:
        """Fold one NDJSON line into the request groups.

        Returns True if the in-memory request list changed (so the caller can
        refresh the selector). Entries that aren't part of a chat completion
        (loose ``event`` lines) are attached to the current group as notes, or
        dropped if there's no open group.
        """
        raw_line = raw_line.strip()
        if not raw_line:
            return False
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            return False
        stage = str(obj.get("stage", ""))
        payload = obj.get("payload", obj)
        timestamp = str(obj.get("timestamp", ""))

        flavor = "v2" if stage.startswith("v2 ") else "v1"

        if self._is_request_stage(stage):
            group = {
                "timestamp": timestamp,
                "flavor": flavor,
                "model": self._extract_model(payload),
                "messages": self._extract_messages(payload),
                "response": None,
                "response_stage": None,
                "status": "pending",
                "completion_id": None,
                "notes": [],
            }
            self._requests.append(group)
            self._cap_requests()
            return True

        # Everything else attaches to the most recent open group of the same
        # flavor (request entries have no id, so we pair by log order).
        group = self._current_open_group(flavor)
        if group is None:
            # No open group to attach to — ignore stray event/response lines.
            return False

        if self._is_response_stage(stage):
            group["response"] = self._extract_response_text(stage, payload)
            group["response_stage"] = stage
            group["status"] = self._classify_response_status(stage)
            cid = _ID_RE.search(stage)
            if cid:
                group["completion_id"] = cid.group(1)
            elif isinstance(payload, dict) and payload.get("id"):
                group["completion_id"] = str(payload["id"])
            return True

        # Auxiliary line (routing event, command response, etc.).
        group["notes"].append({"stage": stage, "payload": payload, "timestamp": timestamp})
        return True

    def _current_open_group(self, flavor: str):
        """Return the most recent group of ``flavor`` that has no response yet."""
        for group in reversed(self._requests):
            if group["flavor"] != flavor:
                continue
            if group["response"] is None and group["status"] != "error":
                return group
        # Fall back to the most recent group of this flavor, even if closed,
        # so late auxiliary lines still land somewhere sensible.
        for group in reversed(self._requests):
            if group["flavor"] == flavor:
                return group
        return None

    def _cap_requests(self):
        if len(self._requests) > _MAX_REQUESTS:
            del self._requests[: len(self._requests) - _MAX_REQUESTS]

    # ── Stage classification & payload extraction ────────────────────────

    @staticmethod
    def _is_request_stage(stage: str) -> bool:
        s = stage.lower()
        # A "raw body" request opens a new group. The "system prompt + history"
        # variant is an alternate internal representation; treat it as a new
        # request only if no raw-body request was logged (defensive).
        return (
            s.startswith("request (raw body)")
            or s.startswith("v2 request (raw body)")
        )

    @staticmethod
    def _is_response_stage(stage: str) -> bool:
        s = stage.lower()
        return (
            s.startswith("response (")
            or s.startswith("v2 response (")
            or "stream end" in s
            or "stream error" in s
            or "stream paused" in s
        )

    @staticmethod
    def _extract_model(payload) -> str:
        if isinstance(payload, dict):
            return str(payload.get("model") or "")
        return ""

    @staticmethod
    def _extract_messages(payload):
        """Return the list of {role, content} dicts from a request payload."""
        if not isinstance(payload, dict):
            return []
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return []
        out = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "")
            content = msg.get("content")
            if content is None:
                # Tool-call-only assistant messages have no content.
                content = ""
            out.append({"role": role, "content": content, "raw": msg})
        return out

    @staticmethod
    def _extract_response_text(stage: str, payload) -> str:
        """Pull the assistant's reply text out of a response/stream payload.

        Branches on the stage string because streaming and non-streaming
        entries carry the text under different keys.
        """
        s = stage.lower()
        if isinstance(payload, dict):
            # Non-stream OpenAI-style response.
            choices = payload.get("choices")
            if isinstance(choices, list) and choices:
                first = choices[0]
                if isinstance(first, dict):
                    msg = first.get("message")
                    if isinstance(msg, dict) and msg.get("content") is not None:
                        return str(msg["content"])
            # v1 stream end.
            if "assistant_raw" in payload and s.startswith("response (stream end"):
                return str(payload.get("assistant_raw") or "")
            # v2 stream end / error / paused.
            if "assistant_message" in payload:
                base = str(payload.get("assistant_message") or "")
                err = payload.get("stream_error")
                if err:
                    base += f"\n\n[stream error: {err}]"
                return base
            # v2 command response.
            if "response" in payload and s.startswith("v2 command response"):
                return str(payload.get("response") or "")
        if isinstance(payload, str):
            return payload
        try:
            return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        except (TypeError, ValueError):
            return str(payload)

    @staticmethod
    def _classify_response_status(stage: str) -> str:
        s = stage.lower()
        if "error" in s:
            return "error"
        if "paused" in s:
            return "paused"
        return "done"

    # ── Selector (left pane) ─────────────────────────────────────────────

    def _refresh_selector(self):
        """Rebuild the left-pane list and update the count label."""
        # Remember which row was selected so we can preserve the selection.
        selected_key = None
        if 0 <= (self._selected_index or -1) < len(self._requests):
            g = self._requests[self._selected_index]
            selected_key = (g["timestamp"], g.get("completion_id"), g["flavor"])

        # Clear existing rows.
        child = self.request_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.request_list.remove(child)
            child = nxt

        self.sidebar_empty.set_visible(not self._requests)
        self.request_list.set_visible(bool(self._requests))
        self.count_label.set_label(_("{} requests").format(len(self._requests)))

        restore_index = None
        for index, group in enumerate(self._requests):
            row = self._build_request_row(group)
            row._rl_index = index  # stash for the selection handler
            self.request_list.append(row)
            if selected_key is not None and restore_index is None:
                if (group["timestamp"], group.get("completion_id"), group["flavor"]) == selected_key:
                    restore_index = index

        # Restore selection, or auto-select the latest if nothing was chosen.
        if restore_index is not None:
            self._select_silent(restore_index)
        elif self._auto_select_latest and self._requests:
            self._select_silent(len(self._requests) - 1)
        elif not self._requests:
            self._selected_index = None
            self.content_stack.set_visible_child(self.chat_empty)

    def _select_silent(self, index: int):
        """Select a row without triggering the selection handler's reload."""
        row = self.request_list.get_row_at_index(index)
        if row is None:
            return
        # Block the handler while we programmatically select, then render once.
        self._selected_index = index
        handler = getattr(self, "_row_selected_handler", None)
        if handler is not None:
            self.request_list.handler_block(handler)
        self.request_list.select_row(row)
        if handler is not None:
            self.request_list.handler_unblock(handler)
        self._render_chat(index)

    def _build_request_row(self, group: dict) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(
            selectable=True,
            css_classes=["rl-request-row"],
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)

        title_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        flavor_label = "v2" if group["flavor"] == "v2" else "v1"
        title_line.append(Gtk.Label(
            label=flavor_label,
            css_classes=["caption", "rl-role"],
            halign=Gtk.Align.START,
        ))
        status = group["status"]
        status_label = {
            "pending": _("pending"),
            "done": _("done"),
            "error": _("error"),
            "paused": _("paused"),
        }.get(status, status)
        status_css = {
            "pending": ["caption", "dim-label"],
            "done": ["caption", "success"],
            "error": ["caption", "error"],
            "paused": ["caption", "warning"],
        }.get(status, ["caption"])
        title_line.append(Gtk.Label(
            label=status_label,
            css_classes=status_css,
            halign=Gtk.Align.START,
        ))
        if group["model"]:
            title_line.append(Gtk.Label(
                label=group["model"],
                css_classes=["caption", "dim-label"],
                ellipsize=True,
                halign=Gtk.Align.START,
                hexpand=True,
            ))
        box.append(title_line)

        # Preview: the last user message, or a fallback.
        preview = self._preview_text(group)
        box.append(Gtk.Label(
            label=preview,
            xalign=0,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            max_width_chars=40,
            lines=2,
            ellipsize=Pango.EllipsizeMode.END,
            css_classes=["caption"],
            halign=Gtk.Align.START,
        ))
        ts = self._format_timestamp(group["timestamp"])
        if ts:
            box.append(Gtk.Label(
                label=ts,
                xalign=0,
                css_classes=["caption", "dim-label"],
                halign=Gtk.Align.START,
            ))

        row.set_child(box)
        return row

    @staticmethod
    def _preview_text(group: dict) -> str:
        messages = group.get("messages") or []
        for msg in reversed(messages):
            if msg["role"] == "user" and msg["content"]:
                return str(msg["content"]).replace("\n", " ").strip()
        if messages:
            first = messages[0]
            if first["content"]:
                return str(first["content"]).replace("\n", " ").strip()
        return _("(empty request)")

    def _on_request_selected(self, _listbox, row):
        if row is None:
            return
        # The user picked a row manually — stop auto-following the latest.
        self._auto_select_latest = False
        index = getattr(row, "_rl_index", None)
        if index is None:
            return
        self._selected_index = index
        self._render_chat(index)

    # ── Chat view (right pane) ───────────────────────────────────────────

    def _render_chat(self, index: int):
        """Render the selected request's messages + response as chat bubbles."""
        if not (0 <= index < len(self._requests)):
            self.content_stack.set_visible_child(self.chat_empty)
            return
        group = self._requests[index]

        # Clear previous content.
        child = self.chat_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.chat_box.remove(child)
            child = nxt

        # Header summarising the request.
        self.chat_box.append(self._build_chat_header(group))

        messages = group.get("messages") or []
        for msg in messages:
            self.chat_box.append(self._build_message_bubble(msg["role"], msg["content"]))

        # Response / status.
        response = group.get("response")
        status = group.get("status")
        if response:
            self.chat_box.append(self._build_message_bubble("assistant", response))
        elif status == "pending":
            self.chat_box.append(self._build_meta_bubble(_("Waiting for response…")))
        elif status == "paused":
            self.chat_box.append(self._build_meta_bubble(_("Run paused for tool interaction.")))

        # Response stage / auxiliary notes (compact, collapsible).
        notes = []
        if group.get("response_stage"):
            notes.append((group["response_stage"], group.get("response") or ""))
        for note in group.get("notes", []):
            notes.append((note["stage"], note["payload"]))
        if notes:
            self.chat_box.append(self._build_notes_expander(notes))

        self.content_stack.set_visible_child(self.chat_scroll)
        # Auto-scroll the chat to the bottom when a new selection renders.
        if self._auto_scroll_chat():
            GLib.idle_add(self._scroll_chat_to_bottom)

    def _build_chat_header(self, group: dict) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_bottom=4)
        parts = []
        if group.get("model"):
            parts.append(group["model"])
        parts.append("v2" if group["flavor"] == "v2" else "v1")
        parts.append(self._format_timestamp(group["timestamp"]) or "")
        if group.get("completion_id"):
            parts.append(group["completion_id"])
        box.append(Gtk.Label(
            label="  ·  ".join(p for p in parts if p),
            xalign=0,
            css_classes=["caption", "dim-label"],
            halign=Gtk.Align.START,
            wrap=True,
        ))
        return box

    def _build_message_bubble(self, role: str, content) -> Gtk.Widget:
        text = content if isinstance(content, str) else self._format_payload(content)
        kind = self._role_kind(role)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.add_css_class("rl-msg")
        box.add_css_class(f"rl-msg-{kind}")

        role_label = Gtk.Label(
            label=role,
            xalign=0,
            css_classes=["rl-role", "dim-label"],
            halign=Gtk.Align.START,
        )
        box.append(role_label)

        body = Gtk.Label(
            label=text or "",
            xalign=0,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            selectable=True,
            css_classes=["rl-text"],
            halign=Gtk.Align.START,
        )
        box.append(body)
        return box

    def _build_meta_bubble(self, text: str) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("rl-msg")
        box.add_css_class("rl-msg-meta")
        box.append(Gtk.Label(
            label=text,
            xalign=0,
            css_classes=["dim-label"],
            halign=Gtk.Align.START,
        ))
        return box

    def _build_notes_expander(self, notes) -> Gtk.Widget:
        expander = Gtk.Expander(
            label=_("Raw log entries"),
            expanded=False,
        )
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        margin_top=6)
        for stage, payload in notes:
            entry_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            entry_box.append(Gtk.Label(
                label=stage,
                xalign=0,
                css_classes=["caption", "rl-role", "dim-label"],
                halign=Gtk.Align.START,
                wrap=True,
            ))
            entry_box.append(Gtk.Label(
                label=self._format_payload(payload),
                xalign=0,
                wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
                selectable=True,
                css_classes=["rl-text", "caption"],
                halign=Gtk.Align.START,
            ))
            inner.append(entry_box)
        expander.set_child(inner)
        return expander

    @staticmethod
    def _role_kind(role: str) -> str:
        r = (role or "").lower()
        if r == "user":
            return "user"
        if r == "assistant":
            return "assistant"
        if r == "system":
            return "system"
        if r == "tool":
            return "tool"
        return "system"

    @staticmethod
    def _format_timestamp(ts: str) -> str:
        """Render an ISO timestamp compactly; fall back to the raw string."""
        if not ts:
            return ""
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return dt.strftime("%H:%M:%S")
        except (ValueError, TypeError):
            return ts

    @staticmethod
    def _format_payload(payload) -> str:
        if isinstance(payload, str):
            return payload
        try:
            return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        except (TypeError, ValueError):
            return str(payload)

    # ── Polling ──────────────────────────────────────────────────────────

    def _start_polling(self):
        self._stop_polling()
        self._poll_source_id = GLib.timeout_add(_POLL_INTERVAL_MS, self._on_poll)

    def _stop_polling(self):
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None

    def _on_poll(self) -> bool:
        if self.pause_button.get_active():
            return True
        self._poll_new_lines()
        return True

    # ── Scrolling ────────────────────────────────────────────────────────

    def _auto_scroll_chat(self) -> bool:
        return self._chat_at_bottom

    def _on_chat_scroll_changed(self, adjustment):
        upper = adjustment.get_upper()
        page_size = adjustment.get_page_size()
        value = adjustment.get_value()
        self._chat_at_bottom = value + page_size >= upper - 2

    def _scroll_chat_to_bottom(self) -> bool:
        vadj = self.chat_scroll.get_vadjustment()
        vadj.set_value(vadj.get_upper())
        return False

    # ── Toolbar actions ──────────────────────────────────────────────────

    def _on_pause_toggled(self, button):
        if button.get_active():
            button.set_icon_name("media-playback-start-symbolic")
            button.set_tooltip_text(_("Resume live updates"))
        else:
            button.set_icon_name("media-playback-pause-symbolic")
            button.set_tooltip_text(_("Pause live updates"))
            # Resume: re-read appends, then re-follow the latest request.
            self._auto_select_latest = True
            self._poll_new_lines()
            if self._requests:
                self._select_silent(len(self._requests) - 1)

    def _on_clear_clicked(self, _button):
        """Drop the in-memory request list (the on-disk file is left alone)."""
        self._requests = []
        self._selected_index = None
        self._auto_select_latest = True
        self._refresh_selector()
        self.content_stack.set_visible_child(self.chat_empty)

    def _on_reveal_clicked(self, _button):
        if not self._log_path:
            return
        try:
            from newelle.utility.system import open_folder
            folder = os.path.dirname(self._log_path) or "."
            open_folder(folder)
        except Exception:
            pass

    # ── Lifecycle ────────────────────────────────────────────────────────

    def _on_root_changed(self, _widget, _pspec):
        # When detached/destroyed, stop polling to avoid leaking the source.
        if self.get_root() is None:
            self._stop_polling()
        else:
            if self._poll_source_id is None:
                self._start_polling()
