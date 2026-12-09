import { useEffect, useState } from "react";
import { ApiError, get, patch, post } from "../../api";
import Icon from "../../components/Icon";
import { useFeature } from "../../site";
import type { Order } from "../../types";
import { Link } from "react-router-dom";

type Offer = { id: string; price: string; valid_until: string; version: number };
type Dispatch = { status: string; label: string; claim_id: string; can_retry: boolean; offer: Offer | null; notice?: string };
type Row = { order: Order; method: "delivery" | "pickup"; address: string; dispatch: Dispatch };
const money = (amount: string) => `${Number(amount).toLocaleString("ru-RU")} ₽`;
const final = new Set(["delivered_finish", "cancelled_with_items_on_hands"]);

export function CourierActions({ order, initial, onUpdate }: {
  order: Order;
  initial?: Dispatch;
  onUpdate?: () => void;
}) {
  const [result, setResult] = useState<Dispatch | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const dispatch = result ?? initial;
  const live = order.status === "open" && !!order.paid_at && order.is_ready;
  const active = !!dispatch?.claim_id && !dispatch.can_retry && !final.has(dispatch.status);

  useEffect(() => {
    if (!active || busy) return;
    let closed = false;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "hidden") return;
      post<Dispatch>(`/fulfillment/yandex/${order.id}/`, { action: "refresh" })
        .then((data) => { if (!closed) setResult((current) => ({ ...data, notice: current?.notice })); })
        .catch(() => {});
    }, 8000);
    return () => { closed = true; window.clearInterval(timer); };
  }, [active, order.id, busy]);

  async function act(action: "calculate" | "accept" | "refresh" | "retry", offer?: Offer) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const current = await post<Dispatch>(`/fulfillment/yandex/${order.id}/`, {
        action, ...(offer ? { offer_id: offer.id, version: offer.version, price: offer.price } : {}),
      });
      setResult(current);
      onUpdate?.();
    } catch (failure) {
      setError(failure instanceof ApiError ? failure.message : "Не удалось обновить заявку.");
    } finally {
      setBusy(false);
    }
  }

  if (!live && !dispatch?.claim_id) return null;
  const offer = dispatch?.offer;
  const offerCurrent = offer && Date.parse(offer.valid_until) > Date.now();
  return (
    <section className="stack my-2" aria-label="Яндекс Доставка">
      <p className="muted sm m-0" aria-live="polite">{dispatch?.label ?? "Курьер ещё не вызван"}</p>
      {offerCurrent && (
        <>
          <div className="between">
            <span>Цена Яндекса для кафе</span>
            <strong>{money(offer.price)}</strong>
          </div>
          <button type="button" className="btn" disabled={busy || !live} onClick={() => act("accept", offer)}>
            Подтвердить вызов за {money(offer.price)}
          </button>
        </>
      )}
      {live && !dispatch?.claim_id && (
        <button type="button" className="btn sm" disabled={busy} onClick={() => act("calculate")}>
          <Icon name="truck" size={16} /> {busy ? "Считаем…" : "Рассчитать вызов курьера"}
        </button>
      )}
      {dispatch?.claim_id && !offerCurrent && !dispatch.can_retry && !final.has(dispatch.status) && (
        <button type="button" className="btn sm ghost" disabled={busy} onClick={() => act("refresh")}>Обновить статус</button>
      )}
      {live && dispatch?.can_retry && (
        <button type="button" className="btn sm ghost" disabled={busy} onClick={() => act("retry")}>Подготовить новый вызов</button>
      )}
      {dispatch?.claim_id && <p className="muted sm m-0">Заявка Яндекса {dispatch.claim_id}</p>}
      {dispatch?.notice && <p className="muted sm m-0" role="status">{dispatch.notice}</p>}
      {error && <p className="error m-0" role="alert">{error}</p>}
    </section>
  );
}

export default function LiveDelivery() {
  const [rows, setRows] = useState<Row[] | null>(null);
  const [error, setError] = useState("");
  const [revision, refresh] = useState(0);
  const [busy, setBusy] = useState<number | null>(null);
  const stations = useFeature("stations");
  const reload = () => refresh((value) => value + 1);

  useEffect(() => {
    let active = true;
    async function load() {
      try {
        const data = await get<Row[]>("/fulfillment/live/");
        if (active) { setRows(data); setError(""); }
      } catch {
        if (active) setError("Не удалось загрузить заказы.");
      }
    }
    void load();
    const timer = window.setInterval(load, 10000);
    return () => { active = false; window.clearInterval(timer); };
  }, [revision]);

  async function change(order: Order, ready: boolean) {
    if (busy !== null) return;
    setBusy(order.id);
    setError("");
    try {
      if (ready) await patch(`/orders/${order.id}/work_status/`, { status: "ready" });
      else await post(`/orders/${order.id}/close/`, { pay_method: order.pay_method });
      reload();
    } catch (failure) {
      setError(failure instanceof ApiError ? failure.message : "Не удалось обновить заказ.");
    } finally {
      setBusy(null);
    }
  }

  return (
    <>
      <h1 className="section-title">Доставка и самовывоз</h1>
      {import.meta.env.DEV && <Link to="/delivery-simulation" className="btn sm ghost mb-3">Открыть симуляцию</Link>}
      {error && <p className="error" role="alert">{error}</p>}
      {!rows && !error && <p role="status">Загружаем заказы…</p>}
      {rows?.length === 0 && <p className="muted">Оплаченные заказы с сайта появятся здесь.</p>}
      <div className="stack loose">
        {rows?.map(({ order, method, address, dispatch }) => (
          <section className="card" key={order.id}>
            <div className="between">
              <h2 className="title m-0">№{order.daily_number ?? order.id} · {order.customer_name}</h2>
              <span className="badge">{method === "delivery" ? "Доставка" : "Самовывоз"}</span>
            </div>
            {address && <p className="muted sm">{address}</p>}
            <ul className="list stack tight mt-3">
              {order.items.map((item) => <li key={item.id}>{item.product_name} × {item.quantity}
                {item.options_text && <span className="muted sm"> · {item.options_text}</span>}</li>)}
            </ul>
            <p className="muted sm">Оплачено {money(order.payable)} · {order.status === "paid" ?
              (method === "delivery" ? "Доставлен" : "Выдан") : order.is_ready ? "Готов" : "Готовится"}</p>
            {order.status === "open" && !order.is_ready && !stations && (
              <button type="button" className="btn sm ghost" disabled={busy !== null}
                onClick={() => change(order, true)}>Заказ готов</button>
            )}
            {order.status === "open" && order.is_ready && method === "pickup" && (
              <button type="button" className="btn sm" disabled={busy !== null}
                onClick={() => change(order, false)}>Заказ выдан</button>
            )}
            {method === "delivery" && <CourierActions order={order} initial={dispatch} onUpdate={reload} />}
          </section>
        ))}
      </div>
    </>
  );
}
