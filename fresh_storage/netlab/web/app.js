const $ = (id) => document.getElementById(id),
  token = document.querySelector('meta[name="lab-token"]').content;
let state = { devices: [], events: [], transfers: [] },
  selected = null,
  revision = "",
  editing = false,
  busy = false;
const bytes = (n) =>
  n >= 2 ** 30
    ? (n / 2 ** 30).toFixed(1) + " ГиБ"
    : n >= 2 ** 20
      ? (n / 2 ** 20).toFixed(1) + " МиБ"
      : n >= 1024
        ? (n / 1024).toFixed(1) + " КиБ"
        : (n || 0) + " Б";
const names = new Map();
async function api(path, body) {
  const r = await fetch("/api/" + path, {
    method: body ? "POST" : "GET",
    headers: body
      ? { "Content-Type": "application/json", "X-Lab-Token": token }
      : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await r.json();
  if (!r.ok)
    throw Error(
      typeof data.detail === "string" ? data.detail : "Проверь параметры",
    );
  return data;
}
function notice(text) {
  $("notice").textContent = text || "";
}
function action(fn) {
  return async () => {
    try {
      await fn();
      notice("");
    } catch (e) {
      notice(e.message);
    }
  };
}
const conn = (d) => d?.zrok || d?.mesh;
const online = (d) =>
  d.powered !== false &&
  d.alive !== false &&
  !!conn(d) &&
  (d.role === "relay" || conn(d)?.relays?.length > 0);
function pick(id) {
  selected = id;
  editing = false;
  draw();
  inspect();
}
const positions = new Map(),
  boxes = [
    { id: "home-a", x: 20, y: 20 },
    { id: "home-b", x: 580, y: 20 },
    { id: "mobile", x: 20, y: 420 },
    { id: "office", x: 580, y: 420 },
  ];
const NS = "http://www.w3.org/2000/svg";
function svg(tag, attrs = {}, text) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  if (text !== undefined) el.textContent = text;
  return el;
}
function line(parent, points, cls) {
  parent.append(svg("path", { d: points, class: cls }));
}
function draw() {
  const root = $("topology");
  root.replaceChildren();
  positions.clear();
  for (const b of boxes) {
    const n = (state.networks || []).find((n) => n.id === b.id);
    if (!n) continue;
    root.append(
      svg("rect", {
        x: b.x,
        y: b.y,
        width: 500,
        height: 260,
        class: "network-rect " + b.id,
      }),
    );
    root.append(
      svg("text", { x: b.x + 20, y: b.y + 28, class: "net-label" }, n.name),
    );
    root.append(
      svg(
        "text",
        { x: b.x + 20, y: b.y + 46, class: "net-sub" },
        n.subnet + ".0/24",
      ),
    );
    root.append(
      svg(
        "text",
        { x: b.x + 480, y: b.y + 28, class: "net-badge", "text-anchor": "end" },
        n.kind,
      ),
    );
    const nodes = state.devices.filter((d) => d.network === b.id),
      cols = 4;
    nodes.forEach((d, i) =>
      positions.set(d.id, {
        x: b.x + 65 + (i % cols) * 118,
        y: b.y + 72 + Math.floor(i / cols) * 46,
      }),
    );
    const gx = b.id === "home-a" || b.id === "mobile" ? b.x + 410 : b.x + 90,
      gy = b.y === 20 ? b.y + 255 : b.y + 5;
    line(root, `M${gx} ${gy} L${gx} 350 L550 350`, "wan-line");
    root.append(
      svg("rect", {
        x: gx - 45,
        y: gy - 10,
        width: 90,
        height: 20,
        class: "router",
      }),
    );
    root.append(
      svg(
        "text",
        { x: gx, y: gy + 4, class: "router-label" },
        n.id === "mobile" ? "NAT × 2" : "Маршрутизатор",
      ),
    );
  }
  root.append(
    svg("rect", { x: 290, y: 293, width: 520, height: 95, class: "wan-chip" }),
  );
  root.append(
    svg(
      "text",
      { x: 550, y: 312, "text-anchor": "middle", class: "wan-label" },
      "ВИРТУАЛЬНЫЙ ИНТЕРНЕТ · 198.18.0.0/24",
    ),
  );
  positions.set("relay-a", { x: 430, y: 350 });
  positions.set("relay-b", { x: 670, y: 350 });
  const current = state.devices.find((d) => d.id === selected),
    owner = state.devices.find((d) => d.role === "owner");
  if (current) {
    const a = positions.get(current.id);
    for (const id of conn(current)?.relays || []) {
      const d = state.devices.find((d) => d.mesh_id === id),
        b = d && positions.get(d.id),
        gatewayId = conn(current)?.routes?.[id]?.gateway,
        gateway = state.devices.find((d) => d.mesh_id === gatewayId),
        g = gateway && positions.get(gateway.id);
      if (a && b && g) {
        line(root, `M${a.x} ${a.y} Q${g.x} ${a.y} ${g.x} ${g.y} Q${b.x} ${g.y} ${b.x} ${b.y}`, "route-line");
      } else if (a && b)
        line(
          root,
          `M${a.x} ${a.y} C${a.x} 350 ${b.x} ${a.y} ${b.x} ${b.y}`,
          "route-line",
        );
    }
    if (current.job?.phase === "downloading") {
      const relay = state.devices.find((d) => d.mesh_id === current.job.route),
        incoming = conn(current)?.routes?.[current.job.route]?.gateway,
        outgoing = conn(relay)?.forwarding?.[owner?.mesh_id]?.gateway,
        ids = [current.id,
          state.devices.find((d) => d.mesh_id === incoming)?.id,
          relay?.id,
          state.devices.find((d) => d.mesh_id === outgoing)?.id,
          owner?.id].filter(Boolean),
        points = ids.map((id) => positions.get(id)).filter(Boolean);
      for (let i = 1; i < points.length; i++) {
        const from = points[i-1], to = points[i];
        line(root, `M${from.x} ${from.y} Q${to.x} ${from.y} ${to.x} ${to.y}`, "active-flow");
      }
    }
  }
  for (const d of state.devices) {
    const p = positions.get(d.id);
    if (!p) continue;
    const g = svg("g", {
      class:
        "device " +
        (online(d) ? "online " : "") +
        (d.powered === false ? "down " : "") +
        (d.role === "relay" ? "relay " : "") +
        (selected === d.id ? "selected" : ""),
      transform: `translate(${p.x},${p.y})`,
      tabindex: 0,
      role: "button",
      "aria-label": d.name + " " + d.ip,
    });
    g.append(
      svg("rect", {
        x: -18,
        y: -15,
        width: 36,
        height: 30,
        rx: 7,
        class: "body",
      }),
    );
    if (d.kind === "Android") {
      g.append(
        svg("rect", {
          x: -6,
          y: -10,
          width: 12,
          height: 20,
          rx: 2,
          class: "device-symbol",
        }),
      );
    } else {
      g.append(
        svg("path", {
          d:
            d.role === "relay"
              ? "M-10 0H10 M0 -8V8 M-8 -6L-11 0L-8 6 M8 -6L11 0L8 6"
              : "M-10 -7H10V5H-10Z M-5 10H5 M0 5V10",
          class: "device-symbol",
        }),
      );
    }
    g.append(svg("circle", { cx: 15, cy: -12, r: 3, class: "node-dot" }));
    g.append(
      svg(
        "text",
        {
          x: 0,
          y: d.role === "relay" ? 30 : 29,
          class: d.role === "relay" ? "relay-label" : "device-name",
        },
        d.role === "owner" ? "Владелец" : d.name,
      ),
    );
    g.addEventListener("click", () => pick(d.id));
    g.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        pick(d.id);
      }
    });
    root.append(g);
  }
}
function detail(label, value) {
  const row = document.createElement("div"),
    dt = document.createElement("dt"),
    dd = document.createElement("dd");
  dt.textContent = label;
  dd.textContent = value;
  row.append(dt, dd);
  return row;
}
function inspect() {
  const d = state.devices.find((d) => d.id === selected);
  $("details").replaceChildren();
  for (const id of ["audit", "toggle", "apply"])
    $(id).disabled = !d || !state.running;
  $("transfer").disabled =
    !d || d.role !== "client" || !state.running || !d.powered;
  if (!d) return;
  $("device-name").textContent = d.name;
  $("device-description").textContent =
    d.role === "relay"
      ? "Доступный посредник в виртуальном WAN"
      : d.role === "owner"
        ? "Cloud Storage · файлы только здесь"
        : d.kind + " · сетевой агент Linux";
  $("device-status").textContent =
    d.powered === false
      ? "Интерфейс выключен"
      : online(d)
        ? "Подключён"
        : "Переподключение";
  $("device-status").className = "status-pill" + (online(d) ? "" : " off");
  $("toggle").textContent =
    d.powered === false ? "Включить интерфейс" : "Выключить интерфейс";
  const pairs = [
    ["IPv4", d.ip],
    ["Сеть", d.network],
    ["Уровней NAT", d.nat_depth],
    ["Network namespace", d.netns || "создаётся"],
    ["Транспорт", conn(d)?.protocol || "Сеть участников SSH"],
    ["Связей с посредниками", conn(d)?.relays?.length || 0],
    ["Вступление в сеть", conn(d)?.enrollment || "Начальный узел"],
    ...(d.zrok ? [["API", d.zrok.api], ["Среда zrok", d.zrok.environment_id || "Узел инфраструктуры"], ["Публикация", d.role === "owner" ? (d.zrok.publication_ready ? "Готова" : "Ожидание") : "HTTPS-клиент"]] : [
      ["Помощь другим", bytes(conn(d)?.relay_bytes_today)],
      ["Помощников через начальный узел", Object.values(conn(d)?.routes || {}).filter((r) => r.kind === "via_gateway").length],
    ]),
    [
      "RTT",
      d.rtt_ms === null || d.rtt_ms === undefined ? "—" : d.rtt_ms + " мс",
    ],
    [
      "Принято / отправлено",
      bytes(d.traffic?.rx) + " / " + bytes(d.traffic?.tx),
    ],
    ["Переподключений", conn(d)?.reconnects || 0],
  ];
  for (const [l, v] of pairs) $("details").append(detail(l, String(v)));
  if (!editing) {
    $("delay").value = d.delay;
    $("loss").value = d.loss || 0;
    $("rate").value = d.rate;
  }
  $("job-box").hidden = !d.job;
  if (d.job) {
    const j = d.job;
    $("job-title").textContent =
      {
        prepare: "Создание файла",
        connecting: "Поиск маршрута",
        downloading: "Получение файла",
        reconnecting: "Восстановление связи",
        complete: "SHA-256 совпал",
        failed: "Ошибка передачи",
      }[j.phase] || j.phase;
    $("job-progress").value = j.total ? j.bytes / j.total : 0;
    $("job-meta").textContent =
      bytes(j.bytes) +
      " / " +
      bytes(j.total) +
      (j.speed ? " · " + bytes(j.speed) + "/с" : "") +
      (j.retries ? " · повторов " + j.retries : "");
  }
  $("audit-results").replaceChildren();
  if (d.audit) {
    for (const [key, label] of [
      ["owner_direct", "Прямой доступ к владельцу"],
      ["relay_a", d.zrok ? "Наш HTTPS :443" : "Посредник A :2222"],
      ["relay_b", d.zrok ? "Наш OpenZiti :3022" : "Посредник B :2222"],
      ["ordinary_port", "Обычный порт :8080"],
    ]) {
      const r = d.audit[key];
      if (!r) continue;
      const el = document.createElement("div");
      el.textContent = label + ": " + (r.reachable ? "доступен" : "недоступен");
      el.className = r.reachable ? "pass" : "blocked";
      $("audit-results").append(el);
    }
  }
}
function render() {
  const running = state.running,
    building = state.phase === "building",
    stopping = state.phase === "stopping";
  if (running) $("device-count").value = String(state.devices.length - 2);
  if (running || building) $("transport").value = state.transport || "mesh";
  const selfhost = $("transport").value === "selfhost-zrok";
  $("transport-note").textContent = selfhost ? "Собственные API, OpenZiti и шлюз. Без NetFoundry; без тарифного лимита." : "Встроенная сеть участников Cloud Storage.";
  $("topology-note").textContent = selfhost ? "Плюс наш zrok2 и клиент виртуального WAN" : "Плюс 2 независимых посредника";
  $("transport").disabled = running || building || stopping;
  $("restart-gateway").hidden = !selfhost;
  $("restart-gateway").disabled = !running;
  $("empty").hidden = running || building;
  $("building").hidden = !building;
  $("building-text").textContent = state.message || "Создаю сети…";
  $("build-progress").value = state.progress || 0;
  $("run-badge").textContent = building
    ? "СОЗДАЁТСЯ"
    : stopping
      ? "ЗАВЕРШАЕТСЯ"
      : running
        ? "РАБОТАЕТ"
        : "ОСТАНОВЛЕНА";
  $("start").disabled = running || building || stopping || busy;
  $("stop").disabled = (!running && !building) || busy;
  $("device-count").disabled = running || building;
  $("batch").disabled = !running;
  $("fail-relay").disabled = !running;
  const selectedDevice = state.devices.find((d) => d.id === selected),
    failed = state.devices.find(
      (d) => d.role === "relay" && d.powered === false,
    ),
    active = state.devices.find(
      (d) => d.mesh_id === selectedDevice?.job?.route,
    ),
    relayTarget =
      failed || active || state.devices.find((d) => d.id === "relay-a");
  $("fail-relay").dataset.target = relayTarget?.id || "relay-a";
  $("fail-relay").textContent =
    (relayTarget?.powered === false ? "Включить " : "Отключить ") +
    (relayTarget?.name.toLowerCase() || "посредник A");
  $("metric-devices").textContent = state.devices.length || "—";
  $("metric-online").textContent = state.devices.length
    ? state.devices.filter(online).length + " подключены"
    : "ожидают запуска";
  $("metric-isolation").textContent =
    state.isolation?.unique_device_netns || "—";
  const received =
    state.transfers.reduce((s, t) => s + (t.bytes || 0), 0) +
    state.devices.reduce(
      (s, d) => s + (d.job?.phase === "downloading" ? d.job.bytes : 0),
      0,
    );
  $("metric-bytes").textContent = bytes(received);
  $("metric-hashes").textContent =
    state.transfers.filter((t) => t.ok).length + " проверок SHA-256";
  if (!selected && running)
    selected =
      state.devices.find((d) => d.network === "mobile")?.id ||
      state.devices[0]?.id;
  for (const d of state.devices) names.set(d.mesh_id, d.name);
  draw();
  inspect();
  const eventRev = JSON.stringify([
    state.events.length,
    state.events.at(-1)?.time,
    state.transfers.length,
  ]);
  if (revision !== eventRev) {
    revision = eventRev;
    $("events").replaceChildren();
    for (const ev of [...state.events].reverse().slice(0, 30)) {
      const row = document.createElement("div");
      row.className = "event";
      const t = document.createElement("time");
      t.textContent = new Date(ev.time * 1000).toLocaleTimeString("ru-RU");
      const text = document.createElement("span");
      text.textContent = ev.message;
      row.append(t, text);
      $("events").append(row);
    }
    $("results").replaceChildren();
    for (const r of [...state.transfers].reverse().slice(0, 20)) {
      const el = document.createElement("div");
      el.className = "result" + (r.ok ? "" : " error");
      const title = document.createElement("strong");
      title.textContent =
        (state.devices.find((d) => d.id === r.device)?.name || r.device) +
        " · " +
        (r.ok ? "SHA-256 ✓" : "ошибка");
      const sub = document.createElement("span");
      sub.textContent =
        bytes(r.bytes) + " · " + r.seconds + " с · повторов " + r.retries;
      el.append(title, sub);
      $("results").append(el);
    }
  }
  $("footer-info").textContent =
    (state.distro || "WSL2") +
    " · " +
    (state.isolation
      ? state.isolation.unique_device_netns +
        " отдельных netns · 5 маршрутизаторов"
      : "network namespaces · veth · iptables · netem");
  if (state.error) notice(state.error);
}
$("start").onclick = action(async () => {
  busy = true;
  render();
  try {
    state = await api("start", { devices: Number($("device-count").value), transport: $("transport").value });
    selected = null;
    revision = "";
  } finally {
    busy = false;
    render();
  }
});
$("stop").onclick = action(async () => {
  busy = true;
  render();
  try {
    state = await api("stop", {});
  } finally {
    busy = false;
    render();
  }
});
for (const id of ["delay", "loss", "rate"])
  $(id).addEventListener("input", () => {
    editing = true;
  });
$("transfer").onclick = action(() =>
  api("action", {
    action: "transfer",
    device: selected,
    mib: Number($("file-size").value),
  }),
);
$("batch").onclick = action(() =>
  api("action", { action: "batch", mib: Number($("file-size").value) }),
);
$("fail-relay").onclick = action(() => {
  const id = $("fail-relay").dataset.target;
  return api("action", {
    action: "toggle",
    device: id,
    down: state.devices.find((d) => d.id === id)?.powered !== false,
  });
});
$("toggle").onclick = action(() =>
  api("action", {
    action: "toggle",
    device: selected,
    down: state.devices.find((d) => d.id === selected)?.powered !== false,
  }),
);
$("audit").onclick = action(() =>
  api("action", { action: "audit", device: selected }),
);
$("transport").onchange = render;
$("restart-gateway").onclick = action(() => api("action", {action:"restart-gateway"}));
$("apply").onclick = action(async () => {
  await api("action", {
    action: "shape",
    device: selected,
    delay: Number($("delay").value),
    loss: Number($("loss").value),
    rate: Number($("rate").value),
  });
  editing = false;
});
async function poll() {
  try {
    state = await api("state");
    state.devices ??= [];
    state.events ??= [];
    state.transfers ??= [];
    render();
  } catch (e) {
    notice("Нет связи с панелью: " + e.message);
  }
  setTimeout(poll, 700);
}
api("environment")
  .then((e) => {
    $("environment").textContent =
      (e.distro ? e.distro + " · " : "") + e.message;
    if (!e.ready) notice(e.message);
  })
  .catch((e) => notice(e.message));
poll();
