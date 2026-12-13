import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const PREFIX = "/ukiyo/v1";
const LIVE = ["RENTING", "PROVISIONING", "BOOTSTRAPPING", "READY", "RUNNING", "STOPPING", "SETTLING"];
const STATE_TEXT = {
  IDLE: "No session", RENTING: "Renting a GPU", PROVISIONING: "Starting the GPU",
  BOOTSTRAPPING: "Setting up ComfyUI on the GPU", READY: "Ready", RUNNING: "Running a workflow",
  STOPPING: "Stopping", SETTLING: "Waiting for the final charge",
};
const PHASE_TEXT = {
  CHECKING: "Checking", "DOWNLOADING MODELS": "Downloading models", "INSTALLING NODES": "Installing custom nodes",
  "UPLOADING MODELS": "Uploading models", QUEUED: "Queued", RUNNING: "Running",
  SAVING: "Saving results", DONE: "Done", FAILED: "Failed", CANCELLED: "Cancelled",
};

// Every call to the local Ukiyo routes carries the local header.
export async function call(path, body) {
  const options = { headers: { "X-Ukiyo-Local": "1" } };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await api.fetchApi(PREFIX + path, options);
  const json = await response.json().catch(() => ({}));
  if (!response.ok) throw json.error ?? { code: "HTTP_" + response.status, message: response.statusText };
  return json.data;
}

// ---------- small helpers ----------
const money = (minor) => (minor < 0 ? "-" : "") + "$" + (Math.abs(minor) / 100).toFixed(2);
const toMinor = (text) => {
  const value = Number(String(text).replace(/[$,\s]/g, ""));
  return Number.isFinite(value) ? Math.round(value * 100) : NaN;
};
function elapsed(sinceMs, untilMs) {
  const seconds = Math.max(0, Math.floor(((untilMs ?? Date.now()) - sinceMs) / 1000));
  const m = Math.floor(seconds / 60), s = seconds % 60;
  return m >= 60 ? `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m` : `${m}:${String(s).padStart(2, "0")}`;
}
function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs ?? {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) if (child !== null && child !== undefined && child !== false) node.append(child);
  return node;
}
const viewUrl = (item) => api.apiURL("/view?" + new URLSearchParams({
  filename: item.filename, subfolder: item.subfolder ?? "", type: item.type ?? "output" }));
function kind(item) {
  const ext = (item.filename.split(".").pop() ?? "").toLowerCase();
  if (["png", "jpg", "jpeg", "webp", "gif"].includes(ext)) return "image";
  if (["mp4", "webm", "mov", "mkv"].includes(ext)) return "video";
  return "file";
}

// ---------- what the customer has typed or clicked; never sent anywhere by itself ----------
const ui = { accepted: false, limit: "", topup: "5.00", gpu: null, cap: "1.00", idle: "10",
             busy: null, error: null, stateError: null, problems: null, terms: null, waitingForFunds: null };
let root = null, last = null, lastKey = "";

async function act(name, work) {
  ui.busy = name; ui.error = null; draw();
  try { await work(); } catch (error) { ui.error = error.message ?? error.code ?? String(error); }
  ui.busy = null;
  await refresh(true);
}
async function refresh(force) {
  // A failed background refresh shows its own message, which goes away as soon as a refresh works again.
  try {
    const state = await call("/state");
    const recovered = ui.stateError !== null;
    ui.stateError = null;
    apply(state, force || recovered);
  } catch (error) { ui.stateError = error.message ?? error.code ?? "Ukiyo could not be reached"; draw(); }
}
function apply(state, force) {
  last = state;
  if (ui.waitingForFunds !== null && (state.balance?.availableMinor ?? 0) !== ui.waitingForFunds) ui.waitingForFunds = null;
  const key = JSON.stringify(state);
  if (force || key !== lastKey) { lastKey = key; draw(); }
}
function draw() {
  if (!root) return;
  if (last) render(root, last);
  else root.replaceChildren(h("div", { class: "ukiyo-panel" }, h("h3", {}, "Ukiyo GPU"),
    h("p", { class: ui.stateError ? "ukiyo-error" : "ukiyo-note" }, ui.stateError ?? "Loading…")));
}

// ---------- sections ----------
function accountSection(state) {
  const account = state.account ?? {};
  if (!account.connected) {
    const limitMinor = toMinor(ui.limit);
    const ready = ui.accepted && ui.terms && Number.isInteger(limitMinor) && limitMinor >= 500;
    return h("section", {},
      h("h4", {}, "Account"),
      h("p", { class: "ukiyo-note" }, "No Ukiyo login was found on this computer."),
      h("label", { class: "ukiyo-check" },
        h("input", { type: "checkbox", checked: ui.accepted, onchange: (e) => { ui.accepted = e.target.checked; draw(); } }),
        h("span", {}, "I agree to the ", h("a", { href: ui.terms?.url ?? "https://u-kiyo.ai/terms/", target: "_blank", rel: "noopener" }, "Ukiyo Terms"),
          ui.terms ? ` (version ${ui.terms.version})` : "")),
      h("label", { class: "ukiyo-field" }, "Lifetime spending limit for this login (USD, at least 5.00)",
        h("input", { type: "text", inputMode: "decimal", placeholder: "e.g. 50.00", value: ui.limit, "data-keep": "limit",
                     oninput: (e) => { ui.limit = e.target.value; syncButtons(); } })),
      h("p", { class: "ukiyo-note" }, "This login can never spend more than this in total. It cannot be raised later."),
      h("button", { class: "ukiyo-primary", "data-needs": "signup", disabled: !ready || ui.busy,
        onclick: () => act("signup", async () => {
          await call("/account/signup", { termsVersion: ui.terms.version, termsSha256: ui.terms.sha256,
                                          accepted: true, budgetLimitMinor: toMinor(ui.limit) });
        }) }, ui.busy === "signup" ? "Creating…" : "Create account"));
  }
  const balance = state.balance;
  return h("section", {},
    h("h4", {}, "Account"),
    h("div", { class: "ukiyo-row" }, h("span", {}, "Balance"), h("strong", {}, balance ? money(balance.availableMinor) : "…")),
    account.remainingBudgetMinor !== null && account.remainingBudgetMinor !== undefined &&
      h("div", { class: "ukiyo-row ukiyo-dim" }, h("span", {}, "Left of this login's limit"), h("span", {}, money(account.remainingBudgetMinor))),
    !account.canRent && h("p", { class: "ukiyo-warn" },
      "This is an older prepaid account. Renting from ComfyUI needs an account-balance account; create one with the Ukiyo CLI or contact Ukiyo."),
    h("div", { class: "ukiyo-inline" },
      h("input", { type: "text", inputMode: "decimal", value: ui.topup, "data-keep": "topup", "aria-label": "Amount to add in USD",
                   oninput: (e) => { ui.topup = e.target.value; syncButtons(); } }),
      h("button", { "data-needs": "topup", disabled: !(toMinor(ui.topup) >= 500) || ui.busy,
        onclick: () => act("topup", async () => {
          const before = state.balance?.availableMinor ?? 0;
          const { checkoutUrl } = await call("/topups", { amountMinor: toMinor(ui.topup) });
          window.open(checkoutUrl, "_blank", "noopener");
          ui.waitingForFunds = before;
        }) }, "Add funds")),
    h("p", { class: "ukiyo-note" }, ui.waitingForFunds !== null
      ? "Waiting for the payment to arrive. Pay in the tab that opened; the balance updates here."
      : "Minimum $5.00. Card payment opens Stripe in a new tab."));
}

function gpuLabel(offer) {
  return `${offer.name ?? offer.gpuModel}${offer.gpuCount > 1 ? " ×" + offer.gpuCount : ""}` +
         `${offer.vramGb ? " · " + offer.vramGb + " GB" : ""} · ${money(offer.hourlyPriceMinor)}/h`;
}
function sessionSection(state) {
  const session = state.session ?? { state: "IDLE" };
  const live = LIVE.includes(session.state);
  const parts = [h("h4", {}, "GPU session")];
  if (session.found && !live) {
    parts.push(h("div", { class: "ukiyo-banner" },
      h("p", {}, "A GPU session from before is still running and still being billed."),
      h("div", { class: "ukiyo-inline" },
        h("button", { class: "ukiyo-primary", disabled: ui.busy, onclick: () => act("reconnect", () => call("/session/reconnect", {})) }, "Reconnect"),
        h("button", { disabled: ui.busy, onclick: () => act("stop", () => call("/session/stop", {})) }, "Stop session"))));
    return h("section", {}, parts);
  }
  if (live) {
    parts.push(
      h("div", { class: "ukiyo-row" }, h("span", {}, "Status"), h("strong", {}, STATE_TEXT[session.state] ?? session.state)),
      session.gpuModel && h("div", { class: "ukiyo-row ukiyo-dim" }, h("span", {}, "GPU"),
        h("span", {}, `${session.gpuModel} · ${money(session.hourlyPriceMinor)}/h`)),
      session.startedAt && h("div", { class: "ukiyo-row ukiyo-dim" }, h("span", {}, "Elapsed"),
        h("span", { "data-since": session.startedAt }, elapsed(session.startedAt))),
      h("div", { class: "ukiyo-row ukiyo-dim" }, h("span", {}, "Charged so far"),
        h("span", {}, `${money(session.chargedMinor ?? 0)} of ${money(session.budgetMinor)} cap`)),
      session.message && h("p", { class: "ukiyo-note" }, session.message),
      ["STOPPING", "SETTLING"].includes(session.state)
        ? h("p", { class: "ukiyo-note" }, "The GPU is being shut down. The final charge appears when Ukiyo confirms it.")
        : h("button", { class: "ukiyo-danger", disabled: ui.busy, onclick: () => act("stop", () => call("/session/stop", {})) }, "Stop session"));
    return h("section", {}, parts);
  }
  if (session.last) {
    const lastSession = session.last;
    parts.push(h("div", { class: "ukiyo-summary" },
      lastSession.chargeFinal === true && h("div", { class: "ukiyo-row" },
        h("span", {}, "Final charge"), h("strong", {}, money(lastSession.chargedMinor))),
      lastSession.reason && h("p", { class: "ukiyo-note" }, lastSession.reason)));
  }
  const offers = state.offers ?? [];
  if (!state.account?.connected) { parts.push(h("p", { class: "ukiyo-note" }, "Create an account to rent a GPU.")); return h("section", {}, parts); }
  if (!offers.length) { parts.push(h("p", { class: "ukiyo-note" }, "No GPUs are available right now.")); return h("section", {}, parts); }
  const key = (o) => o.gpuModel + "x" + o.gpuCount;
  const offer = offers.find((o) => key(o) === ui.gpu) ?? offers[0];
  ui.gpu = key(offer);
  const capMinor = toMinor(ui.cap), idle = Number(ui.idle);
  const capOk = Number.isInteger(capMinor) && capMinor > 0, idleOk = Number.isInteger(idle) && idle >= 1;
  const minutes = capOk ? Math.floor(capMinor * 60 / offer.hourlyPriceMinor) : 0;
  const balance = state.balance?.availableMinor ?? 0;
  parts.push(
    h("label", { class: "ukiyo-field" }, "GPU",
      h("select", { onchange: (e) => { ui.gpu = e.target.value; draw(); } },
        offers.map((o) => h("option", { value: key(o), selected: key(o) === ui.gpu }, gpuLabel(o))))),
    h("div", { class: "ukiyo-two" },
      h("label", { class: "ukiyo-field" }, "Session cap (USD)",
        h("input", { type: "text", inputMode: "decimal", value: ui.cap, "data-keep": "cap", oninput: (e) => { ui.cap = e.target.value; draw(); } })),
      h("label", { class: "ukiyo-field" }, "Stop when idle (minutes)",
        h("input", { type: "text", inputMode: "numeric", value: ui.idle, "data-keep": "idle", oninput: (e) => { ui.idle = e.target.value; draw(); } }))),
    capOk && h("p", { class: "ukiyo-note" },
      `This session never costs more than ${money(capMinor)}, even if your computer is off. At ${money(offer.hourlyPriceMinor)}/h that is up to ${minutes} minutes; it may end sooner because Ukiyo keeps a safety reserve. ` +
      "Setup and model download time is billed. To extend, start a new session."),
    capOk && capMinor > balance && h("p", { class: "ukiyo-warn" }, `Your balance is ${money(balance)}. Add funds or lower the cap.`),
    h("button", { class: "ukiyo-primary", disabled: ui.busy || !capOk || !idleOk || !state.account.canRent || capMinor > balance,
      onclick: () => act("start", () => call("/session/start", {
        gpuModel: offer.gpuModel, gpuCount: offer.gpuCount, maxHourlyPriceMinor: offer.hourlyPriceMinor,
        budgetMinor: capMinor, idleMinutes: idle })) }, ui.busy === "start" ? "Starting…" : "Start GPU session"));
  return h("section", {}, parts);
}

export async function runOnUkiyo() {
  ui.problems = null;
  await act("run", async () => {
    const { output, workflow } = await app.graphToPrompt();
    const check = await call("/preflight", { output, workflow });
    if (!check.ok) { ui.problems = check.problems; return; }   // nothing is sent
    if (check.uploadBytes > 0 && !window.confirm(
      `This workflow uses ${check.uploadBytes >= 1024 ** 3 ? (check.uploadBytes / 1024 ** 3).toFixed(1) + " GB" : Math.ceil(check.uploadBytes / 1024 ** 2) + " MB"} of models that will be uploaded from this computer to the GPU. ` +
      "Upload time is billed. Continue?")) return;
    await call("/run", { output, workflow });
  });
}
function runSection(state) {
  const session = state.session ?? {};
  const canRun = ["READY", "RUNNING"].includes(session.state);
  const runs = state.runs ?? [];
  return h("section", {},
    h("h4", {}, "Run"),
    h("button", { class: "ukiyo-primary", disabled: !canRun || ui.busy, onclick: runOnUkiyo },
      ui.busy === "run" ? "Checking…" : "Run on Ukiyo"),
    !canRun && h("p", { class: "ukiyo-note" }, "Start a GPU session to run the open workflow on it. The normal Run button still runs on this computer."),
    ui.problems && h("div", { class: "ukiyo-problems" },
      h("p", {}, "This workflow was not sent:"),
      h("ul", {}, ui.problems.map((p) => h("li", {}, p.detail)))),
    runs.map((run) => {
      const active = !["DONE", "FAILED", "CANCELLED"].includes(run.phase);
      return h("div", { class: "ukiyo-run" },
        h("div", { class: "ukiyo-row" },
          h("span", {}, PHASE_TEXT[run.phase] ?? run.phase),
          h("span", active ? { "data-since": run.startedAt } : {}, elapsed(run.startedAt, active ? undefined : run.endedAt)),
          active && h("button", { class: "ukiyo-small", disabled: ui.busy,
            onclick: () => act("cancel", () => call(`/run/${encodeURIComponent(run.runId)}/cancel`, {})) }, "Cancel")),
        run.message && h("p", { class: "ukiyo-note" }, run.message),
        (run.outputs ?? []).length > 0 && h("div", { class: "ukiyo-results" }, run.outputs.map((item) => {
          const type = kind(item), url = viewUrl(item);
          if (type === "image") return h("a", { href: url, target: "_blank", rel: "noopener", title: item.filename }, h("img", { src: url, alt: item.filename, loading: "lazy" }));
          if (type === "video") return h("video", { src: url, controls: true, preload: "metadata", title: item.filename });
          return h("a", { class: "ukiyo-file", href: url, target: "_blank", rel: "noopener" }, item.filename);
        })));
    }));
}

function otherSection(state) {
  const others = state.otherRentals ?? [];
  if (!others.length) return null;
  return h("section", {},
    h("h4", {}, "Other rentals on this account"),
    h("p", { class: "ukiyo-note" }, "These were not started here and are never stopped from this panel."),
    others.map((r) => h("div", { class: "ukiyo-row ukiyo-dim" }, h("span", {}, r.gpuModel ?? r.rentalId), h("span", {}, r.status))));
}

// A pure function of /state (plus what is typed in the fields).
export function render(el, state) {
  const focused = el.querySelector("[data-keep]:focus");
  const keep = focused && { name: focused.dataset.keep, at: focused.selectionStart };
  const panel = h("div", { class: "ukiyo-panel" },
    h("h3", {}, "Ukiyo GPU"),
    (ui.error || ui.stateError) && h("p", { class: "ukiyo-error", role: "alert" }, ui.error || ui.stateError),
    accountSection(state), sessionSection(state), runSection(state), otherSection(state));
  el.replaceChildren(panel);
  if (keep) {
    const field = el.querySelector(`[data-keep="${keep.name}"]`);
    if (field) { field.focus(); try { field.setSelectionRange(keep.at, keep.at); } catch {} }
  }
}
// Typing must not rebuild the field being typed in; only the buttons that depend on it change.
function syncButtons() {
  if (!root) return;
  const limit = toMinor(ui.limit);
  const signup = root.querySelector('[data-needs="signup"]');
  if (signup) signup.disabled = !(ui.accepted && ui.terms && Number.isInteger(limit) && limit >= 500) || !!ui.busy;
  const topup = root.querySelector('[data-needs="topup"]');
  if (topup) topup.disabled = !(toMinor(ui.topup) >= 500) || !!ui.busy;
}

app.registerExtension({
  name: "Ukiyo.GPU",
  commands: [{ id: "Ukiyo.Run", label: "Run on Ukiyo", icon: "pi pi-bolt", function: runOnUkiyo }],
  async setup() {
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = new URL("./ukiyo.css", import.meta.url).href;
    document.head.append(link);
    api.addEventListener("ukiyo.state", (event) => { if (event.detail) apply(event.detail); });
    setInterval(() => {            // elapsed clocks tick without redrawing the panel
      if (!root?.isConnected) return;
      for (const node of root.querySelectorAll("[data-since]")) node.textContent = elapsed(Number(node.dataset.since));
    }, 1000);
    setInterval(() => { if (root?.isConnected && !ui.busy) refresh(); }, 3000);
    app.extensionManager.registerSidebarTab({
      id: "ukiyo",
      icon: "pi pi-bolt",
      title: "Ukiyo",
      tooltip: "Ukiyo GPU",
      type: "custom",
      render: (el) => {
        root = el;
        el.replaceChildren(h("div", { class: "ukiyo-panel" }, h("h3", {}, "Ukiyo GPU"), h("p", { class: "ukiyo-note" }, "Loading…")));
        call("/terms").then((terms) => { ui.terms = terms; draw(); }).catch(() => {});
        refresh(true);
      },
    });
  },
});
