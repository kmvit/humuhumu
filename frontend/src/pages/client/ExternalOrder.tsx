import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ApiError, get, post } from "../../api";
import { addLine, lineCaption, linePrice, removeLine, toPayload, type Basket, type Cart } from "../../cart";
import Icon from "../../components/Icon";
import Modal from "../../components/ui/Modal";
import Stepper from "../../components/ui/Stepper";
import type { Order, Product } from "../../types";
import { GuestDeliveryForm, type GuestDeliveryReceipt } from "./GuestDelivery";

const endpoint = "/fulfillment/quote/";
const methods = ["delivery", "pickup"] as const;
type Method = typeof methods[number];
const labels: Record<Method, string> = { pickup: "Самовывоз", delivery: "Доставка" };

type Terms = {
  ordering_opens_at: string | null;
  ordering_closes_at: string | null;
  pickup: { enabled: boolean; live_checkout: boolean; minutes: number; message: string; address: string };
  delivery: { enabled: boolean; live_checkout: boolean; demo_checkout: boolean; minutes: number; message: string; fee: string; minimum: string };
};

type Quote = { subtotal: string; fee: string; total: string; remaining: string };
type Result = {
  method: Method;
  cart: Cart;
  address: string;
  revision: number;
  quote?: Quote;
  error?: string;
  code?: string;
  lines?: Record<string, string>;
};
const rubles = (amount: string | number) => `${Number(amount).toLocaleString("ru-RU")} ₽`;

export function useExternalTerms() {
  const [terms, setTerms] = useState<Terms | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [revision, retry] = useState(0);

  useEffect(() => {
    let active = true;
    setLoadError(false);
    get<Terms>(endpoint).then(
      (data) => { if (active) setTerms(data); },
      () => { if (active) setLoadError(true); },
    );
    return () => { active = false; };
  }, [revision]);

  return { terms, loadError, retry: () => retry((value) => value + 1) };
}

const emptyCart: Cart = {};

export function ExternalOrder({ basket, products, termsState, open, conditionsOnly, onClose, onPlaced, onLivePlaced }: {
  basket: Basket;
  products: Product[];
  termsState: ReturnType<typeof useExternalTerms>;
  open: boolean;
  conditionsOnly: boolean;
  onClose: () => void;
  onPlaced: (receipt: GuestDeliveryReceipt) => void;
  onLivePlaced: (order: Order) => void;
}) {
  const [cart, setCart] = basket;
  const { terms, loadError, retry } = termsState;
  const [methodChoice, setMethod] = useState<Method | null>(null);
  const [address, setAddress] = useState("");
  const [checkedAddress, setCheckedAddress] = useState("");
  const [revision, refreshQuote] = useState(0);
  const [result, setResult] = useState<Result | null>(null);
  const [placing, setPlacing] = useState(false);
  const addressInput = useRef<HTMLInputElement>(null);
  const attempt = useRef<{ payload: string; id: string } | null>(null);
  const method = conditionsOnly ? "delivery" : methodChoice ?? (
    terms && methods.find((choice) => terms[choice].enabled && !terms[choice].message)
  ) ?? (terms?.delivery.enabled ? "delivery" : "pickup");
  const delivery = method === "delivery";
  const methodTerms = terms?.[method];
  const quoteCart = conditionsOnly ? emptyCart : cart;
  const quoteAddress = delivery && address.trim() === checkedAddress ? checkedAddress : "";
  const canQuote = open && !!methodTerms && !methodTerms.message && (
    delivery ? !!quoteAddress : Object.keys(quoteCart).length > 0
  );
  const current = result?.method === method && result.cart === quoteCart &&
    result.address === quoteAddress && result.revision === revision ? result : null;
  const quote = current?.quote;

  useEffect(() => {
    if (!canQuote) return;
    let active = true;
    const timer = window.setTimeout(async () => {
      const request = { method, cart: quoteCart, address: quoteAddress, revision };
      try {
        const next = await post<Quote>(endpoint, {
          method, items: toPayload(quoteCart), ...(quoteAddress ? { address: quoteAddress } : {}),
        });
        if (active) setResult({ ...request, quote: next });
      } catch (error) {
        if (!active) return;
        const body = error instanceof ApiError ? error.body : null;
        setResult({
          ...request,
          error: error instanceof ApiError ? error.message : "Не удалось рассчитать стоимость.",
          code: typeof body?.code === "string" ? body.code : undefined,
          lines: body?.line_errors as Result["lines"],
        });
      }
    }, 250);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [canQuote, method, quoteAddress, quoteCart, revision]);

  const byVariant = useMemo(() => new Map(products.flatMap((product) =>
    product.variants.map((variant) => [variant.id, { product, variant }] as const)
  )), [products]);
  const rows = Object.entries(cart);
  const subtotal = rows.reduce((sum, [, line]) => {
    const found = byVariant.get(line.variant);
    return sum + (found ? linePrice(found.variant, found.product.modifier_groups, line.modifiers) * line.qty : 0);
  }, 0);

  function checkAddress(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (placing || address.trim().length < 5) return;
    setCheckedAddress(address.trim());
    refreshQuote((value) => value + 1);
  }

  const [checkoutError, setCheckoutError] = useState("");

  const [trainingNumber, setTrainingNumber] = useState("");
  const [trainingError, setTrainingError] = useState("");
  async function placeTraining() {
    if (placing) return;
    const items = toPayload(cart);
    const payload = JSON.stringify(items);
    if (attempt.current?.payload !== payload) attempt.current = { payload, id: crypto.randomUUID() };
    setPlacing(true);
    setTrainingError("");
    try {
      const receipt = await post<{ number: string }>("/fulfillment/training/", { request_id: attempt.current.id, items });
      setTrainingNumber(receipt.number);
      attempt.current = null;
      setCart({});
    } catch (error) {
      setTrainingError(error instanceof ApiError ? error.message : "Не удалось оформить учебный заказ.");
    } finally {
      setPlacing(false);
    }
  }

  async function placeLive(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!quote || Number(quote.remaining) > 0 || !methodTerms?.live_checkout || placing) return;
    const fields = new FormData(event.currentTarget);
    const data = {
      method,
      name: String(fields.get("name") ?? "").trim(),
      phone: String(fields.get("phone") ?? "").trim(),
      ...(delivery ? { address: quoteAddress, delivery_note: String(fields.get("delivery_note") ?? "").trim() } : {}),
      items: toPayload(cart),
    };
    const payload = JSON.stringify(data);
    if (attempt.current?.payload !== payload) attempt.current = { payload, id: crypto.randomUUID() };
    setPlacing(true);
    setCheckoutError("");
    try {
      onLivePlaced(await post<Order>("/fulfillment/checkout/", { ...data, request_id: attempt.current.id }));
    } catch (error) {
      const body = error instanceof ApiError ? error.body : null;
      const fieldError = ["name", "phone", "address"].map((key) => body?.[key]).find(Array.isArray)?.[0];
      setCheckoutError(typeof fieldError === "string" ? fieldError :
        error instanceof ApiError ? error.message : "Не удалось оформить заказ. Попробуйте ещё раз.");
    } finally {
      setPlacing(false);
    }
  }

  function editAddress() {
    setCheckedAddress("");
    addressInput.current?.focus();
    addressInput.current?.select();
  }

  if (!open) return null;
  const close = () => { if (!placing) { setTrainingNumber(""); setTrainingError(""); onClose(); } };
  const outsideZone = current?.code === "outside_delivery_area";
  const canPickup = !!terms?.pickup.enabled && !terms.pickup.message;
  const pending = canQuote && !current;
  const title = conditionsOnly ? "Условия доставки" : "Корзина";

  return (
    <Modal variant="sheet" onClose={close} label={title} head={
      <div className="between">
        <h2 className="section-title m-0">{title}</h2>
        <button type="button" className="icon-btn" onClick={close} disabled={placing} aria-label="Закрыть">
          <span className="rot-45"><Icon name="plus" size={18} /></span>
        </button>
      </div>
    }>
      <div className="order-checkout stack loose">
        {loadError && (
          <div role="alert">
            <p className="error m-0">Не удалось загрузить условия.</p>
            <button type="button" className="btn sm ghost mt-2" onClick={retry}>Повторить</button>
          </div>
        )}
        {!terms && !loadError && <p className="muted m-0" role="status">Загружаем условия…</p>}
        {terms && (
          <section aria-label="Получение заказа" className="stack">
            {!conditionsOnly && (
              <div className="order-methods" role="group" aria-label="Способ получения">
                {methods.map((choice) => (
                  <button type="button" key={choice} aria-pressed={choice === method}
                    disabled={placing || !terms[choice].enabled}
                    onClick={() => { setMethod(choice); setCheckoutError(""); }}>
                    <Icon name={choice === "pickup" ? "store" : "truck"} size={18} />
                    {labels[choice]}
                  </button>
                ))}
              </div>
            )}
            {methodTerms?.message && <p className="muted m-0" role="status">{methodTerms.message}</p>}
            {delivery && terms.delivery.enabled && (
              <form className="stack" onSubmit={checkAddress}>
                <label className="field">
                  <span className="label">Адрес доставки</span>
                  <input ref={addressInput} className="input" value={address} disabled={placing}
                    onChange={(event) => {
                      setAddress(event.target.value);
                      setCheckedAddress("");
                    }}
                    placeholder="Город, улица, дом" autoComplete="street-address"
                    minLength={5} maxLength={255} required aria-invalid={outsideZone || undefined} />
                </label>
                {pending && <p className="muted sm m-0" role="status">Проверяем адрес и условия…</p>}
                {!quote && !outsideZone && !pending && !current?.lines && (
                  <div><button className="btn sm ghost" type="submit"
                    disabled={placing || !!methodTerms?.message || address.trim().length < 5}>Проверить адрес</button></div>
                )}
                {outsideZone && (
                  <div className="stack" role="alert">
                    <p className="error m-0">{current.error}</p>
                    <div className="wrap">
                      <button className="btn sm ghost" type="button" onClick={editAddress}>Изменить адрес</button>
                      {!conditionsOnly && canPickup && (
                        <button className="btn sm" type="button" onClick={() => setMethod("pickup")}>Забрать самовывозом</button>
                      )}
                    </div>
                  </div>
                )}
                {quote && (
                  <div className="order-fulfillment-summary" role="status">
                    <strong>{Number(quote.fee) > 0 ? rubles(quote.fee) : "Бесплатно"}</strong>
                    <span>Около {terms.delivery.minutes} мин</span>
                    {Number(terms.delivery.minimum) > 0 && <span>Заказ от {rubles(terms.delivery.minimum)}</span>}
                  </div>
                )}
              </form>
            )}
            {!delivery && terms.pickup.enabled && (
              <div className="order-fulfillment-summary">
                {terms.pickup.address && <strong>{terms.pickup.address}</strong>}
                <span>Около {terms.pickup.minutes} мин</span>
              </div>
            )}
            {conditionsOnly && terms.ordering_opens_at && terms.ordering_closes_at && (
              <p className="muted sm m-0">Приём заказов с {terms.ordering_opens_at} до {terms.ordering_closes_at}</p>
            )}
          </section>
        )}

        {!conditionsOnly && trainingNumber && <strong role="status">Учебный заказ №{trainingNumber} передан на стойку.</strong>}
        {!conditionsOnly && !trainingNumber && rows.length === 0 && <p className="muted m-0">Добавьте блюда из меню.</p>}
        {!conditionsOnly && rows.length > 0 && (
          <>
            <ul className="order-cart-items list">
              {rows.map(([key, line], index) => {
                const found = byVariant.get(line.variant);
                const caption = found && lineCaption(found.variant, found.product.modifier_groups, line.modifiers);
                const lineError = current?.lines?.[index] ?? (
                  !found || !found.product.is_available || found.variant.is_stopped ? "Блюдо сейчас недоступно." : ""
                );
                return (
                  <li key={key} className="order-cart-item">
                    <span className="row-body">
                      <strong>{found?.product.name ?? "Позиция из меню"}</strong>
                      {caption && <span className="muted sm">{caption}</span>}
                      {lineError && <span className="error sm">{lineError}</span>}
                    </span>
                    <div className="order-cart-quantity">
                      {found && <strong className="num">{rubles(linePrice(found.variant, found.product.modifier_groups, line.modifiers) * line.qty)}</strong>}
                      <Stepper value={line.qty} disabled={placing}
                        incDisabled={!!lineError}
                        onDec={() => setCart((value) => removeLine(value, key))}
                        onInc={() => setCart((value) => addLine(value, line.variant, line.modifiers))}
                        ariaDec={`Убрать порцию: ${found?.product.name ?? "позиция"}`}
                        ariaInc={`Добавить порцию: ${found?.product.name ?? "позиция"}`} />
                    </div>
                  </li>
                );
              })}
            </ul>
            {pending && !delivery && <p className="muted sm m-0" role="status">Пересчитываем заказ…</p>}
            <div className="order-cart-totals stack" aria-live="polite">
              <div className="between"><span>Блюда</span><strong>{rubles(quote?.subtotal ?? subtotal)}</strong></div>
              {delivery && quote && <div className="between"><span>Доставка</span><span>{rubles(quote.fee)}</span></div>}
              {quote && <div className="between rule-top"><strong>Итого</strong><strong>{rubles(quote.total)}</strong></div>}
              {quote && Number(quote.remaining) > 0 && (
                <p className="error m-0">Добавьте ещё {rubles(quote.remaining)} для доставки.</p>
              )}
            </div>
            {window.location.hostname === "demo.padacha.ru" && (
              <section className="stack">
                <strong>Учебная доставка</strong>
                <span>Учебная улица, 1 · Без оплаты и вызова курьера</span>
                <button type="button" className="btn" disabled={placing} onClick={placeTraining}>Оформить учебный заказ</button>
                {trainingError && <p role="alert">{trainingError}</p>}
              </section>
            )}
            {quote && methodTerms?.live_checkout ? (
              <form className="stack" onSubmit={placeLive}>
                <fieldset disabled={placing} className="order-contact-fields stack">
                  <label className="field">
                    <span className="label">Ваше имя</span>
                    <input name="name" className="input" autoComplete="name" maxLength={120} required />
                  </label>
                  <label className="field">
                    <span className="label">Телефон для связи</span>
                    <input name="phone" className="input" type="tel" autoComplete="tel"
                      placeholder="+7 999 000-00-00" maxLength={32} required />
                  </label>
                  {delivery && (
                    <label className="field">
                      <span className="label">Квартира, подъезд или комментарий для курьера</span>
                      <input name="delivery_note" className="input" maxLength={300} />
                    </label>
                  )}
                  {delivery && <p className="muted sm m-0">Адрес и телефон получателя передаются Яндекс Доставке.</p>}
                  {checkoutError && <p className="error m-0" role="alert">{checkoutError}</p>}
                  <button type="submit" className="btn" disabled={placing || Number(quote.remaining) > 0}>
                    {placing ? "Оформляем…" : "Оформить заказ"}
                  </button>
                </fieldset>
              </form>
            ) : delivery && quote && terms?.delivery.demo_checkout ? (
              <GuestDeliveryForm cart={cart} address={quoteAddress} blocked={!canQuote || Number(quote.remaining) > 0}
                attempt={attempt} onPendingChange={setPlacing} onPlaced={onPlaced} />
            ) : quote ? (
              <p className="muted sm m-0">Оформление заказа ещё готовится.</p>
            ) : null}
          </>
        )}

        {current?.error && !outsideZone && !current.lines && (
          <div role="alert">
            <p className="error m-0">{current.error}</p>
            {!delivery && <button className="btn sm ghost mt-2" type="button"
              onClick={() => refreshQuote((value) => value + 1)}>Повторить расчёт</button>}
          </div>
        )}
      </div>
    </Modal>
  );
}
