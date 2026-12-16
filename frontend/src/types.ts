export type AppTheme = "neutral" | "warm" | "strict" | "island" | "padacha";

/** Тариф «Падачи» — это формат заведения: стойка дешевле зала. */
export type Plan = "counter" | "hall";

/** Фичи тарифа — по ним фронт прячет разделы; настоящий запрет на бэке. */
export type Feature = "stations" | "inventory" | "shifts" | "finance" | "loyalty";

export interface Site {
  name: string;
  tagline: string;
  app_short_name: string;
  logo: string | null;
  phone: string;
  email: string;
  address: string;
  working_hours: string;
  instagram: string;
  telegram: string;
  about: string;
  /** Логины временных ролей, только для DEMO_STAND. */
  demo_access?: { username: string; label: string; password: string }[];
  /** Зал с официантами или стойка с выдачей по номеру. */
  service_mode: "hall" | "counter";
  workplaces?: ("orders" | "kitchen" | "bar")[];
  theme: AppTheme;
  /** Какой режим видит гость, пока сам не переключил. */
  dark_by_default: boolean;
  /** Гостю показывать кнопку оплаты: банк подключён И владелец не выключил. */
  online_payment: boolean;
  /** Выключатель владельца — сам по себе оплату не включает без доступов. */
  online_payment_on: boolean;
  /** Подключена касса: гость может выбрать «Оплатить на кассе». */
  evotor_lan?: boolean;
  evotor_lan_payment?: boolean;
  evotor_cloud?: boolean;
  kassa_payment: boolean;
  /** Стойка: заказ гостя ждёт оплаты и не уходит на кухню без неё. */
  prepay_required: boolean;
  /** Технический перерыв: меню видно, но заказ с сайта не отправить. */
  ordering_paused: boolean;
  /** Причина перерыва для гостя; пусто — текст по умолчанию (см. site.tsx). */
  ordering_pause_note: string;
  accent_color: string;
  // Бонусная программа (тариф «Максимум»). 1 бонус = 1 ₽.
  bonus_enabled: boolean;
  bonus_welcome: number;
  bonus_earn_percent: string;
  /** Официант списывает бонусы на закрытии счёта. */
  bonus_redeem_waiter: boolean;
  /** Гость списывает бонусы сам в приложении. */
  bonus_redeem_guest: boolean;
  // Реквизиты продавца — подставляются в оферту, оплату и контакты.
  merchant_type: string;
  merchant_name: string;
  merchant_short: string;
  merchant_address: string;
  merchant_inn: string;
  merchant_ogrn: string;
  merchant_account: string;
  merchant_bank: string;
  merchant_bank_inn: string;
  merchant_bik: string;
  merchant_corr_account: string;
  merchant_bank_address: string;
  acquirer: string;
  legal_updated: string;
  /** Тариф заведения по сетке «Падачи» и что в него входит. */
  plan: Plan;
  features: Feature[];
}

export type Role = "client" | "waiter" | "cook" | "bar" | "warehouse" | "admin";

/** Сотрудник заведения — раздел «Сотрудники» в панели владельца. */
export interface StaffMember {
  has_pin?: boolean;
  id: number;
  username: string;
  name: string;
  role: Role;
  role_display: string;
  phone: string | null;
  is_active: boolean;
}

/** Статус подписки «Падачи» — для баннеров персонала (LicenseGuard). */
export interface LicenseInfo {
  enabled: boolean;
  status: "active" | "expiring" | "grace" | "blocked";
  /** Своя точка «Падачи»: подписка не тарифицируется, дата не показывается. */
  internal: boolean;
  plan: Plan;
  paid_until: string | null;
  grace_days: number;
  checked_at: string | null;
}

/** Сколько распознаваний чеков осталось в этом месяце (лимит тарифа). */
export interface ScanQuota {
  used: number;
  limit: number;
  left: number;
}

export type Station = "kitchen" | "bar";

export type StationStatus = "new" | "in_progress" | "ready";

export interface Me {
  id: number;
  username: string;
  phone: string | null;
  role: Role;
  balance: string | null;
}

export interface Category {
  parent?: number | null;
  id: number;
  name: string;
  icon: string | null;
  station: Station;
  sort_order: number;
  is_active: boolean;
}

export interface Table {
  id: number;
  name: string;
  sort_order: number;
  is_active: boolean;
}

/** Вариант товара — то, что продаётся: объём со своей ценой и тех картой. */
export interface ProductVariant {
  id: number;
  /** «0,33 л»; пусто у единственного варианта — тогда размер не показываем. */
  label: string;
  price: string;
  weight_grams: number | null;
  prep_minutes: number | null;
  is_stopped: boolean;
  is_active: boolean;
  sort_order: number;
}

/** Опция внутри набора: «Овсяное», «+ шот», «Без сиропа». */
export interface Modifier {
  id: number;
  name: string;
  /** Надбавка к цене варианта; может быть нулевой и отрицательной. */
  price_delta: string;
  is_stopped: boolean;
  sort_order: number;
  /** Место в тройке ходовых (0 — самая частая) или null: такие лист выбора
   *  показывает чипами, не разворачивая список. Считает бэк по заказам за
   *  месяц (catalog/tasks.py). */
  top?: number | null;
}

/** Набор опций к блюду. Опции набираются ПОВЕРХ выбранного объёма. */
export interface ModifierGroup {
  id: number;
  name: string;
  min_choices: number;
  /** 1 — выбрать одно из набора; больше — можно набрать несколько. */
  max_choices: number;
  is_required: boolean;
  sort_order: number;
  modifiers: Modifier[];
}

export interface Product {
  id: number;
  category: number;
  category_name: string;
  name: string;
  description: string;
  image: string | null;
  thumbnail: string | null;
  /** Фото нарисовано нейросетью — в меню рядом с ним стоит «иллюстрация». */
  image_is_generated: boolean;
  is_available: boolean;
  is_archived?: boolean;
  has_orders?: boolean;
  sort_order: number;
  /** Минимум один. Гостю приходят только продающиеся. */
  variants: ProductVariant[];
  /** Наборы опций блюда; пусто — выбирать нечего. */
  modifier_groups: ModifierGroup[];
  likes?: number;
}

/** Показывать выбор размера, только если вариантов правда несколько. */
export function hasSizes(p: Product): boolean {
  return p.variants.length > 1;
}

/** Самый дешёвый вариант — цена «от» в карточке и выбор по умолчанию. */
export function baseVariant(p: Product): ProductVariant | undefined {
  return p.variants[0];
}

/** Выбранная опция в позиции — снимком на момент продажи. */
export interface OrderItemModifier {
  id: number;
  modifier: number;
  name: string;
  price_delta: string;
}

export interface OrderItem {
  id: number;
  served_at?: string | null;
  /** Что продано. Цена уже зафиксирована в unit_price. */
  variant: number;
  /** «0,33 л» — пусто, если у товара один вариант. */
  variant_label: string;
  /** id карточки меню — для группировок на экранах. */
  product: number;
  /** Полное имя с вариантом: «Кис-кис 0,33 л». */
  product_name: string;
  station: Station;
  status: StationStatus;
  guest: number | null;
  quantity: number;
  /** Цена варианта без надбавок; в subtotal опции уже учтены. */
  unit_price: string;
  subtotal: string;
  modifiers: OrderItemModifier[];
  /** «овсяное, без сиропа» — готовая строка для досок и чека. */
  options_text: string;
}

/** Кого можно выбрать в поле «выполнил»: сегодняшняя смена впереди списка. */
export interface Performer {
  id: number;
  name: string;
  role_display: string;
  in_shift: boolean;
}

export type OrderStatus =
  | "requested" | "unpaid" | "open" | "awaiting" | "paid" | "cancelled" | "refunded";

export type PayMethod = "cash" | "card";

export interface Order {
  fulfillment?: {
    method: "delivery" | "pickup";
    status: "pending" | "ready" | "in_transit" | "completed";
    fee: string;
  } | null;
  evotor_cloud?: boolean;
  evotor_refunded_amount?: string;
  payment_timing?: 'before' | 'after';
  evotor_receipt_sent?: boolean;
  id: number;
  /** Номер для выдачи, обнуляется каждый день. */
  daily_number: number | null;
  client: number | null;
  waiter: number | null;
  closed_by: number | null;
  table: string;
  comment: string;
  customer_name: string;
  public_token: string | null;
  status: OrderStatus;
  status_display: string;
  /** Когда деньги получены. Заполнено у предоплаченного заказа задолго
   *  до закрытия — по нему и видно, что при выдаче платить уже не надо. */
  paid_at: string | null;
  /** Когда вернули деньги. Заполнено — заказ уже возвращён. */
  refunded_at: string | null;
  /** Возврат через кассу: идёт / не прошёл; пусто — нет или завершён. */
  refund_state?: "" | "pending" | "failed";
  /** Почему возврат через кассу не прошёл. */
  refund_error?: string;
  /** Кто выполнил заказ — выбирается вручную, может быть пустым. */
  performer: number | null;
  performer_name: string;
  pay_method: PayMethod;
  pay_method_display: string;
  fiscal_receipt: string;
  food_status: StationStatus;
  drinks_status: StationStatus;
  food_served: boolean;
  drinks_served: boolean;
  has_food: boolean;
  has_drinks: boolean;
  is_ready: boolean;
  total: string;
  /** Списано бонусами (1 бонус = 1 ₽). */
  bonus_spent: string;
  /** Гость бонусной программы, за которым закреплён заказ */
  bonus_guest: { name: string; phone: string; balance: string } | null;
  /** Сколько гость платит деньгами: total за вычетом бонусов. */
  payable: string;
  /** Заказ лежит на кассе и ждёт оплаты — номер на кассе = id заказа. */
  kassa_waiting: boolean;
  payment_pending?: boolean;
  tablet_payment_state?: "idle" | "declined" | "reconcile" | "paid" | null;
  payment_request?: { id: string; state: "waiting" | "stale" | "declined" | "reconcile" | "paid"; amount: string } | null;
  /** Как заплатили: касса / онлайн / отметка сотрудника; пусто — не оплачен. */
  pay_channel: "" | "manual" | "online" | "kassa";
  items: OrderItem[];
  created_at: string;
  food_started_at: string | null;
  food_ready_at: string | null;
  drinks_started_at: string | null;
  drinks_ready_at: string | null;
  food_served_at: string | null;
  drinks_served_at: string | null;
  closed_at: string | null;
}

export interface Wallet {
  id: number;
  balance: string;
}

export interface TokenTransaction {
  id: number;
  type: string;
  type_display: string;
  amount: string;
  balance_after: string;
  order: number | null;
  comment: string;
  created_at: string;
}

export type StockUnit = "g" | "ml" | "pcs";

export interface StockCategory {
  id: number;
  name: string;
  sort_order: number;
  is_active: boolean;
  /** Сколько товаров внутри: непустую категорию удалить нельзя. */
  items_count: number;
}

/** Вариант товара: как его называют при закупке и пишут в чеках. */
export interface StockAlias {
  id: number;
  name: string;
}

/** Товар склада — «Креветки», «Кола»: один остаток независимо от марки. */
export interface StockItem {
  id: number;
  category: number;
  category_name: string;
  name: string;
  unit: StockUnit;
  unit_display: string;
  quantity: string;
  min_quantity: string | null;
  /** До какого остатка закупаем; пусто — два порога. */
  target_quantity: string | null;
  /** Сколько не хватает до цели — столько уйдёт в закуп. */
  shortage: string;
  is_low: boolean;
  is_active: boolean;
  aliases: StockAlias[];
  /** Цена за базовую единицу из последнего прихода; null — приходов с ценой не было. */
  last_unit_cost: string | null;
}

/** Строка тех карты: расход товара на одну порцию блюда. */
export interface RecipeLine {
  id: number;
  item: number;
  item_name: string;
  unit_display: string;
  quantity: string;
  comment: string;
}

/** Тех карта блюда: состав и себестоимость по последним закупкам. */
export interface Recipe {
  /** Карта принадлежит варианту: у каждого объёма состав свой. */
  variant: number;
  /** id карточки меню — объёмы одного блюда группируются по нему. */
  product: number;
  product_name: string;
  category_name: string;
  price: string;
  lines: RecipeLine[];
  cost: string;
  /** Цена известна не по всем ингредиентам — себестоимость неполная. */
  cost_partial: boolean;
}

export interface PurchaseLine {
  id: number;
  purchase: number;
  item: number;
  item_name: string;
  unit_display: string;
  category_name: string;
  in_stock: string;
  quantity: string;
  /** Строку предложила программа (не кладовщик). */
  is_auto: boolean;
  is_done: boolean;
  comment: string;
}

export interface PurchaseList {
  id: number;
  date: string;
  lines: PurchaseLine[];
  created_at: string;
}

export interface ReceiptItem {
  id: number;
  item: number;
  item_name: string;
  unit: StockUnit;
  unit_display: string;
  quantity: string;
  unit_cost: string | null;
  subtotal: string | null;
}

export interface Receipt {
  id: number;
  received_by: number | null;
  received_by_name: string;
  supplier: string;
  comment: string;
  total_cost: string;
  items: ReceiptItem[];
  created_at: string;
}

export interface WriteOffItem {
  id: number;
  item: number;
  item_name: string;
  unit_display: string;
  quantity: string;
  /** Цена за базовую единицу на момент списания; null — приходов с ценой не было. */
  unit_cost: string | null;
  subtotal: string | null;
}

/** Списание мимо продажи: заготовка не ушла, порча, взяли сотрудники. */
export interface WriteOff {
  id: number;
  /** Что списали: «Сливочная шапка», «Капучино 0,3». */
  title: string;
  /** За что: «не продали», «испортилось». */
  reason: string;
  created_by_name: string;
  total_cost: string;
  items: WriteOffItem[];
  created_at: string;
}

// Оприходование по фото чека
export type ReceiptScanStatus = "pending" | "parsed" | "failed" | "confirmed";

export interface ReceiptScanLine {
  raw_name: string;
  raw_quantity: number | null;
  raw_unit: string;
  unit_cost: number | null;
  matched_item_id: number | null;
  matched_item_name: string | null;
  matched_item_unit: StockUnit | null;
  base_quantity: number | null;
  unit_ok: boolean;
  confidence: number;
}

export interface ReceiptScanParsed {
  supplier: string;
  date: string | null;
  total: number | null;
  lines: ReceiptScanLine[];
}

export interface ReceiptScan {
  id: number;
  image: string;
  status: ReceiptScanStatus;
  status_display: string;
  parsed: ReceiptScanParsed | null;
  error: string;
  receipt: number | null;
  created_at: string;
  updated_at: string;
}

/** Работник в смене. */
export interface ShiftMember {
  id: number;
  user: number;
  name: string;
  role: Role;
  role_display: string;
  added_at: string;
  /** Тип смены — снимком: у прошлых смен он может быть уже удалён. */
  shift_type: number | null;
  shift_type_name: string;
  /** «08:00» — фактическое время, менеджер может поправить поверх типа. */
  starts_at: string | null;
  ends_at: string | null;
  worked_minutes?: number | null;
  work_started_at?: string | null;
  work_ended_at?: string | null;
  hours: string | null;
  is_senior: boolean;
  /** Делит выручку и получает бонус за КПД (оплата за результат). */
  in_kpi: boolean;
  /** Оплата по часам: к оплате (до часа), по плану, цена часа. null — за смену. */
  paid_hours: string | null;
  planned_hours: string | null;
  hourly: string | null;
  /** Оплата по часам, а время не отмечено — платим по плану. */
  time_missing?: boolean;
  /** Из чего сложилась выплата: ставка, бонус, надбавка старшему, списания. */
  base: string;
  bonus: string;
  senior_bonus: string;
  /** КПД: личная выручка, её значение в час, надбавка по сетке.
   *  null — человек не участвует в КПД (или оплата поровну). */
  kpi_revenue: string | null;
  kpi: string | null;
  kpi_bonus: string | null;
  /** Следующая ступень сетки; null — выше некуда. */
  kpi_next: KpiStep | null;
  /** Фокусные позиции за день: штук, надбавка, что именно продал. */
  focus_count: number;
  focus_bonus: string;
  focus_items: { title: string; count: number }[];
  /** Допродажи за день: сколько опций, надбавка, каких. */
  upsell_count: number;
  upsell_bonus: string;
  upsell_items: { title: string; count: number }[];
  penalty: string;
  /** К выплате этому человеку за смену. null — чужая строка у сотрудника
   *  при оплате за результат: деньги коллег ему не отдаются. */
  payout: string | null;
  /** Сколько заказов закрыто с его отметкой — на выплату пока не влияет. */
  orders: number;
  orders_total: string;
}

export type PayScheme = "even" | "result";

/** Ступень сетки КПД: от скольких ₽/час (включительно) — надбавка за смену. */
export interface KpiStep {
  from: string;
  bonus: string;
}

/** Тип смены: «Полная 08:00–20:00». Ставки видит только владелец. */
export interface ShiftTypeInfo {
  id: number;
  name: string;
  starts_at: string;
  ends_at: string;
  hours: string;
  /** Ставка по роли; нет ключа — клетка пустая, берётся общая ставка. */
  rates?: Partial<Record<Role, string>>;
}

/** Фокусная позиция: надбавка за каждую проданную штуку. */
export interface FocusItemInfo {
  id: number;
  title: string;
  product: number;
  variant: number | null;
  bonus: string;
  starts_at: string;
  /** Последний день, включительно. */
  date_to: string;
  /** Уже действует (иначе — начнётся позже). */
  active: boolean;
}

export interface FocusPayload {
  items: FocusItemInfo[];
  can_edit: boolean;
  /** Только менеджеру и админу — для выбора позиции. */
  products?: { id: number; name: string; variants: { id: number; label: string }[] }[];
}

export interface Choice<T extends string = string> {
  value: T;
  label: string;
}

/** Из чего менеджер выбирает, ставя человека в смену. */
export interface ShiftOptions {
  scheme: PayScheme;
  roles: Choice<Role>[];
  shift_types: ShiftTypeInfo[];
}

/** Правила оплаты смены — раньше жили только в Django-админке. */
export interface PaySettings {
  scheme: PayScheme;
  schemes: Choice<PayScheme>[];
  senior_bonus: string;
  /** Ставка по отработанным часам (до ближайшего часа); старшему — ₽ в час. */
  prorate: boolean;
  kpi_roles: Role[];
  kpi_grid: KpiStep[];
  roles: Choice<Role>[];
  shift_types: ShiftTypeInfo[];
  daily_rate: string;
  bonus_percent: string;
  penalty_table: number | null;
  tables: { id: number; name: string }[];
}

/** Сотрудник, которого менеджер может поставить в смену. */
export interface StaffUser {
  id: number;
  name: string;
  role: Role;
  role_display: string;
}

/** Смена (рабочий день): состав, выручка и расчёт оплаты. */
export interface Shift {
  closed_at?: string | null;
  id: number | null;
  date: string;
  scheme: PayScheme;
  senior_bonus: string;
  prorate: boolean;
  kpi_grid: KpiStep[];
  /** Выручка заказов, закрытых, когда на смене не было участников КПД. */
  kpi_unassigned: string;
  daily_rate: string;
  bonus_percent: string;
  /** Стол списаний — заказы с него вычитаются из оплаты. */
  penalty_table: string;
  revenue: string;
  penalty: string;
  /** Ручной штраф за смену (задаёт менеджер), делится на всех. */
  manual_penalty: string;
  bonus_pool: string;
  members_count: number;
  /** Доли на одного человека в смене. */
  bonus_share: string;
  penalty_share: string;
  manual_penalty_share: string;
  /** Одинаково на человека — только в оплате поровну, иначе 0. */
  payout: string;
  /** Всем вместе за смену. null — сотруднику при оплате за результат. */
  payout_total: string | null;
  members: ShiftMember[];
  /** Кто выполнял заказы, но в смену не поставлен — менеджер забыл отметить. */
  outsiders: {
    user: number;
    name: string;
    orders: number;
    orders_total: string;
    focus_count: number;
    upsell_count: number;
  }[];
  /** Только в /shifts/day/: я в этой смене. */
  in_shift?: boolean;
  /** Только в /shifts/day/: можно менять состав (менеджер или админ). */
  can_edit?: boolean;
  /** Только владельцу, только в прошлой смене: чем её правила отличаются
   *  от текущих. Пусто — смена уже считается по текущим. */
  rules_diff?: string[];
  /** Только в /shifts/month/: я был в этой смене. */
  mine?: boolean;
}

/** Строка сводки «к выплате» за период. */
export interface PayrollRow {
  user: number;
  name: string;
  role: Role;
  role_display: string;
  days: number;
  hours: string;
  /** К оплате при оплате по часам — округлено до часа. */
  paid_hours: string;
  base: string;
  /** Все надбавки вместе; ниже — из них за КПД и старшему. */
  bonus: string;
  kpi_bonus: string;
  focus_bonus: string;
  focus_count: number;
  upsell_bonus: string;
  upsell_count: number;
  senior_bonus: string;
  penalty: string;
  total: string;
  /** Сделанное за период: закрытые заказы с его отметкой. На выплату не влияет. */
  orders: number;
  orders_total: string;
}

export interface Payroll {
  from: string;
  to: string;
  rows: PayrollRow[];
}

// ——— Финансы: ведомость по зарплате за месяц ———

/** Строка ведомости: начислено из смен, выплачено — из журнала выплат. */
export interface StatementRow extends PayrollRow {
  accrued: string;
  paid: string;
  left: string;
  settled: boolean;
}

export interface StatementTotals {
  accrued: string;
  paid: string;
  left: string;
  people: number;
  shifts: number;
}

export interface Statement {
  period: string;
  from: string;
  to: string;
  rows: StatementRow[];
  totals: StatementTotals;
}

/** Отчёт о прибыли за месяц. */
export interface ProfitReport {
  period: string;
  from: string;
  to: string;
  revenue: string;
  /** Получено по проданным чекам, до вычета возвратов. */
  sales: string;
  /** Вернули гостям в этом месяце. */
  refunds: string;
  checks: number;
  avg_check: string;
  cash: string;
  card: string;
  online: string;
  bonuses_spent: string;
  cogs: string;
  /** Списания со склада за месяц: заготовка не ушла, порча, персоналу. */
  write_offs: string;
  /** Те же списания по причинам, от большей суммы к меньшей. */
  write_offs_by_reason: { reason: string; amount: string }[];
  /** Строк списания без цены закупа — в сумму не вошли. */
  write_offs_unpriced: number;
  gross: string;
  margin: number;
  payroll: string;
  expenses: string;
  profit: string;
  /** Закуп продуктов — справочно, в прибыли не участвует. */
  purchases: string;
  /** Доля товарооборота с рассчитанной себестоимостью, %. */
  cost_coverage: number;
  costs: string;
  taxes: string;
  operating_expenses: string;
  operating_profit: string;
  profit_margin: number | null;
  cost_estimated_lines: number;
  cost_missing_lines: number;
  is_estimate: boolean;
}

/** Статья расходов заведения: аренда, коммуналка и прочее. */
export interface ExpenseCategory {
  parent: number | null;
  monthly_limit: string | null;
  is_tax: boolean;
  id: number;
  name: string;
  sort_order: number;
  is_active: boolean;
}

export type ExpenseKind = "fixed" | "variable" | "unknown";
export type Repeat = "week" | "month" | "year";
export interface Expense {
  planned: boolean;
  paid_on: string | null;
  account: string;
  kind: ExpenseKind;
  counterparty: string;
  document_name: string | null;
  rule: number | null;
  id: number;
  date: string;
  category: number;
  category_name: string;
  amount: string;
  comment: string;
}

export interface Expenses {
  today: string;
  planned_total: string;
  upcoming: Expense[];
  accounts: string[];
  counterparties: string[];
  rules: (Pick<Expense,"id" | "category_name" | "amount" | "counterparty" | "comment" | "account" | "kind"> & {
    frequency: Repeat;
    start: string;
    next_date: string;
  })[];
  period: string;
  from: string;
  to: string;
  rows: Expense[];
  by_category: { category: number; name: string; total: string }[];
  total: string;
}

/** Расшифровка: из чего сложилась сумма работника в конкретный день. */
export interface StatementDay {
  date: string;
  revenue: string;
  members_count: number;
  shift_type_name: string;
  hours: string | null;
  paid_hours: string | null;
  planned_hours: string | null;
  hourly: string | null;
  daily_rate: string;
  /** Все надбавки вместе; ниже — из них за КПД и старшему. */
  bonus_share: string;
  kpi: string | null;
  kpi_bonus: string;
  focus_bonus: string;
  upsell_bonus: string;
  senior_bonus: string;
  penalty_share: string;
  manual_penalty_share: string;
  payout: string;
}

export interface TokenPackage {
  id: number;
  pay_amount: string;
  bonus_amount: string;
  total_tokens: string;
  is_active: boolean;
}

/** Участник бонусной программы: 1 бонус = 1 ₽. */
export interface LoyaltyMember {
  id: number;
  name: string;
  phone: string;
  birth_date: string | null;
  balance: string;
  source?: "guest" | "staff" | "import";
  /** Личный процент начисления; null — общий процент программы. */
  earn_percent?: string | null;
  created_at: string;
}

export interface BonusTransaction {
  id: number;
  type: "welcome" | "earn" | "redeem" | "return" | "adjust" | "import";
  type_display: string;
  amount: string;
  balance_after: string;
  order: number | null;
  comment: string;
  /** Кто провёл руками; у начислений за заказ пусто. */
  created_by_name: string;
  created_at: string;
}

/** Карточка гостя у владельца: данные, итоги, история. */
export interface MemberCard extends LoyaltyMember {
  /** Сколько начисляется сейчас — личный или общий процент. */
  effective_percent: string;
  earned_total: string;
  spent_total: string;
  /** Оплаченных заказов с начислением. */
  visits: number;
  last_visit: string | null;
  transactions: BonusTransaction[];
}

/** Разбор файла с гостями из прежней системы — что сделает перенос. */
export interface MemberImport {
  /** Какие колонки файла взяли: поле → название колонки. */
  columns: Partial<Record<"phone" | "name" | "birth_date" | "balance", string>>;
  total: number;
  to_import: {
    row: number;
    name: string;
    phone: string;
    birth_date: string | null;
    /** Зачислим (целыми). */
    balance: string;
    /** Как было в файле — может быть с копейками. */
    balance_in_file: string;
  }[];
  skipped: { row: number; name: string; phone: string; reason: string }[];
  invalid: { row: number; name: string; reason: string }[];
  notes: { row: number; name: string; note: string }[];
  balance_total: string;
  /** Сколько перенесено; 0 — это был только разбор. */
  imported: number;
}

// ——— фото блюд нейросетью ———

/** Образец посуды: в нём нейросеть рисует блюда заведения. */
export interface DishwareSample {
  id: number;
  name: string;
  image: string;
  note: string;
  category: number | null;
  sort_order: number;
  is_active: boolean;
}

export type PhotoStyle = "studio" | "counter" | "wood" | "dark";

/** Стиль фото меню — один на заведение, чтобы карточки выглядели как серия. */
export interface MenuImageSettings {
  id: number;
  style: PhotoStyle;
  extra_prompt: string;
  aspect_ratio: string;
  background: string | null;
  /** Эталон съёмки: с него берут свет и ракурс, но не само блюдо. */
  sample_photo: string | null;
}

export interface ImageGeneration {
  id: number;
  batch: number | null;
  /** Этот кадр — правка другого: «тот же, но фон темнее». */
  source: number | null;
  product: number;
  product_name: string;
  prompt: string;
  model: string;
  image: string | null;
  status: "pending" | "ready" | "failed";
  error: string;
  cost_usd: string;
  /** Когда эту картинку поставили в меню; у блюда такая одна. */
  applied_at: string | null;
  created_at: string;
}

export interface ImageBatch {
  id: number;
  category: number | null;
  created_at: string;
  counts: { total: number; pending: number; ready: number; failed: number };
  generations: ImageGeneration[];
}

/** Остаток генераций в месяце и потраченное на них. */
export interface ImageQuota {
  /** Рубильник «Падачи»: выключен — раздела у кафе нет вовсе. */
  enabled: boolean;
  used: number;
  limit: number;
  left: number;
  spent_usd: string;
}

// ——— «Сводка» владельца (GET /api/dashboard/) ———
export type DashPeriod = "today" | "week" | "month";

export interface DashTotals {
  revenue: string;
  sales: string;
  checks: number;
  avg_check: string;
  cash: string;
  card: string;
  online: string;
  refunds: string;
  bonuses: string;
}

export interface DashAttention {
  kind: "danger" | "warn" | "info";
  key: string;
  title: string;
  text: string;
  to: string;
}

export interface Dashboard {
  period: DashPeriod;
  from: string;
  to: string;
  current: DashTotals;
  previous: DashTotals;
  // value === null — корзина ещё впереди (будущий час или день)
  series: { at: string; value: string | null; prev: string }[];
  top: { name: string; variant: string; qty: number; sum: string }[];
  cancelled_items: {
    id: number;
    order_id: number;
    daily_number: number | null;
    product_name: string;
    options_text: string;
    quantity: number;
    subtotal: string | number;
    cancelled_by: string;
    cancelled_at: string;
  }[];
  in_work: number;
  attention: DashAttention[];
}
