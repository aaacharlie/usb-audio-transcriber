#!/usr/bin/env python3
"""The desktop window: a native GTK 4 / libadwaita app over the pipeline.

    app.py                       make sure the panel server is running, then
                                 open the window
    app.py --page settings       open on a given page (home, sessions, recordings,
                                 search, settings, tools)
    app.py --connect URL --token-file PATH
                                 (internal) run the window against a running server

The window is a client of the same local API the web panel uses (panel.py),
so every button maps to the same script and the two can be used
interchangeably. It runs with a Python that has the GTK bindings
(python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1 on Debian/Ubuntu), which is usually
the system's python3 rather than the pipeline's virtual environment; app.py
finds one itself and falls back to the web page when there is none.
"""
import argparse
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

APP_ID = "io.github.aaacharlie.UsbAudioTranscriber"
TITLE = "USB Audio Transcriber"
APP_ICON_FILE = Path(__file__).resolve().parent.parent / "share" / f"{APP_ID}.svg"
BACKENDS = [("", "Configured backend"), ("command", "Command-line tool (Codex, Claude Code, ...)"),
            ("openai", "Local model (Ollama)"), ("openrouter", "OpenRouter")]
PROFILES = ["fast", "turbo", "accurate", "both"]
GI_HINT = ("The desktop window needs the GTK bindings: sudo apt install python3-gi "
           "gir1.2-gtk-4.0 gir1.2-adw-1  (opening the web panel instead)")

# The app icon is the brand: navy is the stage (the band on Home), amber is what
# you press, sky blue is sound being processed. One block of libadwaita colours
# per theme; the window loads the right one and swaps it when the theme changes.
PALETTE = {
    False: """
@define-color accent_bg_color #f59e0b;  @define-color accent_fg_color #0f172a;
@define-color accent_color #0369a1;
@define-color success_color #166534;    @define-color warning_color #92400e;
@define-color error_color #b91c1c;      @define-color window_bg_color #f3f5f9;
@define-color uat_busy #075985;         @define-color uat_neutral #475569;
@define-color uat_ok_bg #dcfce7;        @define-color uat_ok_dot #16a34a;
@define-color uat_warn_bg #fef3c7;      @define-color uat_warn_dot #d97706;
@define-color uat_bad_bg #fee2e2;       @define-color uat_bad_dot #dc2626;
@define-color uat_busy_bg #e0f2fe;      @define-color uat_busy_dot #0284c7;
@define-color uat_neutral_bg #e9edf3;   @define-color uat_neutral_dot #94a3b8;
@define-color uat_soft #e9edf3;         @define-color uat_muted #526079;
@define-color uat_hairline #dfe5ee;     @define-color uat_accent_edge #d97706;
""",
    True: """
@define-color accent_bg_color #f59e0b;  @define-color accent_fg_color #0f172a;
@define-color accent_color #7dd3fc;
@define-color success_color #86efac;    @define-color warning_color #fcd34d;
@define-color error_color #fca5a5;
@define-color window_bg_color #0b1220;  @define-color view_bg_color #101828;
@define-color headerbar_bg_color #111a2c; @define-color headerbar_backdrop_color #0b1220;
@define-color card_bg_color #141d2f;    @define-color popover_bg_color #1c2840;
@define-color dialog_bg_color #141d2f;
@define-color uat_busy #7dd3fc;         @define-color uat_neutral #cbd5e1;
@define-color uat_ok_bg rgba(34,197,94,0.16);     @define-color uat_ok_dot #22c55e;
@define-color uat_warn_bg rgba(245,158,11,0.16);  @define-color uat_warn_dot #f59e0b;
@define-color uat_bad_bg rgba(239,68,68,0.18);    @define-color uat_bad_dot #ef4444;
@define-color uat_busy_bg rgba(56,189,248,0.16);  @define-color uat_busy_dot #38bdf8;
@define-color uat_neutral_bg rgba(148,163,184,0.16); @define-color uat_neutral_dot #94a3b8;
@define-color uat_soft #1c2840;         @define-color uat_muted #9aa8bd;
@define-color uat_hairline #26344d;     @define-color uat_accent_edge rgba(217,119,6,0);
""",
}
# The same palette for text drawn with Pango (notes, search hits), which CSS cannot reach.
TONES = {
    False: {"link": "#0369a1", "muted": "#526079", "bad": "#b91c1c", "chip_bg": "#e0f2fe",
            "chip_fg": "#0369a1", "hit_bg": "#fde68a", "hit_alpha": "100%", "hit_fg": "#0f172a",
            "found_bg": "#fef3c7"},
    True: {"link": "#7dd3fc", "muted": "#9aa8bd", "bad": "#fca5a5", "chip_bg": "#1a374f",
           "chip_fg": "#7dd3fc", "hit_bg": "#f59e0b", "hit_alpha": "30%", "hit_fg": "#fde68a",
           "found_bg": "#3a2f12"},
}

# Everything else is stock libadwaita; the rules below only cover what it has no
# widget for: the band on Home, state pills and dots, the console, and the note.
CSS = """
button.suggested-action { box-shadow: inset 0 0 0 1px @uat_accent_edge; }
/* Muted text is a colour that passes AA on every surface, not the stock 55% opacity. */
.dim-label, row label.subtitle, entry > text > placeholder { opacity: 1; color: @uat_muted; }

.pill { border-radius: 999px; padding: 2px 10px; font-size: 0.85em; font-weight: 600;
        background-color: @uat_neutral_bg; color: @uat_neutral; }
.pill > .pill-dot { border-radius: 999px; min-width: 6px; min-height: 6px;
                    background-color: @uat_neutral_dot; }
.pill.ok { background-color: @uat_ok_bg; color: @success_color; }
.pill.ok > .pill-dot { background-color: @uat_ok_dot; }
.pill.warn { background-color: @uat_warn_bg; color: @warning_color; }
.pill.warn > .pill-dot { background-color: @uat_warn_dot; }
.pill.bad { background-color: @uat_bad_bg; color: @error_color; }
.pill.bad > .pill-dot { background-color: @uat_bad_dot; }
.pill.busy { background-color: @uat_busy_bg; color: @uat_busy; }
.pill.busy > .pill-dot { background-color: @uat_busy_dot; }
.chip { border-radius: 6px; padding: 1px 8px; font-size: 0.85em; font-weight: 600;
        background-color: @uat_neutral_bg; color: @uat_neutral; }

.dot { border-radius: 999px; min-width: 10px; min-height: 10px; background-color: #94a3b8; }
.dot.ok { background-color: #22c55e; }
.dot.busy { background-color: #38bdf8; }
.dot.warn { background-color: #f59e0b; }
.dot.bad { background-color: #ef4444; }
@keyframes uat-pulse { 0% { opacity: 1; } 50% { opacity: 0.35; } 100% { opacity: 1; } }
.dot.busy, .pill.busy > .pill-dot { animation: uat-pulse 1.6s ease-in-out infinite; }

.statusbar { padding: 6px 14px; border-top: 1px solid @uat_hairline; font-size: 0.92em; }

.hero { padding: 20px 24px; border-radius: 16px; color: #f8fafc;
        background-image: linear-gradient(120deg, #16233f, #1c3558);
        box-shadow: inset 0 0 0 1px rgba(148,163,184,0.18); }
.hero .dim-label { color: #b8c4d8; opacity: 1; }
.hero button:focus:focus-visible { outline-color: rgba(125,211,252,0.8); }
.hero button.ghost { background-color: rgba(255,255,255,0.10); color: #f8fafc;
                     box-shadow: inset 0 0 0 1px rgba(255,255,255,0.22); }
.hero button.ghost:hover { background-color: rgba(255,255,255,0.16); }
.hero button.ghost:active { background-color: rgba(255,255,255,0.22); }
.hero progressbar > trough { min-height: 6px; border-radius: 999px;
                             background-color: rgba(255,255,255,0.16); }
.hero progressbar > trough > progress { min-height: 6px; border-radius: 999px;
                                        background-color: #38bdf8; }

.stat { padding: 14px 18px; }

row.failed-row { box-shadow: inset 3px 0 @uat_bad_dot; }

.feedback { padding: 12px 16px; border-radius: 12px; background-color: @uat_soft; }
.feedback.bad { background-color: @uat_bad_bg; color: @error_color;
                box-shadow: inset 3px 0 @uat_bad_dot; }

.output-frame { border-radius: 9px; background-color: #0b1220;
                box-shadow: inset 0 0 0 1px rgba(148,163,184,0.16); }
.output, .output text { background-color: transparent; color: #dbe4f0; }
.output { font-family: monospace; font-size: 0.88em; padding: 10px 12px; }

.note, .note text { background-color: transparent; }
.note { line-height: 1.6; }
.note-meta { padding: 10px 14px; border-radius: 9px; background-color: @uat_soft;
             color: @uat_muted; font-size: 0.88em; }
.playerbar { padding: 6px 12px; background-color: @headerbar_bg_color;
             border-top: 1px solid @uat_hairline; }
"""


class ApiError(Exception):
    """A request the panel refused or could not serve."""


class Api:
    """The panel's JSON API. Every call blocks; the window runs them in threads."""

    def __init__(self, base_url, token, verbose=False):
        self.base = base_url.rstrip("/")
        self.token = token
        self.verbose = verbose

    def request(self, path, params=None, body=None):
        if self.verbose:  # keys only: a settings save carries API keys
            shape = sorted(body) if isinstance(body, dict) else ""
            print(f"api {'POST' if body is not None else 'GET'} {path} {params or ''} {shape}",
                  file=sys.stderr, flush=True)
        url = self.base + path
        if params:
            query = {key: value for key, value in params.items() if value not in (None, "")}
            if query:
                url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            url, data=data, method="POST" if data is not None else "GET",
            headers={"X-Panel-Token": self.token, "X-Requested-With": "panel",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=120) as reply:
                text = reply.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            payload = error.read().decode("utf-8", "replace")
            try:
                detail = json.loads(payload)
            except json.JSONDecodeError:
                detail = {}
            if not isinstance(detail, dict):
                detail = {}
            if error.code == 400 and detail.get("failures"):
                return detail  # the settings form shows these
            raise ApiError(detail.get("error") or f"{error.code} {error.reason}") from None
        except (urllib.error.URLError, OSError) as error:
            raise ApiError(f"the panel is not answering ({error})") from None
        return json.loads(text) if text.strip() else None


# --------------------------------------------------------------------------- pure helpers

def when(iso):
    """2026-09-05T09:30:00 -> 2026-09-05 09:30"""
    return (iso or "").replace("T", " ")[:16]


def stamp(seconds):
    seconds = int(seconds or 0)
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def unit_pill(unit):
    """(text, css class) for a systemd unit's state as the API reports it."""
    if not unit:
        return "no systemd", ""
    active = unit.get("active", "unknown")
    return active, "ok" if active in ("active", "activating") else "warn"


def headline(status, running_label=None, unreachable=False):
    """(text, kind) for the big line on Home and the status bar; kind is ok, busy, warn, bad, or ""."""
    if unreachable:
        return "The panel is not answering", "bad"
    if not status:
        return "Connecting", ""
    progress = status.get("progress") or {}
    if progress.get("active"):
        percent = progress.get("current_percent")
        text = progress.get("phase") or "Working"
        return (text + (f" {percent}%" if percent is not None else "")), "busy"
    if running_label:
        return running_label, "busy"
    timer = (status.get("units") or {}).get("timer")
    if status.get("systemd") and timer and timer.get("active") != "active":
        return "Automatic runs paused", "warn"
    return "Idle, watching for the recorder", "ok"


def note_label(hit):
    note = hit.get("note") or ""
    if note:
        return Path(note).stem
    return Path(hit.get("audio") or "").name


def inline_runs(text):
    """Split a line into (kind, text) runs: text, bold, link (a wikilink target), code."""
    runs = []
    pattern = re.compile(r"\*\*(.+?)\*\*|\[\[([^\]]+)\]\]|`([^`]+)`")
    position = 0
    for match in pattern.finditer(text):
        if match.start() > position:
            runs.append(("text", text[position:match.start()]))
        if match.group(1) is not None:
            runs.append(("bold", match.group(1)))
        elif match.group(2) is not None:
            runs.append(("link", match.group(2)))
        else:
            runs.append(("code", match.group(3)))
        position = match.end()
    if position < len(text):
        runs.append(("text", text[position:]))
    return runs


def parse_note(text):
    """A note as blocks: ("meta", [(key, value)]), ("heading", level, runs),
    ("item", runs), ("quote", runs), ("rule",), ("paragraph", runs)."""
    lines = text.split("\n")
    blocks = []
    index = 0
    if lines and lines[0].strip() == "---":
        meta = []
        index = 1
        while index < len(lines) and lines[index].strip() != "---":
            key, _, value = lines[index].partition(":")
            meta.append((key.strip(), value.strip()))
            index += 1
        index += 1
        blocks.append(("meta", meta))
    for line in lines[index:]:
        heading = re.match(r"^(#{1,3})\s+(.*)", line)
        if heading:
            blocks.append(("heading", len(heading.group(1)), inline_runs(heading.group(2))))
        elif line.startswith("- "):
            blocks.append(("item", inline_runs(line[2:])))
        elif line.startswith("> "):
            blocks.append(("quote", inline_runs(line[2:])))
        elif line.strip() == "---":
            blocks.append(("rule",))
        elif line.strip():
            blocks.append(("paragraph", inline_runs(line)))
    return blocks


STAMP = re.compile(r"^\[(\d+):(\d{2}):(\d{2})\]")


def stamp_seconds(text):
    """(seconds, length of the stamp) for text that starts with a transcript
    time such as "[0:01:23]", or None."""
    match = STAMP.match(text)
    if not match:
        return None
    hours, minutes, seconds = (int(part) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds, match.end()


def section_audio(heading, sections, position):
    """The recording a session note's "### 09:05 - title" section belongs to:
    matched by title, or by position when the recording was transcribed again
    and renamed since. Returns (audio or None, is this a recording section)."""
    if not sections or not re.match(r"^\d{2}:\d{2} - ", heading):
        return None, False
    for section in sections:
        if heading.endswith(" - " + section.get("title", "")):
            return section.get("audio"), True
    if position < len(sections):
        return sections[position].get("audio"), True
    return None, True


def session_labels(session):
    """(title, subtitle) of a session's row: its title when it has one, with
    the time underneath; otherwise the time, and the note's name underneath."""
    span = f"{when(session.get('started_at'))} to {(session.get('ended_at') or '')[11:16]}"
    if session.get("title"):
        return session["title"], span
    return span, session.get("note_name") or ""


def template_choices(status):
    """The "summarize as" picker: [(name, label)], the usual kind first (sent as "")."""
    kinds = (status or {}).get("templates") or []
    usual = next((kind["label"] for kind in kinds if kind["name"] == (status or {}).get("template")),
                 "General")
    return [("", f"Usual layout ({usual})")] + [(kind["name"], f"As: {kind['label']}") for kind in kinds
                                                if kind["name"] != (status or {}).get("template")]


def open_followups(items, limit=None):
    """The follow-ups still to do, in the order given; with `limit`, the first few."""
    waiting = [item for item in items or [] if not item.get("done")]
    return waiting if limit is None else waiting[:limit]


def nearest_play(plays, audio, seconds):
    """Which playable line of a note a search hit points at: the last line of
    that recording at or before the hit's time. `plays` is the note window's
    list of (start, end, audio, seconds). A note that names its recording
    differently from the search index (compressed since) is matched on time
    alone. None when the note has no such line."""
    if seconds is None:
        return None
    for same_recording in (True, False):
        found = None
        for index, (_start, _end, line_audio, at) in enumerate(plays):
            if same_recording and line_audio != audio:
                continue
            if at <= seconds + 0.5 and (found is None or at >= plays[found][3]):
                found = index
        if found is not None:
            return found
    return None


def playback_problem(message):
    """What to tell the user when a recording will not play, from GTK's own
    words: a GTK without a player, a missing decoder and a damaged file need
    different advice."""
    text = " ".join((message or "").split())
    if "media module" in text:
        return ("Cannot play audio here. Install GStreamer for GTK: "
                "sudo apt install libgtk-4-media-gstreamer gstreamer1.0-plugins-good")
    if "Missing decoder" in text or "missing a plug-in" in text:
        return ("Cannot play this recording: GStreamer has no decoder for its format. "
                "For m4a (AAC) recordings: sudo apt install gstreamer1.0-libav")
    if not text:
        return "Cannot play this recording."
    return "Cannot play this recording: " + (text if len(text) <= 160 else text[:157] + "...")


def archive_text(status):
    """The Home page's line about the audio archive's size."""
    usage = (status or {}).get("archive")
    if not usage:
        return "measuring…"
    text = f"{usage['size']} in {usage['files']} files"
    if usage.get("compressed"):
        text += f" ({usage['compressed']} compressed)"
    days = (status or {}).get("compress_days")
    return text + (f", compressed after {days} days" if days else "")


def library_marks(status):
    """Two values that change when the recordings list, or the sessions list,
    would show something new: the windows reload the list when one differs."""
    counts = (status or {}).get("counts") or {}
    progress = (status or {}).get("progress") or {}
    return ((counts.get("recordings"), (status or {}).get("queued"), bool(progress.get("active"))),
            (counts.get("sessions"), counts.get("summarized")))


def changed_values(current, initial):
    """The settings to save: only the fields edited in this window, so a form
    that was loaded a while ago does not write old values over newer ones."""
    return {key: value for key, value in current.items() if initial.get(key) != value}


def highlight_markup(text, escape):
    """Search hits mark matched words with [brackets]; show them bold."""
    # The whole text is escaped once; escaping the match again showed "don&apos;t".
    return re.sub(r"\[([^\]]+)\]", lambda m: "<b>" + m.group(1) + "</b>",
                  escape(text).replace("&#91;", "[").replace("&#93;", "]"))


# --------------------------------------------------------------------------- the window

def run_gui(base_url, token, page=None, verbose=False, on_ready=None):
    """Run the window. `on_ready(window)` is called once it is on screen (for scripted checks)."""
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gtk, Pango

    api = Api(base_url, token, verbose)

    def call(work, done):
        """Run `work()` in a thread; `done(result, error)` runs on the main loop."""
        def runner():
            try:
                result, error = work(), None
            except Exception as exc:  # noqa: BLE001 - surfaced to the person
                result, error = None, exc
                if verbose:
                    print(f"api error: {exc}", file=sys.stderr, flush=True)
            GLib.idle_add(lambda: (done(result, error), False)[1])
        threading.Thread(target=runner, daemon=True).start()

    def esc(text):
        return GLib.markup_escape_text(str(text if text is not None else ""))

    def tone(name):
        """A palette colour for text that Pango draws, for the theme in use."""
        return TONES[bool(Adw.StyleManager.get_default().get_dark())][name]

    class Pill(Gtk.Box):
        """A state as a small dot and a word; kind is ok, warn, bad, busy, or "" for neutral."""

        def __init__(self, text, kind=""):
            super().__init__(spacing=6, valign=Gtk.Align.CENTER, halign=Gtk.Align.START)
            self.add_css_class("pill")
            dot = Gtk.Box(valign=Gtk.Align.CENTER)
            dot.add_css_class("pill-dot")
            self.append(dot)
            self.word = Gtk.Label(label=text)
            self.append(self.word)
            self.set_state(text, kind)

        def set_state(self, text, kind=""):
            self.word.set_text(text)
            for css in ("ok", "warn", "bad", "busy"):
                self.remove_css_class(css)
            if kind:
                self.add_css_class(kind)

    def pill(text, kind=""):
        return Pill(text, kind)

    def icon_image(name):
        """A symbolic icon, or None when the theme lacks it (then the row has no picture)."""
        display = Gdk.Display.get_default()
        if not name or display is None or not Gtk.IconTheme.get_for_display(display).has_icon(name):
            return None
        image = Gtk.Image.new_from_icon_name(name)
        image.add_css_class("dim-label")
        return image

    def value_row(title, subtitle=None, icon=None):
        row = Adw.ActionRow(title=title)
        if subtitle:
            row.set_subtitle(subtitle)
        picture = icon_image(icon)
        if picture is not None:
            row.add_prefix(picture)
        value = Gtk.Label(valign=Gtk.Align.CENTER, xalign=1, ellipsize=Pango.EllipsizeMode.MIDDLE,
                          max_width_chars=40)
        value.add_css_class("dim-label")
        value.add_css_class("numeric")
        row.add_suffix(value)
        return row, value

    def state_row(title, icon=None):
        """A row whose value is a state: a pill, with an optional plain value before it."""
        row, value = value_row(title, icon=icon)
        value.set_visible(False)
        state = pill("")
        row.add_suffix(state)
        return row, value, state

    def button(label, callback=None, kind=None):
        widget = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
        if kind:
            widget.add_css_class(kind)
        if callback:
            widget.connect("clicked", lambda *_: callback())
        return widget

    def dim(text="", *classes, **properties):
        """A muted line of text: descriptions, hints, captions."""
        properties.setdefault("xalign", 0)
        properties.setdefault("wrap", True)
        label = Gtk.Label(label=text, **properties)
        for css in ("dim-label",) + classes:
            label.add_css_class(css)
        return label

    def page_head(title, *actions):
        """The row every page but Home starts with: its title, then its actions."""
        row = Gtk.Box(spacing=8, height_request=34)  # a button's height, so titles line up
        heading = Gtk.Label(label=title, xalign=0, hexpand=True)
        heading.add_css_class("title-2")
        row.append(heading)
        for action in actions:
            row.append(action)
        return row

    def clear(container):
        child = container.get_first_child()
        while child is not None:
            following = child.get_next_sibling()
            container.remove(child)
            child = following

    def scroll_to(scrolled, widget):
        """Scroll a page so that `widget` is at the top of the view."""
        ok, bounds = widget.compute_bounds(scrolled.get_child())
        if not ok:
            return False
        adjustment = scrolled.get_vadjustment()
        # The bounds are relative to what is visible now, so the present scroll
        # position is added; without it a scrolled page jumped to the wrong place.
        adjustment.set_value(min(adjustment.get_value() + bounds.get_y() - 12,
                                 adjustment.get_upper() - adjustment.get_page_size()))
        return False

    def clamped(child, width=1080):
        clamp = Adw.Clamp(maximum_size=width, tightening_threshold=width - 80, child=child, hexpand=True)
        if hasattr(Adw, "LengthUnit"):  # 1.4+: sizes default to scalable points; pixels are predictable
            clamp.set_unit(Adw.LengthUnit.PX)
        return clamp

    def page_box(top=24):
        """A scrolling page with a comfortable maximum width."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24, hexpand=True,
                      margin_top=top, margin_bottom=32, margin_start=28, margin_end=28)
        scrolled = Gtk.ScrolledWindow(child=clamped(box), hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      vexpand=True, hexpand=True)
        return scrolled, box

    def group(title, description=None):
        widget = Adw.PreferencesGroup(title=title)
        if description:
            widget.set_description(description)
        return widget

    def output_view():
        view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                            wrap_mode=Gtk.WrapMode.WORD_CHAR)
        view.add_css_class("output")
        scrolled = Gtk.ScrolledWindow(child=view, min_content_height=200, max_content_height=340,
                                      propagate_natural_height=True,
                                      hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      overflow=Gtk.Overflow.HIDDEN)
        scrolled.add_css_class("output-frame")  # the console: navy in both themes
        return scrolled, view.get_buffer()

    class JobsView:
        """Jobs as expandable rows, newest first, updated in place while they run."""

        def __init__(self, title, limit=None, empty="Nothing running. The result of every button appears here, while it runs."):
            self.limit = limit
            self.rows = {}
            self.newest = None
            self.group = group(title)
            self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            self.list.add_css_class("boxed-list")
            self.empty = dim(empty)
            self.group.add(self.empty)
            self.group.add(self.list)
            self.list.set_visible(False)

        def update(self, jobs):
            visible = jobs[:self.limit] if self.limit else jobs
            wanted = {job["id"] for job in visible}
            for ident in list(self.rows):
                if ident not in wanted:
                    self.list.remove(self.rows.pop(ident)["row"])
            for job in reversed(visible):  # oldest first so prepend leaves the newest on top
                if job["id"] not in self.rows:
                    self.rows[job["id"]] = self.make_row(job)
                    self.list.prepend(self.rows[job["id"]]["row"])
                self.fill(self.rows[job["id"]], job)
            newest = visible[0]["id"] if visible else None
            if newest != self.newest:  # a new job opens; what the person folded stays folded
                if self.newest in self.rows:
                    self.rows[self.newest]["row"].set_expanded(False)
                if newest in self.rows:
                    self.rows[newest]["row"].set_expanded(True)
                self.newest = newest
            self.empty.set_visible(not visible)
            self.list.set_visible(bool(visible))

        def make_row(self, job):
            row = Adw.ExpanderRow(title=esc(job["label"]))
            badge = pill("running", "busy")
            row.add_prefix(badge)
            scrolled, buffer = output_view()
            for side in ("top", "bottom", "start", "end"):
                getattr(scrolled, f"set_margin_{side}")(8)
            row.add_row(scrolled)
            return {"row": row, "badge": badge, "buffer": buffer, "text": None}

        def fill(self, parts, job):
            status = job["status"]
            parts["badge"].set_state(status, {"running": "busy", "done": "ok", "failed": "bad"}.get(status, ""))
            parts["row"].set_subtitle(when(job.get("started")))
            text = job.get("output") or ("Running..." if status == "running" else "(no output)")
            if text != parts["text"]:
                parts["buffer"].set_text(text)
                parts["text"] = text

    class NoteWindow(Adw.Window):
        """A note, rendered; wikilinks open the linked note in the same window."""

        def __init__(self, parent, note):
            super().__init__(transient_for=parent, default_width=780, default_height=720,
                             title=Path(note["path"]).name)
            self.parent = parent
            self.path = note["path"]
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            header = Adw.HeaderBar()
            in_obsidian = (parent.status or {}).get("notes_open_in") == "obsidian"
            header.pack_start(button("Open in Obsidian" if in_obsidian else "Open in your editor",
                                     lambda: parent.open_path(self.path)))
            box.append(header)
            self.media = None
            self.playing = None
            self.connect("close-request", self.on_close)
            # The reading column: a hint when times can be played, the note's front
            # matter as a quiet block, then the text, at a width that reads well.
            column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=18,
                             margin_bottom=28, margin_start=24, margin_end=24)
            self.hint = dim("Click a time to play from there.", "caption", visible=False)
            column.append(self.hint)
            self.meta = Gtk.Box(spacing=24, homogeneous=True, visible=False)
            self.meta.add_css_class("note-meta")
            column.append(self.meta)
            self.view = Gtk.TextView(editable=False, cursor_visible=False,
                                     wrap_mode=Gtk.WrapMode.WORD_CHAR)
            self.view.add_css_class("note")
            column.append(self.view)
            self.scroller = Gtk.ScrolledWindow(child=clamped(column, 768), vexpand=True,
                                               hscrollbar_policy=Gtk.PolicyType.NEVER)
            self.scroller.add_css_class("view")
            # The text sits in a clamp, so the scroller wraps it in a viewport,
            # and a viewport scrolls to whatever takes focus: without this the
            # first click on a time jumps the note back to its top.
            self.scroller.get_child().set_scroll_to_focus(False)
            box.append(self.scroller)
            # Docked under the note once a transcript line's time is clicked: plays
            # the recording from there.
            self.controls = Gtk.MediaControls(hexpand=True)
            self.player = Gtk.Box(visible=False)
            self.player.add_css_class("playerbar")
            self.player.append(self.controls)
            box.append(self.player)
            self.set_content(box)
            click = Gtk.GestureClick()
            click.connect("released", self.on_click)
            self.view.add_controller(click)
            self.tags = {}
            self.make_tags()
            self.render(note["text"], note)

        def make_tags(self):
            table = self.view.get_buffer().get_tag_table()
            hanging = Pango.TabArray.new(1, True)
            hanging.set_tab(0, Pango.TabAlign.LEFT, 20)
            for name, props in (("h1", {"weight": Pango.Weight.BOLD, "scale": 1.6,
                                        "pixels-above-lines": 2, "pixels-below-lines": 6}),
                                ("h2", {"weight": Pango.Weight.BOLD, "scale": 1.3,
                                        "pixels-above-lines": 12, "pixels-below-lines": 2}),
                                ("h3", {"weight": Pango.Weight.BOLD, "scale": 1.1,
                                        "pixels-above-lines": 8, "pixels-below-lines": 2}),
                                ("p", {"pixels-below-lines": 10}),
                                ("item", {"left-margin": 4, "indent": -20, "tabs": hanging,
                                          "pixels-below-lines": 2}),
                                ("last", {"pixels-below-lines": 10}),  # the list's last item
                                ("bold", {"weight": Pango.Weight.BOLD}),
                                ("code", {"family": "monospace"}),
                                ("quote", {"style": Pango.Style.ITALIC, "left-margin": 24,
                                           "pixels-below-lines": 10}),
                                ("muted", {}),
                                ("chip", {"weight": Pango.Weight.BOLD, "font-features": "tnum"}),
                                ("found", {}),  # the line a search hit pointed at
                                ("link", {"underline": Pango.Underline.SINGLE})):
                tag = Gtk.TextTag(name=name)
                for key, value in props.items():
                    tag.set_property(key, value)
                table.add(tag)
                self.tags[name] = tag
            self.apply_tones()

        def apply_tones(self):
            """The colours Pango draws with, for the theme in use (called again when it changes)."""
            self.tags["link"].set_property("foreground", tone("link"))
            self.tags["muted"].set_property("foreground", tone("muted"))
            self.tags["chip"].set_property("foreground", tone("chip_fg"))
            self.tags["chip"].set_property("background", tone("chip_bg"))
            self.tags["found"].set_property("paragraph-background", tone("found_bg"))

        def show_meta(self, pairs):
            """The front matter: keys and values in two aligned columns, two pairs a row."""
            clear(self.meta)
            self.meta.set_visible(bool(pairs))
            halves = [Gtk.Grid(column_spacing=14, row_spacing=3) for _ in range(2)]
            for index, (key, value) in enumerate(pairs):
                name = Gtk.Label(xalign=0, yalign=0)
                name.set_markup(f'<span weight="600">{esc(key)}</span>')
                text = Gtk.Label(label=value, xalign=0, hexpand=True, tooltip_text=value,
                                 ellipsize=Pango.EllipsizeMode.END)
                halves[index % 2].attach(name, 0, index // 2, 1, 1)
                halves[index % 2].attach(text, 1, index // 2, 1, 1)
            for half in halves:
                self.meta.append(half)

        def render(self, text, note=None):
            buffer = self.view.get_buffer()
            buffer.set_text("")
            self.links = []
            self.plays = []
            # The recording the lines below belong to: the note's own, or in a
            # session note the one of the latest "### time - title" section.
            audio = (note or {}).get("audio")
            sections = (note or {}).get("sections") or []
            position = 0
            end = buffer.get_end_iter
            blocks = parse_note(text)
            self.show_meta(next((block[1] for block in blocks if block[0] == "meta"), []))
            for index, block in enumerate(blocks):
                kind = block[0]
                if kind == "heading" and block[1] == 3:
                    found, is_section = section_audio("".join(t for _, t in block[2]), sections, position)
                    if is_section:
                        audio, position = found, position + 1
                if kind == "paragraph" and audio and block[1] and block[1][0][0] == "bold":
                    stamp = stamp_seconds(block[1][0][1])
                    if stamp:
                        # "[0:01:23]" becomes a chip that plays from there when clicked.
                        seconds, length = stamp
                        bold = block[1][0][1]
                        chip = f" \u25b6 {bold[1:length - 1]} "
                        start = buffer.get_end_iter().get_offset()
                        buffer.insert_with_tags(end(), chip, self.tags["chip"], self.tags["p"])
                        self.plays.append((start, start + len(chip), audio, seconds))
                        rest = [("bold", bold[length:])] if bold[length:] else []
                        self.insert_runs(buffer, rest + list(block[1][1:]) + [("text", "\n")],
                                         self.tags["p"])
                        continue
                if kind == "meta":
                    continue  # shown above the text, by show_meta
                if kind == "heading":
                    self.insert_runs(buffer, block[2] + [("text", "\n")], self.tags[f"h{block[1]}"])
                elif kind == "item":
                    runs = list(block[1])
                    mark = "\u2022"
                    if runs and runs[0][0] == "text" and runs[0][1][:4].lower() in ("[ ] ", "[x] "):
                        mark = "\u2610" if runs[0][1][1] == " " else "\u2611"
                        runs[0] = ("text", runs[0][1][4:])
                    following = blocks[index + 1][0] if index + 1 < len(blocks) else None
                    tags = [self.tags["item"]] + ([] if following == "item" else [self.tags["last"]])
                    self.insert_runs(buffer, [("text", mark + "\t")] + runs + [("text", "\n")], *tags)
                elif kind == "quote":
                    self.insert_runs(buffer, block[1] + [("text", "\n")], self.tags["quote"])
                elif kind == "rule":
                    buffer.insert_with_tags(end(), "\u2500" * 30 + "\n", self.tags["muted"], self.tags["p"])
                else:
                    self.insert_runs(buffer, block[1] + [("text", "\n")], self.tags["p"])
            self.hint.set_visible(bool(self.plays))

        def insert_runs(self, buffer, runs, *base):
            for kind, text in runs:
                tags = list(base)
                if kind == "bold":
                    tags.append(self.tags["bold"])
                elif kind == "code":
                    tags.append(self.tags["code"])
                elif kind == "link":
                    start = buffer.get_end_iter().get_offset()
                    tags.append(self.tags["link"])
                    self.links.append((start, start + len(text), text))
                buffer.insert_with_tags(buffer.get_end_iter(), text, *tags)

        def on_click(self, gesture, n_press, x, y):
            bx, by = self.view.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
            hit, iterator = self.view.get_iter_at_location(bx, by)
            if not hit:
                return
            offset = iterator.get_offset()
            for start, end, target in self.links:
                if start <= offset < end:
                    self.parent.view_note(self.parent.vault_path(target + ".md"), self)
                    return
            for start, end, audio, seconds in self.plays:
                if start <= offset < end:
                    self.play_from(audio, seconds)
                    return

        def play_from(self, audio, seconds):
            """Play a recording from `seconds`. The file is read from this machine's
            disk, which is where the panel server normally runs."""
            if not os.path.exists(audio):
                self.parent.toast("The recording is not on this machine; play it from the web page instead.")
                return
            if self.playing != audio:
                if self.media is not None:
                    self.media.pause()
                self.media = Gtk.MediaFile.new_for_filename(audio)
                self.media.connect("notify::error", self.on_media_error)
                self.controls.set_media_stream(self.media)
                self.playing = audio
                # A GTK without a media module reports its error while the file
                # is being created, before anything could listen for it.
                if self.media.get_error() is not None:
                    self.on_media_error(self.media, None)
                    return
            self.player.set_visible(True)
            media, target = self.media, int(seconds * 1_000_000)

            def start(*_):
                if media.is_prepared():
                    media.seek(target)
                    media.play()
            if media.is_prepared():
                start()
            else:
                media.connect("notify::prepared", start)
                media.play()  # starts loading; the seek follows once it is ready

        def on_media_error(self, media, _param):
            error = media.get_error()
            if error is not None:
                self.player.set_visible(False)
                self.playing = None
                self.parent.toast(playback_problem(error.message))

        def on_close(self, *_):
            if self.media is not None:
                self.media.pause()
            return False

        def show_note(self, note):
            self.path = note["path"]
            self.set_title(Path(note["path"]).name)
            self.render(note["text"], note)
            self.scroller.get_vadjustment().set_value(0)

        def jump_to(self, audio, seconds, play=False):
            """Bring the line a search hit pointed at into view and mark it;
            with `play`, start the recording there as well."""
            index = nearest_play(self.plays, audio, seconds)
            if index is None:
                return
            start, _end, line_audio, _at = self.plays[index]
            buffer = self.view.get_buffer()
            first = buffer.get_iter_at_offset(start)
            last = first.copy()
            if not last.ends_line():
                last.forward_to_line_end()
            buffer.apply_tag(self.tags["found"], first, last)

            state = {"left": 40, "steady": 0, "y": None, "set": None}

            def scroll():
                # The text view is not the scrolling widget (it sits in a column
                # inside the scroller), so its own scroll_to_iter does nothing.
                # A long note is measured bit by bit, and until then the place
                # of a far line is an estimate: follow it until it stops moving.
                state["left"] -= 1
                adjustment = self.scroller.get_vadjustment()
                if state["set"] is not None and abs(adjustment.get_value() - state["set"]) > 1:
                    return False  # the reader has scrolled; do not pull the note back
                where = self.view.get_iter_location(buffer.get_iter_at_offset(start))
                _x, y = self.view.buffer_to_window_coords(Gtk.TextWindowType.WIDGET, where.x, where.y)
                content = self.scroller.get_child().get_child()
                found, point = self.view.compute_point(content, Graphene.Point().init(0, y))
                page = adjustment.get_page_size()
                if found and point.y <= adjustment.get_upper():
                    top = max(0, point.y - page / 3)
                    adjustment.set_value(min(top, max(0, adjustment.get_upper() - page)))
                    state["set"] = adjustment.get_value()
                    state["steady"] = state["steady"] + 1 if state["y"] == round(point.y) else 0
                    state["y"] = round(point.y)
                return state["left"] > 0 and state["steady"] < 3
            GLib.timeout_add(250, scroll)
            if play and line_audio:
                self.play_from(line_audio, seconds)

    class Window(Adw.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title=TITLE, default_width=1120, default_height=780)
            self.status = None
            self.jobs = []
            self.watching = set()
            self.announced = set()
            self.polling = False
            self.sessions = []
            self.settings = None
            self.fields = {}
            self.entries = {}
            self.note_window = None
            self.pages = {}
            self.failures = 0
            self.status_pending = False
            self.library_seen = None
            self.notes_seen = None
            self.initial_values = {}
            self.recordings = []
            self.hits = None
            self.build()
            if page:
                self.show_page(page)
            self.refresh_status()
            self.load_recordings()
            self.load_followups()
            self.poll_jobs()
            GLib.timeout_add_seconds(4, self.tick)

        # ------------------------------------------------------------ layout
        def build(self):
            self.toasts = Adw.ToastOverlay()
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.stack = Adw.ViewStack()
            header = Adw.HeaderBar()
            title = Adw.ViewSwitcherTitle(stack=self.stack, title=TITLE)
            header.set_title_widget(title)
            root.append(header)
            root.append(self.stack)
            self.stack.set_vexpand(True)
            bar = Adw.ViewSwitcherBar(stack=self.stack)
            title.bind_property("title-visible", bar, "reveal", GObject.BindingFlags.SYNC_CREATE)
            root.append(bar)
            status_box = Gtk.Box(spacing=8)
            status_box.add_css_class("statusbar")
            self.dot = Gtk.Box(valign=Gtk.Align.CENTER)
            self.dot.add_css_class("dot")
            self.spinner = Gtk.Spinner()
            self.status_label = Gtk.Label(label="Connecting", xalign=0, hexpand=True)
            self.version_label = Gtk.Label(label="", xalign=1)
            self.version_label.add_css_class("dim-label")
            status_box.append(self.dot)
            status_box.append(self.spinner)
            status_box.append(self.status_label)
            status_box.append(self.version_label)
            root.append(status_box)
            self.toasts.set_child(root)
            self.set_content(self.toasts)
            for name, label, icon, builder in (
                    ("home", "Home", "go-home-symbolic", self.build_home),
                    ("sessions", "Sessions", "view-list-symbolic", self.build_sessions),
                    ("recordings", "Recordings", "audio-input-microphone-symbolic", self.build_recordings),
                    ("search", "Search", "edit-find-symbolic", self.build_search),
                    ("settings", "Settings", "emblem-system-symbolic", self.build_settings),
                    ("tools", "Tools", "applications-utilities-symbolic", self.build_tools)):
                page = self.stack.add_titled(builder(), name, label)
                page.set_icon_name(icon)
            self.stack.connect("notify::visible-child-name", self.on_page_changed)

        def on_page_changed(self, *_):
            name = self.stack.get_visible_child_name()
            if name == "sessions":
                self.load_sessions()
            elif name == "recordings":
                self.load_recordings()
            elif name == "settings" and self.settings is None:
                self.load_settings()

        def show_page(self, name):
            self.stack.set_visible_child_name(name)

        def toast(self, text):
            self.toasts.add_toast(Adw.Toast.new(esc(text)))

        def on_theme(self):
            """Light or dark changed: redraw what carries Pango colours."""
            self.show_recordings()
            self.show_hits()
            if self.note_window is not None:
                self.note_window.apply_tones()

        def set_state(self, text, kind):
            """The status bar and the Home headline say the same thing."""
            self.status_label.set_text(text)
            self.hero_title.set_text(text)
            for dot in (self.dot, self.hero_dot):
                for css in ("ok", "busy", "warn", "bad"):
                    dot.remove_css_class(css)
                if kind:
                    dot.add_css_class(kind)
            self.dot.set_visible(kind != "busy")  # the status bar shows the spinner instead
            self.spinner.set_visible(kind == "busy")
            if kind == "busy":
                self.spinner.start()
            else:
                self.spinner.stop()

        # ------------------------------------------------------------ home
        def build_home(self):
            scrolled, box = page_box()
            # The one navy band: the icon, what the pipeline is doing, and the two main buttons.
            hero = Gtk.Box(spacing=20)
            hero.add_css_class("hero")
            if APP_ICON_FILE.is_file():
                logo = Gtk.Image.new_from_file(str(APP_ICON_FILE))
            else:
                logo = Gtk.Image.new_from_icon_name(APP_ID)
            logo.set_pixel_size(80)
            logo.set_valign(Gtk.Align.CENTER)
            hero.append(logo)
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.CENTER,
                            hexpand=True)
            line = Gtk.Box(spacing=10)
            self.hero_dot = Gtk.Box(valign=Gtk.Align.CENTER)
            self.hero_dot.add_css_class("dot")
            line.append(self.hero_dot)
            self.hero_title = Gtk.Label(label="Connecting", xalign=0, wrap=True)
            self.hero_title.add_css_class("title-2")
            line.append(self.hero_title)
            self.hero_detail = Gtk.Label(label=TITLE, xalign=0, wrap=True)
            self.hero_detail.add_css_class("dim-label")
            self.hero_detail.add_css_class("numeric")
            self.hero_progress = Gtk.ProgressBar(visible=False, margin_top=6)
            words.append(line)
            words.append(self.hero_detail)
            words.append(self.hero_progress)
            hero.append(words)
            actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, valign=Gtk.Align.CENTER)
            actions.append(button("Run a cycle now", lambda: self.start_job("cycle", {}), "suggested-action"))
            self.pause_button = button("Pause automatic runs", self.toggle_timer, "ghost")
            actions.append(self.pause_button)
            hero.append(actions)
            box.append(hero)

            self.home = {}
            tiles = Gtk.Box(spacing=12, homogeneous=True)
            for key, title, icon in (("recordings", "Recordings", "audio-input-microphone-symbolic"),
                                     ("sessions", "Sessions", "view-list-symbolic"),
                                     ("summarized", "With a summary", "starred-symbolic"),
                                     ("queued", "Queued", "document-open-recent-symbolic")):
                tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                tile.add_css_class("card")
                tile.add_css_class("stat")
                caption = Gtk.Box(spacing=8)
                picture = icon_image(icon)
                if picture is not None:
                    caption.append(picture)
                caption.append(dim(title, wrap=False, ellipsize=Pango.EllipsizeMode.END))
                tile.append(caption)
                number = Gtk.Label(label="\u2013", xalign=0)
                number.add_css_class("title-1")
                number.add_css_class("numeric")
                tile.append(number)
                self.home[key] = number
                tiles.append(tile)
            box.append(tiles)

            # Every checkbox in the recent session notes; ticking one here ticks it in the note.
            self.followups = []
            self.all_followups = False
            self.home_followups = group("Follow-ups")
            self.home_followups.set_visible(False)
            self.home_followups_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            self.home_followups_list.add_css_class("boxed-list")
            self.home_followups.add(self.home_followups_list)
            box.append(self.home_followups)
            self.home_recordings = group("Recent recordings")
            self.home_recordings_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            self.home_recordings_list.add_css_class("boxed-list")
            self.home_recordings.add(self.home_recordings_list)
            box.append(self.home_recordings)

            self.jobs_home = JobsView("Activity")
            box.append(self.jobs_home.group)

            # The plumbing comes last, as four blocks in two columns.
            details = Gtk.Box(spacing=24, homogeneous=True)
            left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
            right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
            details.append(left)
            details.append(right)
            box.append(details)

            pipeline = group("Pipeline")
            for key, title, icon in (("timer", "Timer", "alarm-symbolic"),
                                     ("plug", "Plug-in trigger", "drive-removable-media-symbolic")):
                row, _value, self.home[key] = state_row(title, icon)
                pipeline.add(row)
            for key, title, icon in (("activity", "Last activity", "document-open-recent-symbolic"),
                                     ("phase", "Phase", "system-run-symbolic"),
                                     ("detected", "On the recorder", "audio-input-microphone-symbolic")):
                row, value = value_row(title, icon=icon)
                self.home[key] = value
                pipeline.add(row)
            left.append(pipeline)

            summaries = group("AI summaries")
            suffix = Gtk.Box(spacing=8)
            suffix.append(button("Test", lambda: self.start_job("test-backend", {})))
            suffix.append(button("Change", lambda: self.show_page("settings")))
            summaries.set_header_suffix(suffix)
            row, self.home["backend"], self.home["backend_state"] = state_row("Backend", "document-edit-symbolic")
            self.home["backend"].set_visible(True)
            summaries.add(row)
            row, self.home["subject"] = value_row("Subject", icon="dialog-information-symbolic")
            summaries.add(row)
            left.append(summaries)

            whisper = group("Whisper")
            for key, title, icon in (("profile", "Profile", "preferences-system-symbolic"),
                                     ("fast", "fast (distil-large-v3)", "folder-download-symbolic"),
                                     ("turbo", "turbo (large-v3-turbo)", "folder-download-symbolic"),
                                     ("accurate", "accurate (large-v3)", "folder-download-symbolic")):
                row, value = value_row(title, icon=icon)
                self.home[key] = value
                whisper.add(row)
            right.append(whisper)

            storage = group("Storage")
            self.vault_row = Adw.ActionRow(title="Notes folder", subtitle="", subtitle_lines=2)
            folder_icon = icon_image("folder-symbolic")
            if folder_icon is not None:
                self.vault_row.add_prefix(folder_icon)
            self.vault_row.add_suffix(button("Open folder", lambda: self.open_path(self.vault_path(""))))
            storage.add(self.vault_row)
            self.archive_row = Adw.ActionRow(title="Audio archive", subtitle="")
            archive_icon = icon_image("folder-music-symbolic")
            if archive_icon is not None:
                self.archive_row.add_prefix(archive_icon)
            storage.add(self.archive_row)
            row, self.home["disk"] = value_row("Disk free", icon="drive-harddisk-symbolic")
            storage.add(row)
            right.append(storage)

            self.pages["home"] = (scrolled, self.jobs_home.group)
            return scrolled

        def render_home(self):
            s = self.status
            if not s:
                return
            p = s.get("progress") or {}
            for key in ("timer", "plug"):
                self.home[key].set_state(*unit_pill((s.get("units") or {}).get(key)))
            self.home["activity"].set_text(when(p.get("updated_at")) or "never")
            self.home["phase"].set_text(p.get("phase") or "idle")
            self.home["queued"].set_text(str(s.get("queued", 0)))
            detected = s.get("detected")
            self.home["detected"].set_text("checking" if detected is None else
                                           f"{detected} file{'' if detected == 1 else 's'}")
            counts = s.get("counts") or {}
            self.hero_detail.set_text(
                f"Last activity {when(p.get('updated_at')) or 'never'}  ·  "
                f"{counts.get('recordings', 0)} recordings  ·  {counts.get('sessions', 0)} sessions  ·  "
                f"{s.get('queued', 0)} queued")
            percent = p.get("current_percent") if p.get("active") else None
            self.hero_progress.set_visible(percent is not None)
            if percent is not None:
                self.hero_progress.set_fraction(max(0.0, min(1.0, float(percent) / 100.0)))
            for key in ("recordings", "sessions", "summarized"):
                self.home[key].set_text(str(counts.get(key, 0)))
            self.archive_row.set_subtitle(esc(archive_text(s)))
            summaries = s.get("summaries") or {}
            self.home["backend"].set_text(f"{summaries.get('backend') or 'none'}")
            self.home["backend_state"].set_state(*(("ready", "ok") if summaries.get("ready") else ("off", "warn")))
            self.home["subject"].set_text(summaries.get("subject") or "not set")
            self.home["profile"].set_text(s.get("profile") or "fast")
            for model in s.get("models") or []:
                if model["key"] in self.home:
                    self.home[model["key"]].set_text(
                        f"{model['gib']} GiB cached" if model["cached"] else "not downloaded")
            disk = s.get("disk")
            self.home["disk"].set_text(f"{disk['free_gib']} of {disk['total_gib']} GiB" if disk else "?")
            self.vault_row.set_subtitle(esc(s.get("vault") or ""))
            self.vault_row.set_tooltip_text(s.get("vault") or None)
            self.version_label.set_text(f"control panel {s.get('version', '')}")
            timer = (s.get("units") or {}).get("timer")
            paused = bool(timer) and timer.get("active") != "active"
            self.pause_button.set_label("Resume automatic runs" if paused else "Pause automatic runs")
            self.pause_button.set_sensitive(bool(s.get("systemd")))

        # ------------------------------------------------------------ status and jobs
        def tick(self):
            self.refresh_status()
            return True

        def refresh_status(self):
            if self.status_pending:
                return  # the last request is still out; never pile up
            self.status_pending = True
            call(lambda: api.request("/api/status"), self.on_status)

        def on_status(self, status, error):
            self.status_pending = False
            if error:
                self.failures += 1
                if self.failures >= 2:  # one slow answer is not an outage
                    self.set_state(*headline(self.status, unreachable=True))
                    self.hero_detail.set_text(str(error))
                return
            self.failures = 0
            self.status = status
            running = next((j for j in self.jobs if j["status"] == "running"), None)
            self.set_state(*headline(status, running["label"] if running else None))
            self.render_home()
            self.fill_backend_picker()
            self.fill_template_picker()
            # The lists follow the pipeline: when a cycle imports, transcribes, or
            # writes a session note, the counts change and the lists load again.
            library, notes = library_marks(status)
            if self.library_seen not in (None, library):
                self.load_recordings()
            if self.notes_seen not in (None, notes) and not running:
                self.load_sessions()
                self.load_followups()
            self.library_seen, self.notes_seen = library, notes

        def start_job(self, kind, params):
            def done(job, error):
                if error:
                    self.toast(str(error))
                    return
                self.watching.add(job["id"])
                self.toast("Started: " + job["label"])
                self.poll_jobs()
                page = self.pages.get(self.stack.get_visible_child_name())
                if page:
                    page[1].set_visible(True)
                    GLib.timeout_add(350, lambda: scroll_to(*page))
            call(lambda: api.request("/api/jobs", body={"kind": kind, "params": params}), done)

        def poll_jobs(self):
            if self.polling:
                return
            self.polling = True
            call(lambda: api.request("/api/jobs"), self.on_jobs)

        def on_jobs(self, jobs, error):
            self.polling = False
            if error:
                if any(j["status"] == "running" for j in self.jobs):
                    GLib.timeout_add(3000, lambda: (self.poll_jobs(), False)[1])
                return
            self.jobs = jobs or []
            for view in (self.jobs_home, self.jobs_tools, self.jobs_sessions, self.jobs_settings):
                view.update(self.jobs)
            for job in self.jobs:
                if job["status"] != "running" and job["id"] in self.watching and job["id"] not in self.announced:
                    self.announced.add(job["id"])
                    self.toast(job["label"] + (": done" if job["status"] == "done" else ": failed, see the output below"))
            running = next((j for j in self.jobs if j["status"] == "running"), None)
            if running:
                if self.status and not (self.status.get("progress") or {}).get("active"):
                    self.set_state(*headline(self.status, running["label"]))
                GLib.timeout_add(2000, lambda: (self.poll_jobs(), False)[1])
            else:
                if self.stack.get_visible_child_name() == "sessions":
                    self.load_sessions()
                self.load_followups()  # a summary may have listed new ones
                self.refresh_status()

        def toggle_timer(self):
            timer = ((self.status or {}).get("units") or {}).get("timer")
            action = "pause" if timer and timer.get("active") == "active" else "resume"
            self.start_job("timer", {"action": action})

        # ------------------------------------------------------------ sessions
        def build_sessions(self):
            scrolled, box = page_box()
            self.backend_picker = Gtk.DropDown.new_from_strings([label for _, label in BACKENDS])
            self.backend_picker.set_valign(Gtk.Align.CENTER)
            # The kind of recording the next summary is laid out for.
            self.templates = template_choices(None)
            self.template_picker = Gtk.DropDown.new_from_strings([label for _, label in self.templates])
            self.template_picker.set_valign(Gtk.Align.CENTER)
            self.template_picker.set_tooltip_text("The kind of recording to lay the summary out for")
            intro = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            intro.append(page_head(
                "Sessions", self.backend_picker, self.template_picker,
                button("Summarize all without a summary",
                       lambda: self.start_job("retry", self.summary_choices())),
                button("Summarize selected", self.summarize_selected, "suggested-action")))
            intro.append(dim("A session is one sitting: recordings less than a few minutes apart, "
                             "stitched into one note. Summarizing sends that note's combined transcript "
                             "to the backend you pick."))
            box.append(intro)
            top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.sessions_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            self.sessions_list.add_css_class("boxed-list")
            self.sessions_empty = Adw.StatusPage(icon_name="view-list-symbolic", title="No sessions yet",
                                                 description="They appear after the first transcribed recordings.")
            top.append(self.sessions_empty)
            top.append(self.sessions_list)
            box.append(top)
            self.jobs_sessions = JobsView("Latest action", limit=1, empty="")
            self.jobs_sessions.group.set_visible(False)
            box.append(self.jobs_sessions.group)
            self.session_checks = {}
            self.pages["sessions"] = (scrolled, self.jobs_sessions.group)
            return scrolled

        def fill_backend_picker(self):
            configured = ((self.status or {}).get("summaries") or {}).get("backend") or "none"
            model = self.backend_picker.get_model()
            if model.get_string(0) != f"Configured backend ({configured})":
                selected = self.backend_picker.get_selected()
                strings = [f"Configured backend ({configured})"] + [label for _, label in BACKENDS[1:]]
                self.backend_picker.set_model(Gtk.StringList.new(strings))
                self.backend_picker.set_selected(selected)

        def backend_choice(self):
            return BACKENDS[self.backend_picker.get_selected()][0]

        def fill_template_picker(self):
            choices = template_choices(self.status)
            if choices != self.templates:
                chosen = self.templates[self.template_picker.get_selected()][0]
                self.templates = choices
                self.template_picker.set_model(Gtk.StringList.new([label for _, label in choices]))
                names = [name for name, _ in choices]
                self.template_picker.set_selected(names.index(chosen) if chosen in names else 0)
            self.template_picker.set_visible(len(choices) > 1)

        def summary_choices(self, **more):
            """What every summary job is started with: the backend and the kind picked above."""
            chosen = self.templates[min(self.template_picker.get_selected(), len(self.templates) - 1)][0]
            return {"backend": self.backend_choice(), "template": chosen, **more}

        def load_sessions(self):
            def done(rows, error):
                if error:
                    self.toast(str(error))
                    return
                self.sessions = rows or []
                self.render_sessions()
            call(lambda: api.request("/api/sessions"), done)

        def render_sessions(self):
            clear(self.sessions_list)
            self.session_checks = {}
            self.sessions_empty.set_visible(not self.sessions)
            self.sessions_list.set_visible(bool(self.sessions))
            states = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)  # one column of states
            for session in self.sessions:
                title, subtitle = session_labels(session)
                row = Adw.ActionRow(title=esc(title), subtitle=esc(subtitle))
                row.add_css_class("numeric")
                check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
                self.session_checks[session["id"]] = check
                row.add_prefix(check)
                number = session["recordings"]
                row.add_suffix(dim(f"{number} recording{'' if number == 1 else 's'}", "numeric",
                                   wrap=False, valign=Gtk.Align.CENTER))
                state = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER, margin_start=6, margin_end=6)
                if session.get("summarized"):
                    state.append(pill("summarized", "ok"))
                    if session.get("summary_model"):
                        state.append(dim(session["summary_model"], "caption", wrap=False))
                else:
                    state.append(pill("no summary yet"))
                states.add_widget(state)
                row.add_suffix(state)
                view = button("View", lambda s=session: self.view_note(s["note"]), "flat")
                view.add_css_class("accent")  # reads as a control, like the web page's link colour
                view.set_sensitive(bool(session.get("note_exists")))
                row.add_suffix(view)
                summarize = button("Summarize", lambda s=session: self.start_job(
                    "summarize", self.summary_choices(ids=[s["id"]])), "flat")
                summarize.add_css_class("accent")
                row.add_suffix(summarize)
                row.add_suffix(self.rename_button(session))
                self.sessions_list.append(row)

        def rename_button(self, session):
            """Rename: a small field under the button, saved with Enter or Save."""
            entry = Gtk.Entry(text=session.get("title") or "", width_chars=36, max_length=120,
                              placeholder_text="A title for this session")
            save = Gtk.Button(label="Save")
            save.add_css_class("suggested-action")
            inside = Gtk.Box(spacing=8, margin_top=10, margin_bottom=10, margin_start=10, margin_end=10)
            inside.append(entry)
            inside.append(save)
            popover = Gtk.Popover(child=inside)
            rename = Gtk.MenuButton(label="Rename", popover=popover, valign=Gtk.Align.CENTER,
                                    tooltip_text="Give this session a title of your own")
            for css in ("flat", "accent"):
                rename.add_css_class(css)

            def apply(*_):
                title = " ".join(entry.get_text().split())
                if title:
                    popover.popdown()
                    self.jobs_sessions.group.set_visible(True)
                    self.start_job("rename", {"id": session["id"], "title": title})
            save.connect("clicked", apply)
            entry.connect("activate", apply)
            return rename

        def summarize_selected(self):
            ids = [ident for ident, check in self.session_checks.items() if check.get_active()]
            if not ids:
                self.toast("Tick at least one session first.")
                return
            self.jobs_sessions.group.set_visible(True)
            self.start_job("summarize", self.summary_choices(ids=ids))

        # ------------------------------------------------------------ recordings
        def build_recordings(self):
            scrolled, box = page_box()
            box.append(page_head("Recordings", button("Refresh", self.load_recordings)))
            top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.recordings_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            self.recordings_list.add_css_class("boxed-list")
            self.recordings_empty = Adw.StatusPage(icon_name="audio-input-microphone-symbolic",
                                                   title="No recordings yet",
                                                   description="Plug in the recorder.")
            top.append(self.recordings_empty)
            top.append(self.recordings_list)
            box.append(top)
            return scrolled

        def load_recordings(self):
            def done(rows, error):
                if error:
                    self.toast(str(error))
                    return
                self.recordings = rows or []
                self.show_recordings()
            call(lambda: api.request("/api/recordings"), done)

        def load_followups(self):
            def done(items, error):
                if error:
                    return  # Home stays as it was; the status line already says when the panel is away
                self.followups = items or []
                self.show_followups()
            call(lambda: api.request("/api/followups"), done)

        def show_followups(self):
            items = self.followups
            waiting = open_followups(items)
            shown = waiting if self.all_followups else waiting[:8]
            clear(self.home_followups_list)
            self.home_followups.set_visible(bool(items))
            finished = len(items) - len(waiting)
            self.home_followups.set_description(
                f"{len(waiting)} open" + (f" \u00b7 {finished} done" if finished else ""))
            for item in shown:
                row = Adw.ActionRow(title=esc(item["text"]), title_lines=3,
                                    subtitle=esc(item.get("title") or when(item.get("started_at"))))
                check = Gtk.CheckButton(valign=Gtk.Align.CENTER, tooltip_text="Done")
                check.connect("toggled", lambda box, i=item: self.tick_followup(i, box.get_active()))
                row.add_prefix(check)
                note = button("Note", lambda i=item: self.view_note(i["note"]), "flat")
                note.add_css_class("accent")
                row.add_suffix(note)
                self.home_followups_list.append(row)
            if not waiting:
                self.home_followups_list.append(Adw.ActionRow(
                    title="Nothing open", subtitle="Follow-ups from new summaries appear here."))
            elif len(waiting) > len(shown):
                more = Adw.ActionRow(title=f"Show all {len(waiting)}", activatable=True)
                more.connect("activated", lambda *_: (setattr(self, "all_followups", True),
                                                      self.show_followups()))
                self.home_followups_list.append(more)

        def tick_followup(self, item, done_now):
            def done(_reply, error):
                if error:
                    self.toast(str(error))
                    self.load_followups()
                    return
                item["done"] = done_now
                waiting = len(open_followups(self.followups))
                self.home_followups.set_description(
                    f"{waiting} open \u00b7 {len(self.followups) - waiting} done")
            call(lambda: api.request("/api/followup", body={
                "note": item["note"], "line": item["line"], "text": item["text"], "done": done_now}), done)

        def show_recordings(self):
            rows = self.recordings
            self.recordings_empty.set_visible(not rows)
            self.recordings_list.set_visible(bool(rows))
            self.fill_recordings(self.recordings_list, rows)
            self.fill_recordings(self.home_recordings_list, rows[:8])
            self.home_recordings.set_visible(bool(rows))

        def fill_recordings(self, listbox, rows):
            clear(listbox)
            for item in rows:
                subtitle = esc(f"imported {when(item.get('imported_at'))}")
                row = Adw.ActionRow(title=esc(item["name"]))
                row.add_css_class("numeric")
                if item.get("complete"):
                    state = pill("transcribed", "ok")
                elif item.get("failed"):
                    # The reason is a second line, in the failed colour.
                    state = pill("failed", "bad")
                    subtitle += f'\n<span foreground="{tone("bad")}">{esc(item["failed"])}</span>'
                    row.add_css_class("failed-row")
                    retry = button("Retry", lambda: self.start_job("retry-failed", {}), "flat")
                    retry.add_css_class("accent")
                    retry.set_tooltip_text("Retries all failed recordings on the next cycle")
                    row.add_suffix(retry)
                else:
                    state = pill("waiting")
                row.set_subtitle(subtitle)
                if item.get("note"):
                    # The note reads as a link: a quiet button, a document, the name in the link colour.
                    inside = Gtk.Box(spacing=6)
                    picture = icon_image("text-x-generic-symbolic")
                    if picture is not None:
                        inside.append(picture)
                    name = Gtk.Label(label=item.get("note_name") or "Note")
                    for css in ("body", "accent"):
                        name.add_css_class(css)
                    inside.append(name)
                    note = Gtk.Button(valign=Gtk.Align.CENTER, tooltip_text="Open the note", child=inside)
                    note.add_css_class("flat")
                    note.connect("clicked", lambda _b, i=item: self.view_note(i["note"]))
                    row.add_suffix(note)
                elif item.get("note_missing"):
                    gone = Gtk.Label(label="note moved or deleted", valign=Gtk.Align.CENTER)
                    for css in ("caption", "dim-label"):
                        gone.add_css_class(css)
                    row.add_suffix(gone)
                row.add_suffix(state)  # last, so every pill shares the right edge
                listbox.append(row)

        # ------------------------------------------------------------ search
        def build_search(self):
            scrolled, box = page_box()
            intro = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            intro.append(page_head("Search"))
            form = Gtk.Box(spacing=8)
            self.query = Gtk.SearchEntry(placeholder_text="Words to find, for example: roof leak", hexpand=True)
            self.query.connect("activate", lambda *_: self.run_search())
            self.since = Gtk.Entry(placeholder_text="on or after YYYY-MM-DD", width_chars=20)
            self.speaker = Gtk.Entry(placeholder_text="Speaker label", width_chars=16)
            form.append(self.query)
            form.append(self.since)
            form.append(self.speaker)
            form.append(button("Search", self.run_search, "suggested-action"))
            intro.append(form)
            box.append(intro)
            # Three states: nothing searched yet, no matches, or a count and the hits.
            self.search_hint = "Every word must match. Add * for a prefix (plumb*). Newest recordings first."
            self.results_page = Adw.StatusPage(icon_name="edit-find-symbolic", title="Search your recordings",
                                               description=self.search_hint, vexpand=True)
            self.results_page.add_css_class("compact")
            box.append(self.results_page)
            found = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False)
            self.results_note = dim("", "caption-heading")
            found.append(self.results_note)
            self.results = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            self.results.add_css_class("boxed-list")
            found.append(self.results)
            self.results_box = found
            box.append(found)
            return scrolled

        def search_state(self, title=None, description=None, note=None):
            """Show the centred message (a title), or the list under its count line."""
            self.results_page.set_visible(title is not None)
            self.results_box.set_visible(title is None)
            if title is not None:
                self.results_page.set_title(title)
                self.results_page.set_description(esc(description or ""))
            self.results_note.set_text(note or "")

        def run_search(self):
            words = self.query.get_text().strip()
            if not words:
                return
            self.search_state("Searching...")
            params = {"q": words, "since": self.since.get_text().strip(), "speaker": self.speaker.get_text().strip()}

            def done(hits, error):
                self.hits = None
                if error:
                    clear(self.results)
                    self.search_state("The search did not run", str(error))
                    return
                self.hits = hits or []
                self.show_hits()
            call(lambda: api.request("/api/search", params=params), done)

        def show_hits(self):
            hits = self.hits
            if hits is None:
                return
            clear(self.results)
            if not hits:
                self.search_state("No matches", "Every word must match. Try fewer words, "
                                                "or a prefix such as plumb*.")
                return
            self.search_state(note=f"{len(hits)} match{'' if len(hits) == 1 else 'es'}")
            # highlight_markup marks a hit bold; here it also gets the highlight colours.
            marked = (f'<span background="{tone("hit_bg")}" bgalpha="{tone("hit_alpha")}" '
                      f'foreground="{tone("hit_fg")}" weight="bold">')
            for hit in hits:
                row = Gtk.ListBoxRow(activatable=False)
                inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                                margin_top=10, margin_bottom=12, margin_start=12, margin_end=14)
                head = Gtk.Box(spacing=10)
                link = Gtk.Label(xalign=0, wrap=True)
                moment = (hit.get("audio"), hit.get("start_seconds") or 0)
                if hit.get("note"):
                    # The note opens at the line that matched, not at its top.
                    link.set_markup(f'<a href="note">{esc(note_label(hit))}</a>')
                    link.connect("activate-link", lambda _l, _uri, n=hit["note"], m=moment:
                                 (self.view_note(n, at=m), True)[1])
                else:
                    link.set_text(note_label(hit))
                head.append(link)
                if hit.get("note"):
                    # The time plays the recording from that moment, in the note.
                    at = Gtk.Button(label="\u25b6 " + stamp(hit.get("start_seconds")),
                                    valign=Gtk.Align.CENTER, tooltip_text="Open the note here and play")
                    at.add_css_class("flat")
                    at.connect("clicked", lambda _b, n=hit["note"], m=moment:
                               self.view_note(n, at=m, play=True))
                else:
                    at = Gtk.Label(label=stamp(hit.get("start_seconds")), valign=Gtk.Align.CENTER)
                at.add_css_class("chip")
                at.add_css_class("numeric")
                head.append(at)
                inner.append(head)
                text = Gtk.Label(xalign=0, wrap=True, use_markup=True)
                speaker = hit.get("speaker")
                prefix = f"<b>{GLib.markup_escape_text(speaker)}:</b> " if speaker else ""
                sentence = highlight_markup(hit.get("text") or "", GLib.markup_escape_text)
                text.set_markup(prefix + sentence.replace("<b>", marked).replace("</b>", "</span>"))
                inner.append(text)
                row.set_child(inner)
                self.results.append(row)

        # ------------------------------------------------------------ settings
        def build_settings(self):
            scrolled, box = page_box(top=8)
            scrolled.add_css_class("undershoot-top")
            self.settings_box = box
            # The title and Save stay put above the scrolling form, so Save is always in reach.
            head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True,
                           margin_top=24, margin_bottom=12, margin_start=28, margin_end=28)
            head.append(page_head(
                "Settings", button("Find my Obsidian vault", self.find_vault),
                button("Test summary backend", lambda: self.start_job("test-backend", {})),
                button("Save", self.save_settings, "suggested-action")))
            self.settings_path = dim("", "caption")
            head.append(self.settings_path)
            self.settings_failures = Gtk.Label(xalign=0, wrap=True)
            self.settings_feedback = Gtk.Box(visible=False, margin_top=4)
            self.settings_feedback.add_css_class("feedback")
            self.settings_feedback.append(self.settings_failures)
            head.append(self.settings_feedback)
            self.jobs_settings = JobsView("Latest action", limit=1, empty="")
            self.jobs_settings.group.set_visible(False)
            box.append(self.jobs_settings.group)
            self.settings_groups = []
            self.pages["settings"] = (scrolled, self.jobs_settings.group)
            page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            page.append(clamped(head))
            page.append(scrolled)
            return page

        def load_settings(self):
            def done(data, error):
                if error:
                    self.toast(str(error))
                    return
                self.settings = data
                self.render_settings()
            call(lambda: api.request("/api/config"), done)

        def render_settings(self):
            for old in self.settings_groups:
                self.settings_box.remove(old)
            self.settings_groups = []
            self.fields = {}
            self.entries = {}
            self.settings_path.set_text(f"Saved to {self.settings['path']}. Changes apply on the next cycle.")
            values = self.settings["values"]
            for section in self.settings["settings"]:
                widget = group(section["title"])
                for field in section["fields"]:
                    widget.add(self.make_field(field, values.get(field["key"], "")))
                self.settings_box.append(widget)
                self.settings_groups.append(widget)
            self.initial_values = {key: getter() for key, getter in self.fields.items()}

        def make_field(self, field, value):
            key, kind = field["key"], field["type"]
            subtitle = field.get("help") or key
            if kind == "choice":
                row = Adw.ComboRow(title=field["label"], subtitle=subtitle)
                choices = field["choices"]
                row.set_model(Gtk.StringList.new(["(automatic)" if c == "" else c for c in choices]))
                row.set_selected(choices.index(value) if value in choices else 0)
                self.fields[key] = lambda r=row, c=choices: c[r.get_selected()]
                return row
            row = Adw.ActionRow(title=field["label"], subtitle=subtitle)
            if kind == "bool":
                switch = Gtk.Switch(valign=Gtk.Align.CENTER, active=value == "1")
                row.add_suffix(switch)
                row.set_activatable_widget(switch)
                self.fields[key] = lambda s=switch: "1" if s.get_active() else "0"
                return row
            if kind == "secret":
                entry = Gtk.PasswordEntry(valign=Gtk.Align.CENTER, show_peek_icon=True,
                                          placeholder_text="saved" if value else "not set")
                entry.set_text(value)
                entry.set_size_request(380, -1)
                row.add_suffix(entry)
                self.fields[key] = entry.get_text
                return row
            # One width for every text control, so they form a column at the right.
            entry = Gtk.Entry(valign=Gtk.Align.CENTER, text=value)
            entry.set_size_request(340 if kind == "path" else 380, -1)
            if kind == "int":
                entry.set_input_purpose(Gtk.InputPurpose.DIGITS)
                entry.set_size_request(120, -1)
            row.add_suffix(entry)
            self.entries[key] = entry
            if kind == "path":
                pick = Gtk.Button.new_from_icon_name("folder-open-symbolic")
                pick.set_valign(Gtk.Align.CENTER)
                pick.set_tooltip_text("Choose a folder")
                pick.connect("clicked", lambda _b, e=entry: self.pick_folder(e))
                row.add_suffix(pick)
            self.fields[key] = entry.get_text
            return row

        def pick_folder(self, entry):
            def chosen(path):
                if path:
                    entry.set_text(path)
            if hasattr(Gtk, "FileDialog"):
                dialog = Gtk.FileDialog()

                def finish(dialog, result):
                    try:
                        folder = dialog.select_folder_finish(result)
                    except GLib.Error:
                        return
                    chosen(folder.get_path() if folder else None)
                dialog.select_folder(self, None, finish)
            else:
                chooser = Gtk.FileChooserNative(title="Choose a folder", transient_for=self,
                                                action=Gtk.FileChooserAction.SELECT_FOLDER)

                def responded(chooser, response):
                    if response == Gtk.ResponseType.ACCEPT:
                        chosen(chooser.get_file().get_path())
                    chooser.destroy()
                chooser.connect("response", responded)
                chooser.show()

        def save_settings(self):
            if not self.fields:
                return
            values = changed_values({key: getter() for key, getter in self.fields.items()},
                                    self.initial_values)
            if not values:
                self.toast("Nothing was changed.")
                return

            def done(reply, error):
                if error:
                    self.toast(str(error))
                    return
                failures = (reply or {}).get("failures")
                if failures:
                    self.settings_failures.set_text("Not saved. The doctor found:\n" +
                                                    "\n".join(f"• {f}" for f in failures))
                    self.settings_feedback.add_css_class("bad")
                    self.settings_feedback.set_visible(True)
                    return
                notice = (reply or {}).get("notice")
                self.settings_failures.set_text(notice or "")
                self.settings_feedback.remove_css_class("bad")
                self.settings_feedback.set_visible(bool(notice))
                self.toast("Settings saved.")
                self.load_settings()
                self.refresh_status()
            call(lambda: api.request("/api/config", body={"values": values}), done)

        def find_vault(self):
            def done(vaults, error):
                if error:
                    self.toast(str(error))
                    return
                if not vaults:
                    self.toast("No Obsidian vault found on this machine.")
                    return
                if len(vaults) == 1:
                    self.use_vault(vaults[0])
                    return
                picker = Adw.Window(transient_for=self, modal=True, default_width=560, default_height=360,
                                    title="Vaults found")
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
                box.append(Adw.HeaderBar())
                listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, margin_top=12,
                                      margin_bottom=12, margin_start=12, margin_end=12)
                listbox.add_css_class("boxed-list")
                for vault in vaults:
                    row = Adw.ActionRow(title=esc(Path(vault).name), subtitle=esc(vault), activatable=True)
                    row.connect("activated", lambda _r, v=vault: (self.use_vault(v), picker.close()))
                    listbox.append(row)
                box.append(Gtk.ScrolledWindow(child=listbox, vexpand=True))
                picker.set_content(box)
                picker.present()
            call(lambda: api.request("/api/vaults"), done)

        def use_vault(self, vault):
            entry = self.entries.get("VAULT_DIR")
            if entry is None:
                return
            entry.set_text(vault.rstrip("/") + "/Recordings")
            self.toast("Notes folder set to a Recordings folder in that vault. Save to apply.")

        # ------------------------------------------------------------ tools
        def build_tools(self):
            scrolled, box = page_box()
            box.append(page_head("Tools"))
            upkeep = group("Maintenance")
            sizes = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
            for title, text, label, kind in (
                    ("Doctor", "Checks the configuration, commands, packages, folders, and services.",
                     "Run the doctor", "doctor"),
                    ("Search index", "Rebuilt every cycle; refresh by hand after copying notes around.",
                     "Refresh the index", "index"),
                    ("Failed recordings",
                     "A recording that fails three times is set aside and tried again once a day. "
                     "This tries them on the next cycle instead.",
                     "Retry failed recordings", "retry-failed"),
                    ("Old recordings",
                     "Converts transcribed recordings older than the age set in Settings to a much "
                     "smaller format. It also happens by itself, a little each hour.",
                     "Compress old recordings", "compress")):
                row = Adw.ActionRow(title=title, subtitle=text)
                press = button(label, lambda k=kind: self.start_job(k, {}))
                sizes.add_widget(press)
                row.add_suffix(press)
                upkeep.add(row)
            box.append(upkeep)
            models = group("Whisper models")
            self.profile_picker = Adw.ComboRow(title="Profile", subtitle="fast is distil-large-v3, turbo is large-v3-turbo, accurate is large-v3")
            self.profile_picker.set_model(Gtk.StringList.new(PROFILES))
            models.add(self.profile_picker)
            row = Adw.ActionRow(title="Model cache")
            for action in ("status", "download", "remove"):
                press = button(action.capitalize(), lambda a=action: self.start_job(
                    "model-cache", {"action": a, "profile": PROFILES[self.profile_picker.get_selected()]}))
                if action == "remove":  # destructive, quietly: red words on an ordinary button
                    press.get_child().add_css_class("error")
                row.add_suffix(press)
            models.add(row)
            box.append(models)
            rebuild = group("Rebuild a day's sessions",
                            "Forgets the sessions that started on that day and regroups them, "
                            "for example to fold in a late recording.")
            row = Adw.ActionRow(title="Date")
            self.rebuild_date = Gtk.Entry(placeholder_text="YYYY-MM-DD", valign=Gtk.Align.CENTER, width_chars=14)
            row.add_suffix(self.rebuild_date)
            row.add_suffix(button("Rebuild", self.rebuild_day))
            rebuild.add(row)
            box.append(rebuild)
            device = group("Another device", "To open the panel from your phone, set \"Panel listens on\" to "
                                             "0.0.0.0 in Settings; this link then works on your network.")
            self.link_row = Adw.ActionRow(title="Private link", subtitle="")
            self.link_row.add_suffix(button("Copy", self.copy_link))
            device.add(self.link_row)
            box.append(device)
            self.jobs_tools = JobsView("Activity")
            box.append(self.jobs_tools.group)
            log = group("Log")
            log.set_header_suffix(button("Refresh log", self.load_log))
            scrolled_log, self.log_buffer = output_view()
            self.log_buffer.set_text("Press refresh.")
            log.add(scrolled_log)
            box.append(log)
            self.load_link()
            self.pages["tools"] = (scrolled, self.jobs_tools.group)
            return scrolled

        def rebuild_day(self):
            date = self.rebuild_date.get_text().strip()
            if not date:
                self.toast("Type a date first.")
                return
            self.start_job("rebuild", {"date": date})

        def load_log(self):
            def done(reply, error):
                self.log_buffer.set_text(str(error) if error else ((reply or {}).get("text") or "(empty)"))
            call(lambda: api.request("/api/log", params={"lines": "300"}), done)

        def load_link(self):
            def done(reply, error):
                if not error and reply:
                    self.link_row.set_subtitle(esc(reply.get("url", "")))
            call(lambda: api.request("/api/link"), done)

        def copy_link(self):
            link = self.link_row.get_subtitle()
            if link:
                self.get_clipboard().set(link)
                self.toast("Link copied.")

        # ------------------------------------------------------------ notes and files
        def vault_path(self, name):
            vault = ((self.status or {}).get("vault") or "").rstrip("/")
            return f"{vault}/{name}" if name else vault

        def view_note(self, path, into=None, at=None, play=False):
            """Show a note. `at` is (recording, seconds) from a search hit: the
            note then opens at that line, and with `play` the recording starts there."""
            if not path:
                return

            def done(note, error):
                if error:
                    self.toast(str(error))
                    return
                target = into or self.note_window
                if target is not None and target.get_visible():
                    target.show_note(note)
                    target.present()
                else:
                    target = self.note_window = NoteWindow(self, note)
                    target.present()
                if at is not None:
                    target.jump_to(at[0], at[1], play)
            call(lambda: api.request("/api/note", params={"path": path}), done)

        def open_path(self, path):
            def done(reply, error):
                if error:
                    self.toast(str(error))
                elif reply and reply.get("ok"):
                    self.toast("Opened.")
                else:
                    self.toast((reply or {}).get("error") or "Could not open.")
            call(lambda: api.request("/api/open", body={"path": path}), done)

    class App(Adw.Application):
        """One instance per session: launching again raises the existing window."""

        def __init__(self):
            super().__init__(application_id=APP_ID)
            self.window = None
            action = Gio.SimpleAction.new("show-page", GLib.VariantType.new("s"))
            action.connect("activate", lambda _action, name: self.show_page(name.get_string()))
            self.add_action(action)

        def show_page(self, name):
            if self.window is not None:
                self.window.show_page(name)
                self.window.present()

        def do_activate(self):
            if self.window is None:
                def load(provider, text):
                    if hasattr(provider, "load_from_string"):
                        provider.load_from_string(text)
                    else:
                        provider.load_from_data(text.encode("utf-8"))

                # The palette follows the theme: one block of colours for light, one for dark.
                style = Adw.StyleManager.get_default()
                palette, provider = Gtk.CssProvider(), Gtk.CssProvider()

                def retint(*_):
                    load(palette, PALETTE[bool(style.get_dark())])
                    if self.window is not None:
                        self.window.on_theme()
                retint()
                style.connect("notify::dark", retint)
                load(provider, CSS)
                for css in (palette, provider):
                    Gtk.StyleContext.add_provider_for_display(
                        Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
                Gtk.Window.set_default_icon_name(APP_ID)
                self.window = Window(self)
                if on_ready is not None:
                    GLib.timeout_add(600, lambda: (on_ready(self.window), False)[1])
            self.window.present()

    # On X11 the window's class comes from the program name; the desktop matches
    # it against StartupWMClass in the menu entry to show the icon and track the window.
    GLib.set_prgname(APP_ID)
    application = App()
    try:
        application.register(None)
    except GLib.Error:
        pass  # no session bus: run on our own
    if application.get_is_remote():
        application.activate()
        if page:
            application.activate_action("show-page", GLib.Variant("s", page))
        return 0
    return application.run([])


# --------------------------------------------------------------------------- launching

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--connect", metavar="URL", help="the panel server to use (internal)")
    parser.add_argument("--token-file", type=Path, help="file holding the panel's private token")
    parser.add_argument("--page", choices=("home", "sessions", "recordings", "search", "settings", "tools"),
                        help="the page to open on")
    parser.add_argument("--verbose", action="store_true", help="log every request to stderr")
    args = parser.parse_args(argv)
    if args.connect:
        token = args.token_file.read_text(encoding="utf-8").strip() if args.token_file else ""
        return run_gui(args.connect, token, args.page, args.verbose)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import panel
    base = panel.ensure_server()
    python = panel.gui_python()
    if python is None:
        print(GI_HINT, file=sys.stderr)
        return panel.open_web(base, tab=False)
    os.execv(python, [python, str(Path(__file__).resolve()), "--connect", base,
                      "--token-file", str(panel.TOKEN_FILE)]
             + (["--page", args.page] if args.page else []) + (["--verbose"] if args.verbose else []))


if __name__ == "__main__":
    sys.exit(main())
