import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../App";
import { resetSession } from "../api";

const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const base = {
  role: "business", status: "UPDATED", execution_status: null, error_code: null, last_updated_at: null,
  last_synced_at: null, consent_expires_at: null, hint: null, sync_failed: false, syncing: false, badge: "ok",
};
const manual = {
  ...base, alias: "global", bank: "Global account", source: "manual", imported_to: "2026-11-30",
  accounts: [{ id: "manual-global", type: "BANK", subtype: "MANUAL", name: "Global account", currency: "USD" }],
  history: { transactions: 12, date_from: "2026-11-02", date_to: "2026-11-28" },
};

let created: unknown[] = [];
let createStatus = 201;

beforeEach(() => {
  resetSession();
  created = [];
  createStatus = 201;
  window.history.replaceState({}, "", "/admin");
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    if (path === "/admin/api/session") return reply({ email: "o@example.com", csrf: "t", reauth_fresh: true });
    if (path === "/admin/api/connections/manual") {
      created.push(JSON.parse(String(init?.body)));
      return createStatus === 201 ? reply({ alias: "global" }, 201) : reply({ error: "alias_taken" }, createStatus);
    }
    if (path.endsWith("/disconnect-impact"))
      return reply({ alias: "global", total_transactions: 12, before_window: 0, oldest_date: "2026-11-02",
        window_start: "2025-12-25", manual: true });
    if (path === "/admin/api/connections") return reply({ connections: [manual] });
    return reply({});
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("shows how far a manual account was imported and offers no reload for it", async () => {
  render(<App />);
  expect(await screen.findByText("Imported to")).toBeTruthy();
  expect(screen.getByText("2026-11-30")).toBeTruthy();
  expect(screen.getByText("Global account · Manual · USD")).toBeTruthy();
  // Only the page-wide button is left.
  expect(screen.getAllByRole("button", { name: "Reload now" })).toHaveLength(1);
});

it("creates a manual account and returns to the list", async () => {
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Add manual account" }));
  expect(window.location.pathname).toBe("/admin/manual");
  fireEvent.change(screen.getByLabelText("Alias"), { target: { value: " Global " } });
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Global account" } });
  fireEvent.change(screen.getByLabelText("Role"), { target: { value: "business" } });
  fireEvent.click(screen.getByRole("button", { name: "Add account" }));
  await waitFor(() => expect(window.location.pathname).toBe("/admin"));
  expect(created).toEqual([{ alias: "global", name: "Global account", currency: "USD", role: "business" }]);
});

it("keeps the form when the alias is taken", async () => {
  createStatus = 422;
  window.history.replaceState({}, "", "/admin/manual");
  render(<App />);
  fireEvent.change(await screen.findByLabelText("Alias"), { target: { value: "global" } });
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "X" } });
  fireEvent.click(screen.getByRole("button", { name: "Add account" }));
  expect((await screen.findByRole("alert")).textContent).toBe("That alias is already in use.");
  expect(screen.getByRole("button", { name: "Add account" })).toHaveProperty("disabled", false);
});

it("says that disconnecting a manual account loses every row", async () => {
  window.history.replaceState({}, "", "/admin?disconnect=global");
  render(<App />);
  expect(await screen.findByText(/only copy on this server/)).toBeTruthy();
  expect(screen.queryByText(/Pluggy's current window/)).toBeNull();
});
