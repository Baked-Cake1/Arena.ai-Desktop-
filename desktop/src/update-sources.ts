/* Where an app update may come from: this repo ("plus", the default) or the
   original project ("upstream"). A source is only offered when its latest
   published release is actually an update for this install — the menu never
   lists a source that has nothing to offer. Pure helpers, shared by the
   React UI, the startup check and the logic tests. */

export const UPDATE_SOURCE_IDS = ["plus", "upstream"] as const;
export type UpdateSourceId = (typeof UPDATE_SOURCE_IDS)[number];

export const UPDATE_SOURCE_FALLBACK: Record<string, { label: string; repo: string }> = {
  plus: { label: "Arena Desktop+", repo: "Baked-Cake1/Arena.ai-Desktop-" },
  upstream: { label: "Arena Desktop", repo: "PlayzAe/arena.ai-desktop" },
};

/* Normalise one source's check result, filling label/repo from the fallback
   table when the backend didn't send them. */
export const updateSourceInfo = (id: string, info: any) => ({
  id,
  label: info?.label || UPDATE_SOURCE_FALLBACK[id]?.label || id,
  repo: info?.repo || UPDATE_SOURCE_FALLBACK[id]?.repo || "",
  ...(info || {}),
});

/* Sources that actually have an update — the only rows the picker shows. */
export const visibleUpdateSources = (sources: any): any[] =>
  UPDATE_SOURCE_IDS.map((id) => updateSourceInfo(id, sources?.[id])).filter((s) => s?.update);

/* Pre-selection: this repo when it has an update, else upstream. */
export const defaultUpdateSource = (sources: any): UpdateSourceId | null =>
  sources?.plus?.update ? "plus" : sources?.upstream?.update ? "upstream" : null;

/* The "extra features will be gone" warning applies only when heading to
   upstream — never when staying on Arena Desktop+. */
export const updateSourceWarning = (selected: string | null | undefined): boolean =>
  selected === "upstream";

/* The source the Versions page leads with: "+" when it has an update,
   otherwise upstream when it alone does, otherwise "+" status. */
export const leadUpdateSource = (sources: any): any =>
  updateSourceInfo(sources?.plus?.update ? "plus" : sources?.upstream?.update ? "upstream" : "plus",
    sources?.plus?.update ? sources.plus : sources?.upstream?.update ? sources.upstream : sources?.plus);
