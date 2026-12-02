import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as client from "../api/client";
import { useSelectionStore } from "../state/selectionStore";
import { SelectedSessionStatus } from "./SelectedSessionStatus";

function session(overrides: Partial<client.Session>): client.Session {
  return {
    session_id: "2024_monaco_grand_prix_race",
    season: 2024,
    event_name: "Monaco Grand Prix",
    event_id: "2024_monaco_grand_prix",
    round_number: 8,
    location: "Monaco",
    country: "Monaco",
    session_type: "race",
    session_date: null,
    has_telemetry: true,
    ...overrides,
  };
}

const SESSIONS: Record<string, client.Session> = {
  "2024_monaco_grand_prix_race": session({}),
  "2024_british_grand_prix_race": session({
    session_id: "2024_british_grand_prix_race",
    event_id: "2024_british_grand_prix",
    location: "Silverstone",
    country: "United Kingdom",
  }),
  "2024_monaco_grand_prix_qualifying": session({
    session_id: "2024_monaco_grand_prix_qualifying",
    session_type: "qualifying",
  }),
};

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <SelectedSessionStatus />
    </MemoryRouter>,
  );
}

describe("SelectedSessionStatus", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    useSelectionStore.setState({
      season: null,
      eventId: null,
      sessionId: null,
      driverId: null,
      lapId: null,
    });
    vi.spyOn(client, "getSession").mockImplementation(async (id) => {
      const found = SESSIONS[id];
      if (!found) {
        throw new Error("not found");
      }
      return found;
    });
  });

  it("names both compared sessions on the lap comparison page", async () => {
    renderAt(
      "/laps/compare?sessionA=2024_monaco_grand_prix_race&sessionB=2024_british_grand_prix_race",
    );

    await waitFor(() =>
      expect(screen.getByTestId("selected-session")).toHaveTextContent(
        "Comparing: Monaco 2024 vs Silverstone 2024",
      ),
    );
    expect(screen.getByTestId("selected-session")).toHaveAttribute(
      "title",
      "2024_monaco_grand_prix_race vs 2024_british_grand_prix_race",
    );
  });

  it("names a shared session once on the stint comparison page", async () => {
    renderAt(
      "/stints/compare?sessionA=2024_monaco_grand_prix_race&driverA=LEC&sessionB=2024_monaco_grand_prix_race&driverB=PIA",
    );

    await waitFor(() =>
      expect(screen.getByTestId("selected-session")).toHaveTextContent("Comparing: Monaco 2024"),
    );
    expect(screen.getByTestId("selected-session")).not.toHaveTextContent("vs");
  });

  it("adds the session type for sessions other than the race", async () => {
    renderAt(
      "/laps/compare?sessionA=2024_monaco_grand_prix_race&sessionB=2024_monaco_grand_prix_qualifying",
    );

    await waitFor(() =>
      expect(screen.getByTestId("selected-session")).toHaveTextContent(
        "Comparing: Monaco 2024 vs Monaco 2024 Qualifying",
      ),
    );
  });

  it("shows only side A while side B is still unpicked", async () => {
    renderAt("/laps/compare?sessionA=2024_monaco_grand_prix_race");

    await waitFor(() =>
      expect(screen.getByTestId("selected-session")).toHaveTextContent("Comparing: Monaco 2024"),
    );
  });

  it("falls back to the raw session ID when its details cannot be loaded", async () => {
    renderAt("/laps/compare?sessionA=2024_monaco_grand_prix_race&sessionB=1999_unknown_race");

    await waitFor(() =>
      expect(screen.getByTestId("selected-session")).toHaveTextContent(
        "Comparing: Monaco 2024 vs 1999_unknown_race",
      ),
    );
  });

  it("shows 'none' on a comparison page with no sessions picked", () => {
    renderAt("/laps/compare");

    expect(screen.getByTestId("selected-session")).toHaveTextContent("Selected session: none");
  });

  it("shows the URL's session on a session page", () => {
    renderAt("/sessions/2021_belgian_grand_prix_race/analytics");

    expect(screen.getByTestId("selected-session")).toHaveTextContent(
      "Selected session: 2021_belgian_grand_prix_race",
    );
  });
});
