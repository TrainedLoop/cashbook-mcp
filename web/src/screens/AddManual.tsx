import { useState } from "react";
import { ALIAS_HINT, api, CURRENCIES, errorMessage, normalizeAlias, type Role } from "../api";

interface Props {
  onDone: () => void;
  onCancel: () => void;
}

export default function AddManual({ onDone, onCancel }: Props) {
  const [rawAlias, setRawAlias] = useState("");
  const [name, setName] = useState("");
  const [currency, setCurrency] = useState("USD");
  const [role, setRole] = useState<Role>("personal");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function add() {
    const alias = normalizeAlias(rawAlias);
    if (!alias) {
      setError(ALIAS_HINT);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await api.addManual(alias, name.trim(), currency, role);
      onDone();
    } catch (e) {
      setError(errorMessage(e));
      setBusy(false);
    }
  }

  return (
    <section className="card">
      <h1>Add manual account</h1>
      <p className="muted">
        For an account Pluggy does not reach, such as one abroad. Nothing is synced: give your assistant the statement
        and it fills the account, after showing you what it read.
      </p>
      <label className="field">
        <span>Alias</span>
        <input
          value={rawAlias}
          onChange={(e) => setRawAlias(e.target.value)}
          autoComplete="off"
          autoCapitalize="none"
          spellCheck={false}
        />
      </label>
      <label className="field">
        <span>Name</span>
        <input value={name} maxLength={60} onChange={(e) => setName(e.target.value)} autoComplete="off" />
      </label>
      <label className="field">
        <span>Currency</span>
        <select value={currency} onChange={(e) => setCurrency(e.target.value)}>
          {CURRENCIES.map((c) => (
            <option key={c} value={c}>{c}</option>
          ))}
        </select>
      </label>
      <label className="field">
        <span>Role</span>
        <select value={role} onChange={(e) => setRole(e.target.value as Role)}>
          <option value="personal">Personal</option>
          <option value="business">Business</option>
        </select>
      </label>
      {error && <p role="alert" className="error">{error}</p>}
      <div className="actions">
        <button type="button" onClick={onCancel}>Back</button>
        <button type="button" className="primary" onClick={add} disabled={busy || !name.trim()}>Add account</button>
      </div>
    </section>
  );
}
