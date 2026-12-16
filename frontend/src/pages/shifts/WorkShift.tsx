import { useEffect, useState } from "react";
import { ApiError, get, post } from "../../api";
import Modal from "../../components/ui/Modal";

type WorkState = {
  state: "unassigned" | "scheduled" | "open" | "closed";
  member_id: number | null;
  worked_minutes?: number | null;
  started_at: string | null;
  ended_at: string | null;
  open_orders: { id: number; table: string; number: number }[];
  open_order_count: number;
  order_snapshot: string;
};

const endpoint = "/shifts/work/";
const titles = {
  unassigned: "Нет открытой смены",
  scheduled: "Смена назначена",
  open: "Смена открыта",
  closed: "Смена закрыта",
};

export default function WorkShift({ onChanged }: { onChanged: () => void }) {
  const [work, setWork] = useState<WorkState | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    get<WorkState>(endpoint).then(
      (data) => { if (active) setWork(data); },
      () => { if (active) setError("Не удалось загрузить смену. Обновите статус."); },
    );
    return () => { active = false; };
  }, []);

  async function refresh() {
    setBusy(true);
    setError("");
    try {
      setWork(await get<WorkState>(endpoint));
      onChanged();
    } catch {
      setError("Не удалось обновить смену. Проверьте связь.");
    } finally {
      setBusy(false);
    }
  }

  async function change(action: "open" | "close", snapshot?: string) {
    if (!work?.member_id || busy) return;
    setBusy(true);
    setConfirm(false);
    setError("");
    try {
      setWork(await post<WorkState>(endpoint, {
        action, member_id: work.member_id, ...(snapshot ? { order_snapshot: snapshot } : {}),
      }));
      onChanged();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.body.work_shift) {
        setWork(e.body.work_shift as WorkState);
      } else {
        setWork(null);
      }
      setError(e instanceof ApiError ? e.message : "Ответ потерян. Обновите статус смены.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="card mt-3">
      <div className="between wrap">
        <div>
          <strong className="title">Моя рабочая смена</strong>
          <p className="muted sm m-0" aria-live="polite">
            {work ? titles[work.state] : "Статус смены"}
            {work?.started_at && ` · с ${work.started_at.slice(11, 16)}`}
            {work?.ended_at && ` до ${work.ended_at.slice(11, 16)}`}
            {work?.worked_minutes != null && ` · ${Math.floor(work.worked_minutes / 60)} ч ${work.worked_minutes % 60} мин`}
          </p>
        </div>
        <div className="wrap">
          <button className="btn sm ghost" disabled={busy} onClick={refresh}>Обновить статус</button>
          {work?.state === "scheduled" && (
            <button className="btn sm" disabled={busy} onClick={() => change("open")}>Открыть смену</button>
          )}
          {work?.state === "open" && (
            <button className="btn sm" disabled={busy} onClick={() => {
              if (work.open_order_count) setConfirm(true);
              else void change("close");
            }}>Завершить смену</button>
          )}
        </div>
      </div>
      {work?.state === "unassigned" && <p className="muted sm mb-0">Попросите менеджера добавить вас в смену.</p>}
      {work?.state === "open" && work.open_order_count > 0 && (
        <p className="muted sm mb-0">Открытые заказы к передаче ({work.open_order_count})</p>
      )}
      {error && <p className="error mb-0" role="alert">{error}</p>}
      {confirm && work?.state === "open" && (
        <Modal label="Закрыть рабочую смену?" onClose={() => setConfirm(false)}
          head={<strong className="title">Закрыть рабочую смену?</strong>}>
          <p>Открытые заказы останутся на доске. Передайте их коллегам перед уходом.</p>
          <ul>
            {work.open_orders.map((order) => <li key={order.id}>
              {order.table ? `Стол ${order.table} · заказ №${order.number}` : `Заказ №${order.number}`}
            </li>)}
            {work.open_order_count > work.open_orders.length && (
              <li>Ещё {work.open_order_count - work.open_orders.length}</li>
            )}
          </ul>
          <div className="wrap">
            <button className="btn ghost" onClick={() => setConfirm(false)}>Вернуться</button>
            <button className="btn" onClick={() => change("close", work.order_snapshot)}>Закрыть мою смену</button>
          </div>
        </Modal>
      )}
    </section>
  );
}
