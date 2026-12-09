import { useEffect, useState, type FormEvent } from "react";
import { ApiError, get, patch } from "../../api";
import Icon from "../../components/Icon";
import { useToast } from "../../components/ui/Toast";
import YandexCredentials from "./YandexCredentials";

const endpoint = "/fulfillment/settings/";

const labels = {
  pickup_enabled: "Включить самовывоз",
  delivery_enabled: "Включить доставку",
  delivery_paused: "Поставить доставку на паузу",
  pickup_minutes: "До готовности, мин",
  delivery_minutes: "До получения, мин",
  delivery_fee: "Стоимость доставки, ₽",
  delivery_address_prefixes: "Адреса зоны доставки",
  delivery_minimum: "Минимальная сумма заказа, ₽",
  ordering_opens_at: "Принимать с",
  ordering_closes_at: "Принимать до",
};

type Settings = {
  pickup_enabled: boolean;
  delivery_enabled: boolean;
  delivery_paused: boolean;
  pickup_minutes: number;
  delivery_minutes: number;
  delivery_fee: string;
  delivery_address_prefixes: string;
  delivery_minimum: string;
  ordering_opens_at: string | null;
  ordering_closes_at: string | null;
};

function errorMessage(error: unknown, fallback: string): string {
  if (!(error instanceof ApiError)) return fallback;
  const messages = Object.entries(error.body).flatMap(([key, value]) => {
    if (!Array.isArray(value)) return [];
    const label = labels[key as keyof typeof labels];
    return value.map((message) => label ? `${label} — ${message}` : String(message));
  });
  return messages.join(" ") || error.message;
}

export default function FulfillmentSettings() {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [loadError, setLoadError] = useState("");
  const [saveError, setSaveError] = useState("");
  const [saving, setSaving] = useState(false);
  const notify = useToast();

  useEffect(() => {
    let active = true;
    get<Settings>(endpoint).then(
      (data) => { if (active) setSettings(data); },
      (error: unknown) => {
        if (active) setLoadError(errorMessage(error, "Не удалось загрузить настройки."));
      },
    );
    return () => { active = false; };
  }, []);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!settings || saving) return;
    const form = new FormData(event.currentTarget);
    const text = (field: keyof Settings) => String(form.get(field) ?? "");
    const next: Settings = {
      pickup_enabled: form.has("pickup_enabled"),
      delivery_enabled: form.has("delivery_enabled"),
      delivery_paused: form.has("delivery_paused"),
      pickup_minutes: Number(text("pickup_minutes")),
      delivery_minutes: Number(text("delivery_minutes")),
      delivery_fee: text("delivery_fee"),
      delivery_address_prefixes: text("delivery_address_prefixes").trim(),
      delivery_minimum: text("delivery_minimum"),
      ordering_opens_at: text("ordering_opens_at") === settings.ordering_opens_at?.slice(0, 5)
        ? settings.ordering_opens_at : text("ordering_opens_at") || null,
      ordering_closes_at: text("ordering_closes_at") === settings.ordering_closes_at?.slice(0, 5)
        ? settings.ordering_closes_at : text("ordering_closes_at") || null,
    };
    if ((next.delivery_enabled || next.pickup_enabled || next.ordering_opens_at || next.ordering_closes_at)
      && (!next.ordering_opens_at || !next.ordering_closes_at)) {
      setSaveError("Укажите начало и конец приёма заказов.");
      return;
    }

    const changes = Object.fromEntries(
      (Object.keys(next) as (keyof Settings)[]).filter((key) => next[key] !== settings[key])
        .map((key) => [key, next[key]]),
    );
    setSaveError("");
    if (!Object.keys(changes).length) {
      notify("Настройки уже сохранены", "ok");
      return;
    }
    setSaving(true);
    try {
      await patch<Settings>(endpoint, changes);
      setSettings(next);
      notify("Настройки сохранены", "ok");
    } catch (error) {
      setSaveError(errorMessage(error, "Не удалось сохранить настройки."));
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <h2 className="section-title">Доставка и самовывоз</h2>
      <a className="btn sm ghost" href="/order" target="_blank" rel="noopener">
        <Icon name="laptop" size={16} /> Посмотреть гостевое меню
      </a>
      {import.meta.env.DEV && (
        <a className="btn sm ghost" href="/settings/courier">
          <Icon name="truck" size={16} /> Проверить Яндекс Доставку
        </a>
      )}
      {loadError && <p className="error" role="alert">{loadError}</p>}
      {!settings && !loadError && <p className="muted" role="status">Загружаем настройки…</p>}
      {settings && (
        <>
          <form onSubmit={save} aria-busy={saving}>
            <fieldset className="stack loose" disabled={saving} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
              <section className="card" aria-labelledby="fulfillment-delivery">
                <h3 className="title m-0" id="fulfillment-delivery">Доставка</h3>
                <div className="stack mt-3">
                  <label className="inline">
                    <input type="checkbox" name="delivery_enabled" defaultChecked={settings.delivery_enabled} />
                    {labels.delivery_enabled}
                  </label>
                  <label className="inline">
                    <input type="checkbox" name="delivery_paused" defaultChecked={settings.delivery_paused} />
                    {labels.delivery_paused}
                  </label>
                </div>
                <div className="form-grid">
                  {(["delivery_fee", "delivery_minimum", "delivery_minutes"] as const).map((field) => {
                    const isTime = field === "delivery_minutes";
                    return (
                      <label className="field" key={field}>
                        <span className="label">{labels[field]}</span>
                        <input className="input" type="number" name={field} defaultValue={settings[field]}
                          min={isTime ? 1 : 0} max={isTime ? 32767 : 9999999999.99}
                          step={isTime ? 1 : "0.01"} required />
                      </label>
                    );
                  })}
                </div>
                <label className="field mt-3">
                  <span className="label">{labels.delivery_address_prefixes}</span>
                  <textarea className="input" name="delivery_address_prefixes" rows={3} maxLength={4000}
                    defaultValue={settings.delivery_address_prefixes} />
                  <span className="muted sm">
                    По одной строке на район, улицу или дом. Пишите начало адреса так, как его введёт гость, начиная с города.
                  </span>
                </label>
              </section>
              <section className="card" aria-labelledby="fulfillment-pickup">
                <h3 className="title m-0" id="fulfillment-pickup">Самовывоз</h3>
                <label className="inline mt-3">
                  <input type="checkbox" name="pickup_enabled" defaultChecked={settings.pickup_enabled} />
                  {labels.pickup_enabled}
                </label>
                <div className="form-grid">
                  <label className="field">
                    <span className="label">{labels.pickup_minutes}</span>
                    <input className="input" type="number" name="pickup_minutes"
                      defaultValue={settings.pickup_minutes} min={1} max={32767} step={1} required />
                  </label>
                </div>
              </section>
              <section className="card" aria-labelledby="fulfillment-hours">
                <h3 className="title m-0" id="fulfillment-hours">Часы приёма заказов</h3>
                <p className="muted sm m-0">Один ежедневный график для доставки и самовывоза.</p>
                <div className="form-grid">
                  {(["ordering_opens_at", "ordering_closes_at"] as const).map((field) => (
                    <label className="field" key={field}>
                      <span className="label">{labels[field]}</span>
                      <input className="input" type="time" name={field}
                        defaultValue={settings[field]?.slice(0, 5) ?? ""} />
                    </label>
                  ))}
                </div>
              </section>
              {saveError && <p className="error m-0" role="alert">{saveError}</p>}
              <div>
                <button className="btn" type="submit">
                  <Icon name="check" size={16} />
                  {saving ? "Сохраняем…" : "Сохранить настройки"}
                </button>
              </div>
            </fieldset>
          </form>
        </>
      )}
      <YandexCredentials />
    </>
  );
}
