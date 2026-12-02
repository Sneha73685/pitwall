/**
 * The URL decides what is selected. `selectionStore` is only written while
 * the user clicks down through Seasons -> Events -> Sessions -> Drivers ->
 * Laps, so on its own it stays empty after a refresh or a shared link. This
 * module reads the selection from the current route instead, falling back to
 * the store only on routes whose URL says nothing about it (e.g. "/" or the
 * comparison pages, where the store still holds the last thing picked).
 *
 * - `useActiveSelection()` is what the header and Sidebar read: correct on
 *   the very first render of any URL.
 * - `useSyncSelectionWithRoute()` (mounted once, in App) writes that same
 *   selection back into the store, so it is still there after leaving the
 *   session's pages, and fills in the season and event a session URL does
 *   not carry by fetching the session once.
 */
import { useEffect } from "react";
import { matchPath, useLocation } from "react-router-dom";
import { getSession } from "../api/client";
import { useSelectionStore, type Selection } from "./selectionStore";

export interface RouteSelection {
  season?: number;
  eventId?: string;
  sessionId?: string;
  driverId?: string;
  lapId?: string;
}

// Most specific first: the first pattern that matches wins.
const SELECTION_ROUTE_PATTERNS = [
  "/sessions/:sessionId/drivers/:driverId/laps/:lapId",
  "/sessions/:sessionId/drivers/:driverId/*",
  "/sessions/:sessionId/*",
  "/seasons/:season/events/:eventId/*",
  "/seasons/:season/*",
];

/** The selection named by `pathname`, or null if the route names none. */
export function matchSelectionRoute(pathname: string): RouteSelection | null {
  for (const pattern of SELECTION_ROUTE_PATTERNS) {
    const match = matchPath(pattern, pathname);
    if (!match) {
      continue;
    }
    const { season, eventId, sessionId, driverId, lapId } = match.params;
    const seasonNumber = season === undefined ? undefined : Number(season);
    if (seasonNumber !== undefined && !Number.isInteger(seasonNumber)) {
      return null;
    }
    return { season: seasonNumber, eventId, sessionId, driverId, lapId };
  }
  return null;
}

/**
 * Combine the route's selection with the stored one. Stored values below
 * the route's deepest level are kept only when they belong to the same
 * session/driver (e.g. the driver picked on /sessions/X/drivers/VER stays
 * selected on /sessions/X/analytics); stored values for a different session
 * are dropped. Season routes mirror what their pages already do on load:
 * clear everything below the level in the URL.
 */
export function resolveSelection(route: RouteSelection | null, stored: Selection): Selection {
  if (route?.sessionId) {
    const sameSession = stored.sessionId === route.sessionId;
    const driverId = route.driverId ?? (sameSession ? stored.driverId : null);
    const sameDriver = sameSession && stored.driverId === driverId;
    return {
      season: sameSession ? stored.season : null,
      eventId: sameSession ? stored.eventId : null,
      sessionId: route.sessionId,
      driverId,
      lapId: route.lapId ?? (sameDriver ? stored.lapId : null),
    };
  }
  if (route?.season !== undefined) {
    return {
      season: route.season,
      eventId: route.eventId ?? null,
      sessionId: null,
      driverId: null,
      lapId: null,
    };
  }
  return stored;
}

function storedSelection(): Selection {
  const { season, eventId, sessionId, driverId, lapId } = useSelectionStore.getState();
  return { season, eventId, sessionId, driverId, lapId };
}

export function useActiveSelection(): Selection {
  const { pathname } = useLocation();
  const season = useSelectionStore((state) => state.season);
  const eventId = useSelectionStore((state) => state.eventId);
  const sessionId = useSelectionStore((state) => state.sessionId);
  const driverId = useSelectionStore((state) => state.driverId);
  const lapId = useSelectionStore((state) => state.lapId);
  return resolveSelection(matchSelectionRoute(pathname), {
    season,
    eventId,
    sessionId,
    driverId,
    lapId,
  });
}

export function useSyncSelectionWithRoute(): void {
  const { pathname } = useLocation();

  useEffect(() => {
    const route = matchSelectionRoute(pathname);
    if (!route) {
      return;
    }
    const next = resolveSelection(route, storedSelection());
    const { restore } = useSelectionStore.getState();
    restore(next);

    const routeSessionId = route.sessionId;
    if (!routeSessionId || (next.season !== null && next.eventId !== null)) {
      return;
    }
    // A session URL doesn't carry its season or event; look them up once.
    let cancelled = false;
    getSession(routeSessionId)
      .then((session) => {
        if (!cancelled && useSelectionStore.getState().sessionId === routeSessionId) {
          restore({ season: session.season, eventId: session.event_id });
        }
      })
      .catch(() => {
        // Without them the Events/Sessions links stay hidden; everything
        // else in the trail only needs the session ID.
      });
    return () => {
      cancelled = true;
    };
  }, [pathname]);
}
