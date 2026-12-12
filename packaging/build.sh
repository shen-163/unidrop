#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
#
# Build the two portable distributions:
#
#   dist/unidrop-<ver>-<arch>/          the tree both of them contain
#   dist/unidrop-<ver>-<arch>.tar.gz    extract, run bin/unidrop
#   dist/unidrop-<ver>-<arch>.7z        same, smaller if p7zip is installed
#   dist/unidrop-<ver>-<arch>.AppImage  one file, needs FUSE or --appimage-extract
#
# Nothing is compiled and nothing is installed: unidrop is Python, and the
# archive is the whole program. `--no-python` is not offered because there is
# no way to run it without one; the shebang says python3 and `unidrop doctor`
# reports the version.
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$repo/src/unidrop/__init__.py")
arch=${ARCH:-$(uname -m)}
out=${OUT:-"$repo/dist"}
name="unidrop-${version}-${arch}"
appdir="$out/$name"
dist_dir="$out"

rm -rf "$appdir"
mkdir -p "$appdir/bin" "$appdir/lib/unidrop" "$appdir/share/applications" \
         "$appdir/share/icons/hicolor/scalable/apps"

# The program: package plus the launcher.
cp -a "$repo/src/unidrop/." "$appdir/lib/unidrop/"
find "$appdir/lib/unidrop" -name '__pycache__' -prune -exec rm -rf {} +

cat > "$appdir/bin/unidrop" <<'LAUNCHER'
#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Run unidrop from this unpacked archive, with nothing installed."""
import os
import sys

here = os.path.dirname(os.path.abspath(os.path.realpath(__file__)))
root = os.path.dirname(here)
sys.path.insert(0, os.path.join(root, "lib"))
os.environ.setdefault("UNIDROP_PREFIX", root)

from unidrop.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
LAUNCHER
chmod 0755 "$appdir/bin/unidrop"

cat > "$appdir/unidrop.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=unidrop
Comment=One device list for AirDrop-family transfers on Linux
Exec=unidrop receive
Icon=unidrop
Terminal=true
Categories=Network;FileTransfer;
DESKTOP
cp "$appdir/unidrop.desktop" "$appdir/share/applications/unidrop.desktop"

# A tiny icon: the program has no artwork yet, so draw one from the name.
cat > "$appdir/share/icons/hicolor/scalable/apps/unidrop.svg" <<'SVG'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <circle cx="32" cy="32" r="30" fill="#2ea44f"/>
  <path d="M32 14 L32 40 M22 32 L32 42 L42 32" stroke="#fff" stroke-width="5"
        fill="none" stroke-linecap="round" stroke-linejoin="round"/>
  <rect x="18" y="46" width="28" height="5" rx="2.5" fill="#fff"/>
</svg>
SVG
ln -sf share/icons/hicolor/scalable/apps/unidrop.svg "$appdir/unidrop.svg"

cp "$repo/README.md" "$appdir/README.md" 2>/dev/null || true
cp "$repo/LICENSE" "$appdir/LICENSE" 2>/dev/null || true

# --- tarball -------------------------------------------------------------
tar --create --gzip --file "$dist_dir/$name.tar.gz" -C "$dist_dir" "$name"
echo "$dist_dir/$name.tar.gz"

# --- 7z (only if the tool is here; it is not a build requirement) --------
if command -v 7z >/dev/null 2>&1; then
  ( cd "$dist_dir" && 7z a -bso0 -bsp0 "$name.7z" "$name" >/dev/null )
  echo "$dist_dir/$name.7z"
elif command -v 7za >/dev/null 2>&1; then
  ( cd "$dist_dir" && 7za a -bso0 -bsp0 "$name.7z" "$name" >/dev/null )
  echo "$dist_dir/$name.7z"
else
  echo "(no 7z on this machine: skipping the .7z; install p7zip to get one)" >&2
fi

# --- AppImage ------------------------------------------------------------
# A real AppImage needs appimagetool. Without it, build the same AppDir and a
# self-extracting .run, so a machine with only /bin/sh can still use the build.
appimage="$dist_dir/$name.AppImage"
if command -v appimagetool >/dev/null 2>&1; then
  cat > "$appdir/AppRun" <<'APPRUN'
#!/bin/sh
here=$(dirname "$(readlink -f "$0")")
export APPDIR="$here"
export UNIDROP_PREFIX="$here"
exec "$here/bin/unidrop" "$@"
APPRUN
  chmod 0755 "$appdir/AppRun"
  ARCH=$arch appimagetool --no-appstream "$appdir" "$appimage" >/dev/null
  chmod 0755 "$appimage"
  echo "$appimage"
else
  echo "(no appimagetool: writing a self-extracting .run instead of .AppImage)" >&2
  selfextract="$dist_dir/$name.run"
  payload=$(mktemp)
  tar --create --gzip --file "$payload" -C "$appdir" .
  {
    cat <<'HEADER'
#!/bin/sh
# unidrop self-extracting bundle (built without appimagetool).
set -eu
here=$(dirname "$(readlink -f "$0")")
target="${UNIDROP_EXTRACT:-${XDG_CACHE_HOME:-$HOME/.cache}/unidrop/bundle}"
if [ ! -x "$target/bin/unidrop" ]; then
  mkdir -p "$target"
  line=$(awk '/^__PAYLOAD__$/ { print NR + 1; exit }' "$0")
  tail -n +"$line" "$0" | tar --extract --gzip --file - --directory "$target"
fi
exec "$target/bin/unidrop" "$@"
__PAYLOAD__
HEADER
    cat "$payload"
  } > "$selfextract"
  chmod 0755 "$selfextract"
  rm -f "$payload"
  echo "$selfextract"
fi

echo
echo "built $name in $dist_dir"
