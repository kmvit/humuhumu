import { useEffect, useState, type FormEvent, type MutableRefObject } from "react";
import { ApiError, post } from "../../api";
import { toPayload, type Cart } from "../../cart";
import { courierDemoEndpoint, type CourierPayment } from "../../courierDemo";

const storageKey = "humu_guest_delivery_demo";
const rubles = (value: string | number) => `${Number(value).toLocaleString("ru-RU")} ₽`;

type GuestOrder = {
  order_id: number;
  status_label: string;
  finished: boolean;
  payment_status: CourierPayment;
  can_pay: boolean;
  can_cancel: boolean;
  subtotal: string;
  fee: string;
  total: string;
};
export type GuestDeliveryReceipt = GuestOrder & { token: string };

type PaymentAction = "pay" | "decline" | "cancel";

export function useGuestDelivery(enabled: boolean) {
  const [token, setToken] = useState(() => enabled ? localStorage.getItem(storageKey) : null);
  const [order, setOrder] = useState<GuestOrder | null>(null);
  const [trackingError, setTrackingError] = useState("");
  const [actionError, setActionError] = useState("");
  const [acting, setActing] = useState(false);
  const finished = order?.finished;
  const paid = order?.payment_status === "paid";

  useEffect(() => {
    if (!token || acting || (finished && !paid)) return;
    let active = true;
    let timer: number | undefined;

    async function refresh() {
      try {
        const data = await post<GuestOrder>(`${courierDemoEndpoint}track/`, { token });
        if (!active) return;
        setOrder(data);
        setTrackingError("");
        if (data.finished && data.payment_status !== "paid") return;
        timer = window.setTimeout(refresh, data.finished ? 10000 : 2000);
      } catch (error) {
        if (!active) return;
        if (error instanceof ApiError && error.status === 404) {
          setTrackingError("Заказ больше недоступен.");
          return;
        }
        setTrackingError("Не удалось обновить статус. Повторяем запрос.");
        timer = window.setTimeout(refresh, 2000);
      }
    }

    void refresh();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [token, finished, paid, acting]);

  async function act(action: PaymentAction) {
    if (!token || acting) return;
    setActing(true);
    setActionError("");
    try {
      setOrder(await post<GuestOrder>(`${courierDemoEndpoint}payment/`, { token, action }));
    } catch (error) {
      setActionError(error instanceof ApiError ? error.message : "Не удалось выполнить действие.");
    } finally {
      setActing(false);
    }
  }

  function track(placed: GuestDeliveryReceipt) {
    localStorage.setItem(storageKey, placed.token);
    setTrackingError("");
    setActionError("");
    setOrder(placed);
    setToken(placed.token);
  }

  function clear() {
    localStorage.removeItem(storageKey);
    setOrder(null);
    setToken(null);
    setTrackingError("");
    setActionError("");
  }

  return { token, order, trackingError, actionError, acting, act, track, clear };
}

function checkoutError(error: unknown) {
  if (!(error instanceof ApiError)) return "Не удалось отправить заказ. Попробуйте ещё раз.";
  for (const field of ["address", "phone", "delivery_note", "items"]) {
    const messages = error.body[field];
    if (Array.isArray(messages) && typeof messages[0] === "string") return messages[0];
  }
  return error.message;
}

export function GuestDeliveryForm({ cart, address, blocked, attempt, onPendingChange, onPlaced }: {
  cart: Cart;
  address: string;
  blocked: boolean;
  attempt: MutableRefObject<{ payload: string; id: string } | null>;
  onPendingChange: (pending: boolean) => void;
  onPlaced: (order: GuestDeliveryReceipt) => void;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (blocked || pending) return;
    const fields = new FormData(event.currentTarget);
    const data = {
      address,
      phone: String(fields.get("phone") ?? "").trim(),
      delivery_note: String(fields.get("delivery_note") ?? "").trim(),
      items: toPayload(cart),
    };
    const payload = JSON.stringify(data);
    if (attempt.current?.payload !== payload) {
      attempt.current = { payload, id: crypto.randomUUID() };
    }
    setError("");
    setPending(true);
    onPendingChange(true);
    try {
      const placed = await post<GuestDeliveryReceipt>(`${courierDemoEndpoint}checkout/`, {
        ...data, request_id: attempt.current.id,
      });
      onPlaced(placed);
    } catch (failure) {
      setError(checkoutError(failure));
    } finally {
      setPending(false);
      onPendingChange(false);
    }
  }

  return (
    <form onSubmit={submit}>
      <p className="muted sm m-0">Доставка и оплата имитируются. Используйте вымышленные адрес и телефон.</p>
      <fieldset disabled={pending} className="order-contact-fields stack mt-3">
        <label className="field">
          <span className="label">Телефон</span>
          <input className="input" name="phone" type="tel" placeholder="+7 999 000-00-00"
            autoComplete="tel" maxLength={32} required />
        </label>
        <label className="field">
          <span className="label">Комментарий для доставки (необязательно)</span>
          <input className="input" name="delivery_note" placeholder="Подъезд, этаж или домофон" maxLength={300} />
        </label>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="btn" type="submit" disabled={blocked || pending}>
          {pending ? "Отправляем…" : "Отправить заказ"}
        </button>
      </fieldset>
    </form>
  );
}

export function GuestDeliveryStatus({ tracking }: { tracking: ReturnType<typeof useGuestDelivery> }) {
  const { order, trackingError, actionError, acting, act, clear } = tracking;
  return (
    <section className="card mt-4" aria-labelledby="guest-delivery-status">
      <h1 className="section-title m-0" id="guest-delivery-status">
        {order ? `Заказ №${order.order_id}` : "Ваш заказ"}
      </h1>
      <p className="muted sm">Доставка и оплата имитируются. Списаний нет.</p>
      {trackingError && <p className="error" role="alert">{trackingError}</p>}
      {actionError && <p className="error" role="alert">{actionError}</p>}
      {order ? (
        <>
          <p className="title" role="status">{order.status_label}</p>
          <div className="stack">
            <div className="between"><span>Блюда</span><span>{rubles(order.subtotal)}</span></div>
            <div className="between"><span>Доставка</span><span>{rubles(order.fee)}</span></div>
            <div className="between"><strong>Итого</strong><strong>{rubles(order.total)}</strong></div>
          </div>
          {order.payment_status === "paid" && <p role="status">Оплата подтверждена</p>}
          {order.payment_status === "refunded" && (
            <p role="status">Возврат выполнен · {rubles(order.total)}</p>
          )}
          {order.finished && (order.payment_status === "pending" || order.payment_status === "declined") && (
            <p role="status">Оплаты не было</p>
          )}
          <div className="wrap mt-3">
            {order.can_pay && (
              <>
                <button className="btn" disabled={acting} onClick={() => act("pay")}>Подтвердить оплату</button>
                <button className="btn ghost" disabled={acting} onClick={() => act("decline")}>Смоделировать отказ</button>
              </>
            )}
            {order.can_cancel && (
              <button className="btn ghost" disabled={acting} onClick={() => act("cancel")}>Отменить заказ</button>
            )}
          </div>
        </>
      ) : !trackingError && <p role="status">Загружаем статус…</p>}
      {(order?.finished || (!order && trackingError)) && (
        <button className="btn ghost mt-3" onClick={clear}>К меню</button>
      )}
    </section>
  );
}
