import { useId, useState, type ReactNode } from "react";
import { post, ApiError } from "../../api";
import Icon from "../../components/Icon";
import { useToast } from "../../components/ui/Toast";
import type { Order } from "../../types";

/** Ручная проверка оплаты заказа, который уже отправлен на кассу.

    Сначала сервер спрашивает кассу: подтвердит — заказ уходит в работу
    обычным путём. Не подтвердит (не ответила, назвала оплату иначе) —
    бариста может отметить оплату по уже пробитому чеку. Владелец потом
    сверяет такие оплаты с кассой.
    Подтверждение в карточке, а не confirm(): в киоск-браузере он глушится.
*/
export default function KassaPaid({
  order,
  onDone,
  beside,
  disabled = false,
}: {
  order: Order;
  onDone: () => Promise<void> | void;
  /** Кнопка в ту же строку справа (на карточке — «Отменить»). */
  beside?: ReactNode;
  disabled?: boolean;
}) {
  const notify = useToast();
  const [ask, setAsk] = useState(false);
  const [busy, setBusy] = useState(false);
  const [method, setMethod] = useState<"cash" | "card" | null>(null);
  const methodGroup = useId();

  async function send(method?: "cash" | "card") {
    if (busy || disabled) return;
    setBusy(true);
    try {
      const res = await post<{ confirmed: "kassa" | "manual" | "already_paid" }>(
        `/orders/${order.id}/kassa_paid/`,
        method ? { method } : {}
      );
      notify(
        res.confirmed === "already_paid" ? "Оплата уже подтверждена" :
          order.table ? (res.confirmed === "kassa" ? "Касса подтвердила оплату" : "Оплата отмечена по чеку") :
          res.confirmed === "kassa" ? "Касса подтвердила оплату — заказ в работе" :
            "Оплата отмечена вручную — заказ в работе",
        "ok"
      );
      setAsk(false);
      setMethod(null);
      await onDone();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.body.need_method === true) {
        setMethod(null);
        setAsk(true);
      } else {
        setAsk(false);
        await onDone();
        notify(e instanceof ApiError ? e.message : "Ответ потерян. Сверьте статус заказа перед повтором.", "bad");
      }
    } finally {
      setBusy(false);
    }
  }

  if (!ask) {
    const paid = (
      <button className="btn sm ghost block" disabled={busy || disabled} onClick={() => send()}>
        <Icon name="check" size={15} /> {busy ? "Проверяем…" : "Проверить оплату"}
      </button>
    );
    return beside ? (
      <div className="btn-row mt-2">
        {paid}
        {beside}
      </div>
    ) : (
      <div className="mt-2">{paid}</div>
    );
  }

  return (
    <div className="rule-top mt-2">
      <strong>Оплата пока не подтверждена</strong>
      <p className="sm m-0">Если на aQsi уже есть чек по этому заказу, выберите способ оплаты из чека.</p>
      <fieldset className="stack tight mt-2">
        <legend className="sm">Способ оплаты по чеку</legend>
        <label className="inline tight">
          <input type="radio" name={methodGroup} checked={method === "cash"} onChange={() => setMethod("cash")} />
          Наличными
        </label>
        <label className="inline tight">
          <input type="radio" name={methodGroup} checked={method === "card"} onChange={() => setMethod("card")} />
          Картой
        </label>
      </fieldset>
      <div className="stack tight mt-2">
        <button className="btn sm block" disabled={busy || disabled || method === null}
          onClick={() => { if (method) void send(method); }}>
          Отметить оплату
        </button>
        <button className="btn sm ghost block" disabled={busy} onClick={() => { setAsk(false); setMethod(null); }}>
          Закрыть
        </button>
      </div>
    </div>
  );
}
