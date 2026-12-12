"use client";

import { useCallback, useEffect, useState } from "react";

import { useConfirm } from "@/components/ConfirmDialog";
import {
  ApiError,
  connectAgentKey,
  connectLocalEndpoint,
  deleteLocalEndpoint,
  disconnectAgentCredential,
  finishAgentOAuth,
  listModelEndpoints,
  probeLocalEndpoint,
  probeSavedEndpoint,
  PROBE_ONLY_MODEL,
  setDefaultLocalEndpoint,
  setEndpointContextWindow,
  setEndpointThinking,
  setEndpointThinkingFormat,
  startAgentOAuth,
  type LocalEndpointDoc,
  type LocalProbeResult,
  type ModelEndpoint,
} from "@/lib/api";

// The provider a user connects for their cloud agent. Claude and Codex support
// OAuth (sign in with your subscription) or an API key; OpenRouter is key-only.
// A local box is not one of these cards any more: an account can connect several,
// and agents pin them individually, so they get their own list below.
type Provider = {
  id: string;
  label: string;
  blurb: string;
  oauth: boolean;
  keyHint: string;
};

const PROVIDERS: Provider[] = [
  {
    id: "anthropic",
    label: "Claude Code",
    blurb: "Sign in with your Claude subscription, or paste an Anthropic API key.",
    oauth: true,
    keyHint: "sk-ant-…",
  },
  {
    id: "openai",
    label: "Codex",
    blurb: "Sign in with ChatGPT, or paste an OpenAI API key.",
    oauth: true,
    keyHint: "sk-…",
  },
  {
    id: "openrouter",
    label: "OpenRouter",
    blurb: "Run any model on your own OpenRouter key.",
    oauth: false,
    keyHint: "sk-or-…",
  },
];

export default function AgentModelSection() {
  const [connected, setConnected] = useState<string[]>([]);
  const [endpoints, setEndpoints] = useState<ModelEndpoint[]>([]);
  const [local, setLocal] = useState<LocalEndpointDoc | null>(null);
  // Which box answers for this account, as the server reported it and then as its
  // writes confirm it. It is held here rather than per row because the fact is
  // exclusive: marking a second box takes the mark off the first, which a row's own
  // state could show wrongly.
  const [defaultId, setDefaultId] = useState<string | null>(null);
  // The levels the server says this deployment's harness accepts. Held from the
  // load rather than written out here, so a level pi would refuse can never be
  // offered, and never invented here either: the server reports its accepted
  // levels on every answer, so this is a copy of its list and nothing else.
  const [thinkingLevels, setThinkingLevels] = useState<string[]>([]);
  // The wire formats the server's validator accepts, held from the load for the
  // same reason: a format the server would refuse is one this form must never
  // offer, and the list here is a copy of the server's and nothing else.
  const [thinkingFormats, setThinkingFormats] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const refresh = useCallback(() => {
    listModelEndpoints()
      .then((status) => {
        setConnected(status.connected);
        setEndpoints(status.endpoints);
        setLocal(status.local);
        setDefaultId(status.default_credential_id);
        setThinkingLevels(status.thinking_levels);
        setThinkingFormats(status.thinking_formats);
        setLoadError(null);
      })
      .catch((e) => {
        setLoadError(e instanceof Error ? e.message : "Could not load your model connections");
      })
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => refresh(), [refresh]);

  return (
    <section className="rounded-2xl border border-border bg-surface p-6 space-y-4">
      <div>
        <h2 className="text-lg font-semibold text-foreground">Cloud agent model</h2>
        <p className="text-sm text-muted-foreground mt-1">
          Connect Claude, Codex, OpenRouter, or a local model to run the agent on your own
          account. Pro members without a connection use the managed agent (OpenRouter
          GLM&nbsp;5.2).
        </p>
      </div>
      {loading ? (
        <div className="text-sm text-muted-foreground">Loading…</div>
      ) : (
        <div className="space-y-3">
          {PROVIDERS.map((p) => (
            <ProviderRow
              key={p.id}
              provider={p}
              connected={connected.includes(p.id)}
              onChange={setConnected}
            />
          ))}
          <EndpointsPanel
            endpoints={endpoints}
            local={local}
            defaultId={defaultId}
            thinkingLevels={thinkingLevels}
            thinkingFormats={thinkingFormats}
            onChanged={refresh}
            onDefaulted={setDefaultId}
          />
        </div>
      )}
      {loadError && <p className="text-[12px] text-error">{loadError}</p>}
    </section>
  );
}

function ProviderRow({
  provider,
  connected,
  onChange,
}: {
  provider: Provider;
  connected: boolean;
  onChange: (c: string[]) => void;
}) {
  const [mode, setMode] = useState<"idle" | "key" | "oauth">("idle");
  const [apiKey, setApiKey] = useState("");
  const [oauthState, setOauthState] = useState<string | null>(null);
  const [pasted, setPasted] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function disconnect() {
    setBusy(true);
    try {
      onChange(await disconnectAgentCredential(provider.id));
    } finally {
      setBusy(false);
    }
  }

  async function saveKey() {
    setBusy(true);
    setError(null);
    try {
      onChange(await connectAgentKey(provider.id, apiKey));
      setMode("idle");
      setApiKey("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not save key");
    } finally {
      setBusy(false);
    }
  }

  async function beginOAuth() {
    setBusy(true);
    setError(null);
    try {
      const { authorize_url, state } = await startAgentOAuth(provider.id);
      setOauthState(state);
      setMode("oauth");
      window.open(authorize_url, "_blank", "noopener,noreferrer");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not start sign-in");
    } finally {
      setBusy(false);
    }
  }

  async function finishOAuth() {
    if (!oauthState) return;
    setBusy(true);
    setError(null);
    try {
      onChange(await finishAgentOAuth(provider.id, pasted, oauthState));
      setMode("idle");
      setPasted("");
      setOauthState(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not complete sign-in");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rounded-xl border border-border bg-base p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-[14px] font-medium text-foreground">{provider.label}</span>
            {connected && (
              <span className="rounded-full bg-[var(--color-success)]/15 px-2 py-0.5 text-[11px] font-medium text-[var(--color-success)]">
                Connected
              </span>
            )}
          </div>
          <p className="mt-0.5 text-[12.5px] text-muted-foreground">{provider.blurb}</p>
        </div>
        {connected ? (
          <button
            type="button"
            onClick={disconnect}
            disabled={busy}
            className="shrink-0 rounded-md border border-border px-3 py-1.5 text-[12.5px] text-dim hover:text-error"
          >
            Disconnect
          </button>
        ) : (
          <div className="flex shrink-0 gap-2">
            {provider.oauth && (
              <button
                type="button"
                onClick={beginOAuth}
                disabled={busy}
                className="rounded-md bg-brand px-3 py-1.5 text-[12.5px] font-medium text-white hover:bg-brand-hover disabled:opacity-60"
              >
                Sign in
              </button>
            )}
            <button
              type="button"
              onClick={() => setMode(mode === "key" ? "idle" : "key")}
              className="rounded-md border border-border px-3 py-1.5 text-[12.5px] text-foreground hover:bg-raised"
            >
              API key
            </button>
          </div>
        )}
      </div>

      {mode === "key" && !connected && (
        <div className="mt-3 flex gap-2">
          <input
            type="password"
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
            placeholder={provider.keyHint}
            className="flex-1 rounded-md border border-border bg-surface px-2.5 py-1.5 font-mono text-[12.5px] text-foreground"
          />
          <button
            type="button"
            onClick={saveKey}
            disabled={busy || !apiKey.trim()}
            className="rounded-md bg-brand px-3 py-1.5 text-[12.5px] font-medium text-white disabled:opacity-60"
          >
            Save
          </button>
        </div>
      )}

      {mode === "oauth" && !connected && (
        <div className="mt-3 space-y-2">
          <p className="text-[12.5px] text-muted-foreground">
            Approve in the tab that opened, then paste the code it shows you here.
          </p>
          <div className="flex gap-2">
            <input
              value={pasted}
              onChange={(e) => setPasted(e.target.value)}
              placeholder="Paste the code"
              className="flex-1 rounded-md border border-border bg-surface px-2.5 py-1.5 font-mono text-[12.5px] text-foreground"
            />
            <button
              type="button"
              onClick={finishOAuth}
              disabled={busy || !pasted.trim()}
              className="rounded-md bg-brand px-3 py-1.5 text-[12.5px] font-medium text-white disabled:opacity-60"
            >
              Connect
            </button>
          </div>
        </div>
      )}

      {error && <p className="mt-2 text-[12px] text-error">{error}</p>}
    </div>
  );
}

// ── Local endpoints: several boxes, each probed before it is stored ──

/** The refusal that keeps an endpoint in place: agents still pin it, and the
 *  server deleted nothing. It arrives as an OBJECT detail, which `ApiError.message`
 *  can only flatten, so it is read off the parsed body instead. */
type PinConflict = { message: string; agents: string[] };

function pinConflict(error: unknown): PinConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const detail = (error.body as { detail?: { message?: string; agents?: { name: string }[] } })
    ?.detail;
  if (!detail) return null;
  return { message: String(detail.message), agents: (detail.agents ?? []).map((a) => a.name) };
}

// What a Test connection proved — and only what it proved. The route answers HTTP
// 200 even when the probe failed, so the verdict is read off the response BODY: a
// 401 or 403 is the key being refused, while everything else — a timeout, a refused
// connection, a redirect, a proxy's HTML landing page — is the box not answering as
// a model endpoint. Each failure carries the endpoint's own words unedited, because
// they are the only part that says which of these it was.
//
// ONE classifier serves both places a box is dialled: the pre-save test in the
// add-form, and the re-test of a box that is already stored. A verdict therefore has
// exactly one wording and one styling, and cannot drift between the two surfaces.
type ProbeVerdict =
  | { verdict: "reachable"; label: string; models: string[] }
  | { verdict: "answered-no-models"; label: string }
  | { verdict: "auth-failed"; label: string; reason: string }
  | { verdict: "unreachable"; label: string; reason: string };

/** Name what a probe body proved. A probe that never reached the box, or reached
 *  something that is not a model endpoint, is unreachable — never dressed up as a key
 *  problem. When the box refuses to say why, that is said out loud instead of leaving
 *  the line blank. */
function probeVerdict(result: LocalProbeResult): ProbeVerdict {
  if (result.ok && result.models?.length) {
    return {
      verdict: "reachable",
      label: `Reachable and authenticated — serving ${result.models.length} model(s)`,
      models: result.models,
    };
  }
  if (result.ok) {
    // The box answered for that key but serves nothing, so there is no model to run
    // on it: said plainly, rather than as a reachability claim or a key problem.
    return {
      verdict: "answered-no-models",
      label: "The endpoint answered but listed no models, so there is nothing to run.",
    };
  }
  const reason = result.error_detail ?? "the endpoint gave no reason";
  return result.http_status === 401 || result.http_status === 403
    ? { verdict: "auth-failed", label: `Auth failed (HTTP ${result.http_status}):`, reason }
    : { verdict: "unreachable", label: "Unreachable:", reason };
}

/** The one line a verdict is answered with, so the outcome has a NAME and never has
 *  to be inferred from a colour. `className` carries only the caller's spacing. */
function ProbeVerdictLine({
  verdict,
  className = "",
}: {
  verdict: ProbeVerdict;
  className?: string;
}) {
  const classes = [
    "text-[12px]",
    verdict.verdict === "reachable" ? "text-[var(--color-success)]" : "text-error",
    className,
  ]
    .filter(Boolean)
    .join(" ");
  return (
    <p className={classes}>
      <span className="font-medium">{verdict.label}</span>
      {"reason" in verdict && (
        <>
          {" "}
          {/* The endpoint's own words, unedited: LiteLLM says
              token_not_found_in_db where the HTTP layer says only 401. */}
          <span>{verdict.reason}</span>
        </>
      )}
    </p>
  );
}

function EndpointsPanel({
  endpoints,
  local,
  defaultId,
  thinkingLevels,
  thinkingFormats,
  onChanged,
  onDefaulted,
}: {
  endpoints: ModelEndpoint[];
  local: LocalEndpointDoc | null;
  defaultId: string | null;
  thinkingLevels: string[];
  thinkingFormats: string[];
  onChanged: () => void;
  onDefaulted: (markedId: string | null) => void;
}) {
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState("");
  // The window is kept as typed text, so a half-typed number is visible as what it
  // is rather than silently becoming someone else's default. `parseWindow` decides
  // whether it is a number at all.
  const [contextWindow, setContextWindow] = useState("");
  // The format this box's owner states for how its off-switch is expressed on the
  // wire. Deliberately WITHOUT a preselect: it is a fact about the box that nothing
  // on this machine can detect, so the form refuses until the owner has stated it —
  // the empty value is "not stated yet", never "none".
  const [thinkingFormat, setThinkingFormat] = useState("");
  // A test result is only trustworthy while it describes exactly what is in the two
  // fields, so it is kept beside them and dropped whenever they change: the
  // endpoint cannot be stored on the strength of a test it was not served with, and
  // a verdict belongs to the box that answered it. One state holds whichever verdict
  // came back, so there is no second path a stale answer can survive on. The box's
  // verdict is kept beside the fields it was served with, which is what makes
  // staleness checkable at all.
  const [probed, setProbed] = useState<
    (
      ProbeVerdict & {
        baseUrl: string;
        apiKey: string;
        contextWindow: number;
        thinkingFormat: string;
      }
    ) | null
  >(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const windowTokens = parseWindow(contextWindow);

  const probeIsCurrent =
    probed !== null &&
    probed.baseUrl === baseUrl.trim() &&
    probed.apiKey === apiKey.trim() &&
    probed.contextWindow === windowTokens &&
    probed.thinkingFormat === thinkingFormat;

  // Any edit to the address, the key, the stated size or the stated format retires the
  // probe result: the model list and the save button both belong to the endpoint that
  // was actually tested, and the facts typed alongside that test are part of what it
  // was tested with.
  function invalidateProbe() {
    setProbed(null);
    setModel("");
    setError(null);
  }

  // The address of an endpoint you just removed comes back as the draft: the next
  // move is usually reconnecting that same box, and a URL is not worth retyping.
  // It enters through the same invalidation as typing, so a seed can never leave a
  // test result current for a box that is no longer connected. The key is not
  // carried — it only ever exists server-side, plus the default row's reveal.
  function seedDraftAfterRemoval(removedBaseUrl: string) {
    setBaseUrl(removedBaseUrl);
    invalidateProbe();
    onChanged();
  }

  async function testConnection() {
    const url = baseUrl.trim();
    const key = apiKey.trim();
    if (windowTokens === null || thinkingFormat === "") return;
    setBusy(true);
    setError(null);
    setProbed(null);
    setModel("");
    try {
      const verdict = probeVerdict(
        await probeLocalEndpoint(url, windowTokens, thinkingFormat, key || null, PROBE_ONLY_MODEL),
      );
      if (verdict.verdict === "answered-no-models") {
        // Nothing here can act on a box that serves no models — there is no model to
        // pick and nothing to store — so it is not filed as a test result.
        setError(verdict.label);
      } else {
        setProbed({
          ...verdict,
          baseUrl: url,
          apiKey: key,
          contextWindow: windowTokens,
          thinkingFormat,
        });
        if (verdict.verdict === "reachable") setModel(verdict.models[0]);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not reach the endpoint");
    } finally {
      setBusy(false);
    }
  }

  // Only a reachable-and-authenticated verdict licenses a store, and only while it
  // still describes what is typed.
  async function addEndpoint() {
    if (!probeIsCurrent || probed?.verdict !== "reachable" || !model) return;
    setBusy(true);
    setError(null);
    try {
      await connectLocalEndpoint(
        probed.baseUrl,
        model,
        probed.contextWindow,
        probed.thinkingFormat,
        probed.apiKey || null,
      );
      setBaseUrl("");
      setApiKey("");
      setContextWindow("");
      setThinkingFormat("");
      setModel("");
      setProbed(null);
      onChanged();
    } catch (e) {
      // The typed values stay put: a failed save must not cost the user a
      // retyped URL and key.
      setError(e instanceof Error ? e.message : "Could not add the endpoint");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rounded-xl border border-border bg-base p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-[14px] font-medium text-foreground">Local model endpoints</span>
            {endpoints.length > 0 && (
              <span className="rounded-full bg-[var(--color-success)]/15 px-2 py-0.5 text-[11px] font-medium text-[var(--color-success)]">
                {endpoints.length} connected
              </span>
            )}
          </div>
          <p className="mt-0.5 text-[12.5px] text-muted-foreground">
            Ollama or any OpenAI-compatible endpoint your cloud computer can reach — expose it
            with a tunnel (cloudflared, ngrok) or self-host it. Runs use the endpoint you pin;
            unpinned runs use the box you mark as your default, or the first one you added while
            you have marked none.
          </p>
          {endpoints.length > 0 && (
            <p className="mt-2 text-[12px] text-muted-foreground">
              Marking a default moves this account onto that box for its curator passes, its
              agent turns, ask-the-stash and its session titles, and a box that is not answering
              makes those refuse rather than fall back to our provider. It does not change how
              your content is embedded, and it does not move a turn this deployment runs on a
              cloud computer.
            </p>
          )}
        </div>
      </div>

      {endpoints.length === 0 ? (
        <p className="mt-3 text-[12.5px] text-muted-foreground">No local endpoints yet.</p>
      ) : (
        <ul className="mt-3 space-y-2">
          {endpoints.map((endpoint) => (
            <EndpointRow
              key={endpoint.id}
              endpoint={endpoint}
              keyDoc={local && local.credential_id === endpoint.id ? local : null}
              isDefault={endpoint.id === defaultId}
              thinkingLevels={thinkingLevels}
              thinkingFormats={thinkingFormats}
              onRemoved={seedDraftAfterRemoval}
              onDefaulted={onDefaulted}
            />
          ))}
        </ul>
      )}

      <div className="mt-4 space-y-2 border-t border-border pt-3">
        <p className="text-[12.5px] text-muted-foreground">
          Tested before it is saved: add the address, say how large a context window that server
          was configured for, say how that server&apos;s off-switch is expressed on the wire, test it,
          and pick a model from the ones it answers with. This page cannot find either fact out by
          dialing the box — only the config on the machine running it knows the size, and only the
          box&apos;s owner knows which knob its server reads — and the size we ask that box for on a
          turn is derived from the number stated here.
        </p>
        <div className="flex flex-col gap-2 sm:flex-row">
          <input
            type="url"
            value={baseUrl}
            onChange={(e) => {
              setBaseUrl(e.target.value);
              invalidateProbe();
            }}
            placeholder="http://your-host:11434/v1"
            aria-label="Endpoint base URL"
            className="flex-1 rounded-md border border-border bg-surface px-2.5 py-1.5 font-mono text-[12.5px] text-foreground"
          />
          <input
            type="password"
            value={apiKey}
            onChange={(e) => {
              setApiKey(e.target.value);
              invalidateProbe();
            }}
            placeholder="optional key…"
            aria-label="Endpoint key"
            className="flex-1 rounded-md border border-border bg-surface px-2.5 py-1.5 font-mono text-[12.5px] text-foreground"
          />
          <input
            type="number"
            value={contextWindow}
            min={1}
            step={1}
            onChange={(e) => {
              setContextWindow(e.target.value);
              invalidateProbe();
            }}
            placeholder="context window e.g. 32768"
            aria-label="Endpoint context window"
            className="w-40 rounded-md border border-border bg-surface px-2.5 py-1.5 font-mono text-[12.5px] text-foreground"
          />
          <select
            value={thinkingFormat}
            onChange={(e) => {
              setThinkingFormat(e.target.value);
              invalidateProbe();
            }}
            aria-label="Endpoint thinking format"
            className="rounded-md border border-border bg-surface px-2.5 py-1.5 font-mono text-[12.5px] text-foreground"
          >
            {/* No preselect: the empty option is "not stated yet", and the test and
                store buttons stay refused until the owner states it. The options are
                the server's own list in the server's own order. */}
            <option value="">thinking format…</option>
            {thinkingFormats.map((format) => (
              <option key={format} value={format}>
                {format}
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={testConnection}
            disabled={
              busy || !baseUrl.trim() || windowTokens === null || thinkingFormat === ""
            }
            className="rounded-md border border-border px-3 py-1.5 text-[12.5px] text-foreground hover:bg-raised disabled:opacity-60"
          >
            Test connection
          </button>
        </div>

        {probeIsCurrent && probed && (
          <>
            <ProbeVerdictLine verdict={probed} />

            {probed.verdict === "reachable" && (
              <div className="flex gap-2">
                <label className="flex flex-1 items-center gap-2 text-[12.5px] text-muted-foreground">
                  Model
                  <select
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                    className="min-w-0 flex-1 rounded-md border border-border bg-surface px-2.5 py-1.5 font-mono text-[12.5px] text-foreground"
                  >
                    {probed.models.map((served) => (
                      <option key={served} value={served}>
                        {served}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  type="button"
                  onClick={addEndpoint}
                  disabled={busy || !model}
                  className="rounded-md bg-brand px-3 py-1.5 text-[12.5px] font-medium text-white disabled:opacity-60"
                >
                  Add endpoint
                </button>
              </div>
            )}
          </>
        )}

        {error && <p className="text-[12px] text-error">{error}</p>}
      </div>
    </div>
  );
}

function EndpointRow({
  endpoint,
  keyDoc,
  isDefault,
  thinkingLevels,
  thinkingFormats,
  onRemoved,
  onDefaulted,
}: {
  endpoint: ModelEndpoint;
  /** The stored key document, but only for the one endpoint it describes: the
   *  server reveals a key for the endpoint a run resolves to by default and for
   *  no other, so every other row shows no key affordance at all. */
  keyDoc: LocalEndpointDoc | null;
  /** Whether this box is the one that answers for the account. Exclusive across
   *  rows, so it arrives from the list rather than being kept here. */
  isDefault: boolean;
  /** The levels this deployment's harness accepts, as the server reported them. */
  thinkingLevels: string[];
  /** The wire formats this deployment's validator accepts, as the server reported
   *  them: the row's control offers the server's list and nothing of its own. */
  thinkingFormats: string[];
  /** Fired only once the server confirms the removal, with the address to leave
   *  behind as the add-form's draft. A refusal fires nothing. */
  onRemoved: (removedBaseUrl: string) => void;
  /** Fired with the id the server confirmed as the account's default, or null once
   *  it confirms the mark is cleared. */
  onDefaulted: (markedId: string | null) => void;
}) {
  const confirm = useConfirm();
  const [revealed, setRevealed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState<PinConflict | null>(null);
  const [error, setError] = useState<string | null>(null);
  // A re-test of THIS box, answered with the same named verdicts the add-form's test
  // answers with. It is kept per row on purpose: a verdict belongs to the box that
  // answered for it, so one row's answer can never be read as another's.
  const [probed, setProbed] = useState<ProbeVerdict | null>(null);
  const [testing, setTesting] = useState(false);
  // The level the last save answered with. Kept beside the row instead of read
  // from local state alone, so what the screen shows after a save is the server's
  // word (`thinking` in its response), not the value the browser had typed in.
  const [savedLevel, setSavedLevel] = useState<string | null>(null);
  const storedLevel = savedLevel ?? endpoint.thinking;
  const [draftLevel, setDraftLevel] = useState(endpoint.thinking);
  // The format follows the level's rule exactly: the load's value is what is stored, a
  // save replaces it with the server's own answer, and an unsaved draft is re-typed
  // from the next load rather than left pointing at a format the row never had.
  const [savedFormat, setSavedFormat] = useState<string | null>(null);
  const storedFormat = savedFormat ?? endpoint.thinking_format;
  const [draftFormat, setDraftFormat] = useState(endpoint.thinking_format);
  // The window follows the level's rule exactly: the load's value is what is stored, a
  // save replaces it with the server's own answer, and an unsaved draft is re-typed
  // from the next load rather than left pointing at a size the row never had.
  const [savedWindow, setSavedWindow] = useState<number | null>(null);
  const storedWindow = savedWindow ?? endpoint.context_window;
  const [draftWindow, setDraftWindow] = useState(String(endpoint.context_window));

  // The list load live-probes every box, so a reload is by definition the fresher
  // answer for this row: a verdict clicked against an earlier load retires the moment
  // the row's data is replaced. The level follows the same rule — the load's own
  // value wins, and an unsaved draft is retyped from it rather than left pointing at
  // a level the row no longer has.
  useEffect(() => {
    setProbed(null);
    setSavedLevel(null);
    setDraftLevel(endpoint.thinking);
    setSavedFormat(null);
    setDraftFormat(endpoint.thinking_format);
    setSavedWindow(null);
    setDraftWindow(String(endpoint.context_window));
  }, [endpoint]);

  // Save writes the level and nothing else, and the row answers with the server's
  // own confirmation. A refused save — the stored models.json override included —
  // keeps the draft as typed, because a failed write should not destroy what was
  // chosen, while the sentence under the control goes on naming the level the server
  // actually holds and the server's own words appear under the row. The claim about
  // the box is that sentence, never the selector's value, so no phantom success is
  // readable here.
  async function saveLevel() {
    setBusy(true);
    setError(null);
    try {
      const answer = await setEndpointThinking(endpoint.id, draftLevel);
      setSavedLevel(answer.thinking);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not change the reasoning level");
    } finally {
      setBusy(false);
    }
  }

  // Save writes the format and nothing else, and the answer is the server's own word
  // for what it stored. A refused write — the stored models.json override among them —
  // leaves the draft as typed and puts the server's own sentence under the row, while
  // the sentence beside the control keeps naming the format the server actually holds.
  async function saveFormat() {
    setBusy(true);
    setError(null);
    try {
      const answer = await setEndpointThinkingFormat(endpoint.id, draftFormat);
      setSavedFormat(answer.thinking_format);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not change the thinking format");
    } finally {
      setBusy(false);
    }
  }

  // Resize writes the window and nothing else, and the answer is the server's number,
  // not the one typed. A refused write — the stored models.json override among them —
  // leaves the draft as typed and puts the server's own sentence under the row, while
  // the sentence beside the control keeps naming the size the server actually holds.
  async function saveWindow() {
    const tokens = parseWindow(draftWindow);
    if (tokens === null) return;
    setBusy(true);
    setError(null);
    try {
      const answer = await setEndpointContextWindow(endpoint.id, tokens);
      setSavedWindow(answer.context_window);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not change the context window");
    } finally {
      setBusy(false);
    }
  }

  // The dial happens server-side with the stored key — the only key this box has ever
  // been seen with — and nothing about the row is written. No reload either: the
  // other boxes keep the answers the last load already paid for.
  async function testConnection() {
    setTesting(true);
    setProbed(null);
    setError(null);
    try {
      setProbed(probeVerdict(await probeSavedEndpoint(endpoint.id)));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not re-test the endpoint");
    } finally {
      setTesting(false);
    }
  }

  // The mark is a write and nothing else, and what the row shows afterwards is the id the
  // server answered with rather than the one clicked: an account has one default, so the
  // answer also tells this row whether it still holds the mark. A refusal — a box the
  // account cannot drop while it is marked, among them — leaves the mark where it was and
  // puts the server's own sentence under the row.
  async function markDefault(markedId: string | null) {
    setBusy(true);
    setError(null);
    try {
      const answer = await setDefaultLocalEndpoint(markedId);
      onDefaulted(answer.default_credential_id);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not change the default endpoint");
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    const sure = await confirm({
      title: `Remove ${endpoint.name}?`,
      body: "Anything pinned to it has to be pinned somewhere else first.",
      confirmLabel: "Remove endpoint",
    });
    if (!sure) return;
    setBusy(true);
    setConflict(null);
    setError(null);
    try {
      await deleteLocalEndpoint(endpoint.id);
      onRemoved(endpoint.base_url);
    } catch (e) {
      const pinning = pinConflict(e);
      if (pinning) setConflict(pinning);
      else setError(e instanceof Error ? e.message : "Could not remove the endpoint");
    } finally {
      setBusy(false);
    }
  }

  // One row carries one truth about itself. The list load is the fresher answer while
  // nothing has been clicked since it ran; once this box has answered a click, that
  // verdict is the fresher answer and the load's own complaint about this row retires.
  const staleLoadError = probed === null ? endpoint.probe_error : null;

  return (
    <li className="rounded-lg border border-border bg-surface px-3 py-2">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="font-mono text-[12.5px] text-foreground">{endpoint.name}</div>
          <div className="truncate font-mono text-[11.5px] text-muted-foreground">
            {endpoint.base_url}
          </div>
          {staleLoadError ? (
            <div className="mt-1 text-[11.5px] text-error">{staleLoadError}</div>
          ) : (
            <div className="mt-1 flex flex-wrap gap-1">
              {endpoint.models.map((model) => (
                <span
                  key={model}
                  className="rounded bg-raised px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground"
                >
                  {model}
                </span>
              ))}
            </div>
          )}
          {keyDoc && revealed && (
            <div className="mt-1 font-mono text-[11.5px] text-muted-foreground">
              key: {keyDoc.api_key}
            </div>
          )}
          {isDefault && staleLoadError && (
            // Said plainly, because every lane this mark moves now refuses rather than
            // falling back: a default box that is not answering is a refusal in progress.
            <div className="mt-1 text-[11.5px] text-error">
              This is your default box and it is not answering, so your curator passes, agent
              turns, ask-the-stash and session titles are refusing until it is back.
            </div>
          )}
          <DefaultEndpointControl
            endpointId={endpoint.id}
            endpointName={endpoint.name}
            isDefault={isDefault}
            busy={busy}
            onSet={markDefault}
          />
          <ThinkingLevelControl
            storedLevel={storedLevel}
            levels={thinkingLevels}
            busy={busy}
            draft={draftLevel}
            onDraftChange={setDraftLevel}
            onSave={saveLevel}
          />
          <ThinkingFormatControl
            storedFormat={storedFormat}
            formats={thinkingFormats}
            busy={busy}
            draft={draftFormat}
            onDraftChange={setDraftFormat}
            onSave={saveFormat}
          />
          <ContextWindowControl
            storedWindow={storedWindow}
            busy={busy}
            draft={draftWindow}
            onDraftChange={setDraftWindow}
            onSave={saveWindow}
          />
        </div>
        <div className="flex shrink-0 flex-wrap justify-end gap-2">
          {keyDoc && (
            <button
              type="button"
              onClick={() => setRevealed(!revealed)}
              className="rounded-md border border-border px-3 py-1.5 text-[12.5px] text-dim hover:text-foreground"
            >
              {revealed ? "Hide key" : "Show key"}
            </button>
          )}
          <button
            type="button"
            onClick={testConnection}
            disabled={testing}
            aria-label={`Test connection for ${endpoint.name}`}
            className="rounded-md border border-border px-3 py-1.5 text-[12.5px] text-dim hover:text-foreground disabled:opacity-60"
          >
            Test connection
          </button>
          <button
            type="button"
            onClick={remove}
            disabled={busy}
            className="rounded-md border border-border px-3 py-1.5 text-[12.5px] text-dim hover:text-error disabled:opacity-60"
          >
            Remove
          </button>
        </div>
      </div>
      {probed && <ProbeVerdictLine verdict={probed} className="mt-2" />}
      {conflict && (
        <p className="mt-2 text-[12px] text-error">
          {conflict.message}
          {conflict.agents.length > 0 && ` Still pinned by: ${conflict.agents.join(", ")}.`}
        </p>
      )}
      {error && <p className="mt-2 text-[12px] text-error">{error}</p>}
    </li>
  );
}

/** The account's default box, marked from the row it names. One control answers both
 *  directions — marking this box and clearing the mark are the same write with a
 *  different value — because the account has one default and the server refuses a
 *  second reading of it. The button says which way the next click moves it.
 *
 *  What the mark covers is stated once, above the list, and is not repeated per row. */
function DefaultEndpointControl({
  endpointId,
  endpointName,
  isDefault,
  busy,
  onSet,
}: {
  endpointId: string;
  endpointName: string;
  isDefault: boolean;
  busy: boolean;
  onSet: (markedId: string | null) => Promise<void>;
}) {
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <button
        type="button"
        onClick={() => onSet(isDefault ? null : endpointId)}
        disabled={busy}
        aria-pressed={isDefault}
        aria-label={`${isDefault ? "Clear default box" : "Make default box"} for ${endpointName}`}
        className={
          isDefault
            ? "rounded-md border border-[var(--color-success)] bg-[var(--color-success)]/15 px-2.5 py-1 text-[12px] font-medium text-[var(--color-success)] disabled:opacity-60"
            : "rounded-md border border-border px-2.5 py-1 text-[12px] text-foreground hover:bg-raised disabled:opacity-60"
        }
      >
        {isDefault ? "Default box — clear" : "Make default box"}
      </button>
      <span className="text-[11.5px] text-muted-foreground">
        {isDefault
          ? "your unpinned runs, curator passes, ask-the-stash and session titles dial this box"
          : "the box your unpinned runs, curator passes, ask-the-stash and session titles dial"}
      </span>
    </div>
  );
}

/** The window field's whole client-side rule: a counting number of tokens, or nothing.
 *
 *  Deliberately not a range. How small a box may be is the server's claim to make —
 *  it refuses a number below its floor with its own sentence, and a browser that
 *  repeated that floor would be a second copy able to disagree. What is refused here
 *  is only what could never be a token count: a blank, a decimal, a negative, or text.
 *  Everything else is sent and answered by the machine that stores it. */
export function parseWindow(raw: string): number | null {
  if (!/^\d+$/.test(raw.trim())) return null;
  const tokens = Number(raw.trim());
  return Number.isSafeInteger(tokens) ? tokens : null;
}

/** The reasoning level of one box: a draft selector plus an explicit Save, the same
 *  two-step the curator's run ceiling uses, so nothing is written by a click that
 *  only moved a control. The options and the current value both come from the
 *  server — this component never computes what `off` means or which levels exist,
 *  because the harness that has to honour them is on the other side of the request. */
function ThinkingLevelControl({
  storedLevel,
  levels,
  busy,
  draft,
  onDraftChange,
  onSave,
}: {
  storedLevel: string;
  levels: string[];
  busy: boolean;
  draft: string;
  onDraftChange: (level: string) => void;
  onSave: () => Promise<void>;
}) {
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <label className="flex items-center gap-2 text-[12px] text-muted-foreground">
        Reasoning
        <select
          value={draft}
          onChange={(e) => onDraftChange(e.target.value)}
          className="rounded-md border border-border bg-surface px-2 py-1 font-mono text-[12px] text-foreground"
        >
          {/* The server's own list in the server's own order, with the stored one
              labelled: a stored level is always one the server accepts, since it
              refuses a level outside this very list on its way in. */}
          {levels.map((level) => (
            <option key={level} value={level}>
              {level === storedLevel ? `${level} (stored)` : level}
            </option>
          ))}
        </select>
      </label>
      <button
        type="button"
        onClick={onSave}
        disabled={busy || draft === storedLevel}
        className="rounded-md border border-border px-2.5 py-1 text-[12px] text-foreground hover:bg-raised disabled:opacity-60"
      >
        Save level
      </button>
      <span className="text-[11.5px] text-muted-foreground">
        how much this box may think before it answers; its next turn uses {storedLevel}
      </span>
    </div>
  );
}

/** How one box's off-switch is expressed on the wire: a draft selector plus an explicit
 *  Save, the same two-step as the level, so nothing is written by a click that only
 *  moved a control. The options and the current value both come from the server — this
 *  component never computes what a format means or which formats exist, because the
 *  box that has to honour them is on the other side of the request.
 *
 *  The sentence is where the honesty lives. For `none` it says plainly that no knob is
 *  declared for this box and that turns send it no thinking instruction at all —
 *  whether the box thinks is then the box's own template's business, and a reader who
 *  expects "off" to silence the box must not be left believing the product silences
 *  it. For `qwen` it names the wire shape the owner stated. */
function ThinkingFormatControl({
  storedFormat,
  formats,
  busy,
  draft,
  onDraftChange,
  onSave,
}: {
  storedFormat: string;
  formats: string[];
  busy: boolean;
  draft: string;
  onDraftChange: (format: string) => void;
  onSave: () => Promise<void>;
}) {
  const sentence =
    storedFormat === "none"
      ? "this box declares no thinking switch: turns send it no thinking instruction, and whether it thinks is its own template's business"
      : storedFormat === "qwen"
        ? "this box reads chat_template_kwargs {enable_thinking: ...}; its next turn is worded in that shape"
        : `how this box is told to stop thinking; its next turn is worded in ${storedFormat}`;
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <label className="flex items-center gap-2 text-[12px] text-muted-foreground">
        Stop-thinking format
        <select
          value={draft}
          onChange={(e) => onDraftChange(e.target.value)}
          className="rounded-md border border-border bg-surface px-2 py-1 font-mono text-[12px] text-foreground"
        >
          {/* The server's own list in the server's own order, with the stored one
              labelled: a stored format is always one the server accepts, since it
              refuses a format outside this very list on its way in. */}
          {formats.map((format) => (
            <option key={format} value={format}>
              {format === storedFormat ? `${format} (stored)` : format}
            </option>
          ))}
        </select>
      </label>
      <button
        type="button"
        onClick={onSave}
        disabled={busy || draft === storedFormat}
        className="rounded-md border border-border px-2.5 py-1 text-[12px] text-foreground hover:bg-raised disabled:opacity-60"
      >
        Save format
      </button>
      <span className="text-[11.5px] text-muted-foreground">{sentence}</span>
    </div>
  );
}

/** How large one box's context window is: a draft field plus an explicit Save, the same
 *  two-step as the level, so nothing is written by a keystroke. What is stated beside it
 *  is the size the server holds, never the number in the box, so an unwritten draft
 *  cannot be read as a resize that happened. The size of a turn we then ask this box for
 *  is computed server-side from this number and is not repeated here. */
function ContextWindowControl({
  storedWindow,
  busy,
  draft,
  onDraftChange,
  onSave,
}: {
  storedWindow: number;
  busy: boolean;
  draft: string;
  onDraftChange: (raw: string) => void;
  onSave: () => Promise<void>;
}) {
  const tokens = parseWindow(draft);
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <label className="flex items-center gap-2 text-[12px] text-muted-foreground">
        Context window
        <input
          type="number"
          value={draft}
          min={1}
          step={1}
          onChange={(e) => onDraftChange(e.target.value)}
          aria-label="Context window for this box"
          className="w-28 rounded-md border border-border bg-surface px-2 py-1 font-mono text-[12px] text-foreground"
        />
      </label>
      <button
        type="button"
        onClick={onSave}
        disabled={busy || tokens === null || tokens === storedWindow}
        className="rounded-md border border-border px-2.5 py-1 text-[12px] text-foreground hover:bg-raised disabled:opacity-60"
      >
        Save size
      </button>
      <span className="text-[11.5px] text-muted-foreground">
        tokens this box was configured for; its next turn is planned against {storedWindow}
      </span>
    </div>
  );
}
