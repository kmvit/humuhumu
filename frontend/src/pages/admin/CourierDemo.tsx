import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ApiError, get, post } from "../../api";
import Icon from "../../components/Icon";
import {
  courierDemoEndpoint as endpoint, courierDate, courierOrderLabel, courierOrderStatus,
  type CourierClaim, type CourierOrderReference,
} from "../../courierDemo";

type Scenario = "deliver" | "no_courier" | "return";
type Action = "advance" | "accept" | "cancel";
type Report = {
  total: number;
  active: number;
  delivered: number;
  returned: number;
  cancelled: number;
  failed: number;
  final_cost: string;
};
type Journal = { claims: CourierClaim[]; report: Report };
const rubles = (value: string) => `${Number(value).toLocaleString("ru-RU")} ₽`;

export default function CourierDemo() {
  const [days, setDays] = useState("7");
  const [scenario, setScenario] = useState<Scenario>("deliver");
  const [orders, setOrders] = useState<CourierOrderReference[]>([]);
  const [orderId, setOrderId] = useState("");
  const [ordersError, setOrdersError] = useState("");
  const [journal, setJournal] = useState<Journal | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const requestId = useRef<string | null>(null);

  useEffect(() => {
    let active = true;
    get<CourierOrderReference[]>(`${endpoint}orders/`).then(
      (data) => { if (active) setOrders(data); },
      () => { if (active) setOrdersError("Не удалось загрузить список заказов."); },
    );
    return () => { active = false; };
  }, []);

  useEffect(() => {
    let active = true;
    get<Journal>(`${endpoint}?days=${days}`).then(
      (data) => { if (active) setJournal(data); },
      () => { if (active) setError("Не удалось загрузить журнал."); },
    );
    return () => { active = false; };
  }, [days, refresh]);

  const claim = journal?.claims.find((item) => item.id === selectedId) ?? journal?.claims[0];
  const report = journal?.report;
  const nextTransition = journal?.claims.some((item) => item.next_transition_at);

  useEffect(() => {
    if (!nextTransition || busy) return;
    const timer = window.setTimeout(() => setRefresh((value) => value + 1), 2000);
    return () => window.clearTimeout(timer);
  }, [journal, nextTransition, busy, refresh]);

  async function send(action: Action | "create") {
    setBusy(true);
    setError("");
    try {
      if (action === "create") {
        requestId.current ??= crypto.randomUUID();
        const created = await post<CourierClaim>(endpoint, {
          request_id: requestId.current, scenario, order_id: orderId ? Number(orderId) : null,
        });
        setSelectedId(created.id);
        if (created.order) {
          setOrders((available) => available.filter((order) => order.id !== created.order?.id));
          setOrderId("");
        }
        requestId.current = null;
      } else if (claim) {
        await post<CourierClaim>(`${endpoint}${claim.id}/`, { action, expected_status: claim.status });
      }
      setJournal(await get<Journal>(`${endpoint}?days=${days}`));
    } catch (failure) {
      setError(failure instanceof ApiError ? failure.message : "Не удалось выполнить действие.");
      setRefresh((value) => value + 1);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <h2 className="section-title">Яндекс Доставка</h2>
      <p className="muted">Здесь моделируется доставка. Заявки и суммы условные.</p>
      <Link className="btn sm ghost mb-3" to="/delivery-simulation">
        <Icon name="truck" size={16} /> Открыть экран смены
      </Link>
      <div className="card">
        <div className="wrap">
          <label className="field">
            <span className="label">Сценарий</span>
            <select className="input" value={scenario} disabled={busy} onChange={(event) => {
              requestId.current = null;
              setScenario(event.target.value as Scenario);
            }}>
              <option value="deliver">Успешная доставка</option>
              <option value="no_courier">Курьер не найден</option>
              <option value="return">Возврат в кафе</option>
            </select>
          </label>
          <label className="field">
            <span className="label">Заказ «Падачи»</span>
            <select className="input" value={orderId} disabled={busy || !!ordersError}
              onChange={(event) => {
                requestId.current = null;
                setOrderId(event.target.value);
              }}>
              <option value="">Без заказа · ручной сценарий</option>
              {orders.map((order) => (
                <option key={order.id} value={order.id}>{courierOrderLabel(order)} · {courierOrderStatus(order)}</option>
              ))}
            </select>
          </label>
        </div>
        {ordersError && <p className="error" role="alert">{ordersError}</p>}
        <button className="btn" disabled={busy} onClick={() => send("create")}>
          <Icon name="plus" size={16} /> Создать заявку
        </button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}

      <h3 className="section-title">Отчёт по доставкам</h3>
      <section className="card" aria-label="Отчёт по доставкам">
        <div className="wrap">
          <label className="field">
            <span className="label">Период создания заявки</span>
            <select className="input" value={days} disabled={busy} onChange={(event) => {
              setJournal(null);
              setError("");
              setDays(event.target.value);
            }}>
              <option value="1">Сегодня</option>
              <option value="7">Последние 7 дней</option>
              <option value="30">Последние 30 дней</option>
            </select>
          </label>
        </div>
        {report ? (
          <dl className="grid stats m-0">
            <div><dt className="muted sm">Всего</dt><dd className="title m-0">{report.total}</dd></div>
            <div><dt className="muted sm">В работе</dt><dd className="title m-0">{report.active}</dd></div>
            <div><dt className="muted sm">Доставлено</dt><dd className="title m-0">{report.delivered}</dd></div>
            <div><dt className="muted sm">Возвраты</dt><dd className="title m-0">{report.returned}</dd></div>
            <div><dt className="muted sm">Отмены</dt><dd className="title m-0">{report.cancelled}</dd></div>
            <div><dt className="muted sm">Курьер не найден</dt><dd className="title m-0">{report.failed}</dd></div>
            <div><dt className="muted sm">Итоговые расходы</dt><dd className="title m-0">{rubles(report.final_cost)}</dd></div>
          </dl>
        ) : !error && <p className="muted m-0" role="status">Загружаем отчёт…</p>}
      </section>

      <h3 className="section-title">Журнал заявок</h3>
      <section className="card" aria-label="Журнал заявок">
        {claim ? (
          <>
            <label className="field">
              <span className="label">Последние заявки за период</span>
              <select className="input" value={claim.id} disabled={busy}
                onChange={(event) => setSelectedId(event.target.value)}>
                {journal?.claims.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.order ? courierOrderLabel(item.order) : item.id.slice(0, 8)} · {item.scenario_label} · {courierDate.format(new Date(item.created_at))}
                  </option>
                ))}
              </select>
            </label>
            <h4 className="title m-0" role="status">{claim.status_label}</h4>
            {claim.order && (
              <p className="muted sm">{courierOrderLabel(claim.order)} · Статусы обновляются автоматически</p>
            )}
            {claim.offer_price !== null && <p className="sm">Оценка курьера — {rubles(claim.offer_price)}</p>}
            {claim.final_price !== null && <p className="sm">Итоговая стоимость — {rubles(claim.final_price)}</p>}
            <div className="wrap mt-3">
              {claim.can_advance && <button className="btn" disabled={busy} onClick={() => send("advance")}>Следующий статус</button>}
              {claim.can_accept && <button className="btn" disabled={busy} onClick={() => send("accept")}>Подтвердить заявку</button>}
              {claim.cancellation && (
                <button className="btn ghost" disabled={busy} onClick={() => send("cancel")}>
                  {claim.cancellation.paid ? `Отменить за ${rubles(claim.cancellation.fee)}` : "Отменить бесплатно"}
                </button>
              )}
            </div>
            <ol className="stack mt-3">
              {claim.history.map((entry) => (
                <li key={entry.status}>
                  <span>{entry.label}</span>{" "}
                  <time className="muted sm" dateTime={entry.at}>{courierDate.format(new Date(entry.at))}</time>
                </li>
              ))}
            </ol>
          </>
        ) : <p className="muted m-0">{journal ? "За этот период заявок пока нет." : "Журнал загружается."}</p>}
      </section>
    </>
  );
}
