"""UI adapter for the synthetic fixture. Every effect is an SQLite transaction."""

import ipaddress
import json
import re
import time
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4
from reports import Reports
from seed import CATEGORIES, iso, js, utcnow

OK = {"state": "succeeded"}
MODE = ("DIRECT", "SELECTIVE", "VPN")


class Rejected(ValueError):
    pass


def load(raw, default=None):
    return json.loads(raw) if raw is not None else default


def new(prefix):
    return prefix + "-" + uuid4().hex[:12]


def safe_name(v):
    return (
        isinstance(v, str)
        and 0 < len(v.strip()) <= 128
        and not any(ord(c) < 32 for c in v)
    )


def failed(msg):
    return dict(state="failed", publicMessage=msg)


def active(v):
    return bool(v) if v is not None else None


def demo_host(v):
    if not isinstance(v, str) or len(v) > 253:
        return False
    if re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+test", v):
        return True
    try:
        x = ipaddress.ip_address(v)
        return any(
            x in net
            for net in map(
                ipaddress.ip_network,
                ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32"),
            )
        )
    except ValueError:
        return False


class Backend(Reports):
    def __init__(self, db):
        self.db = db

    def one(self, q, p=()):
        return self.db.execute(q, p).fetchone()

    def rows(self, q, p=()):
        return self.db.execute(q, p).fetchall()

    def sql(self, q, p=()):
        return self.db.execute(q, p)

    def require(self, check, msg):
        if not check:
            raise Rejected(msg)

    def revision(self, k):
        return self.one("SELECT revision FROM apply_versions WHERE resource=?", (k,))[0]

    def bump(self, k):
        self.sql("UPDATE apply_versions SET revision=revision+1 WHERE resource=?", (k,))

    def event(self, cat, level, msg, subject=None):
        self.sql(
            "INSERT INTO operational_logs(time,category,level,message,subject_id) VALUES(?,?,?,?,?)",
            (iso(), cat, level, msg, subject),
        )
        self.bump("events")

    def gate(self, kind):
        r = self.one("SELECT value FROM settings WHERE key='next_failure'")
        if r[0] != kind:
            return False
        self.sql("UPDATE settings SET value='none' WHERE key='next_failure'")
        return True

    def setDemoFailure(self, kind):
        self.require(
            kind
            in ("none", "routing", "priority", "ping", "rules", "module", "report"),
            "Неизвестный тестовый сценарий.",
        )
        self.sql("UPDATE settings SET value=? WHERE key='next_failure'", (kind,))
        return OK

    def getDemoState(self):
        r = self.route()
        return dict(
            mode=r["applied_mode"],
            desired=r["desired_mode"],
            applyState=r["apply_state"],
            nextFailure=self.one("SELECT value FROM settings WHERE key='next_failure'")[
                0
            ],
        )

    def traffic(self, args, subject=None):
        if self.gate("report"):
            self.event("diagnostic", "warning", "Стенд: имитация недоступности отчёта.")
            return failed("Тестовый отказ отчёта.")
        return super().traffic(args, subject)

    def route(self):
        return self.one("SELECT * FROM routing_global_state WHERE singleton=1")

    def candidate(self):
        return self.one(
            """SELECT s.server_id FROM servers s JOIN server_preferences p USING(server_id) JOIN server_ping_state c USING(server_id)
          WHERE s.inventory_state='active' AND p.vpn_auto=1 AND c.status='available' AND c.fresh_until>?
          AND ((SELECT source_id FROM routing_global_state) IS NULL OR EXISTS(SELECT 1 FROM subscription_server_memberships m WHERE m.server_id=s.server_id AND m.source_id=(SELECT source_id FROM routing_global_state)))
          ORDER BY p.vpn_auto_priority IS NULL,p.vpn_auto_priority,c.last_ping_ms,s.server_id LIMIT 1""",
            (iso(),),
        )

    def auto(self):
        c = self.candidate()
        self.sql(
            "UPDATE routing_global_state SET active_auto_server_id=?",
            (c[0] if c else None,),
        )

    def server(self, key):
        return self.one("SELECT * FROM servers WHERE server_id=?", (key,))

    def check(self, r):
        state = r["status"]
        return dict(
            state=state,
            latencyMs=r["last_ping_ms"],
            checkedAt=r["checked_at"],
            freshUntil=r["fresh_until"],
            reason=r["error_message"],
        )

    def getServerInventory(self):
        r = self.route()
        src = self.one(
            "SELECT name FROM subscription_state WHERE source_id=?", (r["source_id"],)
        )
        pending = self.one(
            "SELECT payload_json FROM jobs WHERE kind='selection' AND state IN('queued','running') ORDER BY started_at LIMIT 1"
        )
        source_names = {}
        scope = set()
        for s in self.rows(
            "SELECT m.server_id,m.source_id,t.name FROM subscription_server_memberships m JOIN subscription_state t USING(source_id) ORDER BY t.name"
        ):
            source_names.setdefault(s["server_id"], []).append(s["name"])
            if s["source_id"] == r["source_id"]:
                scope.add(s["server_id"])
        items = []
        for s in self.rows(
            "SELECT * FROM servers JOIN server_preferences USING(server_id) JOIN server_ping_state USING(server_id) ORDER BY inventory_state,server_id"
        ):
            key = s["server_id"]
            present = s["inventory_state"] == "active"
            allowed = present and s["status"] != "failed"
            enabled = bool(s["vpn_auto"])
            eligible = (
                present
                and enabled
                and s["status"] == "available"
                and s["fresh_until"] > iso()
                and (not src or key in scope)
            )
            items.append(
                dict(
                    id=key,
                    name=s["server_name"],
                    countryCode=s["country_code"].lower(),
                    country=s["region"],
                    providerName=s["provider_name"],
                    sourceNames=source_names.get(key, []),
                    present=present,
                    canSelect=allowed,
                    selectReason=(
                        None
                        if allowed
                        else (
                            "Сервер отсутствует в источнике"
                            if not present
                            else "Последняя проверка неуспешна"
                        )
                    ),
                    check=self.check(s),
                    auto=dict(
                        enabled=enabled,
                        priority=s["vpn_auto_priority"],
                        eligible=bool(eligible),
                        editable=present,
                    ),
                )
            )
        target = (
            r["applied_fixed_server_id"]
            if r["server_mode"] == "manual"
            else r["active_auto_server_id"]
        )
        actual = target if r["applied_mode"] != "DIRECT" else None
        sel = dict(
            mode=r["server_mode"], targetServerId=target, autoAvailable=True,
            autoCandidateAvailable=self.candidate() is not None,
        )
        if pending:
            sel["pending"] = load(pending[0])
        return dict(
            items=items,
            revision=self.revision("servers"),
            activeServerId=actual,
            selection=sel,
            vpnAuto=dict(
                scope=(
                    dict(kind="subscription", name=src[0]) if src else dict(kind="all")
                )
            ),
            routing=dict(
                mode=r["applied_mode"],
                fallback=r["selective_default"],
                vpnState="up" if actual else "down",
                desiredMode=r["desired_mode"],
                applyState=r["apply_state"],
                publicMessage=r["error_message"],
            ),
        )

    def enqueue(self, kind, payload, seconds=1.15):
        locked = (
            ("selection", "routing", "priority")
            if kind in ("selection", "routing", "priority")
            else (kind,)
        )
        question = ",".join("?" * len(locked))
        busy = self.one(
            f"SELECT 1 FROM jobs WHERE kind IN ({question}) AND state IN('queued','running')",
            locked,
        )
        self.require(not busy, "Связанная тестовая операция уже выполняется.")
        ident = new("job")
        self.sql(
            "INSERT INTO jobs VALUES(?,?,?,?,?,?,NULL)",
            (ident, kind, "queued", iso(), time.time() + seconds, js(payload)),
        )
        return dict(state="queued", id=ident)

    def setServerSelection(self, p):
        mode = p.get("mode")
        key = p.get("serverId")
        s = self.server(key) if mode == "manual" else None
        self.require(
            mode == "auto"
            or (
                mode == "manual"
                and s
                and s["inventory_state"] == "active"
                and self.one(
                    "SELECT status FROM server_ping_state WHERE server_id=?", (key,)
                )[0]
                != "failed"
            ),
            "Этот сервер недоступен для ручного выбора.",
        )
        out = self.enqueue(
            "selection",
            {"mode": mode, **({"serverId": key} if mode == "manual" else {})},
        )
        self.sql(
            "UPDATE routing_global_state SET apply_state='running',desired_fixed_server_id=?,error_message=NULL,error_code=NULL",
            (key if mode == "manual" else None,),
        )
        self.bump("servers")
        return out

    def setRoutingSettings(self, p):
        r = self.route()
        mode = p.get("mode", r["applied_mode"])
        fallback = p.get("fallback", r["selective_default"])
        self.require(
            mode in MODE and fallback in ("DIRECT", "VPN"), "Неподдерживаемый режим."
        )
        out = self.enqueue("routing", dict(mode=mode, fallback=fallback))
        self.sql(
            "UPDATE routing_global_state SET desired_mode=?,apply_state='running',error_message=NULL,error_code=NULL",
            (mode,),
        )
        self.bump("servers")
        return out

    def setServerAuto(self, key, p):
        r = self.server(key)
        self.require(
            r and r["inventory_state"] == "active", "Сервер отсутствует в инвентаре."
        )
        self.require(
            bool(p) and set(p) <= {"enabled", "priority"},
            "Неподдерживаемая настройка VPN-auto.",
        )
        self.require(
            "enabled" not in p or type(p["enabled"]) is bool,
            "Неверное значение участия.",
        )
        pr = p.get("priority")
        self.require(
            pr is None or type(pr) is int and 0 <= pr <= 9007199254740991,
            "Введите неотрицательное целое число.",
        )
        return self.enqueue("priority", dict(serverId=key, patch=p), 0.8)

    def checkServers(self, ids):
        self.require(ids is None or isinstance(ids, list), "Неверный список серверов.")
        all_ids = [
            r[0]
            for r in self.rows(
                "SELECT server_id FROM servers WHERE inventory_state='active' ORDER BY server_id"
            )
        ]
        subset = all_ids if ids is None else [x for x in all_ids if x in ids]
        self.require(subset, "Нет доступных записей для проверки.")
        return self.enqueue("ping", dict(ids=subset), 1.65)

    def ping_results(self, keys, at):
        checked = at or iso()
        now = utcnow()
        return [
            dict(
                serverId=key,
                check=dict(
                    state="failed" if int(key[-4:]) % 7 == 0 else "available",
                    latencyMs=(
                        None
                        if int(key[-4:]) % 7 == 0
                        else 16 + (int(key[-4:]) * 19) % 134
                    ),
                    checkedAt=checked,
                    freshUntil=iso(now + timedelta(days=2)),
                    reason="Синтетический тайм-аут" if int(key[-4:]) % 7 == 0 else None,
                ),
            )
            for key in keys
        ]

    def finalize_server(self, kind, p, at):
        if self.gate("routing" if kind == "selection" else kind):
            msg = {
                "routing": "Стенд отклонил применение маршрутизации.",
                "selection": "Стенд отклонил выбор сервера.",
                "priority": "Стенд отклонил изменение настроек VPN-auto.",
                "ping": "Стенд имитировал сбой команды Ping.",
            }[kind]
            if kind in ("selection", "routing"):
                self.sql(
                    "UPDATE routing_global_state SET apply_state='failed',error_code='FIXTURE_REJECTED',error_message=?,updated_at=?",
                    (msg, iso()),
                )
                self.bump("servers")
            self.event(
                "server" if kind in ("ping", "priority") else "routing", "error", msg
            )
            return failed(msg)
        if kind == "routing":
            self.sql(
                "UPDATE routing_global_state SET applied_mode=?,selective_default=?,apply_state='applied',updated_at=?",
                (p["mode"], p["fallback"], iso()),
            )
            self.event("routing", "info", "Стенд применил режим " + p["mode"] + ".")
        elif kind == "selection":
            key = p.get("serverId")
            self.sql(
                "UPDATE routing_global_state SET server_mode=?,applied_fixed_server_id=?,apply_state='applied',updated_at=?",
                (p["mode"], key, iso()),
            )
            self.event("server", "info", "Тестовый режим выбора: " + p["mode"] + ".")
        elif kind == "priority":
            key = p["serverId"]
            patch = p["patch"]
            now = iso()
            if "enabled" in patch:
                self.sql(
                    "UPDATE server_preferences SET vpn_auto=?,updated_at=? WHERE server_id=?",
                    (int(patch["enabled"]), now, key),
                )
            if "priority" in patch:
                self.sql(
                    "UPDATE server_preferences SET vpn_auto_priority=?,vpn_auto_priority_origin='user',updated_at=? WHERE server_id=?",
                    (patch["priority"], now, key),
                )
            self.event(
                "server",
                "info",
                "Пользовательская настройка VPN-auto сохранена в тестовой БД.",
            )
        elif kind == "ping":
            checks = self.ping_results(p["ids"], iso())
            for record in checks:
                c = record["check"]
                self.sql(
                    "UPDATE server_ping_state SET status=?,last_ping_ms=?,checked_at=?,checked_by='fixture',error_code=?,error_message=?,manual_status=?,manual_ping_ms=?,manual_checked_at=?,fresh_until=? WHERE server_id=?",
                    (
                        c["state"],
                        c["latencyMs"],
                        c["checkedAt"],
                        "SIM_TIMEOUT" if c["reason"] else None,
                        c["reason"],
                        c["state"],
                        c["latencyMs"],
                        c["checkedAt"],
                        c["freshUntil"],
                        record["serverId"],
                    ),
                )
            # Observational only: no automatic reselection or preference writes on Ping.
            self.event(
                "server", "info", f"Имитация Ping: проверено {len(checks)} серверов."
            )
            self.bump("servers")
            return dict(
                state="succeeded",
                progress=dict(completed=len(checks), total=len(checks), checks=checks),
            )
        if kind in ("priority", "selection") and self.route()["server_mode"] == "auto":
            self.auto()
        self.bump("servers")
        return OK

    def operation(self, key, kinds):
        j = self.one("SELECT * FROM jobs WHERE job_id=?", (key,))
        self.require(j and j["kind"] in kinds, "Тестовая операция не найдена.")
        if j["result_json"]:
            return load(j["result_json"])
        p = load(j["payload_json"])
        kind = j["kind"]
        if time.time() < j["ready_at"]:
            self.sql("UPDATE jobs SET state='running' WHERE job_id=?", (key,))
            reply = dict(state="running")
            if kind == "ping":
                n = len(p["ids"]) // 3 if time.time() > j["ready_at"] - 1 else 0
                reply["progress"] = dict(
                    completed=n,
                    total=len(p["ids"]),
                    checks=self.ping_results(p["ids"][:n], j["started_at"]),
                )
            if kind == "rules":
                reply["phases"] = dict(
                    download="ok",
                    validation="pending",
                    generation="pending",
                    apply="pending",
                    verify="pending",
                )
            return reply
        if kind == "rules":
            out = self.finalize_rules()
        elif kind == "module":
            out = self.finalize_module(p)
        elif kind == "external":
            out = self.finalize_external(p)
        else:
            out = self.finalize_server(kind, p, j["started_at"])
        self.sql(
            "UPDATE jobs SET state=?,result_json=? WHERE job_id=?",
            (out["state"], js(out), key),
        )
        return out

    def getServerOperation(self, key):
        return self.operation(key, ("routing", "selection", "priority", "ping"))

    def getEgressIps(self):
        return dict(
            direct="198.51.100.24",
            vpn="203.0.113.52" if self.route()["applied_mode"] != "DIRECT" else None,
            checkedAt=iso(),
        )

    def subject(self, key):
        r = self.one(
            "SELECT s.*,o.ingress,o.egress FROM subjects s LEFT JOIN subject_user_overrides o USING(subject_id) WHERE s.subject_id=? AND s.is_deleted=0",
            (key,),
        )
        self.require(r, "Клиент не найден.")
        return r

    def getInventory(self, p):
        weeks, start, end = self.period({"weeks": 1})
        counts = {
            r[0]: (r[1], r[2])
            for r in self.rows(
                "SELECT subject_id,sum(rx_bytes),sum(tx_bytes) FROM fixture_traffic_daily WHERE day>=? AND day<? GROUP BY subject_id",
                (start.date().isoformat(), end.date().isoformat()),
            )
        }
        results = []
        for r in self.rows(
            "SELECT s.*,o.ingress,o.egress FROM subjects s LEFT JOIN subject_user_overrides o USING(subject_id) WHERE s.is_deleted=0 ORDER BY subject_id"
        ):
            if p.get("includeInactive") is not True and r["is_active"] != 1:
                continue
            key = r["subject_id"]
            row = dict(
                id=key,
                name=r["alias"] or r["display_name"],
                category=CATEGORIES[r["subject_type"]],
                address=r["address"],
                active=active(r["is_active"]),
                ingress=r["ingress"],
                egress=r["egress"],
                editable=r["subject_type"] != "fwrouter",
            )
            if key in counts:
                row["weeklyTraffic"] = dict(
                    ingressBytes=counts[key][0], egressBytes=counts[key][1]
                )
            results.append(row)
        for r in self.rows("SELECT * FROM external_connections ORDER BY connection_id"):
            results.append(
                dict(
                    id=r["connection_id"],
                    name=r["name"],
                    category="connections",
                    address=r["address"],
                    active=r["status"] == "ready",
                    editable=False,
                )
            )
        return dict(items=results, revision=self.revision("inventory"))

    def updateInventoryDevice(self, key, p):
        r = self.subject(key)
        name = p.get("name")
        ingress = p.get("ingress")
        egress = p.get("egress")
        self.require(
            r["subject_type"] != "fwrouter"
            and safe_name(name)
            and ingress in (None, "DIRECT", "VPN")
            and egress in (None, "DIRECT", "VPN"),
            "Некорректные настройки клиента.",
        )
        self.sql(
            "UPDATE subjects SET alias=?,updated_at=? WHERE subject_id=?",
            (name.strip(), iso(), key),
        )
        self.sql(
            "INSERT INTO subject_user_overrides VALUES(?,?,?) ON CONFLICT(subject_id) DO UPDATE SET ingress=excluded.ingress,egress=excluded.egress",
            (key, ingress, egress),
        )
        self.bump("inventory")
        self.event("host", "info", "Тестовые индивидуальные настройки обновлены.", key)
        return OK

    def getClientDetails(self, key):
        r = self.subject(key)
        s = self.one(
            "SELECT server_name FROM subject_server_overrides JOIN servers USING(server_id) WHERE subject_id=?",
            (key,),
        )
        ids = []
        mac = self.one("SELECT mac FROM subject_lan WHERE subject_id=?", (key,))
        container = self.one(
            "SELECT container_name FROM subject_docker WHERE subject_id=?", (key,)
        )
        if mac:
            ids.append(dict(label="MAC", value=mac[0]))
        if container:
            ids.append(dict(label="Контейнер", value=container[0]))
        labels = {
            "lan": "LAN-клиент",
            "docker": "Контейнер",
            "explicit_external_client": "Внешний клиент",
            "external_network_client": "Сетевой источник",
            "host": "Системный объект",
            "fwrouter": "FWRouter",
        }
        return dict(
            id=key,
            name=r["alias"] or r["display_name"],
            deviceType=labels[r["subject_type"]],
            address=r["address"],
            active=active(r["is_active"]),
            firstSeenAt=r["first_seen_at"],
            lastSeenAt=r["last_seen_at"],
            lastActivityAt=r["last_traffic_at"],
            routingMode=r["applied_mode"],
            vpnServerName=s[0] if s else None,
            ingress=r["ingress"],
            egress=r["egress"],
            identifiers=ids,
            events=[
                dict(time=e[0], message=e[1])
                for e in self.rows(
                    "SELECT time,message FROM operational_logs WHERE subject_id=? ORDER BY time DESC LIMIT 6",
                    (key,),
                )
            ],
        )

    def sub(self, key):
        r = self.one("SELECT * FROM subscription_state WHERE source_id=?", (key,))
        self.require(r, "Источник не найден.")
        return r

    def stages(self, s):
        return dict(
            data=s["data_state"],
            configuration={"saved": "ok", "missing": "skipped"}.get(
                s["config_state"], "unknown"
            ),
            runtime=s["runtime_state"],
        )

    def getSubscriptions(self):
        rows = []
        for s in self.rows("SELECT * FROM subscription_state ORDER BY rowid"):
            name = urlsplit(s["url"]).hostname
            count = self.one(
                "SELECT count(*) FROM subscription_server_memberships JOIN servers USING(server_id) WHERE source_id=? AND inventory_state='active'",
                (s["source_id"],),
            )[0]
            rows.append(
                dict(
                    id=s["source_id"],
                    name=s["name"],
                    maskedUrl=f"https://{name}/•••",
                    serverCount=count,
                    lastAttemptAt=s["last_attempt_at"],
                    lastSuccessAt=s["last_success_at"],
                    stages=self.stages(s),
                    lastError=s["last_error"],
                    schedule=dict(
                        enabled=bool(s["schedule_enabled"]),
                        intervalMinutes=s["interval_minutes"],
                    ),
                    provider=dict(
                        supported=bool(s["provider_supported"]),
                        enabled=bool(s["provider_enabled"]),
                        status="ok" if s["provider_enabled"] else "skipped",
                    ),
                )
            )
        return dict(sources=rows, vpnAutoSourceId=self.route()["source_id"])

    def addSubscription(self, p):
        url = p.get("url")
        self.require(
            isinstance(url, str) and len(url) <= 250,
            "Укажите вымышленный URL на домене .test.",
        )
        u = urlsplit(url)
        self.require(
            u.scheme in ("http", "https")
            and bool(re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+test", u.hostname or ""))
            and not any((u.username, u.password, u.fragment, u.query)),
            "Разрешены только URL на домене .test без токенов и параметров.",
        )
        self.require(
            not self.one("SELECT 1 FROM subscription_state WHERE url=?", (url,)),
            "Этот тестовый источник уже добавлен.",
        )
        key = new("src")
        self.sql(
            "INSERT INTO subscription_state(source_id,name,url,data_state,config_state,runtime_state) VALUES(?,?,?,'unknown','missing','skipped')",
            (key, u.hostname, url),
        )
        return dict(id=key)

    def removeSubscription(self, key):
        self.sub(key)
        self.sql("DELETE FROM subscription_state WHERE source_id=?", (key,))
        if self.route()["server_mode"] == "auto":
            self.auto()
        self.bump("servers")
        self.event(
            "server", "info", "Тестовый источник удалён; общий инвентарь сохранён."
        )
        return OK

    def refreshSubscriptions(self, keys):
        self.require(
            keys is None or isinstance(keys, list), "Неверный список источников."
        )
        records = (
            self.rows("SELECT * FROM subscription_state")
            if keys is None
            else [self.sub(k) for k in keys]
        )
        out = []
        for r in records:
            key = r["source_id"]
            now = iso()
            bad = bool(r["simulate_failure"])
            error = "Синтетический ответ источника: 503" if bad else None
            self.sql(
                "UPDATE subscription_state SET last_attempt_at=?,last_success_at=?,data_state=?,last_error=? WHERE source_id=?",
                (
                    now,
                    r["last_success_at"] if bad else now,
                    "failed" if bad else "ok",
                    error,
                    key,
                ),
            )
            out.append(
                dict(name=r["name"], stages=self.stages(self.sub(key)), error=error)
            )
        self.event(
            "server",
            "warning" if any(r["error"] for r in out) else "info",
            "Стенд обработал обновление подписок без сетевых запросов.",
        )
        return dict(items=out)

    def applySubscriptionChanges(self, key):
        r = self.sub(key)
        if r["data_state"] == "failed":
            return failed("Сначала обновите данные источника без ошибок.")
        self.sql(
            "UPDATE subscription_state SET config_state='saved',runtime_state='ok' WHERE source_id=?",
            (key,),
        )
        return dict(items=[dict(name=r["name"], stages=self.stages(self.sub(key)))])

    def setVpnAutoSubscription(self, key):
        if key is not None:
            self.sub(key)
        self.sql("UPDATE routing_global_state SET source_id=?", (key,))
        if self.route()["server_mode"] == "auto":
            self.auto()
        self.bump("servers")
        return OK

    def setSubscriptionSchedule(self, key, p):
        self.sub(key)
        enabled = p.get("enabled")
        interval = p.get("intervalMinutes")
        self.require(
            type(enabled) is bool
            and (
                interval is None
                and not enabled
                or type(interval) is int
                and 1 <= interval <= 525600
            ),
            "Неверный интервал обновления.",
        )
        self.sql(
            "UPDATE subscription_state SET schedule_enabled=?,interval_minutes=? WHERE source_id=?",
            (int(enabled), interval, key),
        )
        return OK

    def setSubscriptionProvider(self, key, p):
        s = self.sub(key)
        value = p.get("enabled")
        self.require(
            s["provider_supported"] and type(value) is bool,
            "Нет тестовой поддержки провайдера.",
        )
        self.sql(
            "UPDATE subscription_state SET provider_enabled=? WHERE source_id=?",
            (int(value), key),
        )
        return OK

    def refilter(self):
        x = self.one("SELECT * FROM rules_state")
        return dict(
            source="Встроенный синтетический набор",
            lastAttemptAt=x["last_attempt_at"],
            lastSuccessAt=x["last_success_at"],
            configuration="saved",
            runtime="applied" if x["last_success_at"] else "notApplied",
            lastError=x["last_error"],
            phases=dict(
                download="ok",
                validation="failed" if x["last_error"] else "ok",
                generation="skipped" if x["last_error"] else "ok",
                apply="skipped" if x["last_error"] else "ok",
                verify="skipped" if x["last_error"] else "ok",
            ),
        )

    def getRules(self):
        x = self.one("SELECT * FROM rules_state")
        groups = {}
        for r in self.rows("SELECT * FROM rules_metadata"):
            g = dict(
                source=r["source"],
                count=r["rule_count"],
                decision=r["decision"],
                configuration=r["configuration"],
                runtime=r["runtime"],
                objects=load(r["objects_json"]),
            )
            if r["group_key"] == "manual":
                g["objects"] = [
                    dict(
                        decision=line.split()[0],
                        target=line.split()[1],
                        reason="Ручное тестовое правило",
                    )
                    for line in self.rule_lines(x["raw_rules"])
                ]
                g["count"] = len(g["objects"])
                g["runtime"] = (
                    "applied" if x["raw_rules"] == x["runtime_rules"] else "notApplied"
                )
            groups[r["group_key"]] = g
        return dict(groups=groups, rawRules=x["raw_rules"], refilter=self.refilter())

    @staticmethod
    def rule_lines(text):
        return [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]

    def valid_rules(self, text):
        self.require(
            isinstance(text, str) and len(text) <= 32000,
            "Допустимый объём: до 32 000 символов.",
        )
        self.require(
            all(
                re.fullmatch(r"(?:DIRECT|VPN)\s+(?:[A-Za-z0-9-]+\.)+test", line)
                for line in self.rule_lines(text)
            ),
            "Формат стенда: DIRECT или VPN, затем вымышленный домен .test.",
        )

    def saveRawRules(self, text):
        self.valid_rules(text)
        self.sql("UPDATE rules_state SET raw_rules=?", (text,))
        return OK

    def applyRawRules(self, text):
        self.valid_rules(text)
        self.sql("UPDATE rules_state SET raw_rules=?,runtime_rules=?", (text, text))
        self.event("routing", "info", "Ручные правила применены только в тестовой БД.")
        return OK

    def startRefilterUpdate(self):
        out = self.enqueue("rules", {}, 1.7)
        self.sql("UPDATE rules_state SET last_attempt_at=?", (iso(),))
        return out

    def getRefilterOperation(self, key):
        return self.operation(key, ("rules",))

    def finalize_rules(self):
        error = (
            "Стенд имитировал ошибку валидации списка. Рабочие правила сохранены."
            if self.gate("rules")
            else None
        )
        if error:
            self.sql("UPDATE rules_state SET last_error=?", (error,))
        else:
            self.sql(
                "UPDATE rules_state SET last_success_at=?,last_error=NULL", (iso(),)
            )
        self.event(
            "routing",
            "error" if error else "info",
            error or "Синтетические списки Re-filter проверены и применены.",
        )
        details = self.refilter()
        return dict(
            state="failed" if error else "succeeded",
            error=error,
            refilter=details,
            phases=details["phases"],
        )

    def getEvents(self):
        return dict(
            revision=self.revision("events"),
            items=[
                dict(
                    id=str(x["event_id"]),
                    time=x["time"],
                    category=x["category"],
                    level=x["level"],
                    message=x["message"],
                )
                for x in self.rows(
                    "SELECT * FROM operational_logs ORDER BY time DESC,event_id DESC"
                )
            ],
        )

    def getHealth(self):
        w = self.one("SELECT * FROM watchdog_state")
        r = self.route()
        n = self.one(
            "SELECT count(*) FROM subscription_state WHERE data_state='failed'"
        )[0]
        known = self.one("SELECT count(*) FROM modules WHERE status='unavailable'")[0]
        rows = {}
        for key, state, count, summary in [
            ("database", "ok", 0, "SQLite: тестовая схема"),
            (
                "routing",
                "failed" if r["apply_state"] == "failed" else "ok",
                int(r["apply_state"] == "failed"),
                "Применённый тестовый режим: " + r["applied_mode"],
            ),
            ("vpn", "ok", 0, "Имитация; интерфейсы ОС не проверяются"),
            ("clients", "degraded" if n else "ok", n, "Недоступные источники подписок"),
            (
                "integrations",
                "degraded" if known else "ok",
                known,
                "Недоступные тестовые модули",
            ),
            ("vpnWatchdog", w["state"], 1, w["summary"]),
        ]:
            when = w["checked_at"] if key == "vpnWatchdog" else iso()
            rows[key] = dict(
                state=state,
                checkedAt=when,
                issueCount=count,
                warningCount=count if state == "degraded" else 0,
                summary=summary,
                issues=(
                    [
                        dict(
                            name=summary,
                            severity="error" if state == "failed" else "warning",
                            reason=(
                                r["error_message"]
                                if key == "routing"
                                else "Синтетическое состояние"
                            ),
                        )
                    ]
                    if count
                    else []
                ),
            )
        return dict(
            components=rows,
            technical={
                "environment": "synthetic-fixture",
                "networkTouched": False,
                "sqliteForeignKeyViolations": len(
                    self.rows("PRAGMA foreign_key_check")
                ),
            },
        )

    def runHealthCheck(self):
        self.sql("UPDATE watchdog_state SET checked_at=?", (iso(),))
        self.event("diagnostic", "info", "Состояние тестовых компонентов обновлено.")
        return self.getHealth()

    def getModules(self):
        fields = [
            dict(
                key="host",
                kind="host",
                label="Тестовый адрес (.test или TEST-NET)",
                required=True,
            ),
            dict(
                key="port",
                kind="integer",
                label="Порт (не используется для соединения)",
                min=1,
                max=65535,
                default=443,
                required=True,
            ),
        ]
        types = [
            dict(
                id="metrics",
                name="Экспорт метрик",
                canAdd=True,
                description="Имитация без сетевых соединений",
                fields=fields,
            ),
            dict(
                id="notifications",
                name="Уведомления",
                canAdd=True,
                description="Имитация без отправки сообщений",
                fields=fields,
            ),
        ]
        out = []
        for r in self.rows("SELECT * FROM modules ORDER BY module_id"):
            enabled = bool(r["enabled"])
            cfg = load(r["config_json"], {})
            check = load(r["last_check_json"])
            status = r["status"]
            feature = dict(
                id="delivery",
                name="Тестовая функция",
                status=(
                    "ok"
                    if status == "active"
                    else "failed" if status == "unavailable" else "skipped"
                ),
                inUse=status == "active" and r["config_state"] == "applied",
                checkAction=True,
            )
            out.append(
                dict(
                    id=r["module_id"],
                    typeId=r["type_id"],
                    name=r["name"],
                    status=status,
                    enabled=None if status == "unconfigured" else enabled,
                    connected=(
                        True if status == "active" else False if enabled else None
                    ),
                    available=(
                        True if status == "active" else False if enabled else None
                    ),
                    required=False,
                    configState=r["config_state"],
                    config=cfg,
                    lastCheck=check,
                    lastSuccessAt=(
                        check["checkedAt"] if check and check.get("available") else None
                    ),
                    disableImpact=(
                        ["Экспорт синтетических данных"] if status == "active" else []
                    ),
                    capabilities=[feature],
                    actions=dict(
                        edit=True,
                        enable=(
                            True
                            if cfg
                            else dict(
                                allowed=False, reason="Сохраните тестовую конфигурацию"
                            )
                        ),
                        disable=True,
                        remove=True,
                        check=True,
                        apply=(
                            True
                            if cfg
                            else dict(allowed=False, reason="Нет конфигурации")
                        ),
                    ),
                    issues=(
                        [
                            dict(
                                severity="warning",
                                title="Тестовое состояние",
                                message="Модуль отмечен недоступным",
                            )
                        ]
                        if status == "unavailable"
                        else []
                    ),
                )
            )
        return dict(types=types, items=out)

    def module(self, key):
        r = self.one("SELECT * FROM modules WHERE module_id=?", (key,))
        self.require(r, "Модуль не найден.")
        return r

    def runModuleAction(self, p):
        action = p.get("action")
        self.require(
            action
            in (
                "create",
                "edit",
                "enable",
                "disable",
                "apply",
                "check",
                "checkCapability",
                "remove",
            ),
            "Неизвестное действие модуля.",
        )
        if action != "create":
            m = self.module(p.get("moduleId"))
        if action == "create":
            self.require(
                p.get("typeId") in ("metrics", "notifications"),
                "Неизвестный тип модуля.",
            )
        cmd = {
            k: p[k]
            for k in ("action", "moduleId", "typeId", "name", "capabilityId")
            if k in p
        }
        if action in ("create", "edit"):
            cfg = p.get("config")
            port = cfg.get("port") if isinstance(cfg, dict) else None
            self.require(
                safe_name(p.get("name"))
                and isinstance(cfg, dict)
                and demo_host(cfg.get("host"))
                and type(port) is int
                and 1 <= port <= 65535,
                "Укажите имя, тестовый адрес .test/TEST-NET и порт от 1 до 65535.",
            )
            cmd["config"] = dict(host=cfg["host"], port=port)
        if action in ("enable", "apply"):
            self.require(
                bool(load(m["config_json"])), "Сначала сохраните конфигурацию."
            )
        if action == "checkCapability":
            self.require(p.get("capabilityId") == "delivery", "Неизвестная функция.")
        return self.enqueue("module", cmd, 0.9)

    def getModuleOperation(self, key):
        return self.operation(key, ("module",))

    def finalize_module(self, p):
        if self.gate("module"):
            msg = "Стенд отклонил операцию модуля."
            self.event("diagnostic", "error", msg)
            return failed(msg)
        action = p["action"]
        key = p.get("moduleId")
        if action == "create":
            key = new("mod")
            self.sql(
                "INSERT INTO modules VALUES(?,?,?,'disabled',0,'saved',?,NULL)",
                (key, p["typeId"], p["name"].strip(), js(p["config"])),
            )
        elif action == "edit":
            self.sql(
                "UPDATE modules SET name=?,config_json=?,config_state=CASE WHEN enabled THEN 'pending' ELSE 'saved' END,status=CASE WHEN status='unconfigured' THEN 'disabled' ELSE status END WHERE module_id=?",
                (p["name"].strip(), js(p["config"]), key),
            )
        elif action == "enable":
            self.sql(
                "UPDATE modules SET enabled=1,status='active',config_state='applied' WHERE module_id=?",
                (key,),
            )
        elif action == "disable":
            self.sql(
                "UPDATE modules SET enabled=0,status='disabled' WHERE module_id=?",
                (key,),
            )
        elif action == "apply":
            self.sql(
                "UPDATE modules SET config_state='applied' WHERE module_id=?", (key,)
            )
        elif action == "remove":
            self.sql("DELETE FROM modules WHERE module_id=?", (key,))
        else:
            m = self.module(key)
            ok = m["status"] == "active"
            result = dict(
                checkedAt=iso(),
                connected=ok,
                available=ok,
                features=[
                    dict(
                        id="delivery",
                        name="Тестовая функция",
                        status="ok" if ok else "failed",
                        message="Результат имитации",
                    )
                ],
            )
            self.sql(
                "UPDATE modules SET last_check_json=? WHERE module_id=?",
                (js(result), key),
            )
            self.event("diagnostic", "info", "Выполнена имитация проверки модуля.")
            return dict(state="succeeded", moduleId=key, check=result)
        self.bump("inventory")
        self.event("diagnostic", "info", "Тестовый модуль обновлён.")
        return dict(state="succeeded", moduleId=key)

    def getExternalConnectionTypes(self):
        return dict(
            types=[
                dict(
                    id="demo-peer",
                    name="Тестовый внешний узел",
                    description="Запись создаётся только в SQLite; подключение не устанавливается.",
                    canAdd=True,
                    fields=[
                        dict(
                            key="address",
                            kind="host",
                            label="Адрес (.test или TEST-NET)",
                            required=True,
                        )
                    ],
                )
            ]
        )

    def createExternalConnection(self, p):
        config = p.get("config")
        address = config.get("address") if isinstance(config, dict) else None
        self.require(
            p.get("typeId") == "demo-peer"
            and safe_name(p.get("name"))
            and demo_host(address),
            "Укажите имя и адрес из .test или TEST-NET.",
        )
        return self.enqueue(
            "external", dict(name=p["name"].strip(), address=address), 0.9
        )

    def getExternalConnectionOperation(self, key):
        return self.operation(key, ("external",))

    def finalize_external(self, p):
        key = new("link")
        self.sql(
            "INSERT INTO external_connections VALUES(?,'demo-peer',?,?,'ready',?,?)",
            (key, p["name"], p["address"], js(dict(address=p["address"])), iso()),
        )
        self.sql(
            "INSERT INTO external_connection_generated_state VALUES(?,'saved',?)",
            (key, iso()),
        )
        self.bump("inventory")
        self.event("diagnostic", "info", "Тестовое внешнее подключение сохранено.")
        return dict(state="succeeded", connectionId=key)

    def finalize_due(self):
        for j in self.rows(
            "SELECT job_id,kind FROM jobs WHERE state IN('queued','running') AND ready_at<=? ORDER BY ready_at",
            (time.time(),),
        ):
            self.operation(j["job_id"], (j["kind"],))


RPC_METHODS = {
    "getServerInventory": 0,
    "setServerSelection": 1,
    "setRoutingSettings": 1,
    "setServerAuto": 2,
    "checkServers": 1,
    "getServerOperation": 1,
    "getEgressIps": 0,
    "getInventory": 1,
    "updateInventoryDevice": 2,
    "getClientDetails": 1,
    "getClientTraffic": 2,
    "getTrafficReport": 1,
    "getSubscriptions": 0,
    "addSubscription": 1,
    "removeSubscription": 1,
    "refreshSubscriptions": 1,
    "applySubscriptionChanges": 1,
    "setVpnAutoSubscription": 1,
    "setSubscriptionSchedule": 2,
    "setSubscriptionProvider": 2,
    "getRules": 0,
    "saveRawRules": 1,
    "applyRawRules": 1,
    "startRefilterUpdate": 0,
    "getRefilterOperation": 1,
    "getEvents": 0,
    "getHealth": 0,
    "runHealthCheck": 0,
    "getModules": 0,
    "runModuleAction": 1,
    "getModuleOperation": 1,
    "getExternalConnectionTypes": 0,
    "createExternalConnection": 1,
    "getExternalConnectionOperation": 1,
    "setDemoFailure": 1,
    "getDemoState": 0,
}
