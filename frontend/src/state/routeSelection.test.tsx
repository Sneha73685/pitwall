import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as client from "../api/client";
import { matchSelectionRoute, resolveSelection, useSyncSelectionWithRoute } from "./routeSelection";
import { useSelectionStore } from "./selectionStore";

const EMPTY = { season: null, eventId: null, sessionId: null, driverId: null, lapId: null };
const MONACO = "2024_monaco_grand_prix_race";

const monacoSession: client.Session = {
  session_id: MONACO,
  season: 2024,
  event_name: "Monaco Grand Prix",
  event_id: "2024_monaco_grand_prix",
  round_number: 8,
  location: "Monaco",
  country: "Monaco",
  session_type: "race",
  session_date: "2024-05-26T13:00:00",
  has_telemetry: true,
};

describe("matchSelectionRoute", () => {
  it.each([
    ["/sessions/S", { sessionId: "S" }],
    ["/sessions/S/analytics", { sessionId: "S" }],
    ["/sessions/S/drivers/LEC", { sessionId: "S", driverId: "LEC" }],
    ["/sessions/S/drivers/LEC/strategy", { sessionId: "S", driverId: "LEC" }],
    ["/sessions/S/drivers/LEC/laps/10", { sessionId: "S", driverId: "LEC", lapId: "10" }],
    ["/seasons/2024", { season: 2024 }],
    ["/seasons/2024/events/E", { season: 2024, eventId: "E" }],
  ])("reads %s", (path, expected) => {
    expect(matchSelectionRoute(path)).toMatchObject(expected);
  });

  it.each(["/", "/laps/compare", "/stints/compare", "/drivers/VER/seasons/2024/pace-trend"])(
    "names no selection on %s",
    (path) => {
      expect(matchSelectionRoute(path)).toBeNull();
    },
  );

  it("ignores a non-numeric season", () => {
    expect(matchSelectionRoute("/seasons/abc")).toBeNull();
  });
});

describe("resolveSelection", () => {
  it("keeps the stored driver, lap and event when the URL's session matches", () => {
    const stored = {
      season: 2024,
      eventId: "E",
      sessionId: "S",
      driverId: "LEC",
      lapId: "10",
    };

    expect(resolveSelection({ sessionId: "S" }, stored)).toEqual(stored);
  });

  it("drops stored values that belong to a different session", () => {
    const stored = { season: 2021, eventId: "E2", sessionId: "OTHER", driverId: "VER", lapId: "3" };

    expect(resolveSelection({ sessionId: "S" }, stored)).toEqual({ ...EMPTY, sessionId: "S" });
  });

  it("drops the stored lap when the URL names a different driver", () => {
    const stored = { season: 2024, eventId: "E", sessionId: "S", driverId: "LEC", lapId: "10" };

    expect(resolveSelection({ sessionId: "S", driverId: "PIA" }, stored)).toMatchObject({
      driverId: "PIA",
      lapId: null,
    });
  });

  it("falls back to the store on routes that name no selection", () => {
    const stored = { ...EMPTY, sessionId: "S" };

    expect(resolveSelection(null, stored)).toBe(stored);
  });
});

describe("useSyncSelectionWithRoute", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    useSelectionStore.setState({ ...EMPTY });
  });

  function syncAt(path: string) {
    const wrapper = ({ children }: { children: ReactNode }) => (
      <MemoryRouter initialEntries={[path]}>{children}</MemoryRouter>
    );
    return renderHook(() => useSyncSelectionWithRoute(), { wrapper });
  }

  it("restores a directly opened session URL, fetching its season and event once", async () => {
    const spy = vi.spyOn(client, "getSession").mockResolvedValue(monacoSession);

    syncAt(`/sessions/${MONACO}/drivers/LEC/laps/10`);

    await waitFor(() =>
      expect(useSelectionStore.getState()).toMatchObject({
        season: 2024,
        eventId: "2024_monaco_grand_prix",
        sessionId: MONACO,
        driverId: "LEC",
        lapId: "10",
      }),
    );
    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy).toHaveBeenCalledWith(MONACO);
  });

  it("does not fetch when the store already holds the session's season and event", () => {
    useSelectionStore.setState({
      ...EMPTY,
      season: 2024,
      eventId: "2024_monaco_grand_prix",
      sessionId: MONACO,
    });
    const spy = vi.spyOn(client, "getSession");

    syncAt(`/sessions/${MONACO}/analytics`);

    expect(spy).not.toHaveBeenCalled();
    expect(useSelectionStore.getState().season).toBe(2024);
  });

  it("leaves the store alone on routes that name no selection", () => {
    useSelectionStore.setState({ ...EMPTY, sessionId: MONACO, driverId: "LEC" });

    syncAt("/laps/compare?sessionA=x");

    expect(useSelectionStore.getState()).toMatchObject({ sessionId: MONACO, driverId: "LEC" });
  });
});
