import { useState } from "react";
import { patch } from "../../api";
import { useSite, useUpdateSite } from "../../site";
import type { Site } from "../../types";

const screens = [
  ["orders", "Касса", "Официанты принимают заказы, рассчитывают гостей и отмечают готовность позиций без отдельной станции."],
  ["kitchen", "Кухня", "Повара видят блюда и отмечают их готовность."],
  ["bar", "Бар", "Бармены видят напитки и отмечают их готовность."],
] as const;

export default function Workplaces() {
  const site = useSite();
  const updateSite = useUpdateSite();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!site) return null;
  const enabled = site.workplaces ?? [];

  async function toggle(key: typeof screens[number][0]) {
    const workplaces = enabled.includes(key) ? enabled.filter(x => x !== key) : [...enabled, key];
    setBusy(true);
    setError("");
    try {
      updateSite(await patch<Site>("/site/", { workplaces }));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось сохранить рабочие места.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="stack loose">
      <h2 className="section-title">Рабочие места</h2>
      <p className="muted">Сотрудники входят под своей учётной записью в браузере или приложении. Выбранные экраны доступны на всех устройствах заведения.</p>
      {screens.map(([key, title, note]) => (
        <label key={key} className="card inline">
          <input type="checkbox" checked={enabled.includes(key)}
            disabled={busy || (key !== "orders" && !site.features.includes("stations"))}
            onChange={() => void toggle(key)} />
          <span className="row-body"><strong>{title}</strong><span className="muted sm" style={{ display: "block" }}>{note}</span></span>
        </label>
      ))}
      {!enabled.includes("orders") && <p className="muted">Касса выключена. Приём заказов официантом и расчёт гостей недоступны.</p>}
      {error && <p role="alert" className="danger">{error}</p>}
    </div>
  );
}
