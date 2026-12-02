import { useState } from "react";
import type { QueryState } from "@tanstack/react-query";
import type { ImportRun } from "@/features/api/gen/models/import_run";
import { ImportHelper } from "@/features/utils/import-helper";

// How often an imports list refreshes while one of its runs progresses: calmly
// in the domain admin, where many imports may wait in line at once, more
// often in a mailbox's settings, where whoever started them is watching.
export const ADMIN_IMPORTS_POLL_INTERVAL = 60_000;
export const MAILBOX_IMPORTS_POLL_INTERVAL = 20_000;
// While an import starts, so that it is seen to start; a start that outlasts
// its fast polls falls back to the list's steady pace.
export const STARTING_IMPORTS_POLL_INTERVAL = 5_000;
export const MAX_STARTING_IMPORTS_POLLS = 12;

type StartPhase = "queued" | "starting";

type PolledRun = Pick<
  ImportRun,
  "id" | "status" | "last_used_at" | "success_count" | "failure_count"
>;

type AnswerTimes = Pick<QueryState, "dataUpdatedAt" | "errorUpdatedAt">;

/**
 * The `refetchInterval` of one imports list, given its runs, when the list
 * last answered (its query state) and what it shows (`scopeKey`: mailbox,
 * page, filters).
 * Every `steadyInterval` while a run progresses, after a burst of fast polls
 * each time a run starts: when it joins the line, or when a worker claims it.
 * Runs already in line on the first answer of a scope get no burst: opening a
 * long queue must not set the list racing.
 */
export const createImportsPoller = (steadyInterval: number) => {
  let scope: string | undefined;
  let previous: Map<string, StartPhase> | null = null;
  let fastPolls = MAX_STARTING_IMPORTS_POLLS;
  let countedAnswer: number | undefined;

  return (
    runs: ReadonlyArray<PolledRun> | undefined,
    answers: AnswerTimes,
    scopeKey: string,
  ): number | false => {
    if (scopeKey !== scope) {
      scope = scopeKey;
      previous = null;
      fastPolls = MAX_STARTING_IMPORTS_POLLS;
    }
    // Not answered yet: the first answer is the one that sets what was there.
    if (!runs) return false;
    const progressing = runs.filter((run) => ImportHelper.isProgressing(run.status));
    const phases = new Map<string, StartPhase>();
    for (const run of progressing) {
      if (ImportHelper.isQueued(run)) phases.set(run.id, "queued");
      else if (ImportHelper.isStarting(run)) phases.set(run.id, "starting");
    }
    const known = previous;
    const hasStarted = [...phases].some(([id, phase]) =>
      phase === "starting" ? known?.get(id) !== "starting" : known !== null && !known.has(id),
    );
    previous = phases;
    if (hasStarted) fastPolls = 0;
    // React Query asks again on every render: count each answer once. Failed
    // ones count too: they keep the last data, and a list that keeps failing
    // must still leave its burst.
    const answeredAt = Math.max(answers.dataUpdatedAt, answers.errorUpdatedAt);
    if (answeredAt !== countedAnswer) {
      countedAnswer = answeredAt;
      fastPolls += 1;
    }

    if (progressing.length === 0) return false;
    if (phases.size > 0 && fastPolls <= MAX_STARTING_IMPORTS_POLLS) {
      return STARTING_IMPORTS_POLL_INTERVAL;
    }
    return steadyInterval;
  };
};

/** The `createImportsPoller` of one list, kept for the list's lifetime. */
export const useImportsPoller = (steadyInterval: number) => {
  const [poll] = useState(() => createImportsPoller(steadyInterval));
  return poll;
};
