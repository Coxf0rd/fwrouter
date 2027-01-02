#!/bin/bash
# Build the Bookworm backport as an unprivileged user in a clean directory.
set -euo pipefail
export LC_ALL=C DEB_BUILD_OPTIONS="parallel=1"
[[ $EUID -ne 0 && $(dpkg --print-architecture) = amd64 ]]
grep -qx 'VERSION_CODENAME=bookworm' /etc/os-release
recipe=$(dirname "$(realpath "$0")")
version='2.93-0+fwrouter1~deb12u1'
src=dnsmasq_2.93.orig.tar.gz
packaging=dnsmasq_2.90-4~deb12u2.debian.tar.xz
fetch() {
    local file=$1 sha256=$2 snapshot=$3
    if [[ ! -f $file ]]; then
        curl -q --proto '=https' -fsS --max-time 60 --retry 2 -o "$file" \
            "https://deb.debian.org/debian/pool/main/d/dnsmasq/$file" ||
        curl -q --proto '=https' -fsS --max-time 60 --retry 2 -o "$file" \
            "https://snapshot.debian.org/file/$snapshot"
    fi
    echo "$sha256  $file" | sha256sum --check
}
fetch "$src" cc967771abdafeb43d10db18932d6b59fd4bed2c69c22acf8cb96aff6920d55f 8c2ea226d8ffec2a7c3daabd8604f8f591929466
fetch "$src.asc" c3cdf3429e52a07dc95f1f18b174601ff4490e3c1e40fecad1a25199a71ee48c 3e82b8fbd959e938daa8fe4bb9af87fa95faecce
fetch "$packaging" f30e80854745f495b6c1de09502b50c3a5fb4d078b6e651970bf46220de84648 dc4733c034ac77c6bc8dfa058652866f360731a8
fetch dnsmasq_2.93-3.debian.tar.xz abf6b46c7370d1736fb54dfb95ef5bc1d651ad4fb40ef69a519c05cdc308cf88 0fcc56bb248220c0828762e5550ee24a6ca95461
mkdir -m 700 keys
tar -xOf "$packaging" debian/upstream/signing-key.asc | gpg --homedir "$PWD/keys" --batch --dearmor >keys/upstream.gpg
gpgv --keyring "$PWD/keys/upstream.gpg" --status-fd 1 "$src.asc" "$src" |
    grep -F 'VALIDSIG D6EACBD6EE46B834248D111215CDDA6AE19135A2 '
tar -xzf "$src"
tar -xJf "$packaging" -C dnsmasq-2.93
tar -xJf dnsmasq_2.93-3.debian.tar.xz -C dnsmasq-2.93 debian/patches/eliminate-privacy-breaches.patch
cd dnsmasq-2.93
# Debian 2.93-1 dropped these six patches because upstream incorporated them.
# Keep the Bookworm packaging for debhelper 13, service helpers and upgrades.
for cve in 2291 4890 4891 4892 4893 5172; do
    file="CVE-2026-$cve.patch"
    grep -Fxq "$file" debian/patches/series
    unlink "debian/patches/$file"
done
cp "$recipe/nftset-sigchld.patch" debian/patches/
cat > debian/patches/local-version.patch <<'EOF'
--- a/VERSION
+++ b/VERSION
@@ -1 +1 @@
- (HEAD -> master, tag: v2.93)
+ (tag: v2.93-fwrouter1)
EOF
printf '%s\n' eliminate-privacy-breaches.patch nftset-sigchld.patch local-version.patch > debian/patches/series
cat > debian/changelog.new <<EOF
dnsmasq ($version) bookworm; urgency=medium

  * Build upstream 2.93 with Bookworm packaging.
  * Defer SIGCHLD during libnftables transactions in the DNS parent.

 -- FWRouter local build <build@fwrouter.invalid>  Sat, 02 Jan 2027 00:00:00 +0000

EOF
cat debian/changelog >> debian/changelog.new
mv debian/changelog.new debian/changelog
sed -i -e 's/^Maintainer:.*/Maintainer: FWRouter local build <build@fwrouter.invalid>/' -e '/^Uploaders:/d' debian/control
dpkg-source --before-build .
cmp debian/patches/series .pc/applied-patches
grep -Fq 'sigprocmask(SIG_BLOCK, &chld, &saved)' src/nftset.c
grep -Fq 'cache_send_ipset(PIPE_OP_NFTSET' src/rfc1035.c
dpkg-buildpackage -us -uc -b -j1
cd ..
for file in "dnsmasq-base_${version}_amd64.deb" "dnsmasq_${version}_all.deb"; do
    test "$(dpkg-deb -f "$file" Version)" = "$version"
done
dpkg-deb -x "dnsmasq-base_${version}_amd64.deb" check
check/usr/sbin/dnsmasq --version > options
grep -F 'Dnsmasq version 2.93-fwrouter1 ' options
grep -E '^Compile time options:.* DHCP .* nftset .* DNSSEC ' options
check/usr/sbin/dnsmasq --test --conf-file=/dev/null
