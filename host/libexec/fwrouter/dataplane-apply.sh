#!/bin/sh
set -eu

. /usr/local/libexec/fwrouter/dataplane-common.sh

CANDIDATE_PATH="${1:-}"
MANIFEST_PATH="${2:-}"
SNAPSHOT_PATH="${3:-}"
SNAPSHOT_STATE_PATH="${4:-}"
SNAPSHOT_HELPER="/usr/local/libexec/fwrouter/dataplane-snapshot-state.py"

if ! command -v nft >/dev/null 2>&1; then
    echo '{"ok":false,"operation":"apply","stage":"init","adapter":"nft-owned-table","error_code":"NFT_NOT_AVAILABLE","message":"nft command is not available."}'
    exit 1
fi

if [ -z "$CANDIDATE_PATH" ] || [ ! -f "$CANDIDATE_PATH" ]; then
    echo '{"ok":false,"operation":"apply","stage":"render","adapter":"nft-owned-table","error_code":"NFT_CANDIDATE_MISSING","message":"Candidate nft file is missing."}'
    exit 1
fi

if [ -z "$SNAPSHOT_PATH" ] || [ -z "$SNAPSHOT_STATE_PATH" ]; then
    echo '{"ok":false,"operation":"apply","stage":"snapshot","adapter":"nft-owned-table","error_code":"NFT_SNAPSHOT_PATH_MISSING","message":"Snapshot artifact paths are missing."}'
    exit 1
fi

load_routing_contract "$MANIFEST_PATH"
VPN_CONTRACT_REQUIRED="$(resolve_vpn_policy_required "$CANDIDATE_PATH")"

cleanup_policy_routing() {
    if ! command -v ip >/dev/null 2>&1; then
        return 0
    fi
    # Remove only the exact FWRouter-owned mark/priority tuples. The snapshot
    # helper rejects ambiguous table-100 state before any apply mutation.
    while ip -4 rule del priority "$IP_RULE_PRIORITY" fwmark "$FWMARK_HEX" table "$ROUTING_TABLE_ID" 2>/dev/null; do :; done
    while ip -4 rule del priority "$((IP_RULE_PRIORITY + 1))" fwmark "$FULL_VPN_FWMARK_HEX" table "$ROUTING_TABLE_ID" 2>/dev/null; do :; done
    while ip -6 rule del priority "$IP_RULE_PRIORITY" fwmark "$FWMARK_HEX" table "$ROUTING_TABLE_ID" 2>/dev/null; do :; done
    while ip -6 rule del priority "$((IP_RULE_PRIORITY + 1))" fwmark "$FULL_VPN_FWMARK_HEX" table "$ROUTING_TABLE_ID" 2>/dev/null; do :; done
    ip -4 route del local default dev lo table "$ROUTING_TABLE_ID" 2>/dev/null || true
    ip -6 route del local ::/0 dev lo table "$ROUTING_TABLE_ID" 2>/dev/null || true
}

ensure_policy_routing() {
    if ! command -v ip >/dev/null 2>&1; then
        echo '{"ok":false,"operation":"apply","stage":"verify","adapter":"nft-owned-table","error_code":"IP_ROUTE_NOT_AVAILABLE","message":"ip command is not available for VPN policy routing."}'
        exit 1
    fi
    cleanup_policy_routing
    ip -4 route replace local default dev lo table "$ROUTING_TABLE_ID"
    ip -4 rule add priority "$IP_RULE_PRIORITY" fwmark "$FWMARK_HEX" table "$ROUTING_TABLE_ID" 2>/dev/null || true
    ip -4 rule add priority "$((IP_RULE_PRIORITY + 1))" fwmark "$FULL_VPN_FWMARK_HEX" table "$ROUTING_TABLE_ID" 2>/dev/null || true
    ip -6 route replace local ::/0 dev lo table "$ROUTING_TABLE_ID" 2>/dev/null || true
    ip -6 rule add priority "$IP_RULE_PRIORITY" fwmark "$FWMARK_HEX" table "$ROUTING_TABLE_ID" 2>/dev/null || true
    ip -6 rule add priority "$((IP_RULE_PRIORITY + 1))" fwmark "$FULL_VPN_FWMARK_HEX" table "$ROUTING_TABLE_ID" 2>/dev/null || true
}

flush_client_conntrack_for_vpn_contract() {
    if [ "$VPN_CONTRACT_REQUIRED" != "true" ]; then
        return 0
    fi
    if ! command -v conntrack >/dev/null 2>&1; then
        return 0
    fi

    TRUSTED_CLIENT_IPV4_NETWORKS="$(read_json_string_array_words "$MANIFEST_PATH" "extra.network_contract.trusted_client_ipv4_networks")"
    if [ -z "$TRUSTED_CLIENT_IPV4_NETWORKS" ]; then
        return 0
    fi
    for source_cidr in $TRUSTED_CLIENT_IPV4_NETWORKS; do
        conntrack -D -f ipv4 -s "$source_cidr" >/dev/null 2>&1 || true
    done
}

# Capture actual owned nft and policy-routing state and durably publish the
# explicit presence/hash receipt before changing live state. A failed capture
# leaves nft/ip untouched.
if [ ! -f "$SNAPSHOT_HELPER" ]; then
    echo '{"ok":false,"operation":"apply","stage":"snapshot","adapter":"nft-owned-table","error_code":"NFT_SNAPSHOT_HELPER_MISSING","message":"Snapshot state helper is missing."}'
    exit 1
fi
if ! PREVIOUS_STATE="$(python3 "$SNAPSHOT_HELPER" capture "$SNAPSHOT_PATH" "$SNAPSHOT_STATE_PATH")"; then
    printf '%s\n' "$PREVIOUS_STATE"
    exit 1
fi
if [ "$PREVIOUS_STATE" != "present" ] && [ "$PREVIOUS_STATE" != "missing" ]; then
    echo '{"ok":false,"operation":"apply","stage":"snapshot","adapter":"nft-owned-table","error_code":"NFT_SNAPSHOT_STATE_INVALID","message":"Snapshot helper returned an invalid previous state."}'
    exit 1
fi

if [ "$RESTORE_MISSING_CORE_TABLE" = true ] && [ "$PREVIOUS_STATE" != missing ]; then
    echo '{"ok":false,"operation":"apply","stage":"snapshot","adapter":"nft-owned-table","error_code":"NFT_RESTORE_PRECONDITION_CHANGED","message":"The owned table appeared before startup recovery."}'
    exit 1
fi

# The helper validates the snapshot fence and applies delete+candidate in one
# native nft batch. It never exposes a separate delete/load window.
if ! APPLY_RESULT="$(python3 "$SNAPSHOT_HELPER" apply-candidate "$CANDIDATE_PATH" "$SNAPSHOT_PATH" "$SNAPSHOT_STATE_PATH")"; then
    printf '%s\n' "$APPLY_RESULT"
    exit 1
fi

# The successful batch alone is not a readback of the live chain set.
TABLE_OUTPUT="$(nft list table inet fwrouter_v2 2>/dev/null)" || TABLE_OUTPUT=""
for chain in prerouting input output forward postrouting fwrouter_classify fwrouter_direct fwrouter_vpn fwrouter_vpn_full; do
    if ! owned_chain_present "$chain"; then
        echo '{"ok":false,"operation":"apply","stage":"verify","adapter":"nft-owned-table","error_code":"NFT_REQUIRED_CHAIN_MISSING","message":"Incomplete owned table after apply."}'
        exit 1
    fi
done

VPN_CONTRACT_READY=false
VPN_EXTERNAL_VERIFIED=false
if [ "$VPN_CONTRACT_REQUIRED" = "true" ]; then
    ensure_policy_routing
    if ! policy_routing_ready; then
        echo '{"ok":false,"operation":"apply","stage":"verify","adapter":"nft-owned-table","error_code":"NFT_VPN_POLICY_ROUTING_MISSING","message":"VPN policy routing is missing after apply."}'
        exit 1
    fi
    flush_client_conntrack_for_vpn_contract
    VPN_CONTRACT_READY=true
    VPN_EXTERNAL_VERIFIED=true
else
    cleanup_policy_routing
fi

cat <<EOF
{"ok":true,"operation":"apply","stage":"verify","adapter":"nft-owned-table","dataplane_capability":"nft_owned_table","capability":"nft_owned_table","enforcement_level":"owned_table_ready","traffic_enforcement_guaranteed":false,"owned_table":"inet fwrouter_v2","routing_mode":"$ROUTING_MODE","previous_table_state":"$PREVIOUS_STATE","table_exists":true,"required_chains":{"prerouting":true,"input":true,"output":true,"forward":true,"postrouting":true,"fwrouter_classify":true,"fwrouter_direct":true,"fwrouter_vpn":true,"fwrouter_vpn_full":true},"vpn_policy_required":$VPN_CONTRACT_REQUIRED,"vpn_contract_ready":$VPN_CONTRACT_READY,"vpn_external_path_verified":$VPN_EXTERNAL_VERIFIED,"vpn_selector_name":"$VPN_SELECTOR","vpn_tproxy_port":${TPROXY_PORT:-null},"vpn_fwmark_hex":"$FWMARK_HEX","message":"FWRouter-owned nftables table applied and verified."}
EOF
