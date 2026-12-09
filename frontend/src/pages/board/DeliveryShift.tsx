import { useEffect, useState } from "react";
import { ApiError, get, post } from "../../api";
import Icon from "../../components/Icon";
import { useToast } from "../../components/ui/Toast";
import {
  courierDate, courierDemoEndpoint, courierOrderLabel, courierOrderStatus, type CourierClaim,
} from "../../courierDemo";
import "./DeliveryShift.css";

type ShiftClaim = CourierClaim & {
  order: NonNullable<CourierClaim["order"]>;
  items: { id: number; name: string; quantity: number }[];
  contact: { address: string; phone: string; note: string } | null;
  can_dispatch: boolean;
  can_cancel: boolean;
  can_refund: boolean;
};

type QueueView = "active" | "history";
type Queue = { claims: ShiftClaim[]; counts: Record<QueueView, number>; page: number; pages: number };

export default function DeliveryShift() {
  const [queue, setQueue] = useState<Queue | null>(null);
  const [view, setView] = useState<QueueView>("active");
  const [page, setPage] = useState(1);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState(false);
  const [confirming, setConfirming] = useState<string | null>(null);
  const [confirmationError, setConfirmationError] = useState("");
  const notify = useToast();

  function navigate(nextView: QueueView, nextPage = 1) {
    if (nextView === view && nextPage === page) return;
    setQueue(null);
    setError(false);
    setConfirmationError("");
    setExpanded(null);
    setView(nextView);
    setPage(nextPage);
  }

  async function change(id: string, action: "accept" | "cancel" | "refund") {
    if (confirming) return;
    setConfirming(id);
    setConfirmationError("");
    try {
      await post(`${courierDemoEndpoint}shift/${id}/${action}/`, {});
      setRevision((value) => value + 1);
      if (action === "cancel") notify("Доставка отменена. Заказ перемещён в историю.", "ok");
      if (action === "refund") notify("Возврат выполнен", "ok");
    } catch (failure) {
      setConfirmationError(failure instanceof ApiError ? failure.message : "Не удалось выполнить действие.");
    } finally {
      setConfirming(null);
    }
  }

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    async function refresh() {
      try {
        const data = await get<Queue>(`${courierDemoEndpoint}shift/?view=${view}&page=${page}`);
        if (active) {
          setQueue(data);
          setError(false);
        }
      } catch {
        if (active) setError(true);
      } finally {
        if (active) timer = window.setTimeout(refresh, 2000);
      }
    }
    void refresh();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [view, page, revision]);

  return (
    <>
      <h1 className="h1">Доставка</h1>
      <p className="muted">Доставка и оплата имитируются. Статусы обновляются автоматически.</p>
      <div className="tabs" role="group" aria-label="Очередь доставки">
        <button className={`btn sm${view === "active" ? "" : " ghost"}`}
          aria-pressed={view === "active"} onClick={() => navigate("active")}>
          В работе{queue ? ` · ${queue.counts.active}` : ""}
        </button>
        <button className={`btn sm${view === "history" ? "" : " ghost"}`}
          aria-pressed={view === "history"} onClick={() => navigate("history")}>
          История{queue ? ` · ${queue.counts.history}` : ""}
        </button>
      </div>
      {error && <p className="error" role="alert">Связь с сервером потеряна. Повторяем загрузку.</p>}
      {confirmationError && <p className="error" role="alert">{confirmationError}</p>}
      {!queue && !error && <p className="muted" role="status">Загружаем заказы…</p>}
      {queue?.claims.length === 0 && (
        <div className="card mt-3">
          <p className="m-0">{view === "active" ? "Сейчас нет доставок в работе." : "История пока пуста."}</p>
        </div>
      )}
      {queue && queue.claims.length > 0 && (
        <ul className="list card delivery-shift-list mt-3">
          {queue.claims.map((claim) => (
            <li className="delivery-shift-entry" key={claim.id}>
              <button type="button" className="delivery-shift-row"
                aria-expanded={expanded === claim.id} aria-controls={`delivery-${claim.id}`}
                onClick={() => setExpanded((id) => id === claim.id ? null : claim.id)}>
                <span className="stack tight">
                  <strong>{courierOrderLabel(claim.order)}</strong>
                  <time className="muted sm" dateTime={claim.created_at}>{courierDate.format(new Date(claim.created_at))}</time>
                </span>
                <span className="chip">{claim.status_label}</span>
                <Icon name={expanded === claim.id ? "chevronDown" : "chevronRight"} size={16} />
              </button>
              <div id={`delivery-${claim.id}`} className="delivery-shift-details" hidden={expanded !== claim.id}>
                <p className="muted sm mt-2">Статус заказа в «Падаче» — {courierOrderStatus(claim.order)}</p>
                {claim.payment_status === "paid" && <p className="sm">Оплата подтверждена</p>}
                {claim.payment_status === "refunded" && <p className="sm">Возврат выполнен</p>}
                {claim.contact && (
                  <div className="stack tight my-3">
                    <span>{claim.contact.address}</span>
                    <a href={`tel:${claim.contact.phone}`}>{claim.contact.phone}</a>
                    {claim.contact.note && <span className="muted sm">{claim.contact.note}</span>}
                  </div>
                )}
                {claim.items.length > 0 && (
                  <ul className="list stack tight">
                    {claim.items.map((item) => <li key={item.id}>{item.quantity} × {item.name}</li>)}
                  </ul>
                )}
                <div className="wrap mt-3">
                  {claim.can_dispatch && (
                    <button className="btn sm" disabled={confirming !== null} onClick={() => change(claim.id, "accept")}>
                      Подтвердить доставку
                    </button>
                  )}
                  {claim.can_cancel && (
                    <button className="btn sm ghost" disabled={confirming !== null} onClick={() => change(claim.id, "cancel")}>
                      Отменить доставку
                    </button>
                  )}
                  {claim.can_refund && (
                    <button className="btn sm ghost" disabled={confirming !== null} onClick={() => change(claim.id, "refund")}>
                      Вернуть оплату
                    </button>
                  )}
                </div>
                <details className="mt-3">
                  <summary>История доставки</summary>
                  <ol className="stack mt-2">
                    {claim.history.map((entry) => (
                      <li key={entry.status}>
                        {entry.label}{" "}
                        <time className="muted sm" dateTime={entry.at}>{courierDate.format(new Date(entry.at))}</time>
                      </li>
                    ))}
                  </ol>
                </details>
              </div>
            </li>
          ))}
        </ul>
      )}
      {queue && queue.pages > 1 && (
        <nav className="wrap mt-3" aria-label="Страницы доставок">
          <button className="btn sm ghost" disabled={queue.page === 1}
            onClick={() => navigate(view, queue.page - 1)}>Назад</button>
          <span className="muted sm inline">Страница {queue.page} из {queue.pages}</span>
          <button className="btn sm ghost" disabled={queue.page === queue.pages}
            onClick={() => navigate(view, queue.page + 1)}>Дальше</button>
        </nav>
      )}
    </>
  );
}
