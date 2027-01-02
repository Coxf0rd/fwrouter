"""All aggregates derive from the same fixture_daily interval."""

from datetime import datetime, timedelta
from seed import CATEGORIES, iso


def totals(rx, tx):
    return dict(rxBytes=rx, txBytes=tx)


class Reports:
    def period(self, args):
        weeks = args.get("weeks")
        self.require(
            type(weeks) is int and 1 <= weeks <= 12, "Выберите от 1 до 12 недель."
        )
        end = datetime.fromisoformat(
            self.one("SELECT value FROM schema_meta WHERE key='report_end'")[0].replace(
                "Z", "+00:00"
            )
        )
        return weeks, end - timedelta(weeks=weeks), end

    def traffic(self, args, subject=None):
        weeks, start, end = self.period(args)
        lo, hi = start.date().isoformat(), end.date().isoformat()
        where = "day>=? AND day<?" + (" AND subject_id=?" if subject else "")
        vals = (lo, hi, subject) if subject else (lo, hi)
        rows = self.rows("SELECT * FROM fixture_traffic_daily WHERE " + where, vals)
        result = {"period": dict(weeks=weeks, startAt=iso(start), endAt=iso(end))}
        if rows:
            per_day = {}
            per_subject = {}
            per_route = {}

            def add(mapping, key, rx, tx):
                a, b = mapping.get(key, (0, 0))
                mapping[key] = (a + rx, b + tx)

            for r in rows:
                for m, k in [
                    (per_day, r["day"]),
                    (per_subject, r["subject_id"]),
                    (per_route, r["route"].lower()),
                ]:
                    add(m, k, r["rx_bytes"], r["tx_bytes"])
            result.update(
                totals=totals(
                    sum(r["rx_bytes"] for r in rows), sum(r["tx_bytes"] for r in rows)
                ),
                routes={k: totals(*v) for k, v in per_route.items()},
            )
            step = timedelta(days=1 if weeks <= 4 else 7)
            day = start
            result["buckets"] = []
            while day < end:
                days = [
                    (day + timedelta(days=i)).date().isoformat()
                    for i in range(step.days)
                ]
                # The synthetic ledger is exhaustive for the interval. An unrecorded day is inactive for a tracked object.
                buckets = [per_day.get(d, (0, 0)) for d in days]
                result["buckets"].append(
                    dict(
                        startAt=iso(day),
                        endAt=iso(day + step),
                        rxBytes=sum(x[0] for x in buckets),
                        txBytes=sum(x[1] for x in buckets),
                    )
                )
                day += step
            if subject:
                result.update(
                    peak=dict(
                        bytes=max(a + b for a, b in per_day.values()),
                        durationSeconds=86400,
                    ),
                    lastTrafficAt=self.one(
                        "SELECT max(recorded_at) FROM traffic_counter_snapshots WHERE subject_id=? AND recorded_at>=? AND recorded_at<?",
                        (subject, iso(start), iso(end)),
                    )[0],
                )
            else:
                subjects = {
                    r["subject_id"]: r for r in self.rows("SELECT * FROM subjects")
                }
                categories = {}
                devices = []
                labels = {
                    "lan": "LAN",
                    "services": "Контейнеры",
                    "external": "Внешние клиенты",
                    "network": "Сетевые источники",
                    "host": "Система",
                }
                for k, (a, b) in per_subject.items():
                    r = subjects[k]
                    add(categories, CATEGORIES[r["subject_type"]], a, b)
                    devices.append(
                        dict(name=r["alias"] or r["display_name"], **totals(a, b))
                    )
                result.update(
                    activeClients=len(per_subject),
                    devices=devices,
                    categories=[
                        dict(name=labels[k], **totals(*v))
                        for k, v in categories.items()
                    ],
                )
        else:
            result["empty"] = True
        if subject:
            result["clientId"] = subject
            has_dns = self.one(
                "SELECT 1 FROM fixture_dns_daily WHERE subject_id=? LIMIT 1", (subject,)
            )
            if has_dns:
                dns = self.rows(
                    "SELECT domain,sum(queries) AS queries,max(last_seen_at) AS observed,CASE WHEN count(*)=count(attributed_bytes) THEN sum(attributed_bytes) END AS bytes FROM fixture_dns_daily WHERE subject_id=? AND day>=? AND day<? GROUP BY domain",
                    (subject, lo, hi),
                )
                result["dns"] = dict(
                    items=[
                        dict(
                            domain=r["domain"],
                            queries=r["queries"],
                            lastSeenAt=r["observed"],
                            trafficBytes=r["bytes"],
                        )
                        for r in dns
                    ]
                )
                if any(r["bytes"] is not None for r in dns):
                    result["dns"]["trafficAttribution"] = "measured"
        return result

    def getTrafficReport(self, args):
        return self.traffic(args)

    def getClientTraffic(self, subject, args):
        self.subject(subject)
        return self.traffic(args, subject)
