import type { Order } from "../../types";

export default function TabletPaymentStatus({ state }: { state: Order["tablet_payment_state"] }) {
  const text = state === "reconcile" ? "Тестовый расчёт · нужна сверка" :
    state === "paid" ? "Тестовая оплата подтверждена" :
    state === "declined" ? "Тестовый расчёт отклонён" : "Тестовый расчёт на планшете";
  return <p className="muted sm mt-2" role="status">{text}</p>;
}
