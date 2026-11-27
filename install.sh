#!/data/data/com.termux/files/usr/bin/sh
# Remote Localhost - Termux installer.
#
# One-liner from the dashboard:
#   curl -fsSL "http://<pc>:8787/install.sh?token=<token>" | bash
#
# Manual:
#   bash install.sh --host 192.168.1.20 --token <token>
#
# Options:
#   --host <host>       server host or IP (required unless baked in)
#   --token <token>     auth token (required unless baked in)
#   --port <port>       tunnel port (default 8788)
#   --http-port <port>  dashboard port used to download the client (default 8787)
#   --boot              also install a Termux:Boot autostart script
set -eu

RLH_HOST="${RLH_HOST:-}"
RLH_TOKEN="${RLH_TOKEN:-}"
RLH_TUNNEL_PORT="${RLH_TUNNEL_PORT:-8788}"
RLH_HTTP_PORT="${RLH_HTTP_PORT:-8787}"
INSTALL_BOOT=0

die() {
  echo "error: $*" >&2
  exit 1
}

usage() {
  sed -n '2,17p' "$0" 2>/dev/null || true
}

while [ $# -gt 0 ]; do
  case "$1" in
    --host)
      [ $# -ge 2 ] || die "--host needs a value"
      RLH_HOST="$2"
      shift 2
      ;;
    --token)
      [ $# -ge 2 ] || die "--token needs a value"
      RLH_TOKEN="$2"
      shift 2
      ;;
    --port)
      [ $# -ge 2 ] || die "--port needs a value"
      RLH_TUNNEL_PORT="$2"
      shift 2
      ;;
    --http-port)
      [ $# -ge 2 ] || die "--http-port needs a value"
      RLH_HTTP_PORT="$2"
      shift 2
      ;;
    --boot)
      INSTALL_BOOT=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "unknown option: $1"
      ;;
  esac
done

if [ -z "${PREFIX:-}" ] || [ ! -d "${PREFIX:-/nonexistent}" ]; then
  die "this installer must run inside Termux (PREFIX is not set)"
fi

if [ -z "$RLH_HOST" ] || [ -z "$RLH_TOKEN" ]; then
  die "--host and --token are required (or run the one-liner from the dashboard)"
fi

case "$RLH_TUNNEL_PORT$RLH_HTTP_PORT" in
  *[!0-9]*|"") die "ports must be numeric" ;;
esac

echo ""
echo "  Remote Localhost - Termux setup"
echo "  -------------------------------"
echo "  server  $RLH_HOST (tunnel $RLH_TUNNEL_PORT, dashboard $RLH_HTTP_PORT)"
echo ""

if ! command -v python3 >/dev/null 2>&1 && ! command -v python >/dev/null 2>&1; then
  echo "Installing Python..."
  pkg install -y python
fi

PYTHON_BIN=$(command -v python3 || command -v python)
[ -n "$PYTHON_BIN" ] || die "Python was not found after installation"

DATA_DIR="$HOME/.local/share/rlh"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/rlh"
mkdir -p "$DATA_DIR" "$CONFIG_DIR" "$PREFIX/bin"

TMP="$DATA_DIR/client.py.tmp"
COPIED=0
if [ -f "$0" ]; then
  SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || true)
  if [ -n "${SCRIPT_DIR:-}" ] && [ -f "$SCRIPT_DIR/client.py" ]; then
    cp "$SCRIPT_DIR/client.py" "$TMP"
    COPIED=1
  fi
fi

if [ "$COPIED" -eq 0 ]; then
  echo "Downloading client..."
  if ! curl -fsSL "http://$RLH_HOST:$RLH_HTTP_PORT/client.py" -o "$TMP"; then
    rm -f "$TMP"
    die "could not download client.py - is the server running and reachable?"
  fi
fi

if [ ! -s "$TMP" ]; then
  rm -f "$TMP"
  die "the downloaded client is empty"
fi

mv "$TMP" "$DATA_DIR/client.py"

cat > "$CONFIG_DIR/config.json" <<EOF
{
  "host": "$RLH_HOST",
  "port": $RLH_TUNNEL_PORT,
  "token": "$RLH_TOKEN",
  "bind": "127.0.0.1"
}
EOF
chmod 600 "$CONFIG_DIR/config.json"

WRAPPER="$PREFIX/bin/rlh"
cat > "$WRAPPER" <<EOF
#!$PREFIX/bin/sh
exec "$PYTHON_BIN" "$DATA_DIR/client.py" "\$@"
EOF
chmod +x "$WRAPPER"

if [ "$INSTALL_BOOT" -eq 1 ]; then
  BOOT_DIR="$HOME/.termux/boot"
  mkdir -p "$BOOT_DIR"
  cat > "$BOOT_DIR/rlh.sh" <<EOF
#!$PREFIX/bin/sh
termux-wake-lock 2>/dev/null || true
exec "$PREFIX/bin/rlh" >> "$HOME/.rlh.log" 2>&1
EOF
  chmod +x "$BOOT_DIR/rlh.sh"
fi

echo ""
echo "  Installed."
echo "  client  $DATA_DIR/client.py"
echo "  config  $CONFIG_DIR/config.json"
echo "  command rlh"
echo ""
echo "  Test:   rlh --check"
echo "  Start:  rlh"
if [ "$INSTALL_BOOT" -eq 1 ]; then
  echo "  Boot:   ~/.termux/boot/rlh.sh (requires the Termux:Boot app)"
else
  echo "  Boot:   re-run with --boot to autostart after a reboot"
fi
echo ""
echo "  On this phone, open http://127.0.0.1:1001 (or any mapped port)."
echo ""
