"""Deterministic synthetic data. No production import, network or credentials."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import sqlite3

APP_ID = 1179993164
MARKER = "FWRouter synthetic lab / v1"
CATEGORIES = dict(
    lan="lan",
    docker="services",
    explicit_external_client="external",
    external_network_client="network",
    host="host",
    fwrouter="host",
)
COUNTRIES = [
    ("DE", "Frankfurt"),
    ("NL", "Amsterdam"),
    ("FI", "Helsinki"),
    ("FR", "Paris"),
    ("SE", "Stockholm"),
    ("GB", "London"),
    ("PL", "Warsaw"),
    ("EE", "Tallinn"),
    ("US", "New York"),
    ("JP", "Tokyo"),
]
UTC = timezone.utc


def utcnow():
    return datetime.now(UTC).replace(microsecond=0)


def iso(value=None):
    return (value or utcnow()).isoformat(timespec="seconds").replace("+00:00", "Z")


def js(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def verify(db):
    item = db.execute("PRAGMA application_id").fetchone()[0]
    if item != APP_ID or db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("Файл не является тестовой базой FWRouter v1; он не изменён.")
    marker = db.execute("SELECT value FROM schema_meta WHERE key='fixture'").fetchone()
    if not marker or marker[0] != MARKER:
        raise ValueError("У базы нет метки лаборатории.")


def create(path, anchor=None):
    today = anchor or utcnow().replace(hour=0, minute=0, second=0)
    if path.exists():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb"):
        pass
    rng = random.Random(70990)
    db = connect(path)
    at = lambda days=0, hours=0: iso(today + timedelta(days=days, hours=hours))
    try:
        db.executescript(
            Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        )
        with db:
            db.executemany(
                "INSERT INTO schema_meta VALUES (?,?)",
                [("fixture", MARKER), ("report_end", at())],
            )
            db.executemany(
                "INSERT INTO apply_versions(resource) VALUES (?)",
                [(s,) for s in ("servers", "inventory", "events")],
            )
            db.execute("INSERT INTO settings VALUES('next_failure','none')")
            for i in range(4):
                label = [
                    "Полярный маршрут",
                    "Тестовые метки",
                    "Резервный источник",
                    "Пустой источник",
                ][i]
                src = f"src-{i+1}"
                fail = int(i == 2)
                db.execute(
                    "INSERT INTO subscription_state VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        src,
                        label,
                        f"https://subscription-{i+1}.example.test/list",
                        at(-i - 1, 12),
                        at(-i - 2, 14) if i < 3 else None,
                        "failed" if fail else "ok",
                        "saved" if i < 3 else "missing",
                        "failed" if fail else "ok" if i < 3 else "skipped",
                        "Тестовый ответ источника: 503" if fail else None,
                        int(i == 0),
                        180 if i == 0 else None,
                        int(i == 1),
                        int(i == 1),
                        fail,
                    ),
                )
                db.execute(
                    "INSERT INTO subscription_accounts VALUES(?,?,?)",
                    (f"acct-{i}", src, f"Fixture Provider {i+1}"),
                )
                db.execute(
                    "INSERT INTO subscription_clients VALUES(?,?,?)",
                    (f"client-{i}", f"acct-{i}", f"Тестовый профиль {i+1}"),
                )
            for i in range(1, 669):
                sid = f"vpn-{i:04d}"
                active = i <= 38
                cc, city = COUNTRIES[(i - 1) % len(COUNTRIES)]
                source = 1 + (i - 1) % 3
                db.execute(
                    "INSERT INTO servers VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        sid,
                        f"{city}-{i:03d}",
                        f"Fixture Provider {source}",
                        cc,
                        city,
                        js(
                            {
                                "label": f"fixture-{i:04d}",
                                "host": f"node-{i:04d}.example.test",
                                "synthetic": True,
                            }
                        ),
                        "active" if active else "missing",
                        at(-145),
                        at(-1 if active else -17),
                        None if active else at(-16),
                        at(),
                    ),
                )
                # 26 currently present + 108 missing = 134 remembered preferences.
                enabled = int(i <= 26 or 39 <= i <= 146)
                priority = None if i % 13 == 0 else 0 if i in (1, 2) else (i * 7) % 31
                db.execute(
                    "INSERT INTO server_preferences VALUES(?,?,?,?,?,?,?,?)",
                    (
                        sid,
                        enabled,
                        priority,
                        1,
                        None,
                        None,
                        at(),
                        "user" if i % 4 == 0 else "fixture",
                    ),
                )
                db.execute(
                    "INSERT INTO subscription_server_memberships VALUES(?,?)",
                    (f"src-{source}", sid),
                )
                if i % 9 == 0:
                    status = "unknown"
                elif i % 7 == 0:
                    status = "failed"
                elif i % 5 == 0:
                    status = "stale"
                else:
                    status = "available"
                ping = (
                    round(16 + (i * 9) % 126 + rng.random(), 1)
                    if status in ("available", "stale")
                    else None
                )
                db.execute(
                    "INSERT INTO server_ping_state VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        sid,
                        status,
                        ping,
                        (
                            None
                            if status == "unknown"
                            else at(-8 if status == "stale" else 0, 0)
                        ),
                        None if status == "unknown" else "fixture",
                        "SIM_TIMEOUT" if status == "failed" else None,
                        "Синтетический тайм-аут" if status == "failed" else None,
                        None,
                        None,
                        None,
                        (
                            None
                            if status == "unknown"
                            else at(-6 if status == "stale" else 2)
                        ),
                    ),
                )
            db.execute(
                "INSERT INTO logical_server_topology VALUES('pool-1','Демонстрационный пул','vpn-0001')"
            )
            for key, role in [
                ("vpn-0001", "primary"),
                ("vpn-0002", "standby"),
                ("vpn-0007", "standby"),
            ]:
                db.execute(
                    "INSERT INTO logical_server_members VALUES('pool-1',?,?)",
                    (key, role),
                )
                db.execute(
                    "INSERT INTO logical_server_member_health SELECT 'pool-1',server_id,status,checked_at FROM server_ping_state WHERE server_id=?",
                    (key,),
                )
            db.execute(
                "INSERT INTO logical_server_probe_state VALUES('pool-1',?,'partial')",
                (at(),),
            )
            db.execute(
                "INSERT INTO logical_server_group_probe_outcome VALUES('pool-1',?,'partial')",
                (at(),),
            )
            db.execute(
                "INSERT INTO subscription_profile_snapshots SELECT s.source_id,?,sum(CASE WHEN v.inventory_state='active' THEN 1 ELSE 0 END) FROM subscription_state s LEFT JOIN subscription_server_memberships m USING(source_id) LEFT JOIN servers v USING(server_id) GROUP BY s.source_id",
                (at(-1),),
            )
            db.execute(
                "INSERT INTO subscription_node_identities SELECT 'node-id-'||server_id,source_id,server_id FROM subscription_server_memberships WHERE server_id<='vpn-0038'"
            )
            db.execute(
                "INSERT INTO subscription_node_aliases SELECT node_id,server_name FROM subscription_node_identities JOIN servers USING(server_id)"
            )
            db.execute(
                "INSERT INTO provider_bindings VALUES('binding-1','src-2','Тестовый провайдер')"
            )
            db.execute(
                "INSERT INTO provider_locations VALUES('loc-1','binding-1','Amsterdam')"
            )
            db.execute("INSERT INTO provider_members VALUES('loc-1','vpn-0002')")
            db.execute(
                "INSERT INTO provider_evidence VALUES('evidence-1','binding-1',?,'Синтетическая привязка')",
                (at(-1),),
            )
            db.execute(
                "INSERT INTO routing_global_state VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "DIRECT",
                    "DIRECT",
                    "DIRECT",
                    "auto",
                    None,
                    None,
                    "vpn-0001",
                    "applied",
                    None,
                    None,
                    at(),
                    None,
                    "src-1",
                ),
            )
            seq = 0
            populations = [
                ("lan", 5),
                ("docker", 10),
                ("explicit_external_client", 57),
                ("external_network_client", 4),
                ("host", 30),
                ("fwrouter", 1),
                ("lan", 9),
                ("explicit_external_client", 11),
            ]
            names = {
                "lan": [
                    "Ноутбук Orion",
                    "Телефон Vega",
                    "Планшет Deneb",
                    "ТВ Lyra",
                    "Компьютер Atlas",
                ],
                "docker": ["Демо-контейнер"],
                "explicit_external_client": ["Внешний клиент"],
                "external_network_client": ["Сетевой источник"],
                "host": ["Системный объект"],
                "fwrouter": ["FWRouter (тест)"],
            }
            for batch, (kind, n) in enumerate(populations):
                for j in range(n):
                    seq += 1
                    sid = f"subject-{seq:03d}"
                    active = 1 if batch < 6 else (None if j % 3 == 0 else 0)
                    alias = None
                    title = (
                        names[kind][j]
                        if kind == "lan" and batch == 0
                        else (
                            names[kind][0]
                            if kind == "fwrouter"
                            else f"{names[kind][0]} {seq:03d}"
                        )
                    )
                    address = f'{["192.0.2","198.51.100","203.0.113"][batch%3]}.{seq}'
                    mode = ["DIRECT", "SELECTIVE", "VPN", "GLOBAL"][seq % 4]
                    seen = at(0 if active else -16)
                    db.execute(
                        "INSERT INTO subjects VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            sid,
                            kind,
                            "router" if kind == "fwrouter" else "client",
                            "fixture",
                            f"fixture-{sid}",
                            title,
                            alias,
                            address,
                            mode,
                            mode,
                            "applied",
                            (
                                "online"
                                if active
                                else "offline" if active == 0 else "unknown"
                            ),
                            active,
                            0,
                            at(-136),
                            seen,
                            None,
                            at(-16) if active == 0 else None,
                            None,
                            js({"synthetic": True}),
                            at(-136),
                            at(),
                        ),
                    )
                    if kind == "lan":
                        db.execute(
                            "INSERT INTO subject_lan VALUES(?,?)",
                            (sid, f"02:00:00:00:00:{seq:02x}"),
                        )
                    if kind == "docker":
                        db.execute(
                            "INSERT INTO subject_docker VALUES(?,?)",
                            (sid, f"fixture-container-{seq:03d}"),
                        )
                    if kind in ("host", "fwrouter"):
                        db.execute(
                            f"INSERT INTO subject_{kind} VALUES(?,?)", (sid, title)
                        )
                    db.execute(
                        "INSERT INTO subject_user_overrides VALUES(?,?,?)",
                        (
                            sid,
                            "DIRECT" if seq % 9 == 0 else None,
                            "VPN" if seq % 4 == 0 else None,
                        ),
                    )
                    if mode == "VPN":
                        db.execute(
                            "INSERT INTO subject_server_overrides VALUES(?,?)",
                            (sid, f"vpn-{1+seq%20:04d}"),
                        )
                    cumulative_rx = cumulative_tx = 0
                    for ago in range(91, 0, -1):
                        if (
                            seq % 16 == 0
                            or (not active and ago < 16)
                            or rng.random() < 0.12
                        ):
                            continue
                        day = (today - timedelta(days=ago)).date().isoformat()
                        route = (
                            "VPN" if (seq + ago) % 5 == 0 or mode == "VPN" else "DIRECT"
                        )
                        rx = (seq % 13 + 1) * rng.randint(150000, 35_000_000)
                        tx = rng.randint(2500, max(2501, rx // (seq % 5 + 2)))
                        cumulative_rx += rx
                        cumulative_tx += tx
                        db.execute(
                            "INSERT INTO fixture_traffic_daily VALUES(?,?,?,?,?)",
                            (sid, day, route, rx, tx),
                        )
                        db.execute(
                            "INSERT INTO traffic_counter_snapshots VALUES(?,?,?,?)",
                            (sid, at(-ago, 23), cumulative_rx, cumulative_tx),
                        )
                        db.execute(
                            "UPDATE subjects SET last_traffic_at=? WHERE subject_id=?",
                            (at(-ago, 23), sid),
                        )
                        if seq <= 12:
                            for k, domain in enumerate(
                                (
                                    "media.example.test",
                                    "updates.example.test",
                                    "sync.example.test",
                                    "video.example.test",
                                    "docs.example.test",
                                    "api.example.test",
                                    "assets.example.test",
                                )
                            ):
                                if rng.random() < 0.22:
                                    continue
                                queries = rng.randint(1, 22 + k * 3)
                                attributed = (
                                    min(rx // 16, queries * 19000) if seq == 1 else None
                                )
                                db.execute(
                                    "INSERT INTO fixture_dns_daily VALUES(?,?,?,?,?,?)",
                                    (
                                        sid,
                                        day,
                                        domain,
                                        queries,
                                        at(-ago, 14 + k),
                                        attributed,
                                    ),
                                )
            db.execute(
                "INSERT INTO traffic_monthly SELECT subject_id,substr(day,1,7),sum(rx_bytes),sum(tx_bytes) FROM fixture_traffic_daily GROUP BY 1,2"
            )
            raw = "DIRECT docs.example.test\nVPN media.example.test"
            db.execute(
                "INSERT INTO rules_state VALUES(1,?,?,?,?,?)",
                (raw, raw, at(-1), at(-1), None),
            )
            for k, name, n, decision, target in [
                ("protected", "Локальные сети", 3, "DIRECT", "192.0.2.0/24"),
                ("manual", "Пользователь", 2, "MIXED", "docs.example.test"),
                ("directList", "Тестовый Direct", 48, "DIRECT", "static.example.test"),
                ("vpnList", "Тестовый VPN", 64, "VPN", "media.example.test"),
                (
                    "staticDirect",
                    "Статические исключения",
                    6,
                    "DIRECT",
                    "198.51.100.0/24",
                ),
                ("default", "Маршрут по умолчанию", 1, "DIRECT", "*"),
            ]:
                db.execute(
                    "INSERT INTO rules_metadata VALUES(?,?,?,?,?,?,?)",
                    (
                        k,
                        name,
                        n,
                        decision,
                        "saved",
                        "applied",
                        js(
                            [
                                {
                                    "target": target,
                                    "decision": decision,
                                    "reason": "Тестовое правило",
                                }
                            ]
                        ),
                    ),
                )
            for i, (name, status, enabled, config) in enumerate(
                [
                    ("Метрики стенда", "active", 1, "applied"),
                    ("Резервная телеметрия", "disabled", 0, "saved"),
                    ("Тестовые уведомления", "unavailable", 1, "applied"),
                    ("Новый экспорт", "unconfigured", 0, "missing"),
                ],
                1,
            ):
                db.execute(
                    "INSERT INTO modules VALUES(?,?,?,?,?,?,?,?)",
                    (
                        f"mod-{i}",
                        "metrics" if i != 3 else "notifications",
                        name,
                        status,
                        enabled,
                        config,
                        js(
                            {}
                            if i == 4
                            else {"host": f"module-{i}.example.test", "port": 443}
                        ),
                        None,
                    ),
                )
            for i, status in enumerate(("ready", "unavailable", "disabled"), 1):
                db.execute(
                    "INSERT INTO external_connections VALUES(?,?,?,?,?,?,?)",
                    (
                        f"link-{i}",
                        "demo-peer",
                        f"Внешнее подключение {i}",
                        f"192.0.2.{210+i}",
                        status,
                        js({"address": f"192.0.2.{210+i}"}),
                        at(),
                    ),
                )
            db.execute(
                "INSERT INTO external_connection_generated_state SELECT connection_id,CASE WHEN status='ready' THEN 'applied' ELSE 'saved' END,updated_at FROM external_connections"
            )
            db.execute(
                "INSERT INTO watchdog_state VALUES(1,?,?,?)",
                ("degraded", at(), "Один тестовый источник недоступен"),
            )
            for i in range(56):
                labels = [
                    ("routing", "info", "Снимок маршрутизации обновлён"),
                    ("watchdog", "warning", "Измерение задержки устарело"),
                    ("server", "error", "Тестовое измерение: тайм-аут"),
                    ("host", "info", "Клиент обнаружен"),
                    ("diagnostic", "warning", "Тестовый источник недоступен"),
                ]
                cat, lev, msg = labels[i % len(labels)]
                db.execute(
                    "INSERT INTO operational_logs(time,category,level,message,subject_id) VALUES(?,?,?,?,?)",
                    (
                        at(-i // 6, 23 - i % 9),
                        cat,
                        lev,
                        msg,
                        f"subject-{i%5+1:03d}" if cat == "host" else None,
                    ),
                )
            verify(db)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Broken synthetic relations")
    except BaseException:
        db.close()
        path.unlink(missing_ok=True)
        raise
    finally:
        db.close()
