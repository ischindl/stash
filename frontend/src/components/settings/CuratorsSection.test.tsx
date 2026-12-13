import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, type Curator, type ScopedLane } from "@/lib/api";
import { ConfirmDialogProvider } from "../ConfirmDialog";
import CuratorsSection from "./CuratorsSection";

const listCurators = vi.fn();
const listModelEndpoints = vi.fn();
const listSessionFolders = vi.fn();
const patchCurator = vi.fn();
const createCurator = vi.fn();
const deleteCurator = vi.fn();
const drainCuratorHistory = vi.fn();

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    listCurators: () => listCurators(),
    listModelEndpoints: () => listModelEndpoints(),
    listSessionFolders: () => listSessionFolders(),
    patchCurator: (...args: unknown[]) => patchCurator(...args),
    createCurator: (...args: unknown[]) => createCurator(...args),
    deleteCurator: (...args: unknown[]) => deleteCurator(...args),
    drainCuratorHistory: (...args: unknown[]) => drainCuratorHistory(...args),
  };
});

// Two boxes: the server returns them oldest-first, so an unpinned curator resolves
// against box-one and only box-one.
const BOX_ONE = { id: "cred-1", name: "box-one", base_url: "http://box-one:11434/v1", models: ["llama3.1:8b", "qwen2:7b"] };
const BOX_TWO = { id: "cred-2", name: "box-two", base_url: "http://box-two:11434/v1", models: ["gemma3:4b"] };

function curator(over: Partial<Curator>): Curator {
  return {
    id: "cur-x",
    name: "Curator",
    model_provider: null,
    model_id: null,
    credential_id: null,
    digest_provider: null,
    digest_model_id: null,
    run_mode: "scheduled",
    schedule_cron: "0 2 * * *",
    curator_wiki: "internal",
    curator_folder_id: null,
    curated_through: null,
    last_run_at: null,
    last_run_outcome: null,
    last_run_error: null,
    next_run_at: "2026-09-09T02:00:00Z",
    // The server resolves the effective ceiling; these are fixtures, so each row
    // carries its own number rather than one shared stand-in for a default.
    turn_timeout_seconds: null,
    effective_turn_timeout_seconds: 720,
    // Each row carries its own worked-run count; a test that cares about the
    // allowance overrides this rather than sharing one stand-in across all of them.
    month_run_count: 0,
    month_run_anchor: "2026-09-01",
    // The guard vocabulary is closed and server-written; a fixture row starts with
    // no stopped chain, and a test that cares overrides it rather than sharing one.
    chain_stop_guard: null,
    chain_stop_at: null,
    ...over,
  };
}

/** What `listCurators` answers now: the rows, the account's monthly ceiling, and
 *  the sentence about who answers a scoped lane right now.
 *
 *  The ceiling describes the account rather than a curator, so it travels on the
 *  envelope and no row carries it. A test that needs an account with no cap passes
 *  null explicitly, because the component has to read that as unlimited and never
 *  as a zero or a numeral it invented. The scoped-lane block is required on every
 *  envelope: the hosted shape is the default fixture, and a test that cares about
 *  another origin passes its own.
 */
const HOSTED_SCOPED_LANE: ScopedLane = {
  origin: "deployment_cloud_key",
  endpoint: null,
  model_id: null,
  detail: "This deployment answers scoped curator lanes on its own backend key.",
  inherit_label: "Default (the backend's key)",
};

function listResponse(
  curators: Curator[],
  freeRunsPerMonth: number | null = 10,
  scopedLane: ScopedLane = HOSTED_SCOPED_LANE,
) {
  return { curators, free_runs_per_month: freeRunsPerMonth, scoped_lane: scopedLane };
}

// The workspace pair every account can have (the shared-wiki one only exists on the
// developer platform, so the section must cope with it being absent too) plus two
// project curators: one pinned to box-one and scheduled, one pinned to box-two and
// idle.
const WORKSPACE = curator({ id: "cur-ws", next_run_at: "2026-09-09T02:00:00Z" });
const EXTERNAL = curator({ id: "cur-ex", name: "External curator", curator_wiki: "external", schedule_cron: "0 5 * * *" });
// The two rows the ceiling tests drive are both workspace lanes, because only a lane
// the server resolves a workspace for has a ceiling to show: WORKSPACE sits on the
// deployment default, SCOPED_PINNED carries its own number.
const SCOPED_PINNED = curator({
  id: "cur-scoped-pinned",
  curator_wiki: "external",
  schedule_cron: "0 5 * * *",
  turn_timeout_seconds: 1200,
  effective_turn_timeout_seconds: 1200,
});
// A project lane resolves no ceiling at all, so every folder fixture reports null
// rather than a number nothing on that lane would ever read.
function folderCurator(over: Partial<Curator>): Curator {
  return curator({ effective_turn_timeout_seconds: null, ...over });
}
const ATLAS = folderCurator({
  id: "cur-a",
  name: "Curator: Project Atlas",
  curator_folder_id: "f-atlas",
  folder_name: "Project Atlas",
  model_provider: "local",
  credential_id: "cred-1",
  model_id: "llama3.1:8b",
  schedule_cron: "0 4 * * *",
  event_backlog: {
    distinct_events: 7,
    raw_rows: 9,
    distinct_sessions: 2,
    // A closed drain: the readout counted from the lane's one live position, so the
    // row needs no clause about a drain.
    read_from: "2026-08-01T03:00:00+00:00",
    draining: false,
    drain_estimate: null,
  },
});
// Beanie keeps a stored ceiling from before its lane stopped resolving one: the row
// must not render it, because that number is not what bounds this curator's run.
const BEANIE = folderCurator({
  id: "cur-b",
  name: "Curator: Beanie",
  curator_folder_id: "f-beanie",
  folder_name: "Beanie",
  model_provider: "local",
  credential_id: "cred-2",
  model_id: "gemma3:4b",
  digest_provider: "local",
  digest_model_id: "gemma3:4b",
  schedule_cron: null,
  next_run_at: null,
  turn_timeout_seconds: 1200,
});

function renderSection() {
  return render(
    <ConfirmDialogProvider>
      <CuratorsSection />
    </ConfirmDialogProvider>,
  );
}

async function rowNamed(name: string): Promise<HTMLElement> {
  const row = (await screen.findByText(name)).closest("li");
  if (!row) throw new Error(`no curator row for ${name}`);
  return row;
}

async function picker(label: string, row: HTMLElement) {
  const all = await screen.findAllByRole("combobox", { name: label });
  return all.find((el) => row.contains(el));
}

function optionValues(select: HTMLElement): string[] {
  return within(select as HTMLElement).getAllByRole("option").map((o) => o.textContent ?? "");
}

beforeEach(() => {
  vi.clearAllMocks();
  listCurators.mockResolvedValue(listResponse([WORKSPACE, EXTERNAL, ATLAS, BEANIE]));
  listModelEndpoints.mockResolvedValue({ connected: ["local"], endpoints: [BOX_ONE, BOX_TWO], local: null });
  listSessionFolders.mockResolvedValue({
    folders: [
      { id: "f-default", name: "Default", is_default: true, share_wiki: false },
      { id: "f-atlas", name: "Project Atlas", is_default: false, share_wiki: false },
      { id: "f-beanie", name: "Beanie", is_default: false, share_wiki: false },
      { id: "f-notes", name: "Notes", is_default: false, share_wiki: true },
    ],
  });
  patchCurator.mockImplementation(async (_id: string, patch: Record<string, unknown>) => ({
    ...ATLAS,
    ...patch,
  }));
  createCurator.mockResolvedValue(ATLAS);
  deleteCurator.mockResolvedValue({ ok: true });
  drainCuratorHistory.mockResolvedValue(undefined);
});

describe("CuratorsSection rows", () => {
  it("names every curator, workspace ones and project ones alike", async () => {
    renderSection();

    expect(await screen.findByText("Workspace curator")).toBeDefined();
    expect(screen.getByText("Shared-wiki curator")).toBeDefined();
    expect(screen.getByText("Project Atlas")).toBeDefined();
    expect(screen.getByText("Beanie")).toBeDefined();
  });

  it("says so when the project behind a curator is gone", async () => {
    listCurators.mockResolvedValue(listResponse([
      folderCurator({ id: "cur-gone", curator_folder_id: "f-gone", folder_name: null }),
    ]));

    renderSection();

    expect(await screen.findByText("Curator of a deleted project")).toBeDefined();
  });

  it("says when the unread figure belongs to a history drain, not to the watermark", async () => {
    // One count, two positions. While a history drain is in flight its backlog sits
    // BEHIND the nightly watermark and the watermark does not move until the drain
    // retires, so the same number means something else depending on which position it
    // was counted from, and the row has to say which it was. A lane with no position
    // named at all claims only its count.
    listCurators.mockResolvedValue(
      listResponse([
        folderCurator({
          id: "cur-draining",
          name: "Curator: Project Atlas",
          curator_folder_id: "f-atlas",
          folder_name: "Project Atlas",
          event_backlog: {
            distinct_events: 7,
            raw_rows: 9,
            distinct_sessions: 2,
            read_from: "2026-01-05T03:00:00+00:00",
            draining: true,
            drain_estimate: null,
          },
        }),
        folderCurator({
          id: "cur-unread",
          name: "Curator: Beanie",
          curator_folder_id: "f-beanie",
          folder_name: "Beanie",
          event_backlog: {
            distinct_events: 7,
            raw_rows: 9,
            distinct_sessions: 2,
            read_from: null,
            draining: false,
            drain_estimate: null,
          },
        }),
      ]),
    );

    renderSection();

    const draining = await rowNamed("Project Atlas");
    expect(within(draining).getByText("7 unread events during a history drain")).toBeDefined();

    const neverRead = await rowNamed("Beanie");
    expect(within(neverRead).getByText("7 unread events")).toBeDefined();
  });

  it("shows the backlog the server counted and the schedule state it reports", async () => {
    renderSection();

    // The row also carries a switch labelled "Idle", so the state chip is picked out
    // by its own element rather than by the shared word.
    const atlas = await rowNamed("Project Atlas");
    expect(within(atlas).getByText("7 unread events")).toBeDefined();
    expect(within(atlas).queryByText("Idle", { selector: "span.rounded-full" })).toBeNull();
    expect(within(atlas).getByRole("switch").getAttribute("aria-checked")).toBe("false");

    const beanie = await rowNamed("Beanie");
    expect(within(beanie).getByText("Idle", { selector: "span.rounded-full" })).toBeDefined();
  });
});

describe("CuratorsSection model picker", () => {
  it("writes a choice as the local provider plus the box and the model", async () => {
    renderSection();
    const atlas = await rowNamed("Project Atlas");

    fireEvent.change((await picker("Model", atlas))!, {
      target: { value: "cred-2⋄gemma3:4b" },
    });

    await waitFor(() =>
      expect(patchCurator).toHaveBeenCalledWith("cur-a", {
        model_provider: "local",
        credential_id: "cred-2",
        model_id: "gemma3:4b",
      }),
    );
  });

  it("clears all three pins explicitly on inherit, which is what inheritance means", async () => {
    renderSection();
    const atlas = await rowNamed("Project Atlas");

    fireEvent.change((await picker("Model", atlas))!, { target: { value: "" } });

    await waitFor(() =>
      expect(patchCurator).toHaveBeenCalledWith("cur-a", {
        model_provider: null,
        model_id: null,
        credential_id: null,
      }),
    );
  });

  it("offers the model list grouped by box and keeps an orphaned model visible", async () => {
    listCurators.mockResolvedValue(listResponse([
      folderCurator({
        id: "cur-orphan",
        curator_folder_id: "f-atlas",
        folder_name: "Project Atlas",
        model_provider: "local",
        credential_id: "cred-1",
        model_id: "removed-last-night:1",
      }),
    ]));

    renderSection();
    const atlas = await rowNamed("Project Atlas");
    const select = (await picker("Model", atlas))!;

    // The stored model is still what this curator runs, so it must read as the
    // current choice rather than falling back to an inheritance label.
    expect((select as HTMLSelectElement).value).toBe("cred-1⋄removed-last-night:1");
    expect(optionValues(select)).toContain("removed-last-night:1 (not on this endpoint)");
    expect(within(select as HTMLElement).getByText("qwen2:7b")).toBeDefined();
    expect(within(select as HTMLElement).getByText("gemma3:4b")).toBeDefined();
  });

  it("words inheritance the way each row kind actually resolves", async () => {
    renderSection();
    const workspace = await rowNamed("Workspace curator");
    const atlas = await rowNamed("Project Atlas");

    expect(optionValues((await picker("Model", workspace))!)[0]).toBe(
      // A scoped lane answers on one provider per run, and which one that is right
      // now is the server's answer to read — the picker shows the envelope's string,
      // never a label the browser composes.
      HOSTED_SCOPED_LANE.inherit_label,
    );
    expect(optionValues((await picker("Model", atlas))!)[0]).toBe("Inherit the default curator");
  });

  it("renders the server's scoped-lane sentence and picker label, not a client copy", async () => {
    const deploymentLane: ScopedLane = {
      origin: "deployment_endpoint",
      endpoint: "http://192.168.12.40:8000/v1",
      model_id: "qwen3-coder",
      detail:
        "This deployment answers scoped curator lanes on its named endpoint http://192.168.12.40:8000/v1 (model qwen3-coder).",
      inherit_label:
        "Default (the endpoint this deployment names: http://192.168.12.40:8000/v1)",
    };
    listCurators.mockResolvedValue(listResponse([WORKSPACE, EXTERNAL, ATLAS, BEANIE], 10, deploymentLane));

    renderSection();
    await screen.findByText("Workspace curator");

    // The sentence renders once, above the rows, verbatim from the envelope.
    expect(screen.getAllByText(deploymentLane.detail)).toHaveLength(1);
    // A scoped row's picker label is the server's string, not the old hard-coded literal.
    const workspace = await rowNamed("Workspace curator");
    const select = (await picker("Model", workspace))!;
    expect(optionValues(select)[0]).toBe(deploymentLane.inherit_label);
    expect(optionValues(select)).not.toContain(
      "Default (the backend’s key, or its oldest connected endpoint)",
    );
  });
});

describe("CuratorsSection digest picker", () => {
  it("offers a digest on project curators and never on a workspace one", async () => {
    renderSection();
    await screen.findByText("Project Atlas");

    expect(screen.getAllByRole("combobox", { name: "Digest" })).toHaveLength(2);
    const workspace = await rowNamed("Workspace curator");
    const external = await rowNamed("Shared-wiki curator");
    expect(within(workspace).queryByRole("combobox", { name: "Digest" })).toBeNull();
    expect(within(external).queryByText(/Digest/)).toBeNull();
  });

  it("offers only what the box that curator pins serves", async () => {
    renderSection();
    const atlas = await rowNamed("Project Atlas");
    const beanie = await rowNamed("Beanie");

    // Atlas pins box-one, Beanie pins box-two: a digest inherits that same pin, so
    // the two rows must not see each other's models.
    expect(optionValues((await picker("Digest", atlas))!)).toEqual([
      "None (single-phase)",
      "llama3.1:8b",
      "qwen2:7b",
    ]);
    expect(within(atlas).getByText("on box-one")).toBeDefined();
    expect(optionValues((await picker("Digest", beanie))!)).toEqual([
      "None (single-phase)",
      "gemma3:4b",
    ]);
    expect(within(beanie).getByText("on box-two")).toBeDefined();
  });

  it("writes a digest as the local provider plus the model, and clears both on none", async () => {
    renderSection();
    const atlas = await rowNamed("Project Atlas");
    fireEvent.change((await picker("Digest", atlas))!, { target: { value: "qwen2:7b" } });
    await waitFor(() =>
      expect(patchCurator).toHaveBeenCalledWith("cur-a", {
        digest_provider: "local",
        digest_model_id: "qwen2:7b",
      }),
    );

    const beanie = await rowNamed("Beanie");
    fireEvent.change((await picker("Digest", beanie))!, { target: { value: "" } });
    await waitFor(() =>
      expect(patchCurator).toHaveBeenCalledWith("cur-b", {
        digest_provider: null,
        digest_model_id: null,
      }),
    );
  });
});

describe("CuratorsSection schedule", () => {
  it("saves an edited cron and refuses to send a blank one", async () => {
    renderSection();
    const atlas = await rowNamed("Project Atlas");
    const field = within(atlas).getByLabelText("Schedule") as HTMLInputElement;

    expect(field.value).toBe("0 4 * * *");
    fireEvent.change(field, { target: { value: " 15 6 * * * " } });
    fireEvent.click(within(atlas).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(patchCurator).toHaveBeenCalledWith("cur-a", { schedule_cron: "15 6 * * *" }));

    fireEvent.change(field, { target: { value: "   " } });
    expect((within(atlas).getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("has no idle switch on a workspace curator, which the server refuses", async () => {
    renderSection();
    await screen.findByText("Project Atlas");

    expect(screen.getAllByRole("switch")).toHaveLength(2);
    const workspace = await rowNamed("Workspace curator");
    expect(within(workspace).queryByRole("switch")).toBeNull();
  });

  it("clears the schedule to null when the switch is turned on", async () => {
    renderSection();
    const atlas = await rowNamed("Project Atlas");

    fireEvent.click(within(atlas).getByRole("switch"));

    await waitFor(() => expect(patchCurator).toHaveBeenCalledWith("cur-a", { schedule_cron: null }));
  });

  it("installs the nightly cron when a curator is switched off idle", async () => {
    renderSection();
    const beanie = await rowNamed("Beanie");
    const idleSwitch = within(beanie).getByRole("switch");

    expect(idleSwitch.getAttribute("aria-checked")).toBe("true");
    expect(within(beanie).queryByRole("button", { name: "Save" })).toBeNull();
    expect((within(beanie).getByLabelText("Schedule") as HTMLInputElement).disabled).toBe(true);

    fireEvent.click(idleSwitch);

    await waitFor(() => expect(patchCurator).toHaveBeenCalledWith("cur-b", { schedule_cron: "0 3 * * *" }));
  });

  it("renders the server's refusal instead of a silent no-op", async () => {
    patchCurator.mockRejectedValue(new ApiError(400, "invalid schedule_cron"));

    renderSection();
    const atlas = await rowNamed("Project Atlas");
    fireEvent.click(within(atlas).getByRole("button", { name: "Save" }));

    expect(await screen.findByText("invalid schedule_cron")).toBeDefined();
    expect(listCurators).toHaveBeenCalledTimes(1);
  });
});

describe("CuratorsSection create and delete", () => {
  it("offers only projects that have no curator and no Default catch-all", async () => {
    renderSection();
    const select = (await screen.findByRole("combobox", { name: "Project" }))!;

    expect(optionValues(select as HTMLElement)).toEqual(["Choose a project", "Notes"]);
  });

  it("creates a curator for the chosen project and reloads the list", async () => {
    renderSection();
    const select = (await screen.findByRole("combobox", { name: "Project" }))!;

    fireEvent.change(select, { target: { value: "f-notes" } });
    fireEvent.click(screen.getByRole("button", { name: "Add curator" }));

    await waitFor(() => expect(createCurator).toHaveBeenCalledWith({ folder_id: "f-notes" }));
    await waitFor(() => expect(listCurators).toHaveBeenCalledTimes(2));
  });

  it("deletes a project curator only after a confirmation", async () => {
    renderSection();
    const atlas = await rowNamed("Project Atlas");

    fireEvent.click(within(atlas).getByRole("button", { name: "Delete" }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(deleteCurator).not.toHaveBeenCalled();

    fireEvent.click(within(atlas).getByRole("button", { name: "Delete" }));
    fireEvent.click(await screen.findByRole("button", { name: "Delete curator" }));

    await waitFor(() => expect(deleteCurator).toHaveBeenCalledWith("cur-a"));
    await waitFor(() => expect(listCurators).toHaveBeenCalledTimes(2));
  });

  it("offers no delete on the permanent workspace rows", async () => {
    renderSection();
    await screen.findByText("Project Atlas");

    // Atlas and Beanie are the only deletable rows; the two workspace rows refuse deletion.
    expect(screen.getAllByRole("button", { name: "Delete" })).toHaveLength(2);
  });
});

// On a stack with no backend key and no connected model endpoint, every tick of
// every scheduled curator records `skipped_no_credential` and the watchdog stays
// quiet by design — a designed skip is a resolved outcome. The row is therefore
// the only place that state can become visible, and a self-hoster reading
// "Next run tomorrow" while the Memory wiki never grows is the failure this
// guards against.
describe("CuratorsSection blocked state", () => {
  it("states which curator cannot run and exactly what to connect", async () => {
    listCurators.mockResolvedValue(listResponse([
      curator({ id: "cur-blocked", last_run_outcome: "skipped_no_credential" }),
    ]));

    renderSection();
    const row = await rowNamed("Workspace curator");

    expect(within(row).getByText("No model connected")).toBeDefined();
    // The badge alone is not actionable: the row has to name both remedies.
    const remedy = within(row).getByText(/ANTHROPIC_API_KEY/).textContent ?? "";
    expect(remedy).toMatch(/Cloud agent model/);
    // Half of those remedies are a box, not a key: a stack with no cloud key is
    // the stack that curates on the endpoint its own console connects.
    expect(remedy).toMatch(/local model endpoint/i);
    // A blocked curator's next tick is another skip, so the date is not its state.
    expect(within(row).queryByText(/Next run/)).toBeNull();
  });

  it("says nothing for the outcomes that are a healthy tick", async () => {
    listCurators.mockResolvedValue(listResponse([
      curator({ id: "cur-ran", last_run_outcome: "ran" }),
      curator({ id: "cur-clean", last_run_outcome: "skipped_no_changes" }),
      curator({ id: "cur-never", last_run_outcome: null }),
    ]));

    renderSection();
    // All three are healthy scheduled rows: each keeps its own schedule chip.
    expect(await screen.findAllByText(/Next run/)).toHaveLength(3);
    expect(screen.queryByText("No model connected")).toBeNull();
    expect(screen.queryByText("Allowance spent")).toBeNull();
  });

  // A spent allowance is a designed skip like a missing model — no error row, no
  // watchdog alert, and it repeats every tick — but it is not the same thing. A
  // missing model needs the user to act and never clears on its own; a spent
  // allowance needs no action and clears at the month boundary. Saying "no changes"
  // for the second one is what this row used to do, and it read as a healthy
  // schedule that had simply found nothing to do.
  it("states a spent allowance as its own block, and names when it clears", async () => {
    listCurators.mockResolvedValue(
      listResponse([
        curator({ id: "cur-spent", last_run_outcome: "skipped_credits", month_run_count: 10 }),
        curator({
          id: "cur-paused-credits",
          curator_wiki: "external",
          schedule_cron: null,
          next_run_at: null,
          last_run_outcome: "skipped_credits",
          month_run_count: 10,
        }),
      ]),
    );

    renderSection();
    const spent = await rowNamed("Workspace curator");

    expect(within(spent).getByText("Allowance spent")).toBeDefined();
    expect(within(spent).getByText(/first day of next month/)).toBeDefined();
    expect(within(spent).getByText("10 of 10 free runs used this month.")).toBeDefined();
    // Its next tick is another skip, so the date is not its state.
    expect(within(spent).queryByText(/Next run/)).toBeNull();

    // The user turned the second one off; the spent allowance is not why it is idle.
    const paused = await rowNamed("Shared-wiki curator");
    expect(within(paused).getByText("Idle", { selector: "span.rounded-full" })).toBeDefined();
    expect(within(paused).queryByText("Allowance spent")).toBeNull();
  });

  it("leaves a paused curator labelled Idle even after a blocked tick", async () => {
    listCurators.mockResolvedValue(listResponse([
      curator({ id: "cur-paused", schedule_cron: null, next_run_at: null, last_run_outcome: "skipped_no_credential" }),
    ]));

    renderSection();
    const row = await rowNamed("Workspace curator");

    // The user turned it off; the block is not why it is not running.
    expect(within(row).getByText("Idle", { selector: "span.rounded-full" })).toBeDefined();
    expect(within(row).queryByText("No model connected")).toBeNull();
  });
});

// A run ceiling is one curator's own number, and this row is the only place an
// operator can set it - on the lane whose run resolves one. The control therefore
// never shows a number it invented: an unset ceiling renders an empty field beside
// the server's own effective value, so "this curator was tuned" and "it is on the
// deployment default" cannot look alike. A row whose lane resolves no ceiling shows
// one sentence, no control, and no digit, which the last case pins.
describe("CuratorsSection run ceiling", () => {
  it("sends a typed ceiling as that curator's own number", async () => {
    listCurators.mockResolvedValue(listResponse([WORKSPACE]));

    renderSection();
    const row = await rowNamed("Workspace curator");
    const field = within(row).getByLabelText("Run ceiling") as HTMLInputElement;

    expect(field.value).toBe("");
    expect(field.placeholder).toBe("720");

    fireEvent.change(field, { target: { value: "900" } });
    fireEvent.click(within(row).getByRole("button", { name: "Save ceiling" }));

    await waitFor(() =>
      expect(patchCurator).toHaveBeenCalledWith("cur-ws", { turn_timeout_seconds: 900 }),
    );
  });

  it("clears back to the deployment default with an explicit null", async () => {
    listCurators.mockResolvedValue(listResponse([SCOPED_PINNED]));

    renderSection();
    const row = await rowNamed("Shared-wiki curator");

    expect((within(row).getByLabelText("Run ceiling") as HTMLInputElement).value).toBe("1200");

    fireEvent.click(within(row).getByRole("button", { name: "Deployment default" }));

    await waitFor(() =>
      expect(patchCurator).toHaveBeenCalledWith("cur-scoped-pinned", {
        turn_timeout_seconds: null,
      }),
    );
  });

  it("leaves saving disabled for a ceiling too broken for the server to accept", async () => {
    listCurators.mockResolvedValue(listResponse([WORKSPACE]));

    renderSection();
    const row = await rowNamed("Workspace curator");
    const field = within(row).getByLabelText("Run ceiling") as HTMLInputElement;
    const save = within(row).getByRole("button", { name: "Save ceiling" }) as HTMLButtonElement;

    for (const unusable of ["", "  ", "0", "-4", "12.5"]) {
      fireEvent.change(field, { target: { value: unusable } });
      expect(save.disabled).toBe(true);
    }

    fireEvent.change(field, { target: { value: "60" } });
    expect(save.disabled).toBe(false);
  });

  it("renders the server's refusal instead of a ceiling that was never stored", async () => {
    listCurators.mockResolvedValue(listResponse([WORKSPACE]));
    patchCurator.mockRejectedValue(
      new ApiError(
        400,
        "turn_timeout_seconds must be between 1 and 1499 seconds; 1500 is refused because the worker bounds a task at 1500 seconds",
      ),
    );

    renderSection();
    const row = await rowNamed("Workspace curator");
    fireEvent.change(within(row).getByLabelText("Run ceiling"), { target: { value: "1500" } });
    fireEvent.click(within(row).getByRole("button", { name: "Save ceiling" }));

    expect(await screen.findByText(/worker bounds a task at 1500 seconds/)).toBeDefined();
    // The row never reloads as though the save had landed, so no phantom ceiling.
    expect(listCurators).toHaveBeenCalledTimes(1);
  });

  // The honest half of the rule, guarded the other way too: a lane that does resolve
  // a ceiling must keep stating the server's exact number, so no future change can
  // fix the case below by silencing this one.
  it("states which number the next run will actually use", async () => {
    listCurators.mockResolvedValue(listResponse([WORKSPACE, SCOPED_PINNED]));

    renderSection();
    const scoped = await rowNamed("Workspace curator");
    const pinned = await rowNamed("Shared-wiki curator");

    expect(within(scoped).getByText(/uses 720/)).toBeDefined();
    expect(within(pinned).getByText(/uses 1200/)).toBeDefined();
    expect((within(pinned).getByLabelText("Run ceiling") as HTMLInputElement).placeholder).toBe(
      "1200",
    );
  });

  it("shows one sentence and no ceiling control on a lane that resolves none", async () => {
    listCurators.mockResolvedValue(listResponse([ATLAS, BEANIE]));

    renderSection();
    const atlas = await rowNamed("Project Atlas");
    const beanie = await rowNamed("Beanie");

    for (const row of [atlas, beanie]) {
      expect(within(row).getByText(/no per-curator ceiling/)).toBeDefined();
      expect(within(row).queryByLabelText("Run ceiling")).toBeNull();
      expect(within(row).queryByRole("spinbutton")).toBeNull();
      expect(within(row).queryByRole("button", { name: "Save ceiling" })).toBeNull();
      expect(within(row).queryByRole("button", { name: "Deployment default" })).toBeNull();
    }
    // No digit survives, not even one the row's own column still holds: Beanie's
    // stored 1200 predates its lane resolving no ceiling and must not be rendered.
    expect(atlas.textContent).not.toContain("720");
    expect(beanie.textContent).not.toContain("1200");
  });
});

describe("CuratorsSection allowance line", () => {
  it("states the runs worked against the account's ceiling", async () => {
    listCurators.mockResolvedValue(
      listResponse([curator({ id: "cur-ws", month_run_count: 3 })], 10),
    );

    renderSection();
    const row = await rowNamed("Workspace curator");

    // Both numerals come from the response, so the sentence is checked whole rather
    // than as a number plucked out of it: a ceiling copied into the component would
    // make it wrong in silence.
    expect(within(row).getByText("3 of 10 free runs used this month.")).toBeDefined();
  });

  it("renders no line for an account the allowance does not bound", async () => {
    listCurators.mockResolvedValue(
      listResponse([curator({ id: "cur-ws", month_run_count: 41 })], null),
    );

    renderSection();
    const row = await rowNamed("Workspace curator");

    // The response says this account has no cap. Every careless handling of that
    // null — a nullish default of zero, a falsy-or, a ceiling defaulted to ten —
    // lands here as a numeral stating a limit the account does not have.
    expect(within(row).queryByText(/free runs used this month/)).toBeNull();
  });

  it("renders no line for a lane that has never charged the allowance", async () => {
    listCurators.mockResolvedValue(
      listResponse([curator({ id: "cur-local", month_run_count: 0, last_run_outcome: "ran" })], 10),
    );

    renderSection();
    const row = await rowNamed("Workspace curator");

    // A curator on the customer's own endpoint is never metered, so its counter is
    // provably zero: "0 of 10 used" would imply a metering that never happened.
    expect(within(row).queryByText(/free runs used this month/)).toBeNull();
  });

  it("renders no allowance state at all while the list is still in flight", async () => {
    // An unset value and a server-said null look identical to a fallback that
    // defaults the ceiling, which would state a cap to an uncapped account on every
    // single load.
    listCurators.mockReturnValue(new Promise(() => null));

    renderSection();

    expect(await screen.findByText("Loading…")).toBeDefined();
    expect(screen.queryByText(/free runs used this month/)).toBeNull();
  });
});

describe("CuratorsSection drain control", () => {
  it("puts the drain control on every row, workspace and scoped alike", async () => {
    renderSection();

    // The control is on every row: a scoped or External lane is a legitimate drain
    // target, and the refusals are the row's own answers.
    for (const name of ["Workspace curator", "Shared-wiki curator", "Project Atlas", "Beanie"]) {
      const row = await rowNamed(name);
      expect(within(row).getByRole("button", { name: "Drain now" })).toBeDefined();
    }
  });

  it("dispatches one drain and reads the queued note off the row", async () => {
    listCurators.mockResolvedValue(listResponse([ATLAS]));

    renderSection();
    const atlas = await rowNamed("Project Atlas");
    fireEvent.click(within(atlas).getByRole("button", { name: "Drain now" }));

    await waitFor(() => expect(drainCuratorHistory).toHaveBeenCalledWith("cur-a"));
    expect(await screen.findByText(/Drain queued/)).toBeDefined();
    // The row refreshes: the backlog and the estimate come back on the list.
    await waitFor(() => expect(listCurators).toHaveBeenCalledTimes(2));
  });

  it("renders the server's refusal instead of a silent no-op", async () => {
    listCurators.mockResolvedValue(listResponse([ATLAS]));
    drainCuratorHistory.mockRejectedValue(
      new ApiError(
        409,
        "Nothing left to drain: this curator has 0 unread events and no history drain open.",
      ),
    );

    renderSection();
    const atlas = await rowNamed("Project Atlas");
    fireEvent.click(within(atlas).getByRole("button", { name: "Drain now" }));

    expect(await screen.findByText(/0 unread events/)).toBeDefined();
    // A refused press never moves the row's dispatch state.
    expect(listCurators).toHaveBeenCalledTimes(1);
  });

  it("says which guard stopped the chain on the row that stopped it", async () => {
    listCurators.mockResolvedValue(
      listResponse([
        curator({ id: "cur-stopped", chain_stop_guard: "no_progress", chain_stop_at: "2026-09-08T02:10:00Z" }),
        curator({ id: "cur-running", curator_wiki: "external", schedule_cron: "0 5 * * *" }),
      ]),
    );

    renderSection();

    const stopped = await rowNamed("Workspace curator");
    expect(
      within(stopped).getByText(/chain stopped here because the last pass advanced nothing/),
    ).toBeDefined();

    // A row that never stopped a chain says nothing, and says it on every load.
    const running = await rowNamed("Shared-wiki curator");
    expect(within(running).queryByText(/chain stopped here/)).toBeNull();
  });

  it("says what a switched-off lane costs, and what restores it", async () => {
    listCurators.mockResolvedValue(
      listResponse([curator({ id: "cur-off", schedule_cron: null, next_run_at: null })]),
    );

    renderSection();

    const row = await rowNamed("Workspace curator");
    expect(within(row).getByText(/switched off/)).toBeDefined();
    // The button is queried by role: the sentence above also names the lever, and
    // a text query would match both.
    expect(within(row).getByRole("button", { name: "Drain now" })).toBeDefined();
    expect(within(row).getByText(/set a schedule/)).toBeDefined();
  });

  it("projects the backlog's cost without phrasing it as a finish time", async () => {
    listCurators.mockResolvedValue(
      listResponse([
        folderCurator({
          id: "cur-priced",
          name: "Curator: Project Atlas",
          curator_folder_id: "f-atlas",
          folder_name: "Project Atlas",
          event_backlog: {
            distinct_events: 12,
            raw_rows: 14,
            distinct_sessions: 3,
            read_from: "2026-08-01T03:00:00+00:00",
            draining: false,
            drain_estimate: {
              pending_events: 12,
              pending_characters: 90000,
              window_characters: 90000,
              window_hours: 72,
              passes_in_window: 3,
              minutes_per_window: 36,
              estimated_minutes: 108,
              window_start: "2026-08-01T03:00:00+00:00",
              window_end: "2026-08-04T03:00:00+00:00",
              rate_source: "seed",
            },
          },
        }),
      ]),
    );

    renderSection();

    const row = await rowNamed("Project Atlas");
    expect(
      within(row).getByText(
        "12 unread events — about 108 min of reading projected (not a finish time)",
      ),
    ).toBeDefined();
  });
});
