#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
#
# Install unidrop, or take it away again.
#
#   ./install.sh                 per-user: ~/.local (no root)
#   sudo ./install.sh --system  /usr/local     (root)
#   ./install.sh --prefix /opt/unidrop
#   ./install.sh --uninstall
#
# There is nothing to compile: this copies a Python package and writes one
# launcher. `unidrop` also runs straight out of the tarball, so installing is
# only about putting it on PATH.
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
prefix=${PREFIX:-}
mode=user
uninstall=0

while [ $# -gt 0 ]; do
  case "$1" in
    --user) mode=user ;;
    --system) mode=system; prefix=${prefix:-/usr/local} ;;
    --prefix) prefix=$2; shift ;;
    --uninstall) uninstall=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ -z "$prefix" ]; then
  if [ "$mode" = system ]; then prefix=/usr/local; else prefix=$HOME/.local; fi
fi
python=${PYTHON:-python3}
bindir="$prefix/bin"
pythonlib="$prefix/lib/unidrop"
# The package goes in .../lib/unidrop/unidrop, so .../lib/unidrop can go on
# sys.path and `import unidrop` finds it (flattening it would not).
libdir="$pythonlib/unidrop"
appdir="$prefix/share/applications"
icondir="$prefix/share/icons/hicolor/scalable/apps"
version=$("$python" -c "import sys; sys.path.insert(0, '$repo/src'); import unidrop; print(unidrop.__version__)")

if [ "$uninstall" -eq 1 ]; then
  rm -f "$bindir/unidrop" "$appdir/unidrop.desktop" "$icondir/unidrop.svg"
  rm -rf "$pythonlib"
  echo "removed unidrop from $prefix"
  echo "(settings and received files are kept in your XDG directories)"
  exit 0
fi

mkdir -p "$bindir" "$libdir" "$appdir" "$icondir"
cp -a "$repo/src/unidrop/." "$libdir/"
find "$libdir" -name '__pycache__' -prune -exec rm -rf {} +

cat > "$bindir/unidrop" <<LAUNCHER
#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Written by unidrop's install.sh; remove with \`install.sh --uninstall\`.
import os
import sys

sys.path.insert(0, "$pythonlib")
# Tell the program which tree it was installed into: sys.prefix is the
# interpreter's prefix (/usr), not ours (/tmp/udinst or ~/.local).
os.environ.setdefault("UNIDROP_PREFIX", "$prefix")

from unidrop.cli import main

if __name__ == "__main__":
    sys.exit(main())
LAUNCHER
chmod 0755 "$bindir/unidrop"

cat > "$appdir/unidrop.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=unidrop
Comment=One device list for AirDrop-family transfers on Linux
Exec=$bindir/unidrop receive
Icon=unidrop
Terminal=true
Categories=Network;FileTransfer;
DESKTOP
cat > "$icondir/unidrop.svg" <<'SVG'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <circle cx="32" cy="32" r="30" fill="#2ea44f"/>
  <path d="M32 14 L32 40 M22 32 L32 42 L42 32" stroke="#fff" stroke-width="5"
        fill="none" stroke-linecap="round" stroke-linejoin="round"/>
  <rect x="18" y="46" width="28" height="5" rx="2.5" fill="#fff"/>
</svg>
SVG

echo "installed unidrop $version into $prefix"
case ":$PATH:" in
  *":$bindir:"*) ;;
  *) echo "note: $bindir is not on PATH" ;;
esac
echo "try: unidrop doctor"
