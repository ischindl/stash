import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, PROBE_ONLY_MODEL, type ModelEndpointsStatus } from "@/lib/api";
import { ConfirmDialogProvider } from "../ConfirmDialog";
import AgentModelSection, { parseWindow } from "./AgentModelSection";

const listModelEndpoints = vi.fn();
const probeLocalEndpoint = vi.fn();
const probeSavedEndpoint = vi.fn();
const connectLocalEndpoint = vi.fn();
const deleteLocalEndpoint = vi.fn();
const disconnectAgentCredential = vi.fn();
const setEndpointThinking = vi.fn();
const setEndpointThinkingFormat = vi.fn();
const setEndpointContextWindow = vi.fn();
const setDefaultLocalEndpoint = vi.fn();

// Mocked at the module boundary on purpose: the two PROBE_ONLY_MODEL pins below
// read the arguments that actually leave this component, which is the only place
// a wrong model literal on the probe path (or a right one on the store path)
// would be visible.
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listModelEndpoints: () => listModelEndpoints(),
    probeLocalEndpoint: (...args: unknown[]) => probeLocalEndpoint(...args),
    probeSavedEndpoint: (...args: unknown[]) => probeSavedEndpoint(...args),
    connectLocalEndpoint: (...args: unknown[]) => connectLocalEndpoint(...args),
    deleteLocalEndpoint: (...args: unknown[]) => deleteLocalEndpoint(...args),
    disconnectAgentCredential: (...args: unknown[]) => disconnectAgentCredential(...args),
    setEndpointThinking: (...args: unknown[]) => setEndpointThinking(...args),
    setEndpointThinkingFormat: (...args: unknown[]) => setEndpointThinkingFormat(...args),
    setEndpointContextWindow: (...args: unknown[]) => setEndpointContextWindow(...args),
    setDefaultLocalEndpoint: (...args: unknown[]) => setDefaultLocalEndpoint(...args),
  };
});

// The two boxes deliberately disagree about size: one fixture number could not tell a
// per-endpoint window apart from a constant the server happened to echo. Both state the
// no-knob format: the fixtures are about size and routing, and a format is a fact about
// the box that only the format-control tests below argue about.
const FIRST = {
  id: "cred-1",
  name: "box-one",
  base_url: "http://box-one:11434/v1",
  thinking: "off",
  thinking_format: "none",
  context_window: 32768,
  models: ["llama3.1:8b", "qwen2:7b"],
};
const SECOND = {
  id: "cred-2",
  name: "box-two",
  base_url: "http://box-two:11434/v1",
  thinking: "off",
  thinking_format: "none",
  context_window: 245760,
  models: ["gemma3:4b"],
};
// The server names only one endpoint's key — the one a run resolves to by default, which
// is the row the account marked or, while it has marked none, the OLDEST connected row.
// Nothing else in the UI may show a key. The doc names the row it came from because two
// rows can carry one address and the address cannot say which one the key belongs to. The
// box's reasoning level travels with it too, because the row has to display what is stored.
const DEFAULT_DOC = {
  base_url: FIRST.base_url,
  model: "llama3.1:8b",
  api_key: "sk-local-42",
  thinking: "off",
  thinking_format: "none",
  context_window: FIRST.context_window,
  credential_id: FIRST.id,
};

function status(over: Partial<ModelEndpointsStatus> = {}): ModelEndpointsStatus {
  return {
    connected: ["local"],
    endpoints: [FIRST, SECOND],
    local: DEFAULT_DOC,
    default_credential_id: null,
    thinking_levels: ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
    thinking_formats: ["none", "qwen"],
    ...over,
  };
}

function renderSection() {
  return render(
    <ConfirmDialogProvider>
      <AgentModelSection />
    </ConfirmDialogProvider>,
  );
}

async function removeFirstEndpoint() {
  const row = (await screen.findByText("box-one")).closest("li");
  return within(row!).getByRole("button", { name: "Remove" });
}

// Every add-flow test in this file types through here, and the window draft and the
// format pick are part of the helper rather than extra steps a test can forget: both
// facts are required, so a flow that never states them cannot reach the button at all,
// and a test that skipped them would be testing a form the product no longer has. The
// format has NO preselect on the real form, and the helper states it deliberately —
// the refusal-before-stated tests below are the ones that check the empty state.
async function typeDraft(
  url: string,
  key?: string,
  window = String(FIRST.context_window),
  format = "none",
) {
  fireEvent.change(screen.getByLabelText("Endpoint base URL"), { target: { value: url } });
  if (key !== undefined) {
    fireEvent.change(screen.getByLabelText("Endpoint key"), { target: { value: key } });
  }
  fireEvent.change(screen.getByLabelText("Endpoint context window"), { target: { value: window } });
  fireEvent.change(screen.getByLabelText("Endpoint thinking format"), { target: { value: format } });
}

// A test result renders as one line: its leading span names the outcome, and on a
// failure the endpoint's own words follow it verbatim. Reading the whole line is
// how these tests pin that the verdict is NAMED, not merely coloured.
function verdictLine(): HTMLElement {
  const label = screen.getByText(
    /^(Unreachable:|Auth failed \(HTTP \d+\):|Reachable and authenticated)/,
  );
  return label.closest("p")!;
}

async function typeAndTest() {
  await typeDraft("http://box-three:11434/v1", "sk-test");
  fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
}

beforeEach(() => {
  vi.clearAllMocks();
  listModelEndpoints.mockResolvedValue(status());
  probeLocalEndpoint.mockResolvedValue({ ok: true, http_status: 200, models: ["new-model:1"] });
  probeSavedEndpoint.mockResolvedValue({ ok: true, http_status: 200, models: ["served:1"] });
  connectLocalEndpoint.mockResolvedValue({ id: "cred-3", connected: ["local"] });
  deleteLocalEndpoint.mockResolvedValue({ ok: true, connected: ["local"] });
  disconnectAgentCredential.mockResolvedValue([]);
  setEndpointContextWindow.mockResolvedValue({ ok: true, context_window: 24576 });
  setEndpointThinkingFormat.mockResolvedValue({ ok: true, thinking_format: "qwen" });
  setDefaultLocalEndpoint.mockImplementation(async (id: string | null) => ({ ok: true, default_credential_id: id }));
});

describe("AgentModelSection local endpoint list", () => {
  it("lists every connected endpoint with the models it serves", async () => {
    renderSection();

    expect(await screen.findByText("box-one")).toBeDefined();
    expect(screen.getByText("box-two")).toBeDefined();
    const row = screen.getByText("box-one").closest("li");
    expect(within(row!).getByText("llama3.1:8b")).toBeDefined();
    expect(within(row!).getByText("qwen2:7b")).toBeDefined();
    expect(within(row!).getByText(FIRST.base_url)).toBeDefined();
  });

  it("keeps an unreachable box in the list and shows the server's own reason", async () => {
    listModelEndpoints.mockResolvedValue(
      status({
        endpoints: [
          { ...FIRST, models: [], probe_error: "connect: connection refused" },
          SECOND,
        ],
      }),
    );

    renderSection();

    const row = (await screen.findByText("box-one")).closest("li");
    expect(within(row!).getByText("connect: connection refused")).toBeDefined();
  });

  it("tests before it stores, and offers only the models that test answered with", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1", "sk-test");
    // Nothing can be stored off an untested address: the model pick does not exist
    // until the box has answered for the address currently typed.
    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));

    await screen.findByRole("button", { name: "Add endpoint" });
    const picker = screen.getByLabelText("Model");
    expect(within(picker).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "new-model:1",
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Add endpoint" }));

    await waitFor(() =>
      expect(connectLocalEndpoint).toHaveBeenCalledWith(
        "http://box-three:11434/v1",
        "new-model:1",
        FIRST.context_window,
        "none",
        "sk-test",
      ),
    );
  });

  it("retires a successful test as soon as the address changes", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });

    await typeDraft("http://box-four:11434/v1");

    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });

  it("shows the probe's own failure verbatim and keeps what was typed", async () => {
    probeLocalEndpoint.mockResolvedValue({
      ok: false,
      http_status: 502,
      error_detail: "upstream refused the connection",
    });

    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1", "sk-test");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));

    expect(await screen.findByText("upstream refused the connection")).toBeDefined();
    // A 502 is the box refusing to serve, not a key being refused: it is named
    // unreachable, and the endpoint's own words are kept exactly as they arrived.
    expect(verdictLine().textContent).toBe("Unreachable: upstream refused the connection");
    expect((screen.getByLabelText("Endpoint base URL") as HTMLInputElement).value).toBe(
      "http://box-three:11434/v1",
    );
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });

  it("keeps the typed address and key when the store is refused", async () => {
    connectLocalEndpoint.mockRejectedValue(new ApiError(400, "endpoint probe failed: box is down"));

    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1", "sk-test");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });
    fireEvent.click(screen.getByRole("button", { name: "Add endpoint" }));

    expect(await screen.findByText("endpoint probe failed: box is down")).toBeDefined();
    expect((screen.getByLabelText("Endpoint base URL") as HTMLInputElement).value).toBe(
      "http://box-three:11434/v1",
    );
  });

  it("names the placeholder the probe contract demands and nothing else", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1", "sk-test");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });
    fireEvent.click(screen.getByRole("button", { name: "Add endpoint" }));
    await waitFor(() => expect(connectLocalEndpoint).toHaveBeenCalled());

    expect(probeLocalEndpoint).toHaveBeenCalledWith(
      "http://box-three:11434/v1",
      FIRST.context_window,
      "none",
      "sk-test",
      PROBE_ONLY_MODEL,
    );
  });

  it("never lets the probe placeholder reach a store request", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });
    fireEvent.click(screen.getByRole("button", { name: "Add endpoint" }));
    await waitFor(() => expect(connectLocalEndpoint).toHaveBeenCalled());

    for (const call of connectLocalEndpoint.mock.calls) {
      expect(call).not.toContain(PROBE_ONLY_MODEL);
    }
    expect(connectLocalEndpoint.mock.calls[0][1]).toBe("new-model:1");
  });

  it("surfaces the agents that pin an endpoint instead of claiming it was removed", async () => {
    deleteLocalEndpoint.mockRejectedValue(
      new ApiError(409, "API error 409", {
        detail: {
          message: "agents still pin this endpoint — re-pin or unpin them first",
          agents: [
            { id: "a1", name: "Memory curator" },
            { id: "a2", name: "Wiki curator — Project Atlas" },
          ],
        },
      }),
    );
    listModelEndpoints.mockResolvedValue(status());

    renderSection();
    fireEvent.click(await removeFirstEndpoint());
    fireEvent.click(await screen.findByRole("button", { name: "Remove endpoint" }));

    expect(await screen.findByText(/Wiki curator — Project Atlas/)).toBeDefined();
    expect(screen.getByText(/agents still pin this endpoint/)).toBeDefined();
    // Refused means nothing changed, so the list is not re-fetched as if it had.
    expect(listModelEndpoints).toHaveBeenCalledTimes(1);
  });

  it("removes an endpoint through the by-id route after a confirmation", async () => {
    renderSection();

    fireEvent.click(await removeFirstEndpoint());
    fireEvent.click(await screen.findByRole("button", { name: "Remove endpoint" }));

    await waitFor(() => expect(deleteLocalEndpoint).toHaveBeenCalledWith("cred-1"));
    await waitFor(() => expect(listModelEndpoints).toHaveBeenCalledTimes(2));
  });

  it("seeds the add-form with the address of the endpoint you just removed", async () => {
    renderSection();
    fireEvent.click(await removeFirstEndpoint());
    fireEvent.click(await screen.findByRole("button", { name: "Remove endpoint" }));

    // Reconnecting the same box must never mean retyping its address.
    await waitFor(() =>
      expect((screen.getByLabelText("Endpoint base URL") as HTMLInputElement).value).toBe(
        FIRST.base_url,
      ),
    );
    // The key stays absent — it is never held client-side — and a seed on its own
    // cannot store: the address still has to answer a test before a model exists. The
    // size is stated again here rather than carried across the removal, because the
    // removal deleted the only record of what it was: a seeded number would be a
    // default, and a default is the thing this card took out of the service layer.
    expect((screen.getByLabelText("Endpoint key") as HTMLInputElement).value).toBe("");
    expect((screen.getByLabelText("Endpoint context window") as HTMLInputElement).value).toBe("");
    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();
    expect(connectLocalEndpoint).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText("Endpoint context window"), {
      target: { value: String(FIRST.context_window) },
    });
    // The format is stated again here for the same reason the size is: the seed
    // carries the address alone, and a format preselected into the draft would be
    // the product restating a fact the owner has to state.
    fireEvent.change(screen.getByLabelText("Endpoint thinking format"), {
      target: { value: "none" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });

  it("leaves the add-form blank when the removal is refused", async () => {
    deleteLocalEndpoint.mockRejectedValue(
      new ApiError(409, "API error 409", {
        detail: { message: "agents still pin this endpoint — re-pin or unpin them first", agents: [] },
      }),
    );

    renderSection();
    fireEvent.click(await removeFirstEndpoint());
    fireEvent.click(await screen.findByRole("button", { name: "Remove endpoint" }));
    expect(await screen.findByText(/agents still pin this endpoint/)).toBeDefined();

    // Nothing was removed, so nothing may be remembered: seeding on a refusal
    // would offer to re-add an endpoint that is still connected.
    expect((screen.getByLabelText("Endpoint base URL") as HTMLInputElement).value).toBe("");
  });

  it("retires a test result that belonged to the endpoint just removed", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft(FIRST.base_url);
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });

    fireEvent.click(await removeFirstEndpoint());
    fireEvent.click(await screen.findByRole("button", { name: "Remove endpoint" }));

    // The seed brings the same address back, but the box it was tested against is
    // gone: the store button must not survive on the old test's strength.
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull(),
    );
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });

  it("reveals the key only on the endpoint the server named as the default", async () => {
    renderSection();
    await screen.findByText("box-two");

    const reveal = screen.getAllByRole("button", { name: "Show key" });
    expect(reveal).toHaveLength(1);
    expect(reveal[0]!.closest("li")?.textContent).toContain("box-one");

    fireEvent.click(reveal[0]!);
    expect(await screen.findByText(/sk-local-42/)).toBeDefined();
  });

  it("offers no key control at all when the server sent no default endpoint", async () => {
    listModelEndpoints.mockResolvedValue(status({ local: null }));

    renderSection();
    await screen.findByText("box-one");

    expect(screen.queryByRole("button", { name: "Show key" })).toBeNull();
  });

  it("reloads the list after an endpoint is added", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });
    fireEvent.click(screen.getByRole("button", { name: "Add endpoint" }));

    await waitFor(() => expect(listModelEndpoints).toHaveBeenCalledTimes(2));
  });
});

describe("AgentModelSection Test connection verdicts", () => {
  it("names a healthy box reachable and authenticated, and counts what it serves", async () => {
    probeLocalEndpoint.mockResolvedValue({ ok: true, http_status: 200, models: ["a:1", "b:2"] });

    renderSection();
    await screen.findByText("box-one");
    await typeAndTest();

    expect(
      await screen.findByText("Reachable and authenticated — serving 2 model(s)"),
    ).toBeDefined();
    // Success reads as success the way the connected pills do, so a green line
    // does not have to be parsed to be understood.
    expect(verdictLine().className).toContain("text-[var(--color-success)]");
    // The verdict is a pre-save answer only: the picker appears, nothing is stored.
    await screen.findByRole("button", { name: "Add endpoint" });
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });

  it("names a refused key an auth failure and shows the box's own words", async () => {
    probeLocalEndpoint.mockResolvedValue({
      ok: false,
      http_status: 401,
      error_detail: "token_not_found_in_db",
    });

    renderSection();
    await screen.findByText("box-one");
    await typeAndTest();

    await screen.findByText("token_not_found_in_db");
    expect(verdictLine().textContent).toBe("Auth failed (HTTP 401): token_not_found_in_db");
    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();
    expect((screen.getByLabelText("Endpoint base URL") as HTMLInputElement).value).toBe(
      "http://box-three:11434/v1",
    );
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });

  it("names a 403 refusal the same auth failure a 401 is", async () => {
    probeLocalEndpoint.mockResolvedValue({
      ok: false,
      http_status: 403,
      error_detail: "key rejected by proxy",
    });

    renderSection();
    await screen.findByText("box-one");
    await typeAndTest();

    await screen.findByText("key rejected by proxy");
    expect(verdictLine().textContent).toBe("Auth failed (HTTP 403): key rejected by proxy");
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });

  it("names a box that never answers unreachable, never an auth failure", async () => {
    probeLocalEndpoint.mockResolvedValue({
      ok: false,
      http_status: null,
      error_detail: "connection failed: connection refused",
    });

    renderSection();
    await screen.findByText("box-one");
    await typeAndTest();

    await screen.findByText("connection failed: connection refused");
    expect(verdictLine().textContent).toBe("Unreachable: connection failed: connection refused");
    // A dead box must never be dressed up as a key problem — that is the sentence
    // that sends a user hunting for a typo in a key that is fine.
    expect(screen.queryByText(/auth failed/i)).toBeNull();
    expect(verdictLine().className).not.toContain("text-[var(--color-success)]");
    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();
  });

  it("says the endpoint gave no reason when the probe sends none, instead of going blank", async () => {
    probeLocalEndpoint.mockResolvedValue({ ok: false, http_status: null });

    renderSection();
    await screen.findByText("box-one");
    await typeAndTest();

    await screen.findByText("Unreachable:");
    expect(verdictLine().textContent).toBe("Unreachable: the endpoint gave no reason");
  });

  it("keeps the plain sentence when a reachable box serves no models", async () => {
    probeLocalEndpoint.mockResolvedValue({ ok: true, http_status: 200, models: [] });

    renderSection();
    await screen.findByText("box-one");
    await typeAndTest();

    expect(
      await screen.findByText(
        "The endpoint answered but listed no models, so there is nothing to run.",
      ),
    ).toBeDefined();
    expect(screen.queryByText(/Reachable and authenticated/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();
  });

  it("retires the reachable verdict the moment the address changes", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByText(/Reachable and authenticated/);

    await typeDraft("http://box-four:11434/v1");

    // One source of truth: the verdict retires with the picker it unlocked, so no
    // stale "reachable" can survive for a box that was never dialled.
    expect(screen.queryByText(/Reachable and authenticated/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();
  });
});

describe("AgentModelSection key and OAuth providers", () => {
  it("still renders the three provider cards with their own controls", async () => {
    listModelEndpoints.mockResolvedValue(status({ connected: ["anthropic", "local"] }));

    renderSection();

    expect(await screen.findByText("Claude Code")).toBeDefined();
    expect(screen.getByText("Codex")).toBeDefined();
    expect(screen.getByText("OpenRouter")).toBeDefined();
    // Claude is already connected (so it offers Disconnect instead), Codex offers
    // both paths, and OpenRouter is key-only.
    expect(screen.getByRole("button", { name: "Disconnect" })).toBeDefined();
    expect(screen.getAllByRole("button", { name: "Sign in" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "API key" })).toHaveLength(2);
  });

  it("disconnects a key provider by provider and never sends local there", async () => {
    listModelEndpoints.mockResolvedValue(status({ connected: ["anthropic", "local"] }));

    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));

    await waitFor(() => expect(disconnectAgentCredential).toHaveBeenCalledWith("anthropic"));
    for (const call of disconnectAgentCredential.mock.calls) {
      expect(call).not.toContain("local");
    }
  });

  it("has no trace of the single-endpoint flow it replaced", async () => {
    renderSection();
    await screen.findByText("box-one");

    expect(screen.queryByRole("button", { name: "Connect endpoint" })).toBeNull();
    expect(screen.queryByText("Local model")).toBeNull();
    // One action, one name. The retired label is matched by pattern rather than
    // spelled out, so this file holds no copy of it while still pinning that no
    // spelling of it can come back, and the operator's word is what renders.
    expect(screen.queryByRole("button", { name: /test\s*endpoint/i })).toBeNull();
    expect(screen.getByRole("button", { name: "Test connection" })).toBeDefined();
  });
});

// A saved row is only as fresh as the last list load, and the list dials EVERY box,
// so refreshing one row meant reloading all of them. These tests pin the per-row
// re-test: it dials the by-id route (the stored key never reaches the browser, so a
// browser-side probe would dial keyed boxes keyless and call healthy endpoints
// refused), it answers with the same named verdicts the add-form test answers with,
// and it changes nothing else on the page.
describe("AgentModelSection per-endpoint re-test", () => {
  // With several rows on screen the only globally-unique verdict line is the
  // add-form's, so a row's own verdict is always read inside its own <li>.
  function rowOf(name: string): HTMLElement {
    return screen.getByText(name).closest("li")!;
  }

  function rowVerdict(row: HTMLElement): HTMLElement {
    const label = within(row).getByText(
      /^(Unreachable:|Auth failed \(HTTP \d+\):|Reachable and authenticated|The endpoint answered)/,
    );
    return label.closest("p")!;
  }

  // Awaiting the row here is what makes the click land on a rendered list rather
  // than on the loading state, so no test has to remember to do it first.
  async function retest(name: string): Promise<HTMLElement> {
    const row = (await screen.findByText(name)).closest("li")!;
    fireEvent.click(within(row).getByRole("button", { name: `Test connection for ${name}` }));
    return row;
  }

  it("dials the by-id route for exactly the row that was tested, and nothing else", async () => {
    renderSection();
    await screen.findByText("box-two");

    const row = await retest("box-two");
    await waitFor(() => expect(probeSavedEndpoint).toHaveBeenCalledTimes(1));

    // The id is the only thing that may leave: the pre-save probe route needs a
    // base_url plus the PROBE_ONLY_MODEL placeholder, and a stored row has to be
    // re-dialled server-side with a key this page never holds.
    expect(probeSavedEndpoint.mock.calls[0]).toEqual(["cred-2"]);
    expect(probeLocalEndpoint).not.toHaveBeenCalled();
    // And a re-check is a question, not an edit: no reload (which would re-dial
    // every other box) and no row mutation.
    expect(listModelEndpoints).toHaveBeenCalledTimes(1);
    await within(row).findByText(/Reachable and authenticated/);
  });

  it("names a stored key that has stopped working, in the box's own words", async () => {
    probeSavedEndpoint.mockResolvedValue({
      ok: false,
      http_status: 401,
      error_detail: "token_not_found_in_db: no token with that hash",
    });
    renderSection();

    const row = await retest("box-two");
    await waitFor(() =>
      expect(rowVerdict(row).textContent).toBe(
        "Auth failed (HTTP 401): token_not_found_in_db: no token with that hash",
      ),
    );
    expect(rowVerdict(row).className).toContain("text-error");
    expect(rowVerdict(row).className).not.toContain("text-[var(--color-success)]");
  });

  it("calls a box that cannot be reached unreachable, never an auth failure", async () => {
    probeSavedEndpoint.mockResolvedValue({ ok: false, http_status: 0, error_detail: "no route to host" });
    renderSection();

    const row = await retest("box-one");
    await waitFor(() => expect(rowVerdict(row).textContent).toBe("Unreachable: no route to host"));
    expect(rowVerdict(row).className).toContain("text-error");
  });

  it("says so out loud when the box refuses to give a reason", async () => {
    probeSavedEndpoint.mockResolvedValue({ ok: false, http_status: 502 });
    renderSection();

    const row = await retest("box-one");
    await waitFor(() =>
      expect(rowVerdict(row).textContent).toBe("Unreachable: the endpoint gave no reason"),
    );
  });

  it("renders the honest no-models answer for a box that serves nothing", async () => {
    probeSavedEndpoint.mockResolvedValue({ ok: true, http_status: 200, models: [] });
    renderSection();

    const row = await retest("box-one");
    await within(row).findByText(
      "The endpoint answered but listed no models, so there is nothing to run.",
    );
    expect(within(row).queryByText(/Reachable and authenticated/)).toBeNull();
  });

  it("styles a reachable box as a success, the same way the add-form test does", async () => {
    probeSavedEndpoint.mockResolvedValue({ ok: true, http_status: 200, models: ["a:1", "b:2"] });
    renderSection();

    const row = await retest("box-two");
    await waitFor(() =>
      expect(rowVerdict(row).textContent).toBe("Reachable and authenticated — serving 2 model(s)"),
    );
    expect(rowVerdict(row).className).toContain("text-[var(--color-success)]");
  });

  it("reports a refused id through the error path, on that row only", async () => {
    probeSavedEndpoint.mockRejectedValue(new ApiError(404, "no such local endpoint"));
    renderSection();
    await screen.findByText("box-two");

    const row = await retest("box-two");

    // An ApiError is the route refusing the request, not the box refusing a dial:
    // the message renders and no verdict is claimed for a probe that never ran.
    await within(row).findByText("no such local endpoint");
    expect(within(row).queryByText(/^(Unreachable:|Auth failed|Reachable)/)).toBeNull();
    expect(within(rowOf("box-one")).queryByText("no such local endpoint")).toBeNull();
  });

  it("allows one dial per row and locks only that row's own button", async () => {
    let answerProbe!: (result: unknown) => void;
    probeSavedEndpoint.mockReturnValue(new Promise((resolve) => (answerProbe = resolve)));
    renderSection();
    await screen.findByText("box-two");

    const row = await retest("box-two");
    fireEvent.click(within(row).getByRole("button", { name: "Test connection for box-two" }));
    await waitFor(() => expect(probeSavedEndpoint).toHaveBeenCalledTimes(1));

    expect(within(row).getByRole("button", { name: "Test connection for box-two" })).toBeDisabled();
    // A slow box must not hold the other rows or the row's own Remove hostage.
    expect(
      within(rowOf("box-one")).getByRole("button", { name: "Test connection for box-one" }),
    ).not.toBeDisabled();
    expect(within(row).getByRole("button", { name: "Remove" })).not.toBeDisabled();

    answerProbe({ ok: true, http_status: 200, models: ["a:1"] });
    await within(row).findByText(/Reachable and authenticated/);
  });

  // The other half of the row's freshness rule. A list load live-probes every box, so
  // the load is the fresher answer while nothing has been clicked, and the click is the
  // fresher answer afterwards — which is why the load's own refusal must retire under a
  // verdict rather than sit above it as a second, older truth about the same box.
  it("retires the load-time error once a manual re-test answers", async () => {
    listModelEndpoints.mockResolvedValue(
      status({
        endpoints: [
          { ...FIRST, models: [], probe_error: "connect: connection refused" },
          { ...SECOND, models: [], probe_error: "connect: connection refused" },
        ],
      }),
    );
    probeSavedEndpoint.mockResolvedValue({ ok: true, http_status: 200, models: ["a:1", "b:2"] });
    renderSection();

    // Both boxes were down at list time, so both rows loaded carrying that refusal.
    const row = await retest("box-one");
    await within(row).findByText(/Reachable and authenticated/);

    expect(rowVerdict(row).textContent).toBe("Reachable and authenticated — serving 2 model(s)");
    expect(within(row).queryByText("connect: connection refused")).toBeNull();
    // A re-test is a question, not an edit: the served list belongs to the last full
    // load, so a verdict must not quietly rewrite the row's chips.
    expect(within(row).queryByText("a:1")).toBeNull();
    // Row-local on purpose: box-two was never asked, so its own load-time answer stands.
    expect(within(rowOf("box-two")).getByText("connect: connection refused")).toBeDefined();
  });

  it("retires a row's verdict when a list reload brings fresher probe data", async () => {
    listModelEndpoints
      .mockResolvedValueOnce(status())
      .mockResolvedValueOnce(
        status({ endpoints: [{ ...FIRST, models: ["freshly-probed:1"] }, SECOND] }),
      );
    renderSection();
    await screen.findByText("box-one");

    const row = await retest("box-one");
    await within(row).findByText(/Reachable and authenticated/);

    // Storing another endpoint reloads the list, and that load live-probes every
    // box — by definition fresher than a verdict clicked against an earlier load.
    await typeDraft("http://box-three:11434/v1", "sk-test");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    fireEvent.click(await screen.findByRole("button", { name: "Add endpoint" }));
    await waitFor(() => expect(listModelEndpoints).toHaveBeenCalledTimes(2));

    // The call count only says the reload started; its data reaches the row one
    // render later, so both facts are pinned against the rendered row.
    await waitFor(() => {
      expect(within(row).queryByText(/Reachable and authenticated/)).toBeNull();
      expect(within(row).getByText("freshly-probed:1")).toBeDefined();
    });
  });
});

// The reasoning level is the setting this card exists to add, and the reason it is a
// setting is that the founder's box was reasoning without being asked to. So these
// pin the two ways that claim could be a lie on screen: the row showing a level the
// server never reported, and a level that looks saved but was never written.
describe("AgentModelSection per-endpoint reasoning level", () => {
  function rowOf(name: string): HTMLElement {
    return screen.getByText(name).closest("li") as HTMLElement;
  }

  function levelSelect(row: HTMLElement) {
    return within(row).getByLabelText("Reasoning") as HTMLSelectElement;
  }

  it("shows the level the server reported for that box, not a computed default", async () => {
    listModelEndpoints.mockResolvedValue(
      status({
        endpoints: [{ ...FIRST, thinking: "low" }, { ...SECOND, thinking: "high" }],
      }),
    );
    renderSection();
    await screen.findByText("box-one");

    // Each row carries its own box's level: a shared or defaulted value here would
    // show a bound that the other box's next turn does not have.
    expect(levelSelect(rowOf("box-one")).value).toBe("low");
    expect(levelSelect(rowOf("box-two")).value).toBe("high");
  });

  it("offers only the levels the server says this harness accepts", async () => {
    listModelEndpoints.mockResolvedValue(status({ thinking_levels: ["off", "low"] }));
    renderSection();
    await screen.findByText("box-one");

    const options = Array.from(levelSelect(rowOf("box-one")).options).map((o) => o.value);
    expect(options).toEqual(["off", "low"]);
    // A level `pi` does not know would be refused at the next turn, one session after
    // the click, so the browser must never be able to name one.
    expect(options).not.toContain("medium");
  });

  it("writes nothing until Save is clicked, then names the box and the level only", async () => {
    setEndpointThinking.mockResolvedValue({ ok: true, thinking: "low" });
    renderSection();
    await screen.findByText("box-one");
    const row = rowOf("box-one");

    fireEvent.change(levelSelect(row), { target: { value: "medium" } });
    expect(setEndpointThinking).not.toHaveBeenCalled();

    fireEvent.click(within(row).getByRole("button", { name: "Save level" }));
    await waitFor(() => expect(setEndpointThinking).toHaveBeenCalledWith("cred-1", "medium"));
    // The other box is untouched by a save on this one — the level is per box.
    expect(setEndpointThinking.mock.calls.length).toBe(1);
  });

  it("keeps showing the stored level and the server's own words when the save is refused", async () => {
    setEndpointThinking.mockRejectedValue(
      new ApiError(400, '{"detail":"the thinking level cannot be applied"}'),
    );
    renderSection();
    await screen.findByText("box-one");
    const row = rowOf("box-one");

    fireEvent.change(levelSelect(row), { target: { value: "high" } });
    fireEvent.click(within(row).getByRole("button", { name: "Save level" }));

    // What the box will actually do stays on screen and it is the server's word: the
    // sentence under the control still names `off`, the refusal shows verbatim, and
    // Save stays clickable because the draft and the stored level differ. The draft
    // keeps what was typed instead of being destroyed by a failed write; the claim
    // about the box is the sentence, not the selector.
    await waitFor(() => expect(within(row).getByText(/cannot be applied/)).toBeDefined());
    expect(within(row).getByText(/next turn uses off/)).toBeDefined();
    expect(within(row).getByRole("button", { name: "Save level" }).hasAttribute("disabled")).toBe(
      false
    );
  });
});

// The thinking format is the fact STAS-551 added: which wire knob the box's off-switch
// is expressed in. It is a fact about the box that nothing on this machine can detect,
// so these pin the ways that fact could be invented on screen: a format shown that the
// server never reported, a format typed but never sent, a save that looks written but
// was not, and — the honesty half — a `none` box whose screen must not claim a switch
// the box does not have.
describe("AgentModelSection per-endpoint thinking format", () => {
  function rowOf(name: string): HTMLElement {
    return screen.getByText(name).closest("li") as HTMLElement;
  }

  function formatSelect(row: HTMLElement) {
    return within(row).getByLabelText("Stop-thinking format") as HTMLSelectElement;
  }

  it("shows the format the server reported for that box, not a computed default", async () => {
    listModelEndpoints.mockResolvedValue(
      status({
        endpoints: [{ ...FIRST, thinking_format: "qwen" }, { ...SECOND, thinking_format: "none" }],
      }),
    );
    renderSection();
    await screen.findByText("box-one");

    // Each row carries its own box's format: a shared or defaulted value here would
    // claim a stop switch the other box's next turn does not have.
    expect(formatSelect(rowOf("box-one")).value).toBe("qwen");
    expect(formatSelect(rowOf("box-two")).value).toBe("none");
  });

  it("offers only the formats the server says its validator accepts", async () => {
    listModelEndpoints.mockResolvedValue(status({ thinking_formats: ["none"] }));
    renderSection();
    await screen.findByText("box-one");

    const options = Array.from(formatSelect(rowOf("box-one")).options).map((o) => o.value);
    expect(options).toEqual(["none"]);
    // A format the server would refuse is one the browser must never be able to name.
    expect(options).not.toContain("qwen");
  });

  it("writes nothing until Save is clicked, then names the box and the format only", async () => {
    setEndpointThinkingFormat.mockResolvedValue({ ok: true, thinking_format: "qwen" });
    renderSection();
    await screen.findByText("box-one");
    const row = rowOf("box-one");

    fireEvent.change(formatSelect(row), { target: { value: "qwen" } });
    expect(setEndpointThinkingFormat).not.toHaveBeenCalled();

    fireEvent.click(within(row).getByRole("button", { name: "Save format" }));
    await waitFor(() =>
      expect(setEndpointThinkingFormat).toHaveBeenCalledWith("cred-1", "qwen")
    );
    // The other box is untouched by a save on this one — the format is per box.
    expect(setEndpointThinkingFormat.mock.calls.length).toBe(1);
  });

  it("keeps showing the stored format and the server's own words when the save is refused", async () => {
    setEndpointThinkingFormat.mockRejectedValue(
      new ApiError(400, '{"detail":"the thinking format cannot be applied"}'),
    );
    renderSection();
    await screen.findByText("box-one");
    const row = rowOf("box-one");

    fireEvent.change(formatSelect(row), { target: { value: "qwen" } });
    fireEvent.click(within(row).getByRole("button", { name: "Save format" }));

    // What the box will actually do stays on screen and it is the server's word: the
    // sentence under the control still names `none`, the refusal shows verbatim, and
    // Save stays clickable because the draft and the stored format differ. The draft
    // keeps what was typed instead of being destroyed by a failed write.
    await waitFor(() => expect(within(row).getByText(/cannot be applied/)).toBeDefined());
    expect(within(row).getByText(/declares no thinking switch/)).toBeDefined();
    expect(
      within(row).getByRole("button", { name: "Save format" }).hasAttribute("disabled")
    ).toBe(false);
  });

  it("says plainly that a none box has no switch, instead of implying one is driven", async () => {
    renderSection();
    await screen.findByText("box-one");
    const row = rowOf("box-one");

    // The honesty sentence: for a `none` box the screen must not claim the product
    // silences the box — it sends no thinking instruction at all, and whether the box
    // thinks is the box's own template's business.
    expect(within(row).getByText(/turns send it no thinking instruction/)).toBeDefined();
  });

  it("names the wire shape a qwen box reads", async () => {
    listModelEndpoints.mockResolvedValue(
      status({ endpoints: [{ ...FIRST, thinking_format: "qwen" }, SECOND] }),
    );
    renderSection();
    await screen.findByText("box-one");

    expect(within(rowOf("box-one")).getByText(/chat_template_kwargs/)).toBeDefined();
  });
});

// The add-form's format pick is a required fact with no preselect: the form must refuse
// to test or store until the owner has stated it, because a format is a fact about the
// box that nothing here can detect — and a preselected `none` would be the product
// inventing the owner's assertion for him.
describe("AgentModelSection add-form format pick", () => {
  it("refuses to test until a format is stated, and carries the stated one through probe and store", async () => {
    renderSection();
    await screen.findByText("box-one");

    // Address and window are in; the format is not stated yet.
    fireEvent.change(screen.getByLabelText("Endpoint base URL"), {
      target: { value: "http://box-five:11434/v1" },
    });
    fireEvent.change(screen.getByLabelText("Endpoint context window"), {
      target: { value: String(FIRST.context_window) },
    });
    const testButton = screen.getByRole("button", { name: "Test connection" });
    expect(testButton.hasAttribute("disabled")).toBe(true);
    fireEvent.click(testButton);
    expect(probeLocalEndpoint).not.toHaveBeenCalled();

    // Stating the format unlocks the test, and the stated format is what both the
    // probe and the store carry — the server validates the doc the form states.
    fireEvent.change(screen.getByLabelText("Endpoint thinking format"), {
      target: { value: "qwen" },
    });
    expect(testButton.hasAttribute("disabled")).toBe(false);
    fireEvent.click(testButton);
    await screen.findByRole("button", { name: "Add endpoint" });
    expect(probeLocalEndpoint).toHaveBeenCalledWith(
      "http://box-five:11434/v1",
      FIRST.context_window,
      "qwen",
      null,
      PROBE_ONLY_MODEL
    );

    fireEvent.click(screen.getByRole("button", { name: "Add endpoint" }));
    await waitFor(() => expect(connectLocalEndpoint).toHaveBeenCalled());
    expect(connectLocalEndpoint.mock.calls[0][3]).toBe("qwen");
  });

  it("retires a test result the moment the stated format changes", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-six:11434/v1", undefined, String(FIRST.context_window), "none");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });

    fireEvent.change(screen.getByLabelText("Endpoint thinking format"), {
      target: { value: "qwen" },
    });
    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });
});

// The context window is the size the box's owner stated for that one box, and it is the
// number a turn's output ceiling is derived from. So these pin the three ways the claim
// could be a lie on screen: a size shown that the server never reported, a size typed but
// never sent, and a resize that looks saved but was never written.
describe("AgentModelSection per-endpoint context window", () => {
  function rowOf(name: string): HTMLElement {
    return screen.getByText(name).closest("li") as HTMLElement;
  }

  function windowField(row: HTMLElement) {
    return within(row).getByLabelText("Context window for this box") as HTMLInputElement;
  }

  it("shows the size the server reported for that box, not one this file computes", async () => {
    renderSection();
    await screen.findByText("box-one");

    // Each row carries its own box's number. One shared figure here would be the shipped
    // constant wearing a different hat: it would look per-endpoint and read as both boxes
    // being the same size, which is the bug this card removes.
    expect(windowField(rowOf("box-one")).value).toBe("32768");
    expect(windowField(rowOf("box-two")).value).toBe("245760");
    expect(within(rowOf("box-one")).getByText(/planned against 32768/)).toBeDefined();
    expect(within(rowOf("box-two")).getByText(/planned against 245760/)).toBeDefined();
  });

  it("sends the typed size to the test and to the store, not a number it picked", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1", "sk-test", "4096");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });
    fireEvent.click(screen.getByRole("button", { name: "Add endpoint" }));

    await waitFor(() => expect(connectLocalEndpoint).toHaveBeenCalled());
    expect(probeLocalEndpoint).toHaveBeenCalledWith(
      "http://box-three:11434/v1",
      4096,
      "none",
      "sk-test",
      PROBE_ONLY_MODEL,
    );
    expect(connectLocalEndpoint).toHaveBeenCalledWith(
      "http://box-three:11434/v1",
      "new-model:1",
      4096,
      "none",
      "sk-test",
    );
  });

  it("will not dial a box whose size has not been stated as a whole number", async () => {
    renderSection();
    await screen.findByText("box-one");
    const field = screen.getByLabelText("Endpoint context window") as HTMLInputElement;
    const testButton = screen.getByRole("button", { name: "Test connection" });

    fireEvent.change(screen.getByLabelText("Endpoint base URL"), {
      target: { value: "http://box-three:11434/v1" },
    });
    // The format is stated up front so the only thing this loop varies is the size:
    // a second required fact left unstated would keep the button disabled for every
    // draft and prove nothing about the size field.
    fireEvent.change(screen.getByLabelText("Endpoint thinking format"), {
      target: { value: "none" },
    });
    // Blank, a fraction, a negative and text are not token counts, and no request leaves
    // for any of them. The floor a real box may have is the server's claim to make, so
    // this refuses only what could never be a size, and 32768 — a number below no
    // server's floor but this one's — is accepted here and answered by the server.
    for (const draft of ["", "12.5", "-4096", "32k"]) {
      fireEvent.change(field, { target: { value: draft } });
      expect(testButton.hasAttribute("disabled")).toBe(true);
    }
    expect(probeLocalEndpoint).not.toHaveBeenCalled();

    fireEvent.change(field, { target: { value: "32768" } });
    expect(testButton.hasAttribute("disabled")).toBe(false);
  });

  it("retires a test result as soon as the stated size changes", async () => {
    renderSection();
    await screen.findByText("box-one");

    await typeDraft("http://box-three:11434/v1", "sk-test", "32768");
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await screen.findByRole("button", { name: "Add endpoint" });

    await typeDraft("http://box-three:11434/v1", "sk-test", "8192");

    // A verdict about a 32768-token box cannot license storing an 8192-token claim, and
    // the store sends the size the test was served with, never the one typed since.
    expect(screen.queryByRole("button", { name: "Add endpoint" })).toBeNull();
    expect(connectLocalEndpoint).not.toHaveBeenCalled();
  });

  it("writes a resize to one box only, then repeats the server's number back", async () => {
    renderSection();
    await screen.findByText("box-one");
    const row = rowOf("box-one");

    fireEvent.change(windowField(row), { target: { value: "24576" } });
    expect(setEndpointContextWindow).not.toHaveBeenCalled();

    fireEvent.click(within(row).getByRole("button", { name: "Save size" }));
    await waitFor(() => expect(setEndpointContextWindow).toHaveBeenCalledWith("cred-1", 24576));
    expect(setEndpointContextWindow.mock.calls.length).toBe(1);

    // The row now states the number the server answered with, and the other box keeps
    // its own: a resize is not a setting that spreads across endpoints.
    await waitFor(() =>
      expect(within(row).getByText(/planned against 24576/)).toBeDefined(),
    );
    expect(within(rowOf("box-two")).getByText(/planned against 245760/)).toBeDefined();
  });

  it("keeps showing the stored size and the server's own words when the resize is refused", async () => {
    setEndpointContextWindow.mockRejectedValue(
      new ApiError(400, '{"detail":"the context window cannot be changed while a models.json override is stored"}'),
    );
    renderSection();
    await screen.findByText("box-one");
    const row = rowOf("box-one");

    fireEvent.change(windowField(row), { target: { value: "24576" } });
    fireEvent.click(within(row).getByRole("button", { name: "Save size" }));

    // The sentence beside the control keeps naming the size the server holds, the refusal
    // arrives verbatim, and Save stays clickable: a failed write does not destroy the
    // number that was typed, and the claim about the box is the sentence, not the field.
    await waitFor(() => expect(within(row).getByText(/models.json override is stored/)).toBeDefined());
    expect(within(row).getByText(/planned against 32768/)).toBeDefined();
    expect(
      within(row).getByRole("button", { name: "Save size" }).hasAttribute("disabled"),
    ).toBe(false);
  });

  it("refuses every draft that is not a whole count of tokens, and only those", () => {
    // The rule the form's disabled button is derived from, pinned directly so a change
    // to what counts as a number is visible here rather than as a silent request.
    expect(parseWindow("32768")).toBe(32768);
    expect(parseWindow("  4096  ")).toBe(4096);
    expect(parseWindow("")).toBeNull();
    expect(parseWindow("12.5")).toBeNull();
    expect(parseWindow("-4096")).toBeNull();
    expect(parseWindow("32k")).toBeNull();
    expect(parseWindow("1e32768")).toBeNull();
  });
});

// The default box is the account's own model answering for its own lanes, so these pin
// the three ways this screen could lie about it: a mark shown that no server ever
// confirmed, a click that never reached the one route that writes it, and a sentence that
// overclaims what the mark moves. The mark is exclusive across rows, which is why one
// row's write changes what another row shows.
describe("AgentModelSection default endpoint", () => {
  function rowOf(name: string): HTMLElement {
    return screen.getByText(name).closest("li") as HTMLElement;
  }

  function defaultButton(row: HTMLElement) {
    return within(row).getByRole("button", { name: /^(Make|Clear) default box for / });
  }

  it("offers the mark on every row and carries it on none while the account has marked none", async () => {
    renderSection();
    await screen.findByText("box-two");

    for (const name of ["box-one", "box-two"]) {
      const button = defaultButton(rowOf(name));
      expect(button.getAttribute("aria-pressed")).toBe("false");
      expect(button.textContent).toBe("Make default box");
    }
  });

  it("carries the mark on the row the server reported and offers the other row the mark", async () => {
    listModelEndpoints.mockResolvedValue(status({ default_credential_id: SECOND.id }));
    renderSection();
    await screen.findByText("box-two");

    expect(defaultButton(rowOf("box-two")).getAttribute("aria-pressed")).toBe("true");
    expect(defaultButton(rowOf("box-two")).textContent).toBe("Default box — clear");
    expect(defaultButton(rowOf("box-one")).getAttribute("aria-pressed")).toBe("false");
  });

  it("writes the clicked row's id and nothing beside it, then carries the server's answer", async () => {
    renderSection();
    await screen.findByText("box-two");

    fireEvent.click(defaultButton(rowOf("box-two")));

    await waitFor(() => expect(setDefaultLocalEndpoint).toHaveBeenCalledWith("cred-2"));
    // One route, one field: nothing about the box's address, key or size travels.
    expect(setDefaultLocalEndpoint.mock.calls.length).toBe(1);
    // The row the server named now reads as marked, and the other one stops claiming it.
    await waitFor(() =>
      expect(defaultButton(rowOf("box-two")).getAttribute("aria-pressed")).toBe("true"),
    );
    expect(defaultButton(rowOf("box-one")).getAttribute("aria-pressed")).toBe("false");
  });

  it("clears the mark through the same route with null", async () => {
    listModelEndpoints.mockResolvedValue(status({ default_credential_id: FIRST.id }));
    renderSection();
    await screen.findByText("box-one");

    fireEvent.click(defaultButton(rowOf("box-one")));

    await waitFor(() => expect(setDefaultLocalEndpoint).toHaveBeenCalledWith(null));
    await waitFor(() =>
      expect(defaultButton(rowOf("box-one")).getAttribute("aria-pressed")).toBe("false"),
    );
  });

  it("keeps the mark where it was and shows the server's own words when the write is refused", async () => {
    setDefaultLocalEndpoint.mockRejectedValue(new ApiError(404, '{"detail":"no such endpoint"}'));
    listModelEndpoints.mockResolvedValue(status({ default_credential_id: FIRST.id }));
    renderSection();
    await screen.findByText("box-one");

    const row = rowOf("box-one");
    fireEvent.click(defaultButton(row));

    // The refusal is the server's sentence, the mark stays on the row that held it, and
    // the button stays clickable: a failed write must not read as a cleared default.
    await waitFor(() => expect(within(row).getByText(/no such endpoint/)).toBeDefined());
    expect(defaultButton(row).getAttribute("aria-pressed")).toBe("true");
  });

  it("says which lanes the mark moves and which it leaves on the server", async () => {
    renderSection();
    await screen.findByText("box-two");

    // Said once for the panel rather than once per row, and it names what is NOT moved:
    // embedding a claim the backend does not honour here would be an overclaim.
    const blurb = screen.getByText(/Marking a default moves this account onto that box/);
    expect(blurb.textContent).toMatch(/curator passes/);
    expect(blurb.textContent).toMatch(/ask-the-stash/);
    expect(blurb.textContent).toMatch(/session titles/);
    expect(blurb.textContent).toMatch(/refuse rather than fall back/);
    expect(blurb.textContent).toMatch(/does not change how\s*\n?\s*your content is embedded/);
    expect(blurb.textContent).toMatch(/does not move a turn this deployment runs on a/);
  });

  it("names a default box that is not answering as the refusal it is", async () => {
    listModelEndpoints.mockResolvedValue(
      status({
        default_credential_id: FIRST.id,
        endpoints: [{ ...FIRST, models: [], probe_error: "connection refused" }, SECOND],
      }),
    );
    renderSection();
    await screen.findByText("box-one");

    const row = rowOf("box-one");
    expect(within(row).getByText(/default box and it is not answering/)).toBeDefined();
    // The other row keeps its own verdict and borrows none of this one's complaint.
    expect(within(rowOf("box-two")).queryByText(/not answering/)).toBeNull();
  });

  it("attributes the revealed key to the row the server named when two rows share one address", async () => {
    // `connect` appends, so one address can be stored twice. The reveal follows the row
    // id the server reported, never the base URL, or a key shows on a row that does not
    // hold it.
    const twin = { ...SECOND, base_url: FIRST.base_url };
    listModelEndpoints.mockResolvedValue(
      status({
        endpoints: [FIRST, twin],
        local: { ...DEFAULT_DOC, credential_id: twin.id },
      }),
    );
    renderSection();
    await screen.findByText("box-two");

    const reveal = screen.getAllByRole("button", { name: "Show key" });
    expect(reveal).toHaveLength(1);
    expect(reveal[0]!.closest("li")?.textContent).toContain("box-two");

    fireEvent.click(reveal[0]!);
    expect(await screen.findByText(/sk-local-42/)).toBeDefined();
  });
});
