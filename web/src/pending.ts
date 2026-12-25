/**
 * Banks authorized in the widget but not added yet, kept in this browser. Pluggy cannot list items
 * on personal accounts, so an id lost with the page would need another authorization. An item id
 * gives no access without the server's Pluggy credentials.
 */
const KEY = "cashbook.pending-items";
const ITEM_ID_RE = /^[A-Za-z0-9-]{1,64}$/;
const MAX_ITEMS = 20; // the server's limit per discover call

export function pendingItems(): string[] {
  try {
    const ids: unknown = JSON.parse(localStorage.getItem(KEY) ?? "[]");
    return Array.isArray(ids) ? ids.filter((i): i is string => typeof i === "string" && ITEM_ID_RE.test(i)) : [];
  } catch {
    return [];
  }
}

function save(ids: string[]): void {
  try {
    if (ids.length > 0) localStorage.setItem(KEY, JSON.stringify(ids.slice(-MAX_ITEMS)));
    else localStorage.removeItem(KEY);
  } catch {
    // storage blocked or full: adding still works, only resuming does not
  }
}

export const rememberItem = (id: string) => save([...pendingItems().filter((i) => i !== id), id]);
export const forgetItems = (ids: string[]) => save(pendingItems().filter((i) => !ids.includes(i)));
