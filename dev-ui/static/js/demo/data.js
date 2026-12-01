export const modes = {
  DIRECT: [
    "Прямой режим",
    "Direct mode",
    "Весь пользовательский трафик идёт напрямую.",
    "All user traffic is routed directly.",
  ],
  SELECTIVE: [
    "Выборочный режим",
    "Selective mode",
    "Трафик направляется напрямую или через VPN по правилам.",
    "Rules determine which traffic goes directly or through the VPN.",
  ],
  VPN: [
    "Режим VPN",
    "VPN mode",
    "Весь пользовательский трафик идёт через VPN.",
    "All user traffic is routed through the VPN.",
  ],
};
export const servers = [
  ["Frankfurt-01", "de", "Германия", "Germany", 24],
  ["Amsterdam-02", "nl", "Нидерланды", "Netherlands", 36],
  ["Helsinki-01", "fi", "Финляндия", "Finland", 48],
  ["Paris-03", "fr", "Франция", "France", 63],
];
export const cats = {
  lan: "monitor",
  network: "route",
  external: "globe",
  services: "box",
  host: "server",
  connections: "layers",
  all: "layers",
};
export const shortCats = {
  lan: ["LAN", "LAN"],
  network: ["Сети", "Networks"],
  external: ["Внешние", "External"],
  services: ["Сервисы", "Services"],
  host: ["Система", "System"],
  connections: ["Подключения", "Connections"],
  all: ["Все", "All"],
};
export const clients = [
  ["MacBook Pro", "192.168.1.104", "lan", "VPN", "monitor"],
  ["iPhone 15", "192.168.1.108", "lan", "AUTO", "phone"],
  ["Desk-PC", "192.168.1.112", "lan", "DIRECT", "monitor"],
  ["Apple TV", "192.168.1.117", "lan", "VPN", "tv"],
  ["Guest laptop", "192.168.1.125", "lan", "AUTO", "monitor", true],
  ["Guest subnet", "192.168.10.0/24", "network", "DIRECT", "route"],
  ["IoT subnet", "192.168.20.0/24", "network", "DIRECT", "route"],
  ["Remote Laptop", "10.8.0.2", "external", "VPN", "globe"],
  ["Mobile client", "10.8.0.3", "external", "AUTO", "phone"],
  ["DNS Resolver", "172.18.0.4", "services", "DIRECT", "box"],
  ["Media server", "172.18.0.8", "services", "VPN", "box"],
  ["FWRouter", "192.168.1.1", "host", "DIRECT", "server"],
  ["WAN uplink", "eth0", "host", "DIRECT", "route"],
  ["WireGuard tunnel", "wg0", "connections", "VPN", "layers"],
];
export const initialEvents = [
  [
    "10:42:18",
    "routing",
    "info",
    "Применён выборочный режим",
    "Selective mode applied",
  ],
  [
    "10:41:06",
    "server",
    "info",
    "Выбран сервер Frankfurt-01",
    "Frankfurt-01 selected",
  ],
  [
    "10:39:51",
    "watchdog",
    "warning",
    "Задержка Paris-03 выше порога",
    "Paris-03 latency above threshold",
  ],
  [
    "10:35:12",
    "host",
    "info",
    "Инвентарь устройств загружен",
    "Device inventory loaded",
  ],
  [
    "10:30:04",
    "diagnostic",
    "info",
    "Демо-проверка завершена",
    "Demo check completed",
  ],
];
export const egressSample = { direct: "198.51.100.24", vpn: "203.0.113.48" };

// Illustrative seven-day counters, never used when an API adapter is configured.
const MiB = 1024 ** 2;
export const demoWeeklyTraffic = Object.fromEntries(
  Object.entries({
    "MacBook Pro": [4840, 276],
    "iPhone 15": [1380, 193],
    "Desk-PC": [16201, 514],
    "Apple TV": [6702, 62],
    "Guest laptop": [214, 36],
    "Guest subnet": [2160, 129],
    "IoT subnet": [80, 43],
    "Remote Laptop": [1420, 256],
    "Mobile client": [720, 92],
    "DNS Resolver": [372, 214],
    "Media server": [7160, 620],
    "WAN uplink": [21200, 1750],
    "WireGuard tunnel": [3250, 290],
    FWRouter: [65, 43],
  }).map(([name, [ingress, egress]]) => [
    name,
    { ingressBytes: ingress * MiB, egressBytes: egress * MiB },
  ]),
);
