#!/usr/bin/env bash
# Safely update Motou Box v1.0.0 directly onto a Linux ext4 TF card on macOS using debugfs + e2fsck.
# Preserves all user data (/var/lib/siqi, /var/lib/bluetooth, /etc/wpa_supplicant, /etc/overlayroot.local.conf).
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TOOLS_DIR="/Users/wyy/.gemini/antigravity/brain/aac94bee-8490-45e0-956c-f803c626a699/scratch/ext4-tools"
DEBUGFS="${DEBUGFS:-$TOOLS_DIR/debugfs}"
E2FSCK="${E2FSCK:-$TOOLS_DIR/e2fsck}"
TARGET_VERSION="1.0.0"

if [ ! -x "$DEBUGFS" ] || [ ! -x "$E2FSCK" ]; then
  echo "Error: debugfs/e2fsck not found in $TOOLS_DIR" >&2
  exit 1
fi

DEV="${1:-}"
DISK_BASE=""

if [ -z "$DEV" ]; then
  # Auto-detect the external physical Linux partition (e.g. /dev/disk13s1)
  FOUND=$(diskutil list external | awk '
    /^\/dev\/disk[0-9]+ \(external, physical\)/ { cur=$1 }
    cur != "" && / Linux / { print "/dev/" $NF; exit }
  ')
  if [ -z "$FOUND" ]; then
    echo "Error: No external physical Linux TF card partition detected. Plug in the card reader and click Ignore." >&2
    exit 1
  fi
  DEV="$FOUND"
fi

if [[ "$DEV" == /dev/disk* ]]; then
  if [ "$(id -u)" -ne 0 ]; then
    echo "Error: Writing to $DEV requires root. Run with: sudo bash $0 $DEV" >&2
    exit 1
  fi
  DISK_BASE="$(echo "$DEV" | sed -E 's|(/dev/disk[0-9]+)s[0-9]+$|\1|')"
  diskutil unmountDisk "$DISK_BASE" >/dev/null 2>&1 || true
fi

echo "=== 1. Verifying target ext4 partition: $DEV ==="
if ! "$DEBUGFS" -R "stat /opt/siqi-relay/relay/main.py" "$DEV" 2>/dev/null | grep -q "Inode:"; then
  echo "ABORT: $DEV does not contain /opt/siqi-relay/relay/main.py — refusing to touch this disk!" >&2
  exit 1
fi
OLD_VER=$("$DEBUGFS" -R "cat /opt/siqi-relay/VERSION" "$DEV" 2>/dev/null | tr -d '\r\n' || echo "unknown")
echo "Confirmed Motou Box TF card! Current version on card: v${OLD_VER}"

echo "=== 2. Replaying ext4 journal & pre-checking filesystem ==="
set +e
"$E2FSCK" -p "$DEV"
FSCK_RC=$?
set -e
if [ "$FSCK_RC" -ge 4 ]; then
  echo "ABORT: e2fsck reported unrecoverable errors (rc=$FSCK_RC) before write." >&2
  exit 1
fi

echo "=== 3. Preparing debugfs batch update (v${OLD_VER} -> v${TARGET_VERSION}) ==="
TMP_DIR="$(mktemp -d /tmp/motou-tf-update.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT
printf '%s\n' "$TARGET_VERSION" > "$TMP_DIR/VERSION"
CMD_FILE="$TMP_DIR/debugfs.cmds"

: > "$CMD_FILE"
for d in /opt/siqi-relay/relay /opt/siqi-relay/system; do
  if ! "$DEBUGFS" -R "stat $d" "$DEV" 2>/dev/null | grep -F "Inode:" >/dev/null; then
    echo "mkdir $d" >> "$CMD_FILE"
  fi
done

# Remove stale __pycache__ bytecode inside /opt/siqi-relay/relay/__pycache__ so Python loads fresh .py files
PYCACHE_FILES=$("$DEBUGFS" -R "ls -p /opt/siqi-relay/relay/__pycache__" "$DEV" 2>/dev/null | awk -F/ 'NF>=6 && $6 != "." && $6 != ".." && $6 != "" {print $6}' || true)
if [ -n "$PYCACHE_FILES" ]; then
  while IFS= read -r f; do
    [ -n "$f" ] && echo "rm /opt/siqi-relay/relay/__pycache__/$f" >> "$CMD_FILE"
  done <<< "$PYCACHE_FILES"
fi

# Queue all relay/*.py and system/* files with clean root ownership & modes
for sub in relay system; do
  EXISTING_LIST=$("$DEBUGFS" -R "ls -p /opt/siqi-relay/$sub" "$DEV" 2>/dev/null | awk -F/ 'NF>=6 && $6 != "." && $6 != ".." && $6 != "" {print $6}' || true)
  while IFS= read -r -d '' fpath; do
    fname="$(basename "$fpath")"
    case "$fname" in
      ._*|.DS_Store|*.pyc) continue ;;
    esac
    rel="${fpath#"$PROJECT_ROOT/"}"
    remote="/opt/siqi-relay/$rel"
    mode="0100644"
    [[ "$fname" == *.sh ]] && mode="0100755"
    if printf '%s\n' "$EXISTING_LIST" | grep -Fx "$fname" >/dev/null; then
      echo "rm $remote" >> "$CMD_FILE"
    fi
    {
      echo "write \"$fpath\" $remote"
      echo "set_inode_field $remote uid 0"
      echo "set_inode_field $remote gid 0"
      echo "set_inode_field $remote mode $mode"
    } >> "$CMD_FILE"
  done < <(find "$PROJECT_ROOT/$sub" -maxdepth 1 -type f -print0 | sort -z)
done

if "$DEBUGFS" -R "stat /opt/siqi-relay/VERSION" "$DEV" 2>/dev/null | grep -F "Inode:" >/dev/null; then
  echo "rm /opt/siqi-relay/VERSION" >> "$CMD_FILE"
fi
{
  echo "write \"$TMP_DIR/VERSION\" /opt/siqi-relay/VERSION"
  echo "set_inode_field /opt/siqi-relay/VERSION uid 0"
  echo "set_inode_field /opt/siqi-relay/VERSION gid 0"
  echo "set_inode_field /opt/siqi-relay/VERSION mode 0100644"
} >> "$CMD_FILE"

echo "=== 4. Writing v${TARGET_VERSION} files to $DEV via debugfs -w ==="
"$DEBUGFS" -w -f "$CMD_FILE" "$DEV" >/dev/null

echo "=== 5. Verifying written files & ext4 integrity ==="
NEW_VER=$("$DEBUGFS" -R "cat /opt/siqi-relay/VERSION" "$DEV" 2>/dev/null | tr -d '\r\n')
if [ "$NEW_VER" != "$TARGET_VERSION" ]; then
  echo "ERROR: Verification failed! VERSION on card is '$NEW_VER', expected '$TARGET_VERSION'." >&2
  exit 1
fi
"$DEBUGFS" -R "cat /opt/siqi-relay/relay/carplay_engine.py" "$DEV" 2>/dev/null | grep -F "0xFFFFFFFFFFFFFFFF" >/dev/null \
  || { echo "ERROR: carplay_engine.py missing uint64 connID fix!" >&2; exit 1; }
"$DEBUGFS" -R "cat /opt/siqi-relay/relay/ota_manager.py" "$DEV" 2>/dev/null | grep -F "EXDEV" >/dev/null \
  || { echo "ERROR: ota_manager.py missing OverlayFS EXDEV fix!" >&2; exit 1; }

"$E2FSCK" -fn "$DEV"

echo "=== 6. Checking preserved user configs on card ==="
echo -n "VERSION: "
"$DEBUGFS" -R "cat /opt/siqi-relay/VERSION" "$DEV" 2>/dev/null
echo -n "overlayroot.local.conf: "
"$DEBUGFS" -R "cat /etc/overlayroot.local.conf" "$DEV" 2>/dev/null | grep -v '^#' | tr '\n' ' '
echo
echo -n "airplay_credentials exists: "
"$DEBUGFS" -R "stat /var/lib/siqi/airplay_credentials.json" "$DEV" 2>/dev/null | grep -q "Inode:" && echo "YES" || echo "NO"

if [ -n "$DISK_BASE" ]; then
  sync
  diskutil eject "$DISK_BASE"
  echo "=== SUCCESS! TF card updated to v${TARGET_VERSION} and safely ejected. Ready to plug into bike! ==="
else
  echo "=== DRY-RUN IMAGE UPDATE & INTEGRITY CHECK PASSED! ==="
fi
