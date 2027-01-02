#!/bin/sh
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
INSTALL_SH="$SCRIPT_DIR/install.sh"
DEPS_SH="$SCRIPT_DIR/install-host-dependencies.sh"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/fwrouter-install-suite.XXXXXX")"
cleanup_test_root() {
  result=$?
  trap - EXIT
  cleanup_failed() {
    [ "$result" -ne 0 ] || result=1
  }
  # A symlink or unexpected non-directory is a cleanup failure; never inspect
  # or remove its target. A missing path is already clean.
  if [ -L "$TEST_ROOT" ]; then
    cleanup_failed
  elif [ -e "$TEST_ROOT" ]; then
    if [ -d "$TEST_ROOT" ]; then
      # UI releases are immutable (0555). Restore owner write/search only on
      # real directories under this unique test root; find does not follow links.
      find "$TEST_ROOT" -xdev -type d -exec chmod u+rwx {} + || cleanup_failed
      rm -rf -- "$TEST_ROOT" || cleanup_failed
    else
      cleanup_failed
    fi
  fi
  exit "$result"
}
trap cleanup_test_root EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

fail() {
  echo "test-install.sh: $*" >&2
  exit 1
}

assert_exists() {
  [ -e "$1" ] || fail "expected path to exist: $1"
}

assert_not_exists() {
  [ ! -e "$1" ] || fail "expected path to be absent: $1"
}

assert_contains() {
  file="$1"
  needle="$2"
  if ! grep -Fq "$needle" "$file"; then
    fail "expected $file to contain: $needle"
  fi
}

assert_not_contains() {
  file="$1"
  needle="$2"
  if grep -Fq "$needle" "$file"; then
    fail "expected $file not to contain: $needle"
  fi
}

make_target() {
  mktemp -d "$TEST_ROOT/target.XXXXXX"
}

run_install() {
  target="$1"
  shift
  FWROUTER_INSTALL_HOST_DEPS=0 \
  FWROUTER_SETUP_PYTHON_ENV=0 \
  FWROUTER_ENABLE_UNITS=0 \
    "$INSTALL_SH" "$@" --target "$target" >/dev/null
}

run_install_with_repo_root() {
  repo_root="$1"
  shift
  (
    cd "$repo_root"
    "$repo_root/installer/install.sh" "$@"
  ) >/dev/null
}

backend_target="$(make_target)"
mkdir -p "$backend_target/opt/fwrouter-api/fwrouter_api/services"
touch "$backend_target/opt/fwrouter-api/fwrouter_api/services/tailscale.py"
touch "$backend_target/opt/fwrouter-api/fwrouter_api/services/tailscale_live.py"
run_install "$backend_target" --component backend
assert_exists "$backend_target/opt/fwrouter-api"
assert_not_exists "$backend_target/opt/fwrouter-mihomo"
assert_not_exists "$backend_target/opt/fwrouter-xray"
assert_not_exists "$backend_target/opt/fwrouter-api/fwrouter_api/services/tailscale.py"
assert_not_exists "$backend_target/opt/fwrouter-api/fwrouter_api/services/tailscale_live.py"
assert_not_exists "$backend_target/etc/systemd/system/fwrouter-mihomo.service"
assert_not_exists "$backend_target/etc/systemd/system/fwrouter-xray.service"

core_target="$(make_target)"
run_install "$core_target" --component backend --component host
assert_exists "$core_target/opt/fwrouter-api"
assert_exists "$core_target/etc/systemd/system/fwrouter-api.service"
assert_exists "$core_target/usr/local/libexec/fwrouter/dataplane-apply.sh"
test -x "$core_target/usr/local/libexec/fwrouter/dataplane-snapshot-state.py"
assert_exists "$core_target/etc/systemd/system/fwrouter-docker-subject-events.service"
test "$(stat -c '%a' "$core_target/usr/local/libexec/fwrouter/docker-inventory.py")" = "644"
assert_not_exists "$core_target/opt/fwrouter-mihomo"
assert_not_exists "$core_target/opt/fwrouter-xray"

mihomo_target="$(make_target)"
run_install "$mihomo_target" --component mihomo
assert_exists "$mihomo_target/opt/fwrouter-mihomo/docker-compose.yml"
assert_not_exists "$mihomo_target/opt/fwrouter-xray"
assert_not_exists "$mihomo_target/opt/fwrouter-api"

xray_target="$(make_target)"
run_install "$xray_target" --component xray
assert_exists "$xray_target/opt/fwrouter-xray/docker-compose.yml"
assert_not_exists "$xray_target/opt/fwrouter-mihomo"
assert_not_exists "$xray_target/opt/fwrouter-api"
assert_contains "$xray_target/opt/fwrouter-xray/docker-compose.yml" 'FWROUTER_DOCKER_PROXY_NETWORK:-fwrouter_proxy'
assert_not_contains "$xray_target/opt/fwrouter-xray/docker-compose.yml" 'proxy_net:'

# A rejected combined install must not have published earlier components.
echo '# local edit' >>"$xray_target/opt/fwrouter-xray/docker-compose.yml"
if run_install "$xray_target" --all 2>/dev/null; then
  fail "full install ignored runtime drift"
fi
assert_not_exists "$xray_target/opt/fwrouter-api"
assert_not_exists "$xray_target/opt/fwrouter-ui"
assert_not_exists "$xray_target/opt/fwrouter-mihomo"

all_target="$(make_target)"
run_install "$all_target" --all
assert_exists "$all_target/opt/fwrouter-api"
assert_not_exists "$all_target/opt/fw-metrics"
assert_not_exists "$all_target/app/config"

backend_deps="$(mktemp "$TEST_ROOT/backend-deps.XXXXXX")"
"$DEPS_SH" --dry-run --component backend >"$backend_deps"
assert_contains "$backend_deps" 'python3-venv'
assert_contains "$backend_deps" 'sqlite3'
assert_not_contains "$backend_deps" 'docker.io'
assert_not_contains "$backend_deps" 'nftables'

host_deps="$(mktemp "$TEST_ROOT/host-deps.XXXXXX")"
"$DEPS_SH" --dry-run --component host >"$host_deps"
assert_contains "$host_deps" 'nftables'
assert_contains "$host_deps" 'iproute2'
assert_contains "$host_deps" 'dnsmasq'
assert_not_contains "$host_deps" 'python3-venv'

runtime_deps="$(mktemp "$TEST_ROOT/runtime-deps.XXXXXX")"
"$DEPS_SH" --dry-run --component xray >"$runtime_deps"
assert_contains "$runtime_deps" 'kmod'
if ! command -v docker >/dev/null 2>&1; then
  assert_contains "$runtime_deps" 'docker'
fi

# Force the non-root predicate in a test-owned PATH so this refusal is checked
# consistently even when a developer runs the smoke as root. The refusal runs
# before apt-get and cannot mutate host dependencies.
fake_nonroot_bin="$TEST_ROOT/nonroot-bin"
mkdir -p "$fake_nonroot_bin"
cat >"$fake_nonroot_bin/id" <<'EOF'
#!/bin/sh
echo 1000
EOF
chmod 0755 "$fake_nonroot_bin/id"
cat >"$fake_nonroot_bin/apt-get" <<'EOF'
#!/bin/sh
echo "test fixture blocked apt-get" >&2
exit 99
EOF
chmod 0755 "$fake_nonroot_bin/apt-get"
root_guard="$(mktemp "$TEST_ROOT/root-guard.XXXXXX")"
if PATH="$fake_nonroot_bin:$PATH" "$DEPS_SH" --component backend >"$root_guard" 2>&1; then
  fail "host dependency installation unexpectedly succeeded without root"
fi
assert_contains "$root_guard" 'install-host-dependencies.sh: must run as root'
assert_not_contains "$root_guard" 'test fixture blocked apt-get'

deploy_target="$(make_target)"
deploy_repo="$(make_target)"
copy_test_source() {
  (
    cd "$1"
    # The test deploys these components only. Other top-level trees can
    # contain ignored local state, site integrations or private documents.
    set --
    for part in backend installer ui dev-ui runtimes host inputs integrations/fw-metrics; do
      if [ -d "$part" ] && [ ! -L "$part" ]; then
        set -- "$@" "$part"
      fi
    done
    [ "$#" -gt 0 ] || exit 1
    tar \
      --exclude='.git' --exclude='.private' --exclude='.venv' \
      --exclude='__pycache__' --exclude='.pytest_cache' --exclude='.ruff_cache' \
      --exclude='venv' --exclude='local-state' --exclude='*.db-*' --exclude='*.env' \
      --exclude='.env' --exclude='.env.*' \
      --exclude='*.key' --exclude='*.pem' --exclude='*.crt' \
      --exclude='*.p12' --exclude='*.pfx' \
      --exclude='credentials*' --exclude='secrets*' \
      --exclude='config.yaml' --exclude='config.json' \
      --exclude='generated' --exclude='state' --exclude='cache' \
      --exclude='fwrouter-bindings.json' --exclude='*.log' \
      --exclude='*.bak*' --exclude='*.tar*' --exclude='*.zip' \
      --exclude='*.db' --exclude='*.sqlite*' \
      -cf - "$@"
  ) | (
    cd "$2"
    tar -xf -
  )
  # Keep the distribution template required by check-clean-tree-surface.
  template="$1/backend/.env.example"
  if [ -f "$template" ] && [ ! -L "$template" ] && [ ! -L "$1/backend" ] && [ ! -L "$2/backend" ]; then
    cp "$template" "$2/backend/.env.example"
  fi
}

# Exercise the copy boundary using synthetic files only.
privacy_source="$(make_target)"
privacy_copy="$(make_target)"
mkdir -p "$privacy_source/backend" "$privacy_source/backend/nested/.private" "$privacy_source/backend/nested/runtime"
mkdir -p "$privacy_source/local-state" "$privacy_source/integrations/local-service"
printf 'synthetic secret\n' >"$privacy_source/local-state/fixture"
printf 'synthetic secret\n' >"$privacy_source/integrations/local-service/fixture"
printf 'synthetic secret\n' >"$privacy_source/backend/nested/.private/fixture"
for name in .env .env.local example.key credentials.json secrets.json config.yaml config.json; do
  printf 'synthetic secret\n' >"$privacy_source/backend/nested/runtime/$name"
done
printf 'public fixture\n' >"$privacy_source/backend/nested/runtime/example.txt"
printf 'public template\n' >"$privacy_source/backend/.env.example"
printf 'synthetic secret\n' >"$privacy_source/backend/.env.local"
copy_test_source "$privacy_source" "$privacy_copy"
cmp "$privacy_source/backend/.env.example" "$privacy_copy/backend/.env.example"
assert_not_exists "$privacy_copy/backend/.env.local"
assert_not_exists "$privacy_copy/local-state"
assert_not_exists "$privacy_copy/integrations/local-service"
assert_not_exists "$privacy_copy/backend/nested/.private"
for name in .env .env.local example.key credentials.json secrets.json config.yaml config.json; do
  assert_not_exists "$privacy_copy/backend/nested/runtime/$name"
done
assert_exists "$privacy_copy/backend/nested/runtime/example.txt"

# The diagnostics archive must contain metadata only, even when commands
# and runtime files contain synthetic credentials.
diag_root="$(make_target)"
mkdir -p "$diag_root/bin" "$diag_root/state/generated/mihomo" "$diag_root/state/xray"
printf 'SYNTHETIC_SECRET\n' >"$diag_root/state/generated/mihomo/config.yaml"
printf 'SYNTHETIC_SECRET\n' >"$diag_root/state/xray/config.json"
for command in curl systemctl; do
  cat >"$diag_root/bin/$command" <<'EOF'
#!/bin/sh
echo SYNTHETIC_SECRET
EOF
  chmod 0755 "$diag_root/bin/$command"
done
FWROUTER_STATE_ROOT="$diag_root/state" FWROUTER_BASE_URL="http://synthetic.invalid" \
  PATH="$diag_root/bin:$PATH" sh "$SCRIPT_DIR/../backend/scripts/collect-server-diagnostics.sh" \
  "$diag_root/output" >/dev/null
set -- "$diag_root"/output/*.tar.gz
test "$#" -eq 1 && test -f "$1" || fail "expected one diagnostics archive"
tar -xOzf "$1" >"$diag_root/archive-content"
assert_not_contains "$diag_root/archive-content" 'SYNTHETIC_SECRET'
assert_contains "$diag_root/archive-content" 'file mihomo-config: present'
assert_contains "$diag_root/archive-content" 'file xray-config: present'

copy_test_source "$SCRIPT_DIR/.." "$deploy_repo"
cat >"$deploy_repo/installer/install-host-dependencies.sh" <<'EOF'
#!/bin/sh
echo "dependency installer must not run in deploy mode" >&2
exit 42
EOF
chmod 0755 "$deploy_repo/installer/install-host-dependencies.sh"
run_install_with_repo_root "$deploy_repo" --deploy --component backend --component ui --target "$deploy_target"
assert_exists "$deploy_target/opt/fwrouter-api"
assert_exists "$deploy_target/opt/fwrouter-ui"
assert_not_exists "$deploy_target/opt/fwrouter-mihomo"

# Only byte-identical retired entries may be removed from an old bundle.
retired="$deploy_target/opt/fwrouter-api/fwrouter_api/adapters/removed.py"
local_dir="$deploy_target/etc/fwrouter/private"
mkdir -p "$local_dir"
echo "site data" >"$local_dir/settings.json"
echo "local change" >"$retired"
pin="$(printf 'prior version\n' | sha256sum | cut -d' ' -f1)"
echo "fwrouter_api/adapters/removed.py $pin" >>"$deploy_repo/installer/obsolete-backend-paths.txt"
if run_install_with_repo_root "$deploy_repo" --deploy --component backend --target "$deploy_target" 2>/dev/null; then
  fail "modified retired file silently removed"
fi
assert_contains "$retired" 'local change'
echo "prior version" >"$retired"
run_install_with_repo_root "$deploy_repo" --deploy --component backend --target "$deploy_target"
assert_not_exists "$retired"
assert_contains "$local_dir/settings.json" 'site data'

# Publish the optional source context only, in a disposable target and checkout.
metrics_target="$(make_target)"
metrics_source="$deploy_repo/integrations/fw-metrics"
metrics_install="$metrics_target/opt/fw-metrics"
metrics_app="$metrics_install/integrations/fw-metrics"
publish_metrics() {
  run_install_with_repo_root "$deploy_repo" --deploy --target "$metrics_target" --component fw-metrics "$@"
}
metrics_digest() {
  python3 -B "$deploy_repo/installer/fw_metrics.py" --digest
}
first="$(metrics_digest)"
echo 'local notes' >"$metrics_source/host/fixture-notes.md"
test "$(metrics_digest)" = "$first" || fail "local notes changed the fw-metrics release"
publish_metrics --metrics-release "$first"
test "$(readlink "$metrics_install")" = ".fw-metrics-releases/release-$first"
assert_exists "$metrics_app/docker-compose.yaml"
assert_contains "$metrics_app/docker-compose.yaml" 'FW_METRICS_DATA:-metrics-data}:/data'
assert_contains "$metrics_app/docker-compose.yaml" 'FW_METRICS_INPUTS:-metrics-inputs}:/inputs:ro'
first_image="$(grep 'image: fw-metrics:source-' "$metrics_app/docker-compose.yaml")"
assert_exists "$metrics_app/Dockerfile.dockerignore"
assert_exists "$metrics_app/sampler.py"
assert_exists "$metrics_app/dns_inputs/dnsmasq_journal.py"
assert_exists "$metrics_app/host/publish.py"
assert_exists "$metrics_app/host/domains.py"
assert_exists "$metrics_app/host/counters.py"
assert_exists "$metrics_app/host/migrate.py"
python3 -I -B "$metrics_app/host/migrate.py" --help >/dev/null
assert_exists "$metrics_app/host/fw-metrics-publish.service"
assert_exists "$metrics_app/host/fw-metrics-publish.timer"
assert_exists "$metrics_install/backend/fwrouter_api/adapters/dns_events_contract.py"
assert_exists "$metrics_install/backend/fwrouter_api/adapters/metrics_contract.py"
for contract in dns_events_contract metrics_contract; do
  cmp "$deploy_repo/backend/fwrouter_api/adapters/$contract.py" "$metrics_install/backend/fwrouter_api/adapters/$contract.py"
done
assert_not_exists "$metrics_app/tests"
assert_not_exists "$metrics_app/README.md"
assert_not_exists "$metrics_app/host/fixture-notes.md"
assert_not_exists "$metrics_app/__pycache__"
assert_not_exists "$metrics_target/etc"
assert_not_exists "$metrics_target/opt/fwrouter-api"
publish_metrics
echo '# extension' >"$metrics_source/host/local_reader.py"
second="$(metrics_digest)"
if publish_metrics 2>/dev/null || publish_metrics --expected-bundle "$second" 2>/dev/null ||
   publish_metrics --expected-bundle "$first" --metrics-release "$first" 2>/dev/null; then
  fail "fw-metrics update bypassed the digest check"
fi
test "$(readlink "$metrics_install")" = ".fw-metrics-releases/release-$first"
publish_metrics --expected-bundle "$first" --metrics-release "$second"
publish_metrics --expected-bundle "$first" --metrics-release "$second"
assert_exists "$metrics_app/host/local_reader.py"
test "$first_image" != "$(grep 'image: fw-metrics:source-' "$metrics_app/docker-compose.yaml")"
ln -s ../app.py "$metrics_source/host/link.py"
if publish_metrics --expected-bundle "$second" 2>/dev/null; then
  fail "fw-metrics included a symlink"
fi
publish_metrics --expected-bundle "$second" --rollback-bundle "$first"
publish_metrics --expected-bundle "$second" --rollback-bundle "$first"
assert_not_exists "$metrics_app/host/local_reader.py"
test "$first_image" = "$(grep 'image: fw-metrics:source-' "$metrics_app/docker-compose.yaml")"
echo '# drift' >>"$metrics_target/opt/.fw-metrics-releases/release-$second/integrations/fw-metrics/app.py"
if publish_metrics --expected-bundle "$second" --rollback-bundle "$first" 2>/dev/null ||
   publish_metrics --expected-bundle "$first" --rollback-bundle "$second" 2>/dev/null; then
  fail "fw-metrics accepted a modified rollback release"
fi
test "$(readlink "$metrics_install")" = ".fw-metrics-releases/release-$first"

echo "installer tests passed"
