import CategoryNav from "../../components/CategoryNav";
import { categoryTree } from "../../categoryTree";
import { useEffect, useMemo, useRef, useState } from "react";
import { get, post, ApiError } from "../../api";
import type { Category, Order, Product, ProductVariant } from "../../types";
import OptionsSheet from "../../components/OptionsSheet";
import {
  addLine, cartCount, lineCaption, linePrice, lineKey,
  needsPicking, removeLine, toPayload, variantCount, type Basket,
} from "../../cart";
import Icon, { categoryIcon, type IconName } from "../../components/Icon";
import MenuHeader from "../../components/MenuHeader";
import Modal from "../../components/ui/Modal";
import { useToast } from "../../components/ui/Toast";
import { initTable } from "../../table";
import { useOrderingPause, useSite, useFeature } from "../../site";
import { useTrackedOrder } from "../../orderTrack";
import OrderStatus from "./OrderStatus";
import type { ExternalMenuControls } from "./ExternalMenu";

const COACH_KEY = "humu_reels_coached";
const DEVICE_KEY = "humu_device";
const LIKES_KEY = "humu_liked";

// стабильный id устройства для анонимных лайков
function initDevice(): string {
  let d = localStorage.getItem(DEVICE_KEY);
  if (!d) {
    d = (crypto.randomUUID?.() ?? String(Date.now()) + Math.random().toString(16).slice(2));
    localStorage.setItem(DEVICE_KEY, d);
  }
  return d;
}

// Экспериментальное меню в стиле Reels: категории листаем влево-вправо,
// позиции внутри категории — вверх-вниз. Только изображения, минимум текста.
export default function MenuReels({ basket, outside }: { basket: Basket; outside?: ExternalMenuControls }) {
  const external = !!outside;
  const [categories, setCategories] = useState<Category[]>([]);
  const [products, setProducts] = useState<Product[]>([]);
  const [loading, setLoading] = useState(true);
  // Ключ строки — вариант ВМЕСТЕ с опциями (см. cart.ts)
  const [cart, setCart] = basket;
  // выбранный объём в карточке: id товара → id варианта
  const [picked, setPicked] = useState<Record<number, number>>({});
  // блюдо, для которого открыт лист выбора
  const [picking, setPicking] = useState<Product | null>(null);
  const [cartOpen, setCartOpen] = useState(false);
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const notify = useToast();
  const [activeIdx, setActiveIdx] = useState(0);
  const [showSections, setShowSections] = useState(false);
  const [section, setSection] = useState<number | null>(null);
  const [table] = useState<string | null>(() => external ? null : initTable());
  const [coach, setCoach] = useState<boolean>(() => !localStorage.getItem(COACH_KEY));
  const [likes, setLikes] = useState<Record<number, number>>({}); // pid -> счётчик
  const [liked, setLiked] = useState<Set<number>>(
    () => new Set(JSON.parse(localStorage.getItem(LIKES_KEY) || "[]"))
  );
  const [device] = useState(initDevice);
  const site = useSite();
  // Телефон в форме заказа нужен только бонусной программе: по нему заказ
  // привяжется к гостю и ему будет что начислить.
  const bonusOn = useFeature("loyalty") && !!site?.bonus_enabled;
  // Технический перерыв: ленту листаем, заказ не отправляем.
  const pause = useOrderingPause();
  const welcome = site?.bonus_welcome ?? 0;
  const bonusPercent = Number(site?.bonus_earn_percent ?? 0);

  // Свой заказ гостя. В ленте это главный экран после отправки: гость
  // смотрит статус, а на стойке ещё и забирает по номеру.
  const { token, order: myOrder, track, forget, reload: reloadOrder } = useTrackedOrder(!external);
  const [statusOpen, setStatusOpen] = useState(false);

  const trackRef = useRef<HTMLDivElement>(null);

  function dismissCoach() {
    if (!coach) return;
    localStorage.setItem(COACH_KEY, "1");
    setCoach(false);
  }

  useEffect(() => {
    if (external) return;
    Promise.all([
      get<Category[]>("/categories/").then(setCategories),
      get<Product[]>("/products/").then((ps) => {
        setProducts(ps);
        setLikes(Object.fromEntries(ps.map((p) => [p.id, p.likes ?? 0])));
      }),
    ])
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [external]);

  const menuCategories = outside?.categories ?? categories;
  const menuProducts = outside?.products ?? products;

  async function toggleLike(pid: number) {
    const isLiked = liked.has(pid);
    // оптимистично обновляем UI, потом синхронизируем счётчик с сервером
    setLiked((s) => {
      const n = new Set(s);
      isLiked ? n.delete(pid) : n.add(pid);
      localStorage.setItem(LIKES_KEY, JSON.stringify([...n]));
      return n;
    });
    setLikes((m) => ({ ...m, [pid]: Math.max(0, (m[pid] ?? menuProducts.find((product) => product.id === pid)?.likes ?? 0) + (isLiked ? -1 : 1)) }));
    try {
      const res = await post<{ id: number; likes: number }>(
        `/products/${pid}/${isLiked ? "unlike" : "like"}/`,
        { device }
      );
      setLikes((m) => ({ ...m, [pid]: res.likes }));
    } catch {
      /* оставляем оптимистичное значение */
    }
  }

  // страницы пейджера: категории с позициями + «Хиты» (топ по лайкам) в конце.
  // Состав «Хитов» берём из серверных лайков и держим стабильным на сессию,
  // чтобы страница не перетасовывалась под пальцем при каждом лайке.
  const tree = useMemo(() => categoryTree(menuCategories), [menuCategories]);
  const pages = useMemo(() => {
    const visible = new Set(tree.visible.map(c => c.id));
    const catPages = tree.visible
      .map((c) => ({
        key: `c${c.id}`,
        label: tree.label(c.id),
        icon: categoryIcon(c.name),
        items: menuProducts.filter((p) => p.category === c.id && p.is_available),
      }))
      .filter((s) => s.items.length > 0);
    const top = menuProducts
      .filter((p) => visible.has(p.category) && p.is_available && (p.likes ?? 0) > 0)
      // при равных лайках вперёд идёт то, что добавили позже: у новинки лайков
      // ещё мало, и без этого она вечно оказывалась бы в хвосте хитов.
      // Отдельной даты у товара нет, но id автоинкрементный — больше = новее.
      .sort((a, b) => (b.likes ?? 0) - (a.likes ?? 0) || b.id - a.id)
      .slice(0, 12);
    const topPage = top.length
      ? [{ key: "top", label: "Хиты", icon: "heart" as IconName, items: top }]
      : [];
    // «Хиты» последними: гость открывает ленту на меню, а не на витрине
    // лайков — и не пролистывает её каждый раз, чтобы дойти до еды
    return [...catPages, ...topPage];
  }, [tree, menuProducts]);

  // Категория, на которой гость сейчас. Индекс подрезаем: состав страниц
  // может измениться (пришли лайки — появились «Хиты»), а activeIdx остаться
  // от прежнего, более длинного списка.
  const current = pages[Math.min(activeIdx, pages.length - 1)];

  // панель своего заказа: она же поднимает низ карточки, чтобы не перекрыть
  // название блюда
  const showOrderBar =
    !!myOrder && !cartOpen && !statusOpen && myOrder.status !== "cancelled";

  /** Корзина держится на вариантах: продаётся объём, а не карточка. */
  const byVariant = useMemo(() => {
    const map = new Map<number, { product: Product; variant: ProductVariant }>();
    for (const product of menuProducts)
      for (const variant of product.variants) map.set(variant.id, { product, variant });
    return map;
  }, [menuProducts]);

  const priceOf = (vid: number, modifiers: number[] = []) => {
    const found = byVariant.get(vid);
    return found ? linePrice(found.variant, found.product.modifier_groups, modifiers) : 0;
  };
  const count = cartCount(cart);
  const total = Object.values(cart).reduce(
    (s, l) => s + priceOf(l.variant, l.modifiers) * l.qty, 0
  );

  /** Какой объём выбран в карточке. По умолчанию — первый. */
  const variantOf = (p: Product) =>
    p.variants.find((v) => v.id === picked[p.id]) ?? p.variants[0];

  const add = (vid: number, modifiers: number[] = []) =>
    setCart((c) => addLine(c, vid, modifiers));
  const remove = (key: string) => setCart((c) => removeLine(c, key));

  /** Блюду с опциями или объёмами нужен лист выбора; обычному — один тап. */
  function tapAdd(p: Product, v: ProductVariant) {
    if (needsPicking(p)) setPicking(p);
    else add(v.id);
  }

  function onTrackScroll() {
    const el = trackRef.current;
    if (!el) return;
    dismissCoach(); // первый свайп — прячем подсказку
    const i = Math.round(el.scrollLeft / el.clientWidth);
    if (i !== activeIdx) setActiveIdx(i);
  }

  function goCat(i: number) {
    const el = trackRef.current;
    if (!el) return;
    // прямое присваивание надёжнее scrollTo на scroll-snap контейнере;
    // плавность даёт scroll-behavior: smooth в CSS
    el.scrollLeft = i * el.clientWidth;
    setActiveIdx(i);
  }

  async function submit() {
    if (pause) {
      notify(pause, "bad");
      return;
    }
    if (!name.trim()) {
      notify("Укажите имя, чтобы официант нашёл заказ", "bad");
      return;
    }
    setSubmitting(true);
    try {
      const items = toPayload(cart);
      const order = await post<Order>("/orders/place/", {
        customer_name: name.trim(),
        items,
        table: table ?? "",
        ...(bonusOn && phone.trim() ? { phone: phone.trim() } : {}),
      });
      track(order);
      setCart({});
      setCartOpen(false);
      setName("");
      setPhone("");
      setStatusOpen(true); // сразу показываем статус, а не только тост
    } catch (err) {
      notify(err instanceof ApiError ? err.message : "Ошибка", "bad");
    } finally {
      setSubmitting(false);
    }
  }

  if (outside?.loading ?? loading) {
    return (
      <div className="reels">
        <div className="reels-top">
          <MenuHeader mode="photos" external={external} overlay table={table} />
        </div>
        <div className="reels-loading">Загрузка меню…</div>
      </div>
    );
  }

  if (pages.length === 0) {
    return (
      <div className="reels">
        <div className="reels-top">
          <MenuHeader mode="photos" external={external} overlay table={table} />
        </div>
        <div className="reels-loading">
          Нет доступных позиций
        </div>
      </div>
    );
  }

  return (
    <div
      className={
        "reels" +
        (count > 0 ? " has-cart" : "") +
        (showOrderBar ? " has-order" : "")
      }
    >
      {/* верхняя лента категорий */}
      <div className="reels-top">
        <MenuHeader mode="photos" external={external} overlay table={table} />
        {/* полоски-сегменты как в Stories: видно и текущую категорию, и сколько
            их всего. Тап по сегменту — переход к его категории */}
        <div className="reels-nav">
          <div className="reels-bars">
            {pages.map((s, i) => (
              <button
                key={s.key}
                className={"reels-bar" + (i === activeIdx ? " on" : "") + (s.key === "top" ? " top" : "")}
                onClick={() => goCat(i)}
                aria-label={s.label}
                aria-current={i === activeIdx}
              >
                <span />
              </button>
            ))}
          </div>
          <button type="button" className="reels-now" key={current.key}
            style={{ background: "none", padding: 0, border: 0, cursor: "pointer", width: "100%" }}
            aria-label="Выбрать категорию" onClick={() => { setSection(null); setShowSections(true); }}>
            <span className={current.key === "top" ? "reels-top-mark" : undefined}>
              <Icon name={current.icon} size={15} filled={current.key === "top"} />
            </span>
            <strong>{current.label}</strong><Icon name="arrowDown" size={14} />
            <span className="reels-count">{activeIdx + 1} / {pages.length}</span>
          </button>
        </div>
      </div>

      {showSections && (
        <Modal variant="sheet" label="Категории меню" onClose={() => setShowSections(false)}
          head={<div className="between">
            <strong className="title">Категории меню</strong>
            <button className="icon-btn" aria-label="Закрыть" onClick={() => setShowSections(false)}>
              <Icon name="close" size={18} />
            </button>
          </div>}>
          <CategoryNav tree={tree} active={section} select={setSection} />
          <div className="stack tight">
            {pages.map((page, i) => {
              if (section !== null && (page.key === "top" || !tree.within(page.items[0].category, section))) return null;
              return <button key={page.key} className="btn ghost" onClick={() => { goCat(i); setShowSections(false); }}>
                <Icon name={page.icon} size={16} /> {page.label}
              </button>;
            })}
          </div>
        </Modal>
      )}

      {/* горизонтальный пейджер: хиты + категории */}
      <div className="reels-track" ref={trackRef} onScroll={onTrackScroll}>
        {pages.map((s) => (
          <div className="reels-page" key={s.key}>
            {s.items.map((p) => {
              const v = variantOf(p);
              if (!v) return null;  // товар без цен не показываем
              const simple = !needsPicking(p);
              const q = simple ? (cart[lineKey(v.id, [])]?.qty ?? 0) : variantCount(cart, v.id);
              const likeN = likes[p.id] ?? p.likes ?? 0;
              const isLiked = liked.has(p.id);
              return (
                <article className="reel" key={p.id}>
                  {p.image ? (
                    <img className="reel-img" src={p.image} alt={p.name} loading="lazy" />
                  ) : (
                    <div className="reel-ph">
                      <Icon name={categoryIcon(p.category_name)} size={64} />
                    </div>
                  )}
                  <div className="reel-shade" />
                  <button
                    className={"reel-like" + (isLiked ? " on" : "")}
                    onClick={() => toggleLike(p.id)}
                    aria-label={isLiked ? "Убрать лайк" : "Нравится"}
                  >
                    <Icon name="heart" size={26} filled={isLiked} />
                    {likeN > 0 && <span className="reel-like-n">{likeN}</span>}
                  </button>
                  <div className="reel-body">
                    <div className="reel-info">
                      <h2>{p.name}</h2>
                      {p.description && <p className="reel-desc">{p.description}</p>}
                      {p.image_is_generated && p.image && (
                        <p className="reel-desc">Фото — иллюстрация</p>
                      )}
                      <div className="reel-meta">
                        <span className="reel-price">{Number(v.price).toLocaleString("ru")} ₽</span>
                        {v.weight_grams ? <span className="reel-weight">{v.weight_grams} г</span> : null}
                      </div>
                      {p.variants.length > 1 && (
                        <div className="size-row" role="group" aria-label="Объём">
                          {p.variants.map((opt) => (
                            <button
                              key={opt.id}
                              className={"size-chip reel-size" + (opt.id === v.id ? " active" : "")}
                              aria-pressed={opt.id === v.id}
                              onClick={() => setPicked((st) => ({ ...st, [p.id]: opt.id }))}
                            >
                              {opt.label}
                            </button>
                          ))}
                        </div>
                      )}
                      {v.is_stopped && <span className="stop-badge reel-stop">Sold out</span>}
                    </div>
                    <div className="reel-add-wrap">
                      {v.is_stopped ? null : simple && q > 0 ? (
                        // Степпер — только у простого блюда: у блюда с
                        // опциями «минус» не знал бы, какую строку убавлять.
                        <div className="reel-stepper">
                          <button onClick={() => remove(lineKey(v.id, []))} aria-label="Убрать"><Icon name="minus" size={20} /></button>
                          <span className="num">{q}</span>
                          <button onClick={() => add(v.id)} aria-label="Ещё"><Icon name="plus" size={20} /></button>
                        </div>
                      ) : (
                        <button className="reel-add" onClick={() => tapAdd(p, v)} aria-label={`Добавить «${p.name}»`}>
                          {q > 0 && <span className="num-badge">{q}</span>}
                          <Icon name="plus" size={26} />
                        </button>
                      )}
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        ))}
      </div>

      {/* свой заказ: статус всегда под рукой, на стойке — с номером выдачи */}
      {showOrderBar && myOrder && (
        <button className="reels-orderbar" onClick={() => setStatusOpen(true)}>
          <span className="reels-orderbar-l">
            {myOrder.daily_number != null ? (
              <span className={"reels-orderno" + (myOrder.is_ready ? " ready" : "")}>
                {myOrder.daily_number}
              </span>
            ) : (
              <span className={"dot" + (myOrder.is_ready ? " ready" : "")} />
            )}
            <strong>
              {myOrder.status === "requested"
                ? "Заявка принята"
                : myOrder.status === "paid"
                  ? "Заказ закрыт"
                  : myOrder.is_ready
                    ? "Готово!"
                    : "Готовится"}
            </strong>
          </span>
          <span className="num">{Number(myOrder.payable).toLocaleString("ru")} ₽</span>
        </button>
      )}

      {statusOpen && myOrder && (
        <Modal
          variant="sheet"
          onClose={() => setStatusOpen(false)}
          head={
            <div className="between">
              <strong className="title lg">Ваш заказ</strong>
              <button className="icon-btn" onClick={() => setStatusOpen(false)} aria-label="Закрыть">
                <span className="rot-45"><Icon name="plus" size={18} /></span>
              </button>
            </div>
          }
        >
          <OrderStatus
            order={myOrder}
            token={token}
            onReload={reloadOrder}
            onForget={() => { forget(); setStatusOpen(false); }}
          />
        </Modal>
      )}

      {/* корзина */}
      {count > 0 && !cartOpen && (
        <button className="reels-cartbar" onClick={outside?.openCart ?? (() => setCartOpen(true))}>
          <span className="reels-cartbar-l">
            <Icon name="coffee" size={18} /> {count} поз.
          </span>
          <span className="num">{total.toLocaleString("ru")} ₽</span>
        </button>
      )}

      {!external && cartOpen && (
        <Modal
          variant="sheet"
          onClose={() => setCartOpen(false)}
          head={
            <div className="between">
              <strong className="title lg">Ваш заказ</strong>
              <button className="icon-btn" onClick={() => setCartOpen(false)} aria-label="Закрыть">
                <span className="rot-45"><Icon name="plus" size={18} /></span>
              </button>
            </div>
          }
        >
            {pause && (
              <div className="card note-warn">
                <strong className="title">Технический перерыв</strong>
                <p className="muted subtitle m-0">{pause}</p>
              </div>
            )}
            <div className="reels-sheet-items">
              {Object.entries(cart).map(([key, line]) => {
                const found = byVariant.get(line.variant);
                if (!found) return null;
                const { product: p, variant: v } = found;
                const caption = lineCaption(v, p.modifier_groups, line.modifiers);
                return (
                  <div className="between reels-sheet-row" key={key}>
                    <span className="row-body">
                      <span>{p.name}</span>
                      {caption && <span className="muted sm">{caption}</span>}
                    </span>
                    <span className="inline">
                      <div className="reel-stepper sm">
                        <button onClick={() => remove(key)} aria-label="Убрать"><Icon name="minus" size={16} /></button>
                        <span className="num">{line.qty}</span>
                        <button onClick={() => add(line.variant, line.modifiers)} aria-label="Ещё"><Icon name="plus" size={16} /></button>
                      </div>
                      <span className="num" style={{ minWidth: 64, textAlign: "right" }}>
                        {(priceOf(line.variant, line.modifiers) * line.qty).toLocaleString("ru")} ₽
                      </span>
                    </span>
                  </div>
                );
              })}
            </div>
            {table && (
              <div className="muted sm mt-1">
                <Icon name="store" size={14} /> Стол №{table}
              </div>
            )}
            <label className="field mt-3">
              <span className="label">Ваше имя</span>
              <input
                className="input"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Как вас зовут?"
                maxLength={120}
              />
            </label>
            {bonusOn && (
              <label className="field mt-3">
                <span className="label">Телефон — для бонусов</span>
                <input
                  className="input"
                  value={phone}
                  onChange={(e) => setPhone(e.target.value)}
                  placeholder="+7 999 000-00-00"
                  inputMode="tel"
                  autoComplete="tel"
                  maxLength={20}
                />
                <span className="muted sm">
                  Необязательно. Начислим {bonusPercent}% с заказа
                  {welcome > 0 ? `, а за первый визит ещё ${welcome} бонусов` : ""}.
                </span>
              </label>
            )}
            <div className="between mt-4">
              <strong className="num" style={{ fontSize: 20 }}>{total.toLocaleString("ru")} ₽</strong>
              <button className="btn" onClick={submit} disabled={submitting || !!pause}>
                <Icon name={pause ? "lock" : submitting ? "spark" : "check"} size={18} />{" "}
                {pause ? "Перерыв" : "Отправить"}
              </button>
            </div>
        </Modal>
      )}

      {/* одноразовая подсказка по жестам — закрывается тапом, кнопкой или первым свайпом */}
      {coach && !(outside?.loading ?? loading) && (
        <div className="reels-coach" onClick={dismissCoach}>
          <div className="reels-coach-card" onClick={(e) => e.stopPropagation()}>
            <div className="reels-gesture">
              <div className="reels-gesture-h">
                <span className="rot-90"><Icon name="arrowDown" size={22} /></span>
                <span className="reels-hand" />
                <span className="rot--90"><Icon name="arrowDown" size={22} /></span>
              </div>
              <strong>Категории</strong>
              <span>свайп влево-вправо</span>
            </div>
            <div className="reels-gesture">
              <div className="reels-gesture-v">
                <Icon name="arrowUp" size={22} />
                <span className="reels-hand v" />
                <Icon name="arrowDown" size={22} />
              </div>
              <strong>Блюда</strong>
              <span>свайп вверх-вниз</span>
            </div>
            <button className="btn block" onClick={dismissCoach}>
              <Icon name="check" size={18} /> Понятно
            </button>
          </div>
        </div>
      )}

      {picking && (
        <OptionsSheet
          product={picking}
          onClose={() => setPicking(null)}
          onAdd={(variant, modifiers) => {
            add(variant, modifiers);
            setPicking(null);
          }}
        />
      )}
    </div>
  );
}
