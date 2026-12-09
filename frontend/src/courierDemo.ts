export const courierDemoEndpoint = "/fulfillment/courier-demo/";
export const courierShiftRoles = ["waiter", "cook", "bar", "admin"];
export type CourierPayment = "" | "pending" | "declined" | "paid" | "refunded";

export type CourierOrderReference = { id: number; number: number | null; status: string };
export type CourierClaim = {
  id: string;
  created_at: string;
  status: string;
  status_label: string;
  payment_status: CourierPayment;
  order: CourierOrderReference | null;
  next_transition_at: string | null;
  scenario_label: string;
  offer_price: string | null;
  final_price: string | null;
  can_accept: boolean;
  can_advance: boolean;
  cancellation: { fee: string; paid: boolean } | null;
  history: { label: string; status: string; at: string }[];
};

export const courierOrderLabel = (order: CourierOrderReference) => `Заказ №${order.number ?? order.id}`;
export const courierOrderStatus = (order: CourierOrderReference) => order.status === "done" ? "Закрыт" : order.status;
export const courierDate = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "medium" });
