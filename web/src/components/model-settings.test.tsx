// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ProvidersSection } from "@/components/provider-settings";
import { createModel, updateModel, deleteModel, REGISTRY_CHANGED_EVENT } from "@/lib/api";
import type { AgentProfile, Model, PriceField, Provider, Registry } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const PRICE_FIELDS: PriceField[] = ["input_usd_per_mtok", "output_usd_per_mtok", "cache_read_usd_per_mtok", "cache_write_usd_per_mtok"];
const NUMERIC_FIELDS = [
  ["context_window", "Context window"], ["input_usd_per_mtok", "Input price"],
  ["output_usd_per_mtok", "Output price"], ["cache_read_usd_per_mtok", "Cache read price"],
  ["cache_write_usd_per_mtok", "Cache write price"],
] as const;
const endpoint = (protocol: Model["protocol"]) => ({ protocol, base_url: "https://example.invalid/v1", use_runtime_default: false });
const provider = (changes: Partial<Provider> = {}): Provider => ({
  provider_id: "provider-1", name: "Account", vendor_type: "deepseek", auth: "api_key", oauth_runtime_type: null,
  endpoints: [endpoint("openai-chat"), endpoint("anthropic-messages")], suggested_models: [], login: null,
  env: [], max_concurrency: null, api_key: "***", builtin: false, enabled: true, endpoint_count: 2, model_count: 0,
  profile_count: 0, created_at: "", updated_at: "", ...changes,
});
const model = (changes: Partial<Model> = {}): Model => ({
  model_id: "model-1", provider_id: "provider-1", provider_name: "Account", provider_enabled: true, name: "exact[1m]", protocol: "openai-chat",
  chat_dialect: null, effective_chat_dialect: "deepseek", context_window: null, efforts: null, background_model: null, input_usd_per_mtok: null, output_usd_per_mtok: null,
  cache_read_usd_per_mtok: null, cache_write_usd_per_mtok: null, catalog_order: 0, builtin: false, declared_free: false,
  profile_count: 0,
  endpoint: endpoint("openai-chat"), prices: Object.fromEntries(PRICE_FIELDS.map((key) => [key,
    { override: null, effective: null, source: "unknown" }])) as Model["prices"], warnings: [], created_at: "", updated_at: "", ...changes,
});
let data: Registry;
let root: Root;
let container: HTMLDivElement;
let writes: { url: string; method: string; body: Record<string, unknown> }[];
let failure: string;
let warnings: string[];
let skipped: boolean;
let registryReads: number;
beforeEach(() => {
  writes = []; failure = ""; warnings = []; skipped = false; registryReads = 0;
  data = {
    runtime_types: [], runtimes: [], providers: [provider()], models: [], profiles: [],
    vendor_types: [{ vendor_type: "deepseek", auth: "api_key", oauth_runtime_type: null,
      endpoints: [], env: [], requires_url_confirmation: false,
      suggested_models: [{ name: "vendor-exact", protocol: "openai-chat", context_window: 128000, efforts: [], input_usd_per_mtok: 0 },
        { name: "vendor-exact", protocol: "anthropic-messages", context_window: 1000000, background_model: "vendor-small" }] }],
    prices: { as_of: "", sources: [], models: {} },
    limits: { api_formats: [{ family: "anthropic", label: "Anthropic", protocols: [{ protocol: "anthropic-messages", label: "Anthropic Messages" }] }, { family: "openai", label: "OpenAI", protocols: [{ protocol: "openai-responses", label: "OpenAI Responses" }, { protocol: "openai-chat", label: "OpenAI Chat Completions" }] }],  name_max_chars: 100, models_max: 50, price_fields: PRICE_FIELDS, model_fields: [],
      protocols: ["openai-chat", "anthropic-messages", "openai-responses"], auth_kinds: ["api_key", "oauth"],
      effort_levels: ["low", "high"], role_capabilities: { manager: [], planner: [], worker: [], reviewer: [], processor: [], advisor: [], advice_check: [], leads_check: [], outbound_check: [], memory_retro: [] },
      secret_mask: "***", provider_env_owned: [] },
  };
  vi.stubGlobal("confirm", vi.fn(() => true));
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === "/api/v1/admission_settings/get") return Response.json({ status: "ok", result: { enabled: false } });
    if (url === "/api/v1/registry/view") { registryReads++; return Response.json({ status: "ok", result: data }); }
    const body = init?.body ? JSON.parse(String(init.body)) : {};
    writes.push({ url, method: init!.method!, body });
    if (url !== "/api/v1/models/add_many" && !/^\/api\/v1\/ops\/models\/(create|update|delete)$/.test(url)) throw new Error(`Unexpected write: ${url}`);
    if (failure) return Response.json({ status: "error", error: { code: "invalid", message: failure } }, { status: 400 });
    const bulk = url === "/api/v1/models/add_many";
    if (bulk && skipped) return Response.json({ status: "ok", result: {
      models: [], skipped: [{ ...body.models[0], reason: "already registered" }], warnings,
    } });
    const { model: id, provider: providerId, ...fields } = bulk
      ? { provider: body.provider_id, ...body.models[0] } : body;
    if (url.endsWith("/delete")) {
      data = { ...data, models: data.models.filter((m) => m.model_id !== id) };
      return Response.json({ status: "ok", result: { deleted: id } });
    }
    const existing = data.models.find((m) => m.model_id === id);
    const saved = model({ model_id: `model-${data.models.length + 1}`, ...existing,
      ...(providerId ? { provider_id: providerId } : {}), ...fields });
    if (bulk) for (const key of PRICE_FIELDS) saved[key] = fields[key] ?? 0;
    saved.prices = Object.fromEntries(PRICE_FIELDS.map((key) => [key, { override: saved[key], effective: saved[key],
      source: saved[key] === null ? "unknown" : "override" }])) as Model["prices"];
    data = { ...data, models: [...data.models.filter((m) => m.model_id !== saved.model_id), saved] };
    return Response.json({ status: "ok", result: bulk ? { models: [saved], skipped: [], warnings } : { model: saved, warnings } });
  }));
  container = document.createElement("div"); document.body.append(container); root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
async function click(name: string) {
  const button = [...container.querySelectorAll("button")].find((b) => b.getAttribute("aria-label") === name || b.textContent?.trim() === name);
  expect(button, name).toBeTruthy(); await act(async () => button!.click());
}
function field(label: string): HTMLInputElement | HTMLSelectElement {
  const element = [...container.querySelectorAll("label")].find((l) => l.textContent === label);
  expect(element, label).toBeTruthy(); return document.getElementById(element!.htmlFor) as HTMLInputElement;
}
async function fill(label: string, value: string) {
  await act(async () => {
    const item = field(label);
    const proto = item instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(item, value);
    item.dispatchEvent(new Event(item instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }));
  });
}
async function render() { await act(async () => root.render(<ProvidersSection />)); }
async function open() { await render(); await click("Models for provider Account"); }
async function add(protocol = "openai-chat", name = "exact[1m]") {
  await click("Add model"); await fill("Protocol *", protocol); await fill("Exact model name *", name);
}
async function submit() { await act(async () => container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }))); }
const edit = (protocol = "openai-chat") => click(`Edit model exact[1m] (${protocol})`);

it("adds an operator-entered model to the empty Agy login catalog", async () => {
  data.providers = [provider({
    vendor_type: "agy-login", auth: "oauth", oauth_runtime_type: "agy", builtin: true, api_key: null,
    endpoints: [{ protocol: "openai-responses", base_url: "", use_runtime_default: false }], endpoint_count: 1,
  })];
  await open();
  await add("openai-responses", "operator-selected-model");
  await submit();
  expect(writes[0]).toEqual({
    url: "/api/v1/models/add_many", method: "POST",
    body: { provider_id: "provider-1", models: [{ name: "operator-selected-model", protocol: "openai-responses" }] },
  });
  expect(container.textContent).toContain("operator-selected-model");
});

it("places models only inside the expanded provider and scopes them to that account", async () => {
  data.models = [model(), model({ model_id: "model-other", provider_id: "other", name: "Other account model" })];
  await render(); expect(container.textContent).not.toContain("exact[1m]");
  await click("Models for provider Account");
  expect(container.textContent).toContain("exact[1m]"); expect(container.textContent).not.toContain("Other account model");
  await click("Models for provider Account"); expect(container.textContent).not.toContain("exact[1m]");
});

it("creates and edits identical exact names independently for two protocols using only model APIs", async () => {
  await open(); await add(); await submit();
  await add("anthropic-messages"); await submit();
  expect(writes.slice(0, 2).map((w) => [w.url, w.method, w.body])).toEqual([
    ["/api/v1/models/add_many", "POST", { provider_id: "provider-1", models: [{ name: "exact[1m]", protocol: "openai-chat" }] }],
    ["/api/v1/models/add_many", "POST", { provider_id: "provider-1", models: [{ name: "exact[1m]", protocol: "anthropic-messages" }] }],
  ]);
  for (const protocol of ["openai-chat", "anthropic-messages"]) {
    await edit(protocol);
    expect(field("Protocol *").disabled).toBe(true); expect(field("Exact model name *").disabled).toBe(true);
    await fill("Background model", `small-${protocol}`); await submit();
    const body = writes.at(-1)!.body;
    expect(body).not.toHaveProperty("provider"); expect(body).not.toHaveProperty("provider_id");
    expect(body).not.toHaveProperty("name"); expect(body).not.toHaveProperty("protocol");
  }
  expect(writes.slice(2).map((w) => [w.url, w.method, w.body.model])).toEqual([
    ["/api/v1/ops/models/update", "POST", "model-1"], ["/api/v1/ops/models/update", "POST", "model-2"],
  ]);
  expect(data.models.map((m) => m.background_model)).toEqual(["small-openai-chat", "small-anthropic-messages"]);
  expect(container.textContent).toContain("small-openai-chat"); expect(container.textContent).toContain("small-anthropic-messages");
});

it("requires protocol before the exact name and copies only that API's explicitly chosen vendor suggestion", async () => {
  await open(); await click("Add model");
  expect(field("Exact model name *").disabled).toBe(true); expect(writes).toHaveLength(0);
  await fill("Protocol *", "openai-chat");
  expect(field("Exact model name *").value).toBe("");
  await fill("Vendor suggestion", "vendor-exact");
  expect(field("Context window").value).toBe("128000"); expect(field("Effort support").value).toBe("none");
  expect(writes).toHaveLength(0); await submit();
  expect(writes[0].body.models).toEqual([expect.objectContaining({ protocol: "openai-chat", context_window: 128000, efforts: [], input_usd_per_mtok: 0 })]);
  await add("anthropic-messages", ""); await fill("Vendor suggestion", "vendor-exact");
  expect(field("Context window").value).toBe("1000000"); await submit();
  expect(writes[1].body.models).toEqual([expect.objectContaining({ name: "vendor-exact", protocol: "anthropic-messages", background_model: "vendor-small" })]);
});

it("keeps custom model names exact without deriving suffixes from context or protocol", async () => {
  data.providers = [provider({ vendor_type: "custom" })]; await open(); await add("openai-chat", "My.Model-V2[1m]");
  await fill("Context window", "200000"); await submit();
  expect(writes[0].body.models).toEqual([{ name: "My.Model-V2[1m]", protocol: "openai-chat", context_window: 200000 }]); expect(container.textContent).toContain("My.Model-V2[1m]");
});

it("omits every unset create field so server defaults apply and preserves a typed zero", async () => {
  await open(); await add(); await fill("Input price", "0"); await submit();
  expect(writes).toEqual([{ url: "/api/v1/models/add_many", method: "POST", body: {
    provider_id: "provider-1", models: [{ name: "exact[1m]", protocol: "openai-chat", input_usd_per_mtok: 0 }],
  } }]);
  expect(container.textContent).toContain("Input: 0 (free)");
  expect(container.querySelector('[role="status"]')).toBeNull();
});

const freeSwitch = () => container.querySelector<HTMLButtonElement>(
  '[role="switch"][aria-label="Declare this model self-hosted and free"]')!;

it("sends declared_free on a new model only after the operator toggles it", async () => {
  await open(); await add();
  expect(freeSwitch().getAttribute("aria-checked")).toBe("false");
  await submit();
  expect((writes[0].body.models as Record<string, unknown>[])[0]).not.toHaveProperty("declared_free");
  await add();
  await act(async () => freeSwitch().click());
  expect(freeSwitch().getAttribute("aria-checked")).toBe("true");
  await submit();
  expect((writes[1].body.models as Record<string, unknown>[])[0].declared_free).toBe(true);
});

it("round trips a declared_free edit, labels the row and keeps an untouched edit byte-identical", async () => {
  data.models = [model()];
  await open(); await edit();
  expect(freeSwitch().getAttribute("aria-checked")).toBe("false");
  await act(async () => freeSwitch().click());
  await submit();
  expect(writes[0].body.declared_free).toBe(true);
  expect(data.models[0].declared_free).toBe(true);
  expect(container.textContent).toContain("Declared self-hosted and free");
  await edit();
  expect(freeSwitch().getAttribute("aria-checked")).toBe("true");
  await submit();
  expect(writes[1].body).not.toHaveProperty("declared_free");
  await edit();
  await act(async () => freeSwitch().click());
  await submit();
  expect(writes[2].body.declared_free).toBe(false);
  expect(data.models[0].declared_free).toBe(false);
  expect(container.textContent).not.toContain("Declared self-hosted and free");
});

it("keeps an already registered create visible as an action error", async () => {
  await open(); await add(); skipped = true; await submit();
  expect(container.querySelector('[role="alert"]')?.textContent)
    .toBe("Model exact[1m] (openai-chat) is already registered on Account.");
  expect(container.querySelector("form")).toBeTruthy();
  expect(field("Exact model name *").value).toBe("exact[1m]");
  expect(data.models).toHaveLength(0);
});

it("explains create price defaults and labels protocols while preserving edit override copy", async () => {
  data.models = [model()]; await open(); await add();
  expect(container.querySelector("legend")?.textContent).toBe("Prices · USD per million tokens (optional)");
  for (const [, label] of NUMERIC_FIELDS.slice(1)) expect(field(label).getAttribute("placeholder")).toBe("Built-in price, else 0");
  expect(container.textContent).toContain("Empty: Looper's built-in price when it knows this model, otherwise 0, so its runs count as free. Enter prices to count real spend and let spend caps stop its runs.");
  expect([...(field("Protocol *") as HTMLSelectElement).options].map((option) => option.text)).toEqual([
    "Choose a protocol", "OpenAI Chat Completions (openai-chat)", "Anthropic Messages (anthropic-messages)",
  ]);
  await click("Cancel"); await edit();
  expect(container.querySelector("legend")?.textContent).toBe("Price overrides · USD per million tokens");
  for (const [, label] of NUMERIC_FIELDS.slice(1)) expect(field(label).getAttribute("placeholder")).toBe("Use built-in price, if known");
  expect(container.textContent).toContain("Empty clears the override and uses a built-in price if known. 0 means explicitly free.");
  await submit();
  expect(writes).toEqual([{ url: "/api/v1/ops/models/update", method: "POST", body: {
    model: "model-1", chat_dialect: null, context_window: null, efforts: null, background_model: null,
    input_usd_per_mtok: null, output_usd_per_mtok: null, cache_read_usd_per_mtok: null, cache_write_usd_per_mtok: null,
  } }]);
});

it("clears suggestions and their settings when choosing another protocol", async () => {
  await open(); await add("openai-chat", ""); await fill("Vendor suggestion", "vendor-exact");
  await fill("Protocol *", "anthropic-messages");
  expect(field("Exact model name *").value).toBe(""); expect(field("Context window").value).toBe("");
  expect(field("Effort support").value).toBe("unknown"); expect(field("Input price").value).toBe("");
  expect(writes).toHaveLength(0);
});

it("shows context, efforts, background, usage and all four effective price sources", async () => {
  const prices = model().prices;
  prices.input_usd_per_mtok = { override: 0, effective: 0, source: "override" };
  prices.output_usd_per_mtok = { override: null, effective: 2, source: "builtin" };
  data.models = [model({ context_window: 123456, efforts: ["high"], background_model: "small", profile_count: 2, prices })];
  await open();
  for (const text of ["123456", "high", "small", "2 Agent Profiles", "Input: 0 (free)", "2 (builtin)", "unknown"]) expect(container.textContent).toContain(text);
  expect(container.textContent).toContain("Cache read"); expect(container.textContent).toContain("Cache write");
  await edit(); expect(field("Output price").value).toBe(""); await submit();
  expect(writes[0].body.output_usd_per_mtok).toBeNull();
});

it.each(PRICE_FIELDS)("preserves zero and explicitly clears the %s override with null", async (key) => {
  const labels = ["Input price", "Output price", "Cache read price", "Cache write price"];
  const label = labels[PRICE_FIELDS.indexOf(key)];
  data.models = [model({ [key]: 0 })]; await open(); await edit(); expect(field(label).value).toBe("0");
  await submit(); expect(writes[0].body[key]).toBe(0);
  await edit(); await fill(label, ""); await submit(); expect(writes[1].body[key]).toBeNull();
});

it("normalizes numeric text at the v1 API boundary and preserves null and registry events", async () => {
  warnings = ["Partial price data"];
  const changed = vi.fn(); window.addEventListener(REGISTRY_CHANGED_EVENT, changed);
  try {
    const answer = await createModel({ provider_id: "provider-1", name: "exact[1m]", protocol: "openai-chat",
      context_window: " 200000 ", input_usd_per_mtok: "0", output_usd_per_mtok: "1.25",
      cache_read_usd_per_mtok: "0.1", cache_write_usd_per_mtok: "2e-1" });
    expect(writes[0].body).toEqual({ provider: "provider-1", name: "exact[1m]", protocol: "openai-chat",
      context_window: 200000, input_usd_per_mtok: 0, output_usd_per_mtok: 1.25,
      cache_read_usd_per_mtok: 0.1, cache_write_usd_per_mtok: 0.2 });
    expect(answer.warnings).toEqual(warnings); expect(changed).toHaveBeenCalledTimes(1);
    await updateModel(answer.model.model_id, { context_window: null, input_usd_per_mtok: null,
      output_usd_per_mtok: null, cache_read_usd_per_mtok: null, cache_write_usd_per_mtok: null });
    expect(writes[1].body).toEqual({ model: answer.model.model_id, context_window: null,
      input_usd_per_mtok: null, output_usd_per_mtok: null, cache_read_usd_per_mtok: null, cache_write_usd_per_mtok: null });
    expect(changed).toHaveBeenCalledTimes(2);
  } finally { window.removeEventListener(REGISTRY_CHANGED_EVENT, changed); }
});

it.each(NUMERIC_FIELDS)("keeps invalid %s text visible as a server validation error", async (key, label) => {
  data.models = [model()]; await open(); await edit(); await fill(label, "not-a-number");
  failure = `${key} must be a number or null`; const reads = registryReads;
  await submit();
  expect(writes[0].body[key]).toBe("not-a-number");
  expect(container.querySelector('[role="alert"]')?.textContent).toBe(failure);
  expect(field(label).value).toBe("not-a-number"); expect(data.models[0][key]).toBeNull();
  expect(registryReads).toBe(reads);
});

it.each(["create", "update", "delete"])("does not report a pending %s as completed", async (action) => {
  vi.mocked(fetch).mockResolvedValue(Response.json({ status: "needs_confirmation", confirmation_id: "pending",
    expires_in_seconds: 600, impact: "Review this change" }, { status: 202 }));
  const changed = vi.fn(); window.addEventListener(REGISTRY_CHANGED_EVENT, changed);
  try {
    const request = action === "create" ? createModel({ provider_id: "provider-1", name: "exact", protocol: "openai-chat" })
      : action === "update" ? updateModel("model-1", { context_window: 100 }) : deleteModel("model-1");
    await expect(request).rejects.toThrow("Review this change");
    expect(fetch).toHaveBeenCalledTimes(1); expect(changed).not.toHaveBeenCalled();
  } finally { window.removeEventListener(REGISTRY_CHANGED_EVENT, changed); }
});

it.each([{ efforts: null }, { efforts: [] }, { efforts: ["low", "high"] }])("round trips $efforts without conflating unknown and none", async ({ efforts }) => {
  data.models = [model({ efforts })]; await open(); await edit(); await submit(); expect(writes[0].body.efforts).toEqual(efforts);
  await edit(); await fill("Effort support", efforts === null ? "none" : "unknown"); await submit();
  expect(writes[1].body.efforts).toEqual(efforts === null ? [] : null);
});

it("saves supported efforts and clears context and background explicitly", async () => {
  data.models = [model({ context_window: 100000, background_model: "old-background" })]; await open(); await edit();
  await fill("Effort support", "supported"); await fill("Supported efforts", "low, high");
  await fill("Context window", ""); await fill("Background model", ""); await submit();
  expect(writes[0].body).toMatchObject({ efforts: ["low", "high"], context_window: null, background_model: null });
  await edit(); expect(field("Supported efforts").value).toBe("low, high");
});

it("requires a provider endpoint before a model can be created", async () => {
  data.providers = [provider({ endpoints: [] })]; await open(); await click("Add model");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("endpoint");
  expect((field("Protocol *") as HTMLSelectElement).options).toHaveLength(1);
  expect(field("Exact model name *").disabled).toBe(true); await submit(); expect(writes).toHaveLength(0);
});

it("lists the profiles affected by editing this exact model and explains effort changes", async () => {
  data.models = [model({ profile_count: 1 })];
  data.profiles = [{ profile_id: "profile-1", model_id: "model-1", name: "Affected worker" },
    { profile_id: "profile-2", model_id: "another-model", name: "Unrelated worker" }] as AgentProfile[];
  await open(); await edit();
  expect(container.textContent).toContain("Affected worker"); expect(container.textContent).not.toContain("Unrelated worker");
  expect(container.textContent).toMatch(/effort.*runs/i);
});

it.each(["missing endpoint", "referenced delete", "incompatible edit"])("keeps server errors visible for %s", async (operation) => {
  data.models = [model({ profile_count: 2 })]; await open();
  if (operation === "missing endpoint") {
    await add(); failure = "protocol 'openai-chat' needs an endpoint on this provider; available protocols: anthropic-messages";
    await submit(); expect(container.querySelector("form")).toBeTruthy();
  } else if (operation === "referenced delete") {
    failure = "this model still has Agent Profile references: remove or repoint them first";
    await click("Delete model exact[1m] (openai-chat)");
    expect(writes[0]).toMatchObject({ url: "/api/v1/ops/models/delete", method: "POST", body: { model: "model-1" } });
  } else {
    await edit(); failure = "Agent Profile 'worker' uses this model: incompatible context"; await submit();
    expect(container.querySelector("form")).toBeTruthy();
  }
  expect(container.querySelector('[role="alert"]')?.textContent).toBe(failure); expect(data.models).toHaveLength(1);
});

it("deletes through the model API and reloads the list", async () => {
  data.models = [model({ model_id: "model/a b" })]; await open(); const reads = registryReads;
  await click("Delete model exact[1m] (openai-chat)");
  expect(confirm).toHaveBeenCalledWith('Delete model "exact[1m]" (openai-chat) from Account?');
  expect(writes).toEqual([{ url: "/api/v1/ops/models/delete", method: "POST", body: { model: "model/a b" } }]);
  expect(registryReads).toBeGreaterThan(reads);
  expect(container.textContent).not.toContain("exact[1m]");
});

it("does not request deletion until the existing confirmation is accepted", async () => {
  vi.mocked(confirm).mockReturnValue(false);
  data.models = [model()]; await open(); const reads = registryReads;
  await click("Delete model exact[1m] (openai-chat)");
  expect(confirm).toHaveBeenCalledOnce(); expect(writes).toHaveLength(0);
  expect(registryReads).toBe(reads); expect(container.textContent).toContain("exact[1m]");
});

it.each(["create", "update"])("keeps successful %s warnings until acknowledged", async (operation) => {
  warnings = ["No full price: spend caps may not apply."];
  if (operation === "update") data.models = [model()];
  await open(); if (operation === "update") await edit(); else await add(); await submit();
  expect(container.querySelector('[role="status"]')?.textContent).toContain(warnings[0]);
  await click("OK"); expect(container.querySelector("form")).toBeNull(); expect(container.textContent).toContain("exact[1m]");
});

it("allows inspecting built-in providers and models without offering built-in mutation", async () => {
  data.providers = [provider({ builtin: true })]; data.models = [model({ builtin: true })]; await open();
  expect(container.textContent).toContain("exact[1m]");
  expect(container.querySelector('[aria-label="Edit model exact[1m] (openai-chat)"]')).toBeNull();
  expect(container.querySelector('[aria-label="Delete model exact[1m] (openai-chat)"]')).toBeNull();
});


it("selects a model-specific chat dialect, persists it and clears it back to the provider default", async () => {
  data.models = [model()]; await open(); await edit();
  const dialect = field("Chat dialect") as HTMLSelectElement;
  expect(dialect.options[0].text).toBe("Auto (from provider: deepseek)");
  expect([...dialect.options].map((option) => option.value)).toEqual([
    "", "generic", "openai", "deepseek", "moonshot", "zhipu", "qwen", "vllm", "minimax", "ark", "openrouter",
  ]);
  await fill("Chat dialect", "moonshot"); await submit();
  expect(writes[0].body.chat_dialect).toBe("moonshot");
  await edit(); expect(field("Chat dialect").value).toBe("moonshot");
  await fill("Chat dialect", ""); await submit();
  expect(writes[1].body.chat_dialect).toBeNull();
  await add("anthropic-messages");
  expect([...container.querySelectorAll("label")].some((label) => label.textContent === "Chat dialect")).toBe(false);
});
