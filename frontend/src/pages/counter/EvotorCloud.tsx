import { useCallback, useEffect, useRef, useState } from 'react';
import { post } from '../../api';
export type CloudSettings = { device_id: string; tax: string; revision: number; payment_timing: 'before' | 'after'; venue_id?: string; venue_name?: string; venue_host?: string };
type Command = { id: string; state: string; payload: string | null; result: { status: string; message: string } | null; synced: number; sync_error: string | null };
type Refund = { receipt: string; result: string; synced: number; sync_error: string | null };
type Status = { connected?: boolean; refunds?: Refund[]; devices: { id: string; active: number; seen: number | null }[]; commands: Command[] };
function indexCommands(commands: Command[]) {
  const index = new Map<number, Command>();
  for (const command of commands) {
    if (!command.payload) continue;
    try {
      const id = JSON.parse(command.payload).order_id;
      if (Number.isInteger(id) && !index.has(id)) index.set(id, command);
    } catch { /* Пропускаем служебные команды без заказа. */ }
  }
  return index;
}

export function useCloudOrders(enabled: boolean, onChange: () => void) {
  const [status, setStatus] = useState<Status>({ devices: [], commands: [] });
  const [available, setAvailable] = useState(false);
  const callback = useRef(onChange);
  callback.current = onChange;
  const previous = useRef('');
  const revision = useRef(0);
  const refresh = useCallback(async () => {
    const current = ++revision.current;
    try {
      const next = await post<Status>('/evotor-cloud/admin/status/', {});
      if (current !== revision.current) return;
      const signature = JSON.stringify([
        next.commands.map(c => [c.id, c.state, c.synced]),
        next.refunds?.map(r => [r.receipt, r.synced]),
      ]);
      setStatus(next);
      setAvailable(true);
      if (signature !== previous.current) callback.current();
      previous.current = signature;
    } catch {
      if (current === revision.current) setAvailable(false);
    }
  }, []);
  useEffect(() => {
    if (!enabled) return;
    let disposed = false;
    let timer: number;
    async function tick() {
      await refresh();
      if (!disposed) timer = window.setTimeout(tick, 3000);
    }
    void tick();
    return () => { disposed = true; revision.current++; window.clearTimeout(timer); };
  }, [enabled, refresh]);
  return { ...status, byOrder: indexCommands(status.commands), available, refresh };
}

type CloudOrders = ReturnType<typeof useCloudOrders>;

export function onRegister(status: CloudOrders, order: { id: number; evotor_receipt_sent?: boolean }) {
  const command = status.byOrder.get(order.id);
  return !!order.evotor_receipt_sent || (!!command && command.state !== 'cancelled');
}

function progressText(command: Command) {
  if (command.sync_error) return `Нужна сверка: ${command.sync_error}`;
  switch (command.state) {
    case 'queued': return 'В очереди на кассе';
    case 'received': return 'Принят кассиром';
    case 'receipt_opened': return 'Чек открыт. Ожидаем оплату на кассе';
    case 'receipt_paid': return command.synced ? 'Оплачено' : 'Проверяем оплату';
    case 'receipt_cleared': return command.synced ? 'Неоплаченный чек удалён' : 'Проверяем удаление чека';
    case 'expired': return 'Касса не получила счёт. Проверьте передачу';
    case 'cancelled': return 'Передача отменена';
    default: return command.result?.message || 'Проверьте состояние чека на кассе';
  }
}

export function EvotorCloudOrder({ orderId, status, amount, sent }: {
  orderId: number; status: CloudOrders; amount: string; sent?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const command = status.byOrder.get(orderId);
  const retry = command?.state === 'receipt_cleared' && !!command.synced && !command.sync_error;
  const canSend = status.available && (retry || (!sent && (!command || command.state === 'cancelled')));
  async function send() {
    if (!canSend || busy) return;
    setBusy(true);
    setError('');
    try {
      await post('/evotor-cloud/admin/order/', { order_id: orderId, ...(retry ? { retry_of: command?.id } : {}) });
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Не удалось передать заказ');
    } finally {
      await status.refresh();
      setBusy(false);
    }
  }
  const progress = !status.available ? 'Проверяем связь с кассой…'
    : command ? progressText(command) : sent ? 'Обновляем статус счёта…' : '';
  return <div className="mt-2">
    {canSend && <button className="btn sm block ghost" disabled={busy} onClick={send}>
      {busy ? 'Отправляем…' : `${retry ? 'Повторно на кассу' : 'На кассу'} · ${Number(amount).toLocaleString('ru')} ₽`}
    </button>}
    {progress && <p className="sm" role="status">{progress}</p>}
    {error && !command && <p className="error sm" role="alert">{error}</p>}
  </div>;
}

export function EvotorRefunds({ status }: { status: Status }) {
  const pending = (status.refunds || []).filter(r => !r.synced);
  if (!pending.length) return null;
  return <div className="card" role="status"><strong>Возвраты с кассы</strong>{pending.map(r => <p key={r.receipt} className="sm">{r.sync_error ? `Нужна сверка: ${r.sync_error}` : 'Возврат получен. Обновляем заказ и склад.'} · чек {r.receipt.slice(0, 8)}</p>)}</div>;
}
