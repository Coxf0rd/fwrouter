"""Synthetic external metrics producer. Run with Python and the two standalone SDK modules."""
from datetime import datetime, timezone
import json
from pathlib import Path
import runpy
import sys


def produce(parse_metrics_descriptor) -> dict:
    descriptor = parse_metrics_descriptor(json.dumps({
        "schema_version": 1, "source": "example_meter", "runtime_type": "meter_v1",
        "snapshot_path": "/meter/current", "monthly_path": "/meter/months",
        "monthly_format": "standard_monthly_v1",
    }).encode())
    now = datetime.now(timezone.utc)
    common = {
        "schema_version": 1, "source": descriptor["source"], "snapshot_id": "sample-1",
        "sampled_at": now.isoformat(), "source_complete": True, "status": "ok",
    }
    return {
        "descriptor": descriptor,
        descriptor["snapshot_path"]: {
            **common, "inventory_revision": 7,
            "traffic_samples": [{
                "counter_key": "rx1", "subject_id": "sample-lan", "path": "direct",
                "rx_bytes": 17, "tx_bytes": 0, "metadata": {"counter_epoch": "meter-1"},
            }],
        },
        descriptor["monthly_path"]: {
            **common, "period_timezone": "UTC", "accounting_epoch": "meter-1",
            "coverage_started_at": now.isoformat(), "page_complete": True, "next_offset": None,
            "traffic_monthly": [{
                "subject_id": "sample-lan", "period_month": now.strftime("%Y-%m"),
                "direct_rx_bytes": 17, "vpn_rx_bytes": None,
            }],
        },
    }


if __name__ == "__main__":
    contract = Path(__file__).resolve().parents[2] / "fwrouter_api/adapters/metrics_contract.py"
    bundle = produce(runpy.run_path(str(contract))["parse_metrics_descriptor"])
    sdk = runpy.run_path(str(contract.with_name("registry.py")))
    manifest = sdk["AdapterManifest"]("metrics", bundle["descriptor"]["runtime_type"],
                                      required=frozenset({"snapshot", "monthly"}))
    sdk["AdapterRegistry"]([manifest]).select("metrics", "meter_v1", requires=("monthly",))
    if "sqlite3" in sys.modules or "fwrouter_api" in sys.modules:
        raise RuntimeError("Producer must be independent of Core and SQLite.")
    print(json.dumps(bundle, allow_nan=False))
