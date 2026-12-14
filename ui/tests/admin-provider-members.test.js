const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
global.window = global;
global.document = {
  documentElement: { dataset: { locale: "en" }, lang: "en", style: { setProperty: () => {} } },
  addEventListener: () => {},
  dispatchEvent: () => true,
  querySelectorAll: () => [],
};
global.FwrouterUI = {
  escapeHtml(value) {
    return String(value || "").replace(/[&<>"']/g, (char) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[char]));
  },
  countryCodeToFlagEmoji: (code) => String(code || "").toUpperCase(),
  flagEmojiToCountryCode: () => "",
  stripLeadingFlagEmoji: (value) => String(value || ""),
};
vm.runInThisContext(fs.readFileSync(path.join(root, "static/js/fwrouter-user-servers.js"), "utf8"));
vm.runInThisContext(fs.readFileSync(path.join(root, "static/js/fwrouter-i18n.js"), "utf8"));
vm.runInThisContext(fs.readFileSync(path.join(root, "static/js/fwrouter-admin-autolist.js"), "utf8"));

const members = [
  {
    member_id: "sub:runtime-hash-a", provider_member_id: "secret-looking-provider-id-101",
    provider_source_ref: "src:" + "a".repeat(64), provider_protocol: "hysteria2",
    provider_binding_revision: 8, location_id: "us", location_label: "United States",
    provider_member_ordinal: 1, is_provider_member: true, is_provider_current: true,
    is_provider_applied: false, is_effective_active: false, auto_enabled: true, priority: 2,
    provider_advertised: false, is_active: true, status: "unknown", latency_ms: null,
  },
  {
    member_id: "sub:runtime-hash-b", provider_member_id: "provider-id-202",
    provider_source_ref: "src:" + "a".repeat(64), provider_protocol: "hysteria2",
    provider_binding_revision: 8, location_id: "us", location_label: "United States",
    provider_member_ordinal: 2, is_provider_member: true, is_provider_current: false,
    is_provider_applied: true, is_effective_active: true, auto_enabled: false, priority: -1,
    is_active: true, status: "healthy", latency_ms: 91,
  },
];

let html = global.FwrouterAdminAutolist.renderTopologyMembersHtml(members, false);
assert.match(html, /United States/);
assert.match(html, /Current/);
assert.match(html, /Applied/);
assert.match(html, /Runtime effective/);
assert.match(html, /Auto select/);
assert.match(html, /data-provider-switch/);
assert.match(html, /data-provider-auto/);
assert.match(html, /data-provider-priority/);
assert.match(html, /No data/);
assert.match(html, /91 ms/);
assert.ok(html.indexOf("Provider server 1") < html.indexOf("secret-looking-provider-id-101"));
assert.match(html, /Provider server 1<small class="admin-provider-member-id">secret-looking-provider-id-101<\/small>/);
assert.match(html, /data-provider-location="us"/);
assert.match(html, /data-provider-protocol="hysteria2"/);

// A -> B, then the provider advertises A again alongside a new C.
const render = (items) => global.FwrouterAdminAutolist.renderTopologyMembersHtml(items, false);
const a = { ...members[0], provider_member_id: "101", location_id: "6",
  is_provider_current: false, provider_advertised: true, is_active: false };
const b = { ...members[1], provider_member_id: "202", location_id: "6",
  is_provider_current: true, provider_advertised: false };
const c = { ...a, member_id: "sub:runtime-hash-c", provider_member_id: "303",
  provider_member_ordinal: 3, is_active: true };
const rows = render([a, b, c]).match(/<div class="admin-provider-member-row [\s\S]*?<\/div>/g);
assert.strictEqual(rows.length, 3);
for (const id of ["101", "303"]) {
  const row = rows.find((item) => item.includes(`data-provider-member="${id}"`));
  assert.ok(row);
  const scope = `data-provider-source="${a.provider_source_ref}" data-provider-member="${id}" data-provider-location="6" data-provider-protocol="hysteria2" data-provider-revision="8"`;
  const controls = row.match(/<(?:input|button) [^>]*>/g);
  assert.strictEqual(controls.length, 3);
  for (const control of controls) assert.ok(control.includes(scope), control);
  assert.match(row, /<input [^>]*checked[^>]*data-provider-auto/);
  assert.match(row, /<input [^>]*value="2"[^>]*data-provider-priority/);
  assert.match(row, /<button [^>]*data-provider-switch/);
  assert.match(row, /No data/);
  assert.doesNotMatch(row, /disabled|admin-provider-badge|\d+ ms/);
}
const current = rows.find((row) => row.includes('data-provider-member="202"'));
assert.match(current, /<button [^>]*disabled[^>]*data-provider-switch/);
assert.match(current, /Runtime effective/);
assert.match(render([
  { ...a, provider_advertised: false }, { ...a, provider_advertised: "true" },
  { ...a, is_provider_member: false }, { ...a, is_provider_member: "true" },
  { member_id: "ordinary-history", is_active: false },
]), /admin-server-members__empty/);

const other = { ...a, member_id: "sub:other-source", provider_source_ref: "src:" + "b".repeat(64) };
const groups = render([a, other]).match(/<section class="admin-provider-location"[\s\S]*?<\/section>/g);
assert.strictEqual(groups.length, 2);
for (const member of [a, other]) {
  const source = `data-provider-source="${member.provider_source_ref}"`;
  assert.strictEqual(groups.filter((group) => group.includes(source)).length, 1);
}

global.FwrouterI18n.setLocale("ru");
html = global.FwrouterAdminAutolist.renderTopologyMembersHtml([members[0]], false);
assert.match(html, /United States/);
assert.match(html, /Текущий/);
assert.match(html, /Автовыбор/);
assert.match(html, /Нет данных/);

console.log("Admin provider member presentation passed");

const adminSource = fs.readFileSync(path.join(root, 'static/js/admin.js'), 'utf8');
const actionSource = adminSource.match(/async function submitProviderMemberAction\(control, action, values\) \{[\s\S]*?\n  \}/)?.[0];
assert.ok(actionSource);

async function testTopologyReadOwnership() {
  const loader = adminSource.match(/const topologyMemberReads = new WeakMap\(\);[\s\S]*?function toggleTopologyMembers\([\s\S]*?\n  \}/)?.[0];
  assert.ok(loader);
  function panel() {
    const classes = new Set();
    return {
      hidden: true, innerHTML: "",
      get textContent() { return this.innerHTML.replace(/<[^>]*>/g, ""); },
      set textContent(value) { this.innerHTML = global.FwrouterUI.escapeHtml(value); },
      classList: { add: name => classes.add(name), remove: name => classes.delete(name) },
      get loading() { return classes.has("is-loading"); },
    };
  }
  const main = panel(), neighbor = panel();
  const panels = new Map([
    ['[data-topology-members="provider:main"]', main],
    ['[data-topology-members="provider:neighbor"]', neighbor],
  ]);
  const requests = [];
  const context = vm.createContext({
    window: global, document: { querySelector: key => panels.get(key) }, CSS: { escape: String },
    expandedTopologyServerIds: new Set(), manualCheckPending: false,
    t: global.FwrouterI18n.t, escapeHtml: global.FwrouterUI.escapeHtml, actionMessage: error => error.message,
    fetchApiV2(url) {
      const request = Promise.withResolvers();
      requests.push({ ...request, url });
      return request.promise;
    },
  });
  vm.runInContext(loader, context);
  // Capture the real loader's completion even though the click handler returns nothing.
  const load = context.loadTopologyMembers;
  context.loadTopologyMembers = (...args) => {
    const done = load(...args);
    requests.at(-1).done = done;
    return done;
  };
  function open(id = "provider:main") {
    const target = panels.get('[data-topology-members="' + id + '"]');
    if (!target.hidden) context.toggleTopologyMembers(id);
    context.toggleTopologyMembers(id);
    assert.ok(!target.hidden && target.loading);
    assert.strictEqual(requests.length, 1);
    const request = requests.shift();
    assert.strictEqual(typeof request.done.then, "function");
    assert.strictEqual(request.url, "/servers/" + encodeURIComponent(id) + "/members");
    return request;
  }

  for (const lateError of [false, true]) {
    const old = open(), fresh = open();
    fresh.resolve({ topology: { members: [a, b, c] } });
    await fresh.done;
    assert.strictEqual(main.innerHTML, render([a, b, c]));
    const text = main.textContent;
    if (lateError) old.reject(new Error("obsolete"));
    else old.resolve({ topology: { members: [b] } });
    await old.done;
    assert.strictEqual(main.innerHTML, render([a, b, c]));
    assert.strictEqual(main.textContent, text);
    assert.ok(!main.loading);
  }

  const stale = open(), pending = open(), adjacent = open("provider:neighbor");
  stale.resolve({ topology: { members: [b] } });
  await stale.done;
  assert.ok(main.loading && neighbor.loading);
  assert.match(main.innerHTML, /ping-spinner/);
  adjacent.resolve({ topology: { members: [other] } });
  await adjacent.done;
  assert.strictEqual(neighbor.innerHTML, render([other]));
  assert.ok(main.loading && !neighbor.loading);
  pending.reject(new Error("current failure"));
  await pending.done;
  assert.match(main.textContent, /current failure/);
  assert.ok(!main.loading);
  assert.strictEqual(neighbor.innerHTML, render([other]));

  const closed = open();
  context.toggleTopologyMembers("provider:main");
  assert.ok(main.hidden && !main.loading);
  const hiddenHtml = main.innerHTML;
  closed.resolve({ topology: { members: [b] } });
  await closed.done;
  assert.ok(main.hidden && !main.loading);
  assert.strictEqual(main.innerHTML, hiddenHtml);
}

(async () => {
  await testTopologyReadOwnership();
  const requests=[], refreshed=[];
  const target={dataset:{topologyMembers:'provider:logical'},querySelector:()=>({textContent:''}),querySelectorAll:()=>[]};
  const control={dataset:{providerSource:'src:'+'a'.repeat(64),providerMember:'1456',providerLocation:'26',providerProtocol:'hysteria2',providerRevision:'8'},closest:()=>target};
  const context={String,Number,encodeURIComponent,t:global.FwrouterI18n.t,actionMessage:String,
    window:{FwrouterUIAction:{runAction:async spec=>{await spec.action();await spec.refresh();}}},
    dataStore:{invalidate:names=>refreshed.push(names.join(','))},
    fetchApiV2:async(url,opts)=>{requests.push({url,body:JSON.parse(opts.body)});return{job_id:'fixture-job'};},
    loadAdminVpnOverview:async()=>refreshed.push('overview'),
    loadAutolist:async opts=>{assert.strictEqual(opts.liveMeasure,false);refreshed.push('canonical-list');},
  };
  vm.createContext(context);vm.runInContext(actionSource,context);
  await context.submitProviderMemberAction(control,'preferences',{auto:false,priority:-1});
  assert.strictEqual(requests.length,1);
  assert.deepStrictEqual(requests[0].body,{action:'preferences',member_id:'1456',location_id:'26',protocol:'hysteria2',expected_revision:8,auto:false,priority:-1});
  assert.ok(refreshed.includes('canonical-list'),'Provider action must refresh parent canonical Admin projection');
})().catch(error=>{console.error(error);process.exitCode=1;});
