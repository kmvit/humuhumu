import { useEffect, useState } from "react";
import { ApiError, get, patch } from "../../api";

type CodeState = { configured: boolean };
const path = "/site/item-removal-code/";

export default function ItemRemovalCode() {
  const [configured, setConfigured] = useState<boolean | null>(null);
  const [code, setCode] = useState("");
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    get<CodeState>(path).then(
      (state) => { if (active) setConfigured(state.configured); },
      () => { if (active) setError("Не удалось загрузить настройку кода."); },
    );
    return () => { active = false; };
  }, []);

  async function save(next: string) {
    setSaving(true);
    setError("");
    setMessage("");
    try {
      const state = await patch<CodeState>(path, { code: next });
      setConfigured(state.configured);
      setCode("");
      setMessage(next ? "Код сохранён." : "Код отключён.");
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Не удалось сохранить код.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <h2 className="section-title">Код отмены позиции</h2>
      <form className="card" onSubmit={(event) => {
        event.preventDefault();
        if (!saving && /^[0-9]{4,20}$/.test(code)) void save(code);
      }}>
        <p className="muted m-0">
          Официант вводит код, если кухня или бар уже начали готовить позицию.
          При отключённом коде такие позиции может отменять администратор.
        </p>
        {configured !== null && (
          <>
            <p className="sm">{configured ? "Код установлен" : "Код отключён"}</p>
            <label className="field">
              <span className="label">Новый код (4–20 цифр)</span>
              <input className="input" type="password" inputMode="numeric"
                autoComplete="new-password" pattern="[0-9]{4,20}" maxLength={20} required
                disabled={saving} value={code} onChange={(event) => setCode(event.target.value)} />
            </label>
            <div className="wrap mt-2">
              <button className="btn" type="submit" disabled={saving || !/^[0-9]{4,20}$/.test(code)}>
                {configured ? "Заменить код" : "Установить код"}
              </button>
              {configured && (
                <button className="btn ghost" type="button" disabled={saving} onClick={() => void save("")}>
                  Отключить код
                </button>
              )}
            </div>
          </>
        )}
        {message && <p className="muted sm" role="status">{message}</p>}
        {error && <p className="error" role="alert">{error}</p>}
      </form>
    </>
  );
}
