import { useEffect, useState, type FormEvent } from "react";
import { ApiError, get, patch } from "../../api";

const endpoint = "/fulfillment/yandex/";
type Connection = { has_token: boolean; has_geocoder_key: boolean; sender_ready: boolean };

export default function YandexCredentials() {
  const [connection, setConnection] = useState<Connection | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    get<Connection>(endpoint)
      .then((data) => { if (active) setConnection(data); })
      .catch(() => { if (active) setError("Не удалось загрузить параметры Яндекс Доставки."); });
    return () => { active = false; };
  }, []);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const token = String(fields.get("token") ?? "").trim();
    const geocoderKey = String(fields.get("geocoder_key") ?? "").trim();
    if (!token && !geocoderKey) return;
    setError("");
    setMessage("");
    setBusy(true);
    try {
      setConnection(await patch<Connection>(endpoint, {
        ...(token ? { token } : {}), ...(geocoderKey ? { geocoder_key: geocoderKey } : {}),
      }));
      form.reset();
      setMessage("Ключи сохранены.");
    } catch (failure) {
      setError(failure instanceof ApiError ? failure.message : "Не удалось сохранить ключи.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="card mt-4" aria-labelledby="yandex-connection">
      <h3 className="title m-0" id="yandex-connection">Яндекс Доставка</h3>
      <p className="muted sm">Для заказов с сайта подключите онлайн-оплату и заполните адрес, телефон и email кафе.</p>
      {connection && !connection.sender_ready && (
        <p className="muted sm">Для вызова курьера заполните контакты в разделе «Заведение».</p>
      )}
      <form className="stack mt-3" onSubmit={save}>
        <label className="field">
          <span className="label">OAuth-токен Яндекс Доставки</span>
          <input type="password" autoComplete="new-password" name="token" className="input" maxLength={2048}
            placeholder={connection?.has_token ? "Сохранён. Введите новый для замены" : "Введите токен из кабинета Яндекса"} />
        </label>
        <label className="field">
          <span className="label">Ключ HTTP API Геокодера</span>
          <input type="password" autoComplete="new-password" name="geocoder_key" className="input" maxLength={256}
            placeholder={connection?.has_geocoder_key ? "Сохранён. Введите новый для замены" : "Введите ключ из кабинета разработчика"} />
        </label>
        {message && <p className="muted sm m-0" role="status">{message}</p>}
        {error && <p className="error m-0" role="alert">{error}</p>}
        <div><button className="btn" type="submit" disabled={busy || !connection}>
          {busy ? "Сохраняем…" : "Сохранить ключи"}
        </button></div>
      </form>
    </section>
  );
}
