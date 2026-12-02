import type { Session, SessionType } from "../api/client";

/** Shared human-readable labels for Session["session_type"] (was duplicated in SessionListPage and TopSummaryPanel). */
export const SESSION_TYPE_LABELS: Record<Session["session_type"], string> = {
  practice_1: "Practice 1",
  practice_2: "Practice 2",
  practice_3: "Practice 3",
  qualifying: "Qualifying",
  sprint_qualifying: "Sprint Qualifying",
  sprint: "Sprint",
  race: "Race",
};

/**
 * A compact name for a session, e.g. "Monaco 2024" or "Monaco 2024
 * Qualifying": the circuit location and season, plus the session type for
 * anything but the race (the session people mean by default).
 */
export function shortSessionLabel(
  session: Pick<Session, "location" | "season" | "session_type">,
): string {
  const base = `${session.location} ${session.season}`;
  return session.session_type === "race"
    ? base
    : `${base} ${SESSION_TYPE_LABELS[session.session_type]}`;
}

/** Shared session-type filter order (was duplicated across the four driver-trends pages). */
export const FILTERABLE_SESSION_TYPES: SessionType[] = [
  "race",
  "sprint",
  "qualifying",
  "sprint_qualifying",
  "practice_1",
  "practice_2",
  "practice_3",
];
