#!/usr/bin/env bash
#==============================================================================
# setup_local_eda.sh -- install Icarus Verilog + Yosys into $HOME/eda WITHOUT
# root, by extracting the Debian 12 (bookworm) .deb packages with dpkg-deb -x
# and adding small wrapper scripts.  This is how the verification in this
# workspace was actually run in an unprivileged container that has no docker
# daemon and no apt root.
#
# On a normal Debian/Ubuntu host just use:
#   apt-get update && apt-get install -y iverilog yosys
# and skip this script.
#==============================================================================
set -euo pipefail

EDA="$HOME/eda"
DEBS="$EDA/debs"
ROOT="$EDA/root"
BIN="$EDA/bin"
mkdir -p "$DEBS" "$ROOT" "$BIN"

BASE="https://deb.debian.org/debian/pool/main"
PKGS=(
  "$BASE/i/iverilog/iverilog_11.0-1.1+b1_amd64.deb"
  "$BASE/y/yosys/yosys_0.23-6_amd64.deb"
  "$BASE/b/berkeley-abc/berkeley-abc_1.01+20221019git70cb339+dfsg-4_amd64.deb"
)

for url in "${PKGS[@]}"; do
  f="$DEBS/$(basename "$url")"
  if [ ! -s "$f" ] || ! dpkg-deb -f "$f" >/dev/null 2>&1; then
    echo "[setup] downloading $(basename "$url")"
    curl -fsSL -o "$f" "$url"
  fi
  echo "[setup] extracting $(basename "$f")"
  dpkg-deb -x "$f" "$ROOT"
done

# Icarus derives its module dir relative to the binary; Debian's multiarch
# layout lives under usr/lib/x86_64-linux-gnu/ivl while the relocated driver
# looks under usr/x86_64-linux-gnu/ivl.  Provide the compatibility symlink.
ln -sfn lib/x86_64-linux-gnu "$ROOT/usr/x86_64-linux-gnu"

cat > "$BIN/iverilog" <<EOF
#!/bin/sh
export IVERILOG_PREFIX="\$HOME/eda/root/usr"
exec "\$HOME/eda/root/usr/bin/iverilog" "\$@"
EOF
cat > "$BIN/vvp" <<EOF
#!/bin/sh
exec "\$HOME/eda/root/usr/bin/vvp" "\$@"
EOF
cat > "$BIN/yosys" <<EOF
#!/bin/sh
export PATH="\$HOME/eda/root/usr/bin:\$PATH"
exec "\$HOME/eda/root/usr/bin/yosys" "\$@"
EOF
chmod +x "$BIN/iverilog" "$BIN/vvp" "$BIN/yosys"

echo "[setup] versions:"
"$BIN/iverilog" -V 2>/dev/null | head -1
"$BIN/vvp" -V 2>/dev/null | head -1
"$BIN/yosys" -V 2>/dev/null | head -1
echo "[setup] done. Add to PATH: export PATH=\"$BIN:\$PATH\""
