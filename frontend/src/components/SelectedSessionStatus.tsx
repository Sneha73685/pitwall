import { useEffect, useState } from "react";
import { matchPath, useLocation } from "react-router-dom";
import { getSession, type Session } from "../api/client";
import { useActiveSelection } from "../state/routeSelection";
import { shortSessionLabel } from "./sessionTypeLabels";
import { getParam } from "./urlSearchParams";

// Pages whose two sides each choose a session via ?sessionA=&sessionB=.
const COMPARISON_ROUTES = ["/laps/compare", "/stints/compare"];

interface SelectedSessionStatusProps {
  className?: string;
}

/**
 * The header's session line. On a comparison page it names both compared
 * sessions ("Comparing: Monaco 2024 vs Silverstone 2024"); everywhere else
 * it shows the active session from the URL (or the last one picked).
 */
export function SelectedSessionStatus({ className }: SelectedSessionStatusProps) {
  const { pathname, search } = useLocation();
  const { sessionId } = useActiveSelection();

  if (COMPARISON_ROUTES.some((route) => matchPath(route, pathname))) {
    const params = new URLSearchParams(search);
    const compared = [getParam(params, "sessionA"), getParam(params, "sessionB")].filter(
      (id): id is string => id !== null,
    );
    if (compared.length > 0) {
      // The same session on both sides (two drivers in one race) is named once.
      return <ComparedSessions sessionIds={[...new Set(compared)]} className={className} />;
    }
  }

  return (
    <p data-testid="selected-session" className={className}>
      Selected session: {sessionId ?? "none"}
    </p>
  );
}

function ComparedSessions({ sessionIds, className }: { sessionIds: string[]; className?: string }) {
  const [sessions, setSessions] = useState<Record<string, Session>>({});
  const key = sessionIds.join("|");

  useEffect(() => {
    let cancelled = false;
    for (const id of key.split("|")) {
      getSession(id)
        .then((session) => {
          if (!cancelled) {
            setSessions((current) => ({ ...current, [id]: session }));
          }
        })
        .catch(() => {
          // Keep showing the raw session ID for this side.
        });
    }
    return () => {
      cancelled = true;
    };
  }, [key]);

  const label = sessionIds
    .map((id) => (sessions[id] ? shortSessionLabel(sessions[id]) : id))
    .join(" vs ");

  return (
    <p data-testid="selected-session" className={className} title={sessionIds.join(" vs ")}>
      Comparing: {label}
    </p>
  );
}
