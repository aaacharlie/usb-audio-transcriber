#!/usr/bin/env bash
set -euo pipefail

APP_NAME=usb-audio-transcriber
# The window's application id: the app-menu entry and icon carry this name so
# the desktop can match the running window to them.
APP_ID=io.github.aaacharlie.UsbAudioTranscriber
SOURCE_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
INSTALL_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/$APP_NAME"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
ICON_PATH="$DATA_HOME/icons/hicolor/scalable/apps/$APP_ID.svg"

# The installer replaces bin/, prompts/, panel/, share/ and systemd/ under the
# install root; a clone placed there would be deleting its own files.
if [ "$(readlink -f "$SOURCE_ROOT")" = "$(readlink -f "$INSTALL_ROOT")" ]; then
  echo "This clone sits at the install folder ($INSTALL_ROOT), which install.sh rewrites." >&2
  echo "Move the clone somewhere else (bootstrap.sh keeps it under $INSTALL_ROOT/src) and run install.sh from there." >&2
  exit 1
fi

WITH_DIARIZATION=0
RUN_SETUP=1
for arg in "$@"; do
  case "$arg" in
    --with-diarization) WITH_DIARIZATION=1 ;;
    --no-setup) RUN_SETUP=0 ;;
    -h|--help) echo "usage: ./install.sh [--with-diarization] [--no-setup]"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' || {
  echo "Python 3.10 or newer is required" >&2
  exit 1
}
command -v ffmpeg >/dev/null || { echo "ffmpeg is required; install it with: sudo apt install ffmpeg" >&2; exit 1; }
command -v zenity >/dev/null || echo "zenity not found: the desktop progress window will be skipped (headless mode). Install it with: sudo apt install zenity" >&2
command -v flock >/dev/null || { echo "flock is required (usually provided by util-linux)" >&2; exit 1; }
command -v tee >/dev/null || { echo "tee is required (usually provided by coreutils)" >&2; exit 1; }
command -v systemctl >/dev/null || { echo "systemctl is required" >&2; exit 1; }

mkdir -p "$INSTALL_ROOT" "$UNIT_DIR"

# Dependencies install and the doctor gate both run before deployed program
# files are replaced, so neither a pip failure nor a rejected configuration
# can leave an existing installation half upgraded.
python3 -m venv "$INSTALL_ROOT/venv"
"$INSTALL_ROOT/venv/bin/pip" install --upgrade pip
"$INSTALL_ROOT/venv/bin/pip" install -r "$SOURCE_ROOT/requirements.txt"
if [ "$WITH_DIARIZATION" = 1 ]; then
  "$INSTALL_ROOT/venv/bin/pip" install -r "$SOURCE_ROOT/requirements-diarization.txt"
fi

FRESH_CONFIG=0
if [ ! -f "$INSTALL_ROOT/config.env" ]; then
  cp "$SOURCE_ROOT/config.example.env" "$INSTALL_ROOT/config.env"
  FRESH_CONFIG=1
  echo "Created $INSTALL_ROOT/config.env."
fi
chmod 600 "$INSTALL_ROOT/config.env"
"$INSTALL_ROOT/venv/bin/python" "$SOURCE_ROOT/bin/doctor.py" \
  --config "$INSTALL_ROOT/config.env" --skip-systemd

for directory in bin systemd prompts panel share; do
  rm -rf "$INSTALL_ROOT/$directory"
  cp -a "$SOURCE_ROOT/$directory" "$INSTALL_ROOT/$directory"
done
cp "$SOURCE_ROOT/requirements.txt" "$INSTALL_ROOT/requirements.txt"
cp "$SOURCE_ROOT/requirements-diarization.txt" "$INSTALL_ROOT/requirements-diarization.txt"
cp "$SOURCE_ROOT/config.example.env" "$INSTALL_ROOT/config.example.env"
chmod +x "$INSTALL_ROOT/bin/run-cycle.sh" "$INSTALL_ROOT/bin/model-cache.py" \
  "$INSTALL_ROOT/bin/benchmark-models.py" "$INSTALL_ROOT/bin/doctor.py" \
  "$INSTALL_ROOT/bin/sessions.py" "$INSTALL_ROOT/bin/notify.py" \
  "$INSTALL_ROOT/bin/setup.py" "$INSTALL_ROOT/bin/search.py" \
  "$INSTALL_ROOT/bin/panel.py" "$INSTALL_ROOT/bin/app.py" \
  "$INSTALL_ROOT/bin/housekeeping.py"
(git -C "$SOURCE_ROOT" describe --tags --always 2>/dev/null || echo unknown) \
  > "$INSTALL_ROOT/VERSION"

# First-run wizard: find the Obsidian vault and write the essentials. It only
# runs for a brand-new config.env and only where someone can answer.
if [ "$RUN_SETUP" = 1 ] && [ "$FRESH_CONFIG" = 1 ]; then
  if [ -t 0 ] || [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    "$INSTALL_ROOT/venv/bin/python" "$INSTALL_ROOT/bin/setup.py" \
      --config "$INSTALL_ROOT/config.env" || true
    "$INSTALL_ROOT/venv/bin/python" "$INSTALL_ROOT/bin/doctor.py" \
      --config "$INSTALL_ROOT/config.env" --skip-systemd
  else
    echo "Run $INSTALL_ROOT/bin/setup.py later to point the notes at your Obsidian vault."
  fi
fi

# systemd expands % specifiers in unit files, and an unquoted patsub
# replacement expands & on bash 5.2+, so escape/quote both. The templates
# are shared with the pipx install, which fills the same two placeholders
# with its own command.
rendered_root="${INSTALL_ROOT//\%/%%}"
cycle_command="\"$rendered_root/bin/run-cycle.sh\""
panel_command="\"$rendered_root/venv/bin/python\" \"$rendered_root/bin/panel.py\""
render() {
  local text=$1
  text="${text//@CYCLE_COMMAND@/"$cycle_command"}"
  text="${text//@PANEL_COMMAND@/"$panel_command"}"
  printf '%s\n' "${text//@ICON@/"$ICON_PATH"}"
}
for unit in "$APP_NAME.service" "$APP_NAME-plug.service" "$APP_NAME-panel.service"; do
  render "$(<"$SOURCE_ROOT/systemd/$unit")" > "$UNIT_DIR/$unit"
done
cp "$SOURCE_ROOT/systemd/$APP_NAME.timer" "$UNIT_DIR/$APP_NAME.timer"
cp "$SOURCE_ROOT/systemd/$APP_NAME-plug.path" "$UNIT_DIR/$APP_NAME-plug.path"
systemctl --user daemon-reload
systemctl --user enable --now "$APP_NAME.timer"
# "enable --now" leaves a timer that is already running on its old settings.
systemctl --user try-restart "$APP_NAME.timer" || true
# An update is the usual cure for recordings that kept failing (a dependency
# that no longer fitted): they are tried again now, not a day later.
"$INSTALL_ROOT/venv/bin/python" "$INSTALL_ROOT/bin/transcribe.py" --forget-failures >/dev/null 2>&1 || true
systemctl --user enable --now "$APP_NAME-plug.path"
systemctl --user enable --now "$APP_NAME-panel.service"
# A panel server that was already running is still the old code.
systemctl --user try-restart "$APP_NAME-panel.service"

# App menu entry and icon for the control panel. The entry points at the icon
# file by absolute path; the copy in the icon theme serves the window itself.
mkdir -p "$DATA_HOME/applications" "$DATA_HOME/icons/hicolor/scalable/apps"
cp "$SOURCE_ROOT/share/$APP_ID.svg" "$ICON_PATH"
render "$(<"$SOURCE_ROOT/share/$APP_ID.desktop")" \
  > "$DATA_HOME/applications/$APP_ID.desktop"
# Earlier versions installed the entry under the plain name.
rm -f "$DATA_HOME/applications/$APP_NAME.desktop" \
  "$DATA_HOME/icons/hicolor/scalable/apps/$APP_NAME.svg"
# GTK trusts an icon-theme cache until the theme folder itself changes, so a
# stale cache would hide the new icon name; bump the folder and refresh the
# cache where one exists.
touch "$DATA_HOME/icons/hicolor"
if [ -f "$DATA_HOME/icons/hicolor/icon-theme.cache" ]; then
  for tool in gtk-update-icon-cache gtk4-update-icon-cache; do
    if command -v "$tool" >/dev/null; then
      "$tool" -q -t -f "$DATA_HOME/icons/hicolor" 2>/dev/null || true
      break
    fi
  done
fi
command -v update-desktop-database >/dev/null && \
  update-desktop-database "$DATA_HOME/applications" 2>/dev/null || true

cat <<EOF
Installed $APP_NAME to $INSTALL_ROOT
Timer status: systemctl --user status $APP_NAME.timer
Plug-in trigger: systemctl --user status $APP_NAME-plug.path
Control panel: "USB Audio Transcriber" in your app menu, or $INSTALL_ROOT/bin/panel.py open
Edit settings: in the panel, or $INSTALL_ROOT/config.env
Change where notes go: the panel's Settings page, or $INSTALL_ROOT/bin/setup.py
EOF
