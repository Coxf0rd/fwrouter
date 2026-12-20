import json

from fwrouter_api.db.connection import db_session


def _seed_server(server_id: str, *, vpn_auto: bool, global_list: bool) -> str:
    runtime_name = f"Runtime {server_id}"
    raw = {"name": runtime_name, "type": "socks5", "server": "198.18.0.10", "port": 12345}
    with db_session() as connection:
        connection.execute(
            """UPDATE modules SET desired_state='enabled', lifecycle_mode='managed',
                      apply_state='clean' WHERE module_name='core'""",
        )
        connection.execute(
            """
            INSERT INTO servers(server_id, server_name, provider_name, inventory_state, raw_json)
            VALUES (?, ?, 'fixed-mode-source-test', 'active', ?)
            """,
            (server_id, runtime_name, json.dumps(raw, sort_keys=True)),
        )
        connection.execute(
            """
            INSERT INTO server_preferences(server_id, vpn_auto, vpn_auto_priority, global_list)
            VALUES (?, ?, 0, ?)
            """,
            (server_id, int(vpn_auto), int(global_list)),
        )
    return runtime_name
