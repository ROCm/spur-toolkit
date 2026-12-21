#!/usr/bin/env bash
# Usage: run.sh <spur-bin-dir>. Env: PREFIX, KEEP=1, or SSH_NODES="name=ip:port ..." + SSH_KEY
# (pre-booted <PREFIX>-ctl-0/-ctl-1/-gpu-1/-gpu-2, passwordless sudo, a ciuser account).
# Preflight refusals must leave daemon PIDs, binaries, units and on-host keys unchanged.
set -euo pipefail

BIN=$(realpath "${1:?usage: run.sh <spur-bin-dir>}")
REPO=$(cd "$(dirname "$0")/../../.." && pwd)
PREFIX=${PREFIX:-authck}
NET=$PREFIX-net
IMG=${IMG:-jrei/systemd-ubuntu:24.04}
WORK=$(mktemp -d)
CTL=$PREFIX-ctl-0
CTL1=$PREFIX-ctl-1
A1=$PREFIX-gpu-1
A2=$PREFIX-gpu-2
ALL="$CTL $CTL1 $A1 $A2"
KEYDIR=/srv/spur-keys
KEYS=$WORK/keys
PASSED=()

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    for n in $ALL; do
      echo "===== $n journal ====="
      nx "$n" 'journalctl -u "spur*" --no-pager | tail -40' 2>/dev/null || true
    done
  fi
  if [ -z "${KEEP:-}" ] && [ -z "${SSH_NODES:-}" ]; then
    for n in $ALL; do docker rm -f "$n" >/dev/null 2>&1 || true; done
    docker network rm "$NET" >/dev/null 2>&1 || true
    rm -rf "$WORK"
  fi
  printf 'PASSED: %s\n' "${PASSED[@]:-none}"
  exit "$status"
}
trap cleanup EXIT

pass() { PASSED+=("$1"); echo "PASS: $1"; }

declare -A IP PORT
for entry in ${SSH_NODES:-}; do
  IP[${entry%%=*}]=${entry#*=}; IP[${entry%%=*}]=${IP[${entry%%=*}]%%:*}; PORT[${entry%%=*}]=${entry##*:}
done
SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -i "${SSH_KEY:-/dev/null}")
nx() {  # nx <node> <shell command> — run as root
  local n=$1; shift
  if [ -n "${SSH_NODES:-}" ]; then ssh "${SSH_OPTS[@]}" -p "${PORT[$n]}" ubuntu@127.0.0.1 "sudo bash -c $(printf %q "$*")"
  else docker exec "$n" bash -c "$*"; fi
}
nxu() {  # nxu <node> <shell command> — run as ciuser
  local n=$1; shift
  if [ -n "${SSH_NODES:-}" ]; then ssh "${SSH_OPTS[@]}" -p "${PORT[$n]}" ubuntu@127.0.0.1 "sudo -u ciuser bash -c $(printf %q "$*")"
  else docker exec -u ciuser "$n" bash -c "$*"; fi
}
die() { echo "FAIL: $*" >&2; exit 1; }

start_node() {
  LIVE="$LIVE $1"
  [ -z "${SSH_NODES:-}" ] || return 0
  docker run -d --name "$1" --hostname "$1" --network "$NET" --privileged --cgroupns=host \
    -v /sys/fs/cgroup:/sys/fs/cgroup:rw --tmpfs /run --tmpfs /run/lock --tmpfs /tmp "$IMG" >/dev/null
  for _ in $(seq 1 30); do
    case "$(nx "$1" 'systemctl is-system-running 2>/dev/null' || true)" in running|degraded) break ;; esac
    sleep 2
  done
  nx "$1" 'apt-get update -qq && apt-get install -y -qq curl tar iproute2 python3 sudo >/dev/null && useradd -m -s /bin/bash ciuser'
}

inventory() {  # inventory <file> <controllers...> -- <agents...>
  local file=$1; shift
  { echo "[spur_controllers]"
    while [ "$1" != -- ]; do echo "$1"; shift; done; shift
    echo "[spur_agents]"; for a in "$@"; do echo "$a"; done
    printf '[spur_accounting_node]\n[spur_login]\n[all:vars]\nspur_transport=direct\n'
    if [ -n "${SSH_NODES:-}" ]; then
      printf 'ansible_user=ubuntu\nansible_ssh_private_key_file=%s\n' "$SSH_KEY"
      printf "ansible_ssh_common_args='-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ProxyCommand=\"ssh -W %%h:%%p -p %s -i %s -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null ubuntu@127.0.0.1\"'\n" "${PORT[$CTL]}" "$SSH_KEY"
    else
      printf 'ansible_connection=docker\nansible_user=root\n'
    fi
  } > "$file"
  [ -z "${SSH_NODES:-}" ] || for n in "${!IP[@]}"; do sed -i "s/^$n\$/$n ansible_host=${IP[$n]}/" "$file"; done
}

play() {  # play <inventory> <playbook> [ansible args...]
  local inv=$1 pb=$2; shift 2
  (cd "$REPO/ansible" && ANSIBLE_HOST_KEY_CHECKING=False ansible-playbook -i "$inv" "playbooks/$pb" \
    -e @inventory/group_vars/all.yml -e spur_install_dir=/usr/local/bin -e spur_home=/opt/spur \
    -e spur_accounting_enabled=false -e spur_auth_keys_dir="$KEYS" -e spur_drain_wait_secs=30 "$@")
}

snapshot() {  # PIDs, binaries, units, keys and config on every running node
  for n in $LIVE; do
    echo "== $n"
    nx "$n" '
      systemctl show spurctld spurd spurauthd -p Id -p MainPID 2>/dev/null
      cd /usr/local/bin && sha256sum spur spurctld spurd spurauthd 2>/dev/null
      sha256sum /etc/systemd/system/spur*.service /opt/spur/etc/spur.conf '"$KEYDIR"'/*.jwks /etc/spur/*.jwks 2>/dev/null
      true'
  done
}

refuse() {  # refuse <name> <expected-pattern> <inventory> <playbook> [args...]
  local name=$1 pattern=$2; shift 2
  local before log=$WORK/$name.log
  before=$(snapshot)
  if play "$@" >"$log" 2>&1; then tail -40 "$log"; die "$name: run was accepted"; fi
  grep -Eq -- "$pattern" "$log" || { tail -60 "$log"; die "$name: missing /$pattern/"; }
  [ "$before" = "$(snapshot)" ] || { diff <(echo "$before") <(snapshot) || true; die "$name: state changed"; }
  pass "$name"
}

ok() {  # ok <name> <inventory> <playbook> [args...]
  local name=$1; shift
  play "$@" >"$WORK/$name.log" 2>&1 || { tail -80 "$WORK/$name.log"; die "$name: run failed"; }
  pass "$name"
}

unit_has() { nx "$1" "grep -q -- \"$3\" \"/etc/systemd/system/$2.service\"" || die "$1 $2.service lacks $3"; }
barrier() { grep -A3 'TASK \[Stop spurctld on all controllers together' "$1" | grep -Eo '^(ok|changed|skipping)' | head -1; }
job_runs() { nxu "$CTL" "/usr/local/bin/srun -N1 hostname" >/dev/null || die "job failed"; }

LIVE=""
[ -n "${SSH_NODES:-}" ] || docker network create "$NET" >/dev/null
for n in $CTL $A1 $A2; do start_node "$n"; done
INV=$WORK/base.ini; inventory "$INV" "$CTL" -- "$A1"
JOIN=$WORK/join.ini; inventory "$JOIN" "$CTL" -- "$A1" "$A2"

UP=$WORK/bin-upgrade; cp -a "$BIN" "$UP"
for b in spur spurctld spurd spurstepd spurauthd; do printf '\nauthck-upgrade\n' >> "$UP/$b"; done

# --- Non-native cluster: no JWKS anywhere, both flag values off. ---
ok plain-deploy "$INV" deploy.yml -e spur_binary_src="$BIN" -e spur_overwrite_conf=true
ok plain-rolling "$INV" rolling_upgrade.yml -e spur_binary_src="$UP"
nx "$A1" 'test ! -e /etc/spur/auth.jwks' || die "plain cluster got keys"
pass plain-no-jwks

# --- First enablement through deploy.yml with a custom remote key dir. ---
NATIVE=(-e spur_auth_enabled=true -e spur_auth_key_dir=$KEYDIR)
ok native-deploy "$INV" deploy.yml -e spur_binary_src="$BIN" "${NATIVE[@]}" -e spur_overwrite_conf=true \
  -e spur_verify_enabled=true -e spur_verify_submit_user=ciuser
[ "$(barrier "$WORK/native-deploy.log")" != skipping ] || die "plugin switch skipped the stop-all barrier"
unit_has "$CTL" spurctld "SPUR_AUTH_JWKS=$KEYDIR/auth.jwks"
unit_has "$A1" spurd "SPUR_CRED_VERIFICATION_JWKS=$KEYDIR/cred-verification.jwks"
nx "$A1" 'test ! -e /etc/spur/auth.jwks' || die "keys landed in the default dir"
job_runs

ok native-rerun "$INV" deploy.yml -e spur_binary_src="$BIN" "${NATIVE[@]}" -e spur_overwrite_conf=true
[ "$(barrier "$WORK/native-rerun.log")" = skipping ] || die "routine native rerun hit the stop-all barrier"
pass native-rerun-no-barrier

# --- [A] flag omitted, preserved native config: units must keep the custom key paths. ---
ok scenario-A-rolling "$INV" rolling_upgrade.yml -e spur_binary_src="$UP"
unit_has "$CTL" spurctld "SPUR_CONTROLLER_SIGNING_JWKS=$KEYDIR/controller-signing.jwks"
unit_has "$A1" spurd "SPUR_AUTH_JWKS=$KEYDIR/auth.jwks"
unit_has "$A1" spurd "Wants=spurauthd.service"
mint_runs() { [ "$(nx "$1" 'sha256sum /proc/$(systemctl show -p MainPID --value spurauthd)/exe' | cut -d' ' -f1)" = "$(sha256sum "$2/spurauthd" | cut -d' ' -f1)" ]; }
for n in $CTL $A1; do mint_runs "$n" "$UP" || die "$n spurauthd not restarted on the upgraded build"; done
pass preserved-mint-upgraded
job_runs

# Same build again: the preserved mint keeps its PID, so auth.sock stays bind-mounted in jobs.
mint_pid() { nx "$1" 'systemctl show -p MainPID --value spurauthd'; }
before="$(mint_pid "$CTL") $(mint_pid "$A1")"
ok preserved-mint-same-build "$INV" deploy.yml -e spur_binary_src="$UP"
[ "$before" = "$(mint_pid "$CTL") $(mint_pid "$A1")" ] || die "unchanged preserved spurauthd was restarted"

# Busy in-place agent defers its mint restart; the next idle run picks up the new build.
nxu "$CTL" "setsid /usr/local/bin/srun -w $A1 sleep 600 >/tmp/busy.log 2>&1 </dev/null &"
for _ in $(seq 1 60); do
  [ "$(nx "$CTL" "/usr/local/bin/spur queue 2>/dev/null | awk '\$5 == \"R\"' | wc -l")" -ge 1 ] && break; sleep 2
done
before=$(mint_pid "$A1")
ok busy-inplace-defers-mint "$INV" rolling_upgrade.yml -e spur_binary_src="$BIN" -e spur_in_place_upgrade=true
[ "$before" = "$(mint_pid "$A1")" ] || die "busy in-place agent's spurauthd was restarted"
mint_runs "$CTL" "$BIN" || die "$CTL spurauthd not upgraded"
nx "$CTL" "/usr/local/bin/spur queue 2>/dev/null | awk '\$5 == \"R\" {print \$1}' | xargs -r /usr/local/bin/scancel"
for _ in $(seq 1 30); do
  [ "$(nx "$CTL" "/usr/local/bin/spur queue 2>/dev/null | awk '\$5 == \"R\"' | wc -l")" -eq 0 ] && break; sleep 2
done
ok idle-mint-catches-up "$INV" rolling_upgrade.yml -e spur_binary_src="$BIN"
mint_runs "$A1" "$BIN" || die "$A1 spurauthd not upgraded once idle"
job_runs

# Flag omitted must still validate the preserved native keys and the mint.
nx "$A1" "cp $KEYDIR/cred-verification.jwks /root/cv.bak && echo '{' > $KEYDIR/cred-verification.jwks"
refuse disabled-flag-invalid-key "$A1: agent $KEYDIR/cred-verification.jwks: JWKS JSON is invalid" \
  "$INV" rolling_upgrade.yml -e spur_binary_src="$BIN"
nx "$A1" "cp /root/cv.bak \"$KEYDIR/cred-verification.jwks\""
nx "$A1" 'systemctl stop spurauthd'
refuse disabled-flag-missing-mint "$A1: native auth needs the spurauthd mint" \
  "$INV" rolling_upgrade.yml -e spur_binary_src="$BIN"
nx "$A1" 'systemctl start spurauthd'
refuse posture-drop "would drop the native \[auth\] block" \
  "$INV" deploy.yml -e spur_binary_src="$BIN" -e spur_overwrite_conf=true
refuse disable-still-native "spur_auth_disable=true but the next-start spur.conf is still plugin=\"spur\"" \
  "$INV" deploy.yml -e spur_binary_src="$BIN" -e spur_auth_disable=true
refuse disable-rolling "spur_auth_disable=true is only supported by deploy.yml" \
  "$INV" rolling_upgrade.yml -e spur_binary_src="$BIN" -e spur_overwrite_conf=true -e spur_auth_disable=true

# --- [B] enabled flag, complete but invalid local source: refuse before any copy/restart. ---
cp -a "$KEYS" "$WORK/keys-good"
echo '{"keys":[]}' > "$KEYS/auth.jwks"
refuse scenario-B-invalid-source "control-node key source .*auth.jwks: JWKS has no keys" \
  "$INV" rolling_upgrade.yml -e spur_binary_src="$BIN" "${NATIVE[@]}"
rm -rf "$KEYS"; cp -a "$WORK/keys-good" "$KEYS"
# Copy failure on the later host stops the run before the first controller restarts.
before=$(snapshot)
nx "$A1" "mkdir -p /root/kb && cp -a $KEYDIR/. /root/kb/ && mount -t tmpfs -o ro tmpfs $KEYDIR"
play "$INV" rolling_upgrade.yml -e spur_binary_src="$BIN" "${NATIVE[@]}" >"$WORK/B-copy.log" 2>&1 \
  && die "scenario-B-copy-failure accepted"
nx "$A1" "umount $KEYDIR && cp -a /root/kb/. $KEYDIR/"
[ "$before" = "$(snapshot)" ] || { diff <(echo "$before") <(snapshot) || true; die "copy failure changed state"; }
grep -q 'Read-only file system\|read-only' "$WORK/B-copy.log" || { tail -40 "$WORK/B-copy.log"; die "copy failure not observed"; }
pass scenario-B-copy-failure
# A missing key on a later host is repaired by the copy, then verified.
nx "$A1" "rm \"$KEYDIR/controller-verification.jwks\""
ok missing-key-repaired "$INV" rolling_upgrade.yml -e spur_binary_src="$BIN" "${NATIVE[@]}"
nx "$A1" "test -f \"$KEYDIR/controller-verification.jwks\""
job_runs

# --- [C] empty local source on an established cluster: no implicit new trust root. ---
mv "$KEYS" "$WORK/keys-saved"; mkdir -m 700 "$KEYS"
refuse scenario-C-empty-source "already has a native trust root" \
  "$INV" rolling_upgrade.yml -e spur_binary_src="$UP" "${NATIVE[@]}"
refuse scenario-C-empty-source-add "already has a native trust root" \
  "$JOIN" add_nodes.yml -e new_nodes=$A2 -e spur_binary_src="$BIN" "${NATIVE[@]}"
refuse scenario-C-empty-source-limit "already has a native trust root" \
  "$INV" deploy.yml -e spur_binary_src="$BIN" "${NATIVE[@]}" --limit "$A1"
rmdir "$KEYS"; mv "$WORK/keys-saved" "$KEYS"
# A different (valid) trust root in the source is a rotation, never implicit.
mkdir -p "$WORK/other"
nx "$CTL" 'd=$(mktemp -d); S=/usr/local/bin/spur
  $S auth-keys hmac --kid auth-1 --out $d/auth.jwks >&2
  for f in controller cred node; do $S auth-keys ed25519 --kid ${f:0:4}-1 --signing $d/$f-signing.jwks --verify $d/$f-verification.jwks >&2; done
  tar -C $d -cf - . && rm -rf $d' 2>/dev/null | tar -C "$WORK/other" -xf -
refuse foreign-trust-root "uses a trust root the control-node source does not contain" \
  "$INV" rolling_upgrade.yml -e spur_binary_src="$UP" "${NATIVE[@]}" -e spur_auth_keys_dir="$WORK/other"
refuse rotation-rolling "Rotate the trust root with deploy.yml" \
  "$INV" rolling_upgrade.yml -e spur_binary_src="$UP" "${NATIVE[@]}" -e spur_auth_keys_dir="$WORK/other" \
  -e spur_auth_new_trust_root=true

# --- add_nodes: incompatible join refused before anything starts; compatible join works. ---
refuse join-without-native "$A2: joining with plugin=\"jwt\"" \
  "$JOIN" add_nodes.yml -e new_nodes=$A2 -e spur_binary_src="$BIN"
nx "$A2" 'test ! -e /usr/local/bin/spurd' || die "refused join installed spurd"
ok join-native "$JOIN" add_nodes.yml -e new_nodes=$A2 -e spur_binary_src="$BIN" "${NATIVE[@]}"
unit_has "$A2" spurd "SPUR_AUTH_JWKS=$KEYDIR/auth.jwks"
unit_has "$CTL" spurctld "SPUR_AUTH_JWKS=$KEYDIR/auth.jwks"

# --- healthcheck reports configured auth readiness with the flag omitted. ---
ok health-native "$JOIN" healthcheck.yml
grep -q 'native auth: OK' "$WORK/health-native.log" || die "healthcheck did not report native auth"
ok health-limit "$JOIN" healthcheck.yml --limit "$A2,localhost"
grep -q 'native auth: OK' "$WORK/health-limit.log" || die "limited healthcheck did not report native auth"
nx "$A2" "mv $KEYDIR/auth.jwks /root/a.bak"
play "$JOIN" healthcheck.yml >"$WORK/health-broken.log" 2>&1 && die "healthcheck missed a missing key"
grep -q "$A2: agent $KEYDIR/auth.jwks: key set file not found" "$WORK/health-broken.log" || die "healthcheck reason"
nx "$A2" "mv /root/a.bak \"$KEYDIR/auth.jwks\""
pass health-broken-key

# --- Dual-role host: the controller also runs spurd and needs the key union. ---
DUAL=$WORK/dual.ini; inventory "$DUAL" "$CTL" -- "$CTL" "$A1" "$A2"
ok dual-role-deploy "$DUAL" deploy.yml -e spur_binary_src="$BIN" "${NATIVE[@]}" -e spur_overwrite_conf=true
ok dual-role-rolling "$DUAL" rolling_upgrade.yml -e spur_binary_src="$UP"
unit_has "$CTL" spurd "SPUR_CRED_VERIFICATION_JWKS=$KEYDIR/cred-verification.jwks"
unit_has "$CTL" spurctld "SPUR_NODE_SIGNING_JWKS=$KEYDIR/node-signing.jwks"
nx "$CTL" "test -f $KEYDIR/controller-signing.jwks && test -f $KEYDIR/controller-verification.jwks" || die "dual-role key union"
job_runs
nx "$CTL" "systemctl disable --now spurd; rm -f /etc/systemd/system/spurd.service; systemctl daemon-reload" >/dev/null 2>&1

# --- [D] HA: one controller agrees, another differs -> rolling refuses. ---
LIVE=${LIVE/ $A2/}
[ -n "${SSH_NODES:-}" ] && nx "$A2" "systemctl stop spurd spurauthd" || docker stop "$A2" >/dev/null
start_node "$CTL1"
HA=$WORK/ha.ini; inventory "$HA" "$CTL" "$CTL1" -- "$A1"
ok ha-deploy "$HA" deploy.yml -e spur_binary_src="$BIN" "${NATIVE[@]}" -e spur_overwrite_conf=true -e spur_wipe_state=true
nx "$CTL1" "sed -i 's/^mode = \"permissive\"/mode = \"required\"/' /opt/spur/etc/spur.conf"
refuse scenario-D-mixed-controllers "cannot change \[auth\] plugin/mode on an HA cluster" \
  "$HA" rolling_upgrade.yml -e spur_binary_src="$UP"
nx "$CTL1" "sed -i 's/^mode = \"required\"/mode = \"permissive\"/' /opt/spur/etc/spur.conf"
refuse scenario-D-mode-transition "cannot change \[auth\] plugin/mode on an HA cluster" \
  "$HA" rolling_upgrade.yml -e spur_binary_src="$UP" "${NATIVE[@]}" -e spur_auth_mode=required -e spur_overwrite_conf=true
ok ha-rolling-native "$HA" rolling_upgrade.yml -e spur_binary_src="$UP" "${NATIVE[@]}"
job_runs

# --- Deliberate trust-root rotation: deploy.yml only, every controller stops together. ---
ok ha-rotate "$HA" deploy.yml -e spur_binary_src="$BIN" "${NATIVE[@]}" -e spur_auth_keys_dir="$WORK/other" \
  -e spur_auth_new_trust_root=true
[ "$(barrier "$WORK/ha-rotate.log")" = changed ] || die "trust-root rotation skipped the stop-all barrier"
for n in $CTL $CTL1 $A1; do
  [ "$(nx "$n" "sha256sum < $KEYDIR/auth.jwks")" = "$(sha256sum < "$WORK/other/auth.jwks")" ] || die "$n not on the rotated trust root"
done
job_runs
pass ha-rotate-barrier

# --- Intentional disable: explicit opt-in drops native auth cleanly. ---
ok intentional-disable "$HA" deploy.yml -e spur_binary_src="$BIN" -e spur_overwrite_conf=true -e spur_auth_disable=true
for n in $CTL $CTL1 $A1; do
  nx "$n" "! grep -q '^plugin = \"spur\"' /opt/spur/etc/spur.conf" || die "$n still native"
  nx "$n" "! grep -q SPUR_AUTH_JWKS /etc/systemd/system/spur*.service" || die "$n unit kept JWKS env"
  nx "$n" "test ! -e /etc/spur/spur.conf && ! grep -q SPUR_AUTH_PLUGIN /etc/environment" || die "$n kept CLI auth"
  nx "$n" "! systemctl is-active --quiet spurauthd" || die "$n spurauthd still active"
done
job_runs
pass intentional-disable-clean

# --- A wiping teardown only claims the global spurauthd unit when it mints for this cluster. ---
for n in $CTL $A1; do nx "$n" "mkdir -p /etc/spur && echo cli > /etc/spur/spur.conf"; done
nx "$CTL" "printf '[Service]\\nExecStart=/usr/local/bin/spurauthd --cluster spur-cluster --jwks x\\n' > /etc/systemd/system/spurauthd.service"
nx "$A1" "printf '[Service]\\nExecStart=/usr/local/bin/spurauthd --cluster spur-cluster-b --jwks x\\n' > /etc/systemd/system/spurauthd.service"
ok teardown-wipe "$HA" teardown.yml -e wipe=true
nx "$CTL" 'test ! -e /etc/spur/spur.conf' || die "teardown kept this cluster's CLI auth config"
nx "$A1" 'test -e /etc/spur/spur.conf' || die "teardown removed another cluster's CLI auth config"
pass teardown-foreign-mint

echo "ALL SCENARIOS PASSED"
