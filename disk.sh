#!/usr/bin/env bash
#
# disk_monitor.sh - monitor a mount point, report top consumers, alert via Feishu.
#
# Usage:
#   disk_monitor.sh report   # always send a usage report to the group
#   disk_monitor.sh alert    # send only when any monitored mount is below its
#                            #   free threshold (MOUNT_POINT + EXTRA_ALERT_MOUNTS),
#                            #   with cooldown
#
# The Feishu card folds the filesystem overview behind the summary.
#
# Designed to run as root (needs to du into other users' 0700 home dirs).
# Triggered by systemd timers; it runs once and exits (not a daemon).

set -euo pipefail

MODE="${1:-report}"
case "$MODE" in
    report|alert) ;;
    -h|--help) echo "用法：pto-system-doctor disk {report|alert|hourly|quota|cleanup}，hourly、quota、cleanup 支持 --help"; exit 0 ;;
    *) echo "未知磁盘操作：$MODE" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REQUESTED_STATE_DIR="${STATE_DIR:-}"
REQUESTED_LOG_DIR="${LOG_DIR:-}"
APP_DIR="$SCRIPT_DIR"
# shellcheck source=runtime_paths.sh
. "$SCRIPT_DIR/runtime_paths.sh"
CONF="${PTO_CONFIG_FILE:-$CONFIG_FILE}"
[[ -z "$REQUESTED_STATE_DIR" ]] || STATE_DIR="$REQUESTED_STATE_DIR"
[[ -z "$REQUESTED_LOG_DIR" ]] || LOG_DIR="$REQUESTED_LOG_DIR"
LOG_FILE="${LOG_FILE:-$LOG_DIR/disk-monitor.log}"
UNIFIED_STATE_DIR="$STATE_DIR"
UNIFIED_LOG_FILE="$LOG_FILE"

# shellcheck source=/dev/null
[ -f "$CONF" ] || { echo "config not found: $CONF" >&2; exit 1; }
source "$CONF"

# Mutable files always stay in the resolved source/installed runtime tree.
# Legacy configs may still contain LOG_FILE or STATE_DIR; ignore those values
# during migration rather than continuing to depend on an old checkout path.
STATE_DIR="$UNIFIED_STATE_DIR"
LOG_FILE="$UNIFIED_LOG_FILE"

mkdir -p "$STATE_DIR" "$LOG_DIR"
# The Python entry points run from the application directory.
STATE_DIR="$(cd "$STATE_DIR" && pwd)"

log() {
    # Append a timestamped line to the log file and stderr.
    local line
    line="$(date '+%Y-%m-%d %H:%M:%S') [$MODE] $*"
    echo "$line" >>"$LOG_FILE" 2>/dev/null || true
    echo "$line" >&2
}

# Serialize the threshold check, scan and publication so overlapping timers
# cannot send the same alert or run two independent pools of du processes.
exec 9>>"$STATE_DIR/disk-monitor.lock"
flock -n 9 || { log "disk report already in progress"; exit 1; }

IS_ALERT=0
MOUNT_ARGS=()
ALERT_MOUNTS=()
check_mount() {
    local mp="$1" thr="$2" total used avail usepct freepct bytes limit low=0
    if [[ -n "${DISK_ALERT_SSH_ADDRESS:-}" ]] && ! mountpoint -q -- "$mp"; then
        log "skip ${mp}: not mounted"
        return 0
    fi
    if ! read -r total used avail usepct < <(df -Ph -- "$mp" 2>/dev/null |
            awk 'NR==2 {gsub("%","",$5); print $2, $3, $4, $5}'); then
        log "skip ${mp}: df failed"
        return 0
    fi
    [[ "$usepct" =~ ^[0-9]+$ ]] || { log "invalid usage for $mp"; return 1; }
    freepct=$((100 - usepct))
    if [[ "$thr" =~ ^([1-9][0-9]{0,8})GiB$ ]]; then
        limit=$((BASH_REMATCH[1] * 1073741824))
        if ! bytes=$(df -P -B1 -- "$mp" | awk 'NR==2 {print $4}'); then
            log "skip ${mp}: cannot read available bytes"
            return 0
        fi
        [[ "$bytes" =~ ^-?[0-9]+$ ]] || { log "invalid available space for $mp"; return 1; }
        (( bytes >= 0 )) || bytes=0
        (( bytes >= limit )) || low=1
        avail="$((bytes / 1073741824)).$((bytes % 1073741824 * 10 / 1073741824)) GiB"
    elif [[ "$thr" =~ ^(0|[1-9][0-9]?|100)$ ]]; then
        (( freepct >= thr )) || low=1
        thr+="%"
    else
        log "invalid threshold for $mp"
        return 1
    fi
    log "usage $mp: free=$freepct% (avail $avail) thr=$thr"
    MOUNT_ARGS+=(--mount "$mp" "$total" "$used" "$avail" "$freepct" "$thr" "$low")
    if (( low )); then
        IS_ALERT=1
        ALERT_MOUNTS+=("$mp")
    fi
}

if [[ -n "${THRESHOLD_GIB:-}" ]]; then
    check_mount "$MOUNT_POINT" "${THRESHOLD_GIB}GiB"
else
    check_mount "$MOUNT_POINT" "$THRESHOLD_PCT"
fi
read -r -a extra <<< "${EXTRA_ALERT_MOUNTS:-}"
for spec in "${extra[@]}"; do
    check_mount "${spec%:*}" "${spec##*:}"
done
(( ${#MOUNT_ARGS[@]} )) || { log "no readable mounts"; exit 1; }

STAMP="$STATE_DIR/last_alert"
cooldown="${ALERT_COOLDOWN_HOURS:-0}"
[[ "$cooldown" =~ ^(0|[1-9][0-9]{0,5})$ ]] || { log "invalid cooldown"; exit 1; }
if [[ "$MODE" == alert ]]; then
    (( IS_ALERT )) || { log "all monitored mounts above threshold, no alert."; exit 0; }
    if (( cooldown )) && [[ -f "$STAMP" ]]; then
        last=$(cat "$STAMP" 2>/dev/null || true)
        now=$(date +%s)
        if [[ "$last" =~ ^[1-9][0-9]{0,11}$ ]] && (( now >= last && now - last < cooldown * 3600 )); then
            log "within cooldown (${cooldown}h), skip alert."
            exit 0
        fi
    fi
fi

# The timeout covers discovery and all workers, including scans of several disks.
SCAN_WORKERS="${SCAN_WORKERS:-2}"
[[ "$SCAN_WORKERS" =~ ^[1-4]$ && "$DU_TIMEOUT" =~ ^[1-9][0-9]{0,5}$ && "$TOP_N" =~ ^[1-9][0-9]{0,3}$ ]] ||
    { log "invalid SCAN_WORKERS (1-4), DU_TIMEOUT or TOP_N"; exit 1; }
if [[ "$MODE" == alert && -n "${DISK_ALERT_SSH_ADDRESS:-}" ]]; then
    roots=("${ALERT_MOUNTS[@]}")
else
    [[ "$SCAN_DIR" == /* ]] || { log "SCAN_DIR must be absolute"; exit 1; }
    roots=("$SCAN_DIR")
fi
SCAN_FILE="$(mktemp "$(cd "$TMPDIR" && pwd)/disk-scan.XXXXXXXX")"
trap 'rm -f -- "$SCAN_FILE"' EXIT
log "scanning ${roots[*]} (timeout ${DU_TIMEOUT}s, $SCAN_WORKERS workers)"
SCAN_RC=0
(
    cd "$SCRIPT_DIR"
    exec timeout --kill-after=5 "$DU_TIMEOUT" nice -n 19 ionice -c 3 \
        python3 -B -m modules.disk_scan "$SCAN_WORKERS" "${roots[@]}"
) > "$SCAN_FILE" || SCAN_RC=$?

log "scan finished: status=${SCAN_RC}"
DF_OVERVIEW="$(df -h -l | awk '
    NR==1 || $1 ~ /^\/dev\// || $1 == "tmpfs" {
        if (++n <= 256) print
        else if (n == 257) print "明细过长，部分内容已省略。"
    }')" || DF_OVERVIEW=""

# --- 4. Compose message ------------------------------------------------------
NOW="$(date '+%Y-%m-%d %H:%M')"
# Prefer the configured public address: a host behind NAT cannot infer its
# externally assigned address from a local network interface.
PUBLIC_IP="${SERVER_PUBLIC_IP:-}"
if [[ -z "$PUBLIC_IP" && -z "${DISK_ALERT_SSH_ADDRESS:-}" ]]; then
    PUBLIC_IP="$(curl -4 -fsS --max-time 3 --noproxy '*' https://api.ipify.org 2>/dev/null || true)"
fi
if [[ -z "${DISK_ALERT_SSH_ADDRESS:-}" ]] && ! python3 - "$PUBLIC_IP" <<'PY'
import ipaddress
import sys

try:
    valid = ipaddress.ip_address(sys.argv[1]).is_global
except ValueError:
    valid = False
sys.exit(0 if valid else 1)
PY
then
    log "public IP unavailable; set SERVER_PUBLIC_IP in the config"
    PUBLIC_IP="未获取"
fi

disk_notification() (
    cd "$SCRIPT_DIR"
    printf '%s' "$DF_OVERVIEW" | python3 -B -m modules.alert.disk_report "${MOUNT_ARGS[@]}" \
        --when="$NOW" --ip="$PUBLIC_IP" --mode="$MODE" --scan="${roots[*]}" \
        --keyword="${FEISHU_KEYWORD:-}" --ssh="${DISK_ALERT_SSH_ADDRESS:-}" \
        --results "$SCAN_FILE" --status "$SCAN_RC" --timeout "$DU_TIMEOUT" --top "$TOP_N" "$@"
)

record_alert() {
    if (( IS_ALERT )); then
        date +%s > "$STAMP"
    fi
}

if [ "${ALERT_DELIVERY:-direct}" = "queue" ]; then
    disk_notification --queue "$STATE_DIR" --cooldown "$((cooldown * 3600))" >/dev/null
    record_alert
    log "queued ${MODE} message for asynchronous delivery."
    exit 0
fi

MESSAGE="$(disk_notification)"
send_feishu_once() {
    local payload="$1"
    local resp
    resp=$(curl -sS -m 15 -X POST "$FEISHU_WEBHOOK" \
        -H 'Content-Type: application/json' \
        -d "$payload" 2>/dev/null) || { log "Feishu request failed"; return 1; }
    # Feishu returns {"code":0,...} or {"StatusCode":0,...} on success.
    echo "$resp" | grep -Eq '"(code|StatusCode)" *: *0' || { log "feishu send NOT ok"; return 1; }
    return 0
}

send_feishu() {
    local text="$1"
    local max_attempts="${FEISHU_MAX_ATTEMPTS:-4}"
    local retry_delays="${FEISHU_RETRY_DELAYS:-5 30 120}"
    local -a delays=()
    local attempt delay_index delay

    [[ "$max_attempts" =~ ^[1-9][0-9]*$ ]] || {
        log "invalid FEISHU_MAX_ATTEMPTS: expected a positive integer"
        return 1
    }
    read -r -a delays <<<"$retry_delays"
    for delay in "${delays[@]}"; do
        [[ "$delay" =~ ^[0-9]+$ ]] || {
            log "invalid FEISHU_RETRY_DELAYS: expected space-separated non-negative integers"
            return 1
        }
    done

    for ((attempt = 1; attempt <= max_attempts; attempt++)); do
        log "feishu send attempt ${attempt}/${max_attempts}"
        if send_feishu_once "$text"; then
            return 0
        fi
        if (( attempt == max_attempts )); then
            break
        fi

        delay_index=$((attempt - 1))
        if (( ${#delays[@]} == 0 )); then
            delay=0
        elif (( delay_index < ${#delays[@]} )); then
            delay="${delays[$delay_index]}"
        else
            delay="${delays[$((${#delays[@]} - 1))]}"
        fi
        log "feishu send failed; retrying in ${delay}s."
        sleep "$delay"
    done

    log "feishu send exhausted after ${max_attempts} attempt(s)."
    return 1
}

log "sending ${MODE} message to Feishu..."
if send_feishu "$MESSAGE"; then
    log "sent ok."
    record_alert
else
    log "send failed."
    exit 1
fi
