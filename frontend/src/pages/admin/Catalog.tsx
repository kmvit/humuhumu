import { categoryTree, type CategoryTree } from "../../categoryTree";
import { useEffect, useMemo, useState } from "react";
import { del, get, patch, patchForm, post, postForm, ApiError } from "../../api";
import Icon from "../../components/Icon";
import Modal from "../../components/ui/Modal";
import { useToast } from "../../components/ui/Toast";
import type {
  Category,
  ImageQuota,
  Product,
  ProductVariant,
  Station,
} from "../../types";
import { decimalInput } from "../../decimal";
import Modifiers from "./Modifiers";
import PhotoStudio from "./PhotoStudio";
import PhotoStyle from "./PhotoStyle";

/** Правка меню прямо в панели владельца, без Django-админки.

    Товары сгруппированы по категориям — так же, как их видит гость: владелец
    правит меню в той же структуре, в какой оно продаётся.
*/

const STATION_LABEL: Record<Station, string> = { kitchen: "кухня", bar: "бар" };

/** Строка редактора объёмов. id есть у уже сохранённого варианта. */
type VariantDraft = {
  id?: number;
  label: string;
  price: string;
  weight_grams: string;
  prep_minutes: string;
  is_stopped: boolean;
};

type ProductDraft = {
  id?: number;
  category: number | "";
  name: string;
  description: string;
  /** Минимум одна строка: товар без цены продать нельзя. */
  variants: VariantDraft[];
  is_available: boolean;
  sort_order: string;
  image: string | null;
  imageFile?: File | null;
  /** Снять текущую картинку при сохранении. */
  dropImage?: boolean;
};

const emptyVariant = (): VariantDraft => ({
  label: "", price: "", weight_grams: "", prep_minutes: "", is_stopped: false,
});

type CategoryDraft = {
  parent: number | null;
  children: number[];
  id?: number;
  name: string;
  station: Station;
  sort_order: string;
  is_active: boolean;
};

const emptyProduct = (category: number | ""): ProductDraft => ({
  category,
  name: "",
  description: "",
  variants: [emptyVariant()],
  is_available: true,
  sort_order: "0",
  image: null,
  imageFile: null,
});

/** Товар в черновик редактора. Варианты приходят с сервера в своём порядке. */
const draftFrom = (p: Product): ProductDraft => ({
  id: p.id,
  category: p.category,
  name: p.name,
  description: p.description,
  variants: p.variants.length
    ? p.variants.map((v) => ({
        id: v.id,
        label: v.label,
        price: String(v.price),
        weight_grams: v.weight_grams ? String(v.weight_grams) : "",
        prep_minutes: v.prep_minutes ? String(v.prep_minutes) : "",
        is_stopped: v.is_stopped,
      }))
    : [emptyVariant()],
  is_available: p.is_available,
  sort_order: String(p.sort_order),
  image: p.image,
  imageFile: null,
});

const emptyCategory = (parent: Category | null = null): CategoryDraft => ({
  parent: parent?.id ?? null,
  children: [],
  name: "",
  station: parent?.station ?? "bar",
  sort_order: "0",
  is_active: true,
});

export default function Catalog() {
  const notify = useToast();
  const [tab, setTab] = useState<"menu" | "archive" | "options">("menu");
  const [cats, setCats] = useState<Category[]>([]);
  const tree = useMemo(() => categoryTree(cats), [cats]);
  const [items, setItems] = useState<Product[]>([]);
  const [loading, setLoading] = useState(true);
  const [openCats, setOpenCats] = useState<Set<number>>(new Set());
  const [pDraft, setPDraft] = useState<ProductDraft | null>(null);
  const [cDraft, setCDraft] = useState<CategoryDraft | null>(null);
  const [saving, setSaving] = useState(false);
  const [delProduct, setDelProduct] = useState<{ id: number; archive: boolean } | null>(null);
  const [delCategory, setDelCategory] = useState<number | null>(null);
  const [busy, setBusy] = useState<number | null>(null);
  // Студия фото: какие блюда рисуем и как это подписать в шапке.
  const [studio, setStudio] = useState<{ title: string; products: Product[] } | null>(
    null
  );
  // Генерацию фото включает «Падача» каждой точке отдельно. По умолчанию
  // считаем выключенной: лучше кнопка появится через миг, чем мигнёт и
  // пропадёт у того, кому она не положена.
  const [photosOn, setPhotosOn] = useState(false);
  const [styleOpen, setStyleOpen] = useState(false);

  async function load() {
    try {
      const [c, p] = await Promise.all([
        get<Category[]>("/categories/"),
        get<Product[]>("/products/?include_archived=1"),
      ]);
      setCats(c);
      setItems(p);
    } catch (e) {
      notify(e instanceof ApiError ? e.message : "Не удалось загрузить каталог", "bad");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    load();
    get<ImageQuota>("/image-batches/quota/")
      .then((q) => setPhotosOn(q.enabled))
      .catch(() => setPhotosOn(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const { byCat, archived } = useMemo(() => {
    const byCat = new Map<number, Product[]>();
    const archived: Product[] = [];
    for (const p of items) {
      if (p.is_archived) {
        archived.push(p);
        continue;
      }
      const list = byCat.get(p.category) ?? [];
      list.push(p);
      byCat.set(p.category, list);
    }
    return { byCat, archived };
  }, [items]);

  const totals = useMemo(() => {
    const counts = new Map<number, number>();
    for (const [id, products] of byCat) {
      for (const node of tree.path(id)) counts.set(node.id, (counts.get(node.id) ?? 0) + products.length);
    }
    return counts;
  }, [tree, byCat]);

  const toggleCat = (id: number) =>
    setOpenCats((s) => {
      const n = new Set(s);
      n.has(id) ? n.delete(id) : n.add(id);
      return n;
    });

  // ——— товар ———

  async function saveProduct() {
    if (!pDraft) return;
    if (!pDraft.name.trim()) return notify("Укажите название", "bad");
    if (!pDraft.category) return notify("Выберите категорию", "bad");
    const rows = pDraft.variants.filter((v) => v.price.trim() !== "");
    if (!rows.length) return notify("Укажите цену", "bad");
    if (rows.length > 1 && rows.some((v) => !v.label.trim()))
      return notify("У каждого объёма должно быть название", "bad");
    const labels = rows.map((v) => v.label.trim());
    if (new Set(labels).size !== labels.length)
      return notify("Объёмы не должны повторяться", "bad");

    setSaving(true);
    try {
      const variants = rows.map((v) => ({
        ...(v.id ? { id: v.id } : {}),
        label: v.label.trim(),
        price: v.price,
        weight_grams: v.weight_grams === "" ? null : Number(v.weight_grams),
        prep_minutes: v.prep_minutes === "" ? null : Number(v.prep_minutes),
        is_stopped: v.is_stopped,
      }));
      const body: Record<string, unknown> = {
        category: pDraft.category,
        name: pDraft.name.trim(),
        description: pDraft.description.trim(),
        is_available: pDraft.is_available,
        sort_order: pDraft.sort_order || 0,
        variants,
      };
      // Картинку шлём только когда её выбрали: multipart на каждое сохранение
      // гонял бы файл заново при правке одной цены.
      if (pDraft.imageFile) {
        const form = new FormData();
        for (const [k, v] of Object.entries(body)) {
          if (v === null) continue;
          // вложенный список в multipart не передать иначе как JSON-строкой
          form.append(k, k === "variants" ? JSON.stringify(v) : String(v));
        }
        form.append("image", pDraft.imageFile);
        pDraft.id
          ? await patchForm(`/products/${pDraft.id}/`, form)
          : await postForm("/products/", form);
      } else {
        if (pDraft.dropImage) body.image = null;
        pDraft.id
          ? await patch(`/products/${pDraft.id}/`, body)
          : await post("/products/", body);
      }
      notify(pDraft.id ? "Блюдо сохранено" : "Блюдо добавлено", "ok");
      setPDraft(null);
      await load();
    } catch (e) {
      notify(e instanceof ApiError ? e.message : "Не удалось сохранить", "bad");
    } finally {
      setSaving(false);
    }
  }

  async function removeProduct(id: number) {
    setBusy(id);
    try {
      await del(`/products/${id}/`);
      notify("Блюдо удалено", "ok");
      setDelProduct(null);
      await load();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setDelProduct({ id, archive: true });
      } else {
        notify(e instanceof ApiError ? e.message : "Не удалось удалить", "bad");
      }
    } finally {
      setBusy(null);
    }
  }

  async function setProductArchived(id: number, archive: boolean) {
    setBusy(id);
    try {
      const product = await patch<Product>(`/products/${id}/`, {
        is_archived: archive,
        is_available: false,
      });
      setItems((current) => current.map((p) => p.id === id ? { ...p, ...product } : p));
      setDelProduct(null);
      notify(archive ? "Блюдо отправлено в архив" : "Блюдо возвращено в каталог", "ok");
    } catch (e) {
      notify(e instanceof ApiError ? e.message : "Не удалось сохранить", "bad");
    } finally {
      setBusy(null);
    }
  }

  /** Стоп ставится на ОБЪЁМ: кончились большие стаканы — 0,7 снят, 0,33 продаётся.
   *  Если объём один, кнопка в списке снимает стоп с него же. */
  async function toggleStop(p: Product, variant: ProductVariant) {
    setBusy(p.id);
    try {
      await patch(`/products/${p.id}/`, {
        variants: p.variants.map((v) => ({
          id: v.id,
          label: v.label,
          price: v.price,
          weight_grams: v.weight_grams,
          prep_minutes: v.prep_minutes,
          is_stopped: v.id === variant.id ? !v.is_stopped : v.is_stopped,
        })),
      });
      await load();
    } catch (e) {
      notify(e instanceof ApiError ? e.message : "Не удалось сохранить", "bad");
    } finally {
      setBusy(null);
    }
  }

  // ——— категория ———

  async function saveCategory() {
    if (!cDraft) return;
    if (!cDraft.name.trim()) return notify("Укажите название", "bad");
    setSaving(true);
    try {
      const previous = cDraft.id ? (tree.children.get(cDraft.id) ?? []).map(c => c.id) : [];
      const body = {
        parent: cDraft.parent,
        attach: cDraft.children.filter(id => !previous.includes(id)),
        detach: previous.filter(id => !cDraft.children.includes(id)),
        name: cDraft.name.trim(),
        station: cDraft.station,
        sort_order: cDraft.sort_order || 0,
        is_active: cDraft.is_active,
      };
      const saved = cDraft.id
        ? await patch<Category>(`/categories/${cDraft.id}/`, body)
        : await post<Category>("/categories/", body);
      const ancestors = cDraft.parent ? tree.path(cDraft.parent).map(c => c.id) : [];
      setOpenCats(prev => new Set([...prev, ...ancestors, saved.id]));
      notify(cDraft.id ? "Категория сохранена" : "Категория добавлена", "ok");
      setCDraft(null);
      await load();
    } catch (e) {
      notify(e instanceof ApiError ? e.message : "Не удалось сохранить", "bad");
    } finally {
      setSaving(false);
    }
  }

  async function removeCategory(id: number) {
    setBusy(id);
    try {
      await del(`/categories/${id}/`);
      notify("Категория удалена", "ok");
      setDelCategory(null);
      await load();
    } catch (e) {
      notify(e instanceof ApiError ? e.message : "Не удалось удалить", "bad");
    } finally {
      setBusy(null);
    }
  }

  return (
    <>
      <div className="between">
        <h1 className="h1">Каталог</h1>
        {tab === "menu" && (
          <div className="wrap">
            {photosOn && (
              <button className="btn sm ghost" onClick={() => setStyleOpen(true)}>
                <Icon name="spark" size={15} /> Стиль фото
              </button>
            )}
            <button className="btn sm ghost" onClick={() => setCDraft(emptyCategory())}>
              <Icon name="plus" size={15} /> Категория
            </button>
            <button
              className="btn sm"
              disabled={cats.length === 0}
              onClick={() => setPDraft(emptyProduct(cats[0]?.id ?? ""))}
            >
              <Icon name="plus" size={15} /> Блюдо
            </button>
          </div>
        )}
      </div>
      <p className="muted subtitle">
        {loading
          ? "Загрузка…"
          : `Меню заведения · ${cats.length} категорий · ${items.length - archived.length} блюд`}
      </p>

      {/* Опции живут рядом с меню, но отдельной вкладкой: набор общий на
          несколько блюд, внутри карточки блюда его не отредактируешь. */}
      <div className="tabs">
        <button
          className={"navlink" + (tab === "menu" ? " active" : "")}
          onClick={() => setTab("menu")}
        >
          <Icon name="bowl" size={16} /> Меню
        </button>
        <button
          className={"navlink" + (tab === "archive" ? " active" : "")}
          onClick={() => setTab("archive")}
        >
          <Icon name="box" size={16} /> Архив
        </button>
        <button
          className={"navlink" + (tab === "options" ? " active" : "")}
          onClick={() => setTab("options")}
        >
          <Icon name="plus" size={16} /> Опции
        </button>
      </div>

      {tab === "options" && <Modifiers />}
      {tab === "archive" && !loading && (
        <div className="card mt-4 stack">
          {archived.length === 0 && <p className="muted m-0">В архиве пока нет блюд.</p>}
          {archived.map((p) => (
            <div key={p.id} className="row">
              <div className="row-body">
                <strong>{p.name}</strong>
                <span className="muted">{p.category_name}</span>
              </div>
              <button
                className="btn sm ghost"
                disabled={busy !== null}
                onClick={() => setProductArchived(p.id, false)}
              >
                Вернуть в каталог
              </button>
            </div>
          ))}
        </div>
      )}
      {tab === "menu" && (
      <>

      <div className="card mt-4">
        {!loading && cats.length === 0 && (
          <p className="muted m-0">
            Категорий пока нет. Начните с категории — «Кофе», «Завтраки», — а
            потом добавьте в неё блюда.
          </p>
        )}

        <div className="stack">
          {tree.ordered.map((c, i) => {
            const parents = tree.path(c.id).slice(0, -1);
            if (parents.some(p => !openCats.has(p.id))) return null;
            const children = tree.children.get(c.id) ?? [];
            const list = byCat.get(c.id) ?? [];
            const open = openCats.has(c.id);
            return (
              // разделитель между категориями, но не над первой
              <div key={c.id} className={i > 0 ? "rule-top" : undefined}
                style={parents.length ? { marginLeft: Math.min(42, parents.length * 14), borderLeft: "2px solid var(--brand-soft)", paddingLeft: 6 } : undefined}>
                <div className="row mt-2">
                  <button
                    className="icon-btn"
                    onClick={() => toggleCat(c.id)}
                    aria-label={open ? "Свернуть" : "Развернуть"}
                  >
                    <span className={open ? "" : "rot--90"}>
                      <Icon name="arrowDown" size={16} />
                    </span>
                  </button>
                  <div className="row-body">
                    <strong>
                      {parents.length > 2 ? tree.label(c.id) : c.name}
                      {c.is_active && parents.some(p => !p.is_active) && <span className="badge mini ml-2">скрыта родителем</span>}
                      {!c.is_active && <span className="badge mini ml-2">скрыта</span>}
                    </strong>
                    <span className="muted">
                      {children.length
                        ? `Подкатегорий · ${children.length} · Всего блюд · ${totals.get(c.id) ?? 0}`
                        : `${STATION_LABEL[c.station]} · Блюд · ${list.length}`}
                    </span>
                  </div>
                  {photosOn && (
                  <button
                    className="icon-btn"
                    aria-label="Фото нейросетью"
                    title="Сгенерировать фото блюдам категории"
                    disabled={list.length === 0}
                    onClick={() =>
                      setStudio({ title: `Категория «${c.name}»`, products: list })
                    }
                  >
                    <Icon name="spark" size={16} />
                  </button>
                  )}
                  <button
                    className="icon-btn"
                    aria-label="Изменить категорию"
                    title="Изменить категорию"
                    onClick={() =>
                      setCDraft({
                        id: c.id,
                        parent: c.parent ?? null,
                        children: children.map(child => child.id),
                        name: c.name,
                        station: c.station,
                        sort_order: String(c.sort_order),
                        is_active: c.is_active,
                      })
                    }
                  >
                    <Icon name="edit" size={16} />
                  </button>
                  <button
                    className="icon-btn danger"
                    disabled={busy !== null}
                    aria-label="Удалить категорию"
                    title="Удалить категорию"
                    onClick={() => { setDelCategory(c.id); setDelProduct(null); }}
                  >
                    <Icon name="trash" size={16} />
                  </button>
                </div>

                {delCategory === c.id && (
                  <div className="row indent">
                    <span className="muted" style={{ flex: 1, minWidth: 0 }}>
                      Удалить категорию «{c.name}»?
                    </span>
                    <button className="btn sm ghost" onClick={() => setDelCategory(null)}>
                      Отмена
                    </button>
                    <button
                      className="btn sm danger"
                      disabled={busy !== null}
                      onClick={() => removeCategory(c.id)}
                    >
                      <Icon name="trash" size={15} /> Удалить
                    </button>
                  </div>
                )}

                {open && (
                  <div className="stack tight mb-2">
                    <div className="indent">
                      <button className="btn sm ghost" onClick={() => setCDraft(emptyCategory(c))}>
                        <Icon name="plus" size={14} /> Подкатегория
                      </button>
                    </div>
                    {list.length === 0 && children.length === 0 && (
                      <p className="muted sm indent m-0">В категории пока нет блюд.</p>
                    )}
                    {list.map((p) => (
                      <div key={p.id}>
                        <div className="row indent">
                          {p.thumbnail ? (
                            <img
                              src={p.thumbnail}
                              alt=""
                              style={{
                                width: 34, height: 34, borderRadius: "var(--radius-sm)",
                                objectFit: "cover", flexShrink: 0,
                              }}
                            />
                          ) : (
                            <span className="tx-icon"><Icon name="bowl" size={16} /></span>
                          )}
                          <div className="row-body">
                            <strong>
                              {p.name}
                              {!p.is_available && (
                                <span className="badge mini ml-2">не в меню</span>
                              )}
                            </strong>
                            <span className="muted">
                              {p.variants.map((v, i) => (
                                <span key={v.id}>
                                  {i > 0 && " · "}
                                  {v.label && `${v.label} `}
                                  {Number(v.price).toLocaleString("ru")} ₽
                                  {v.is_stopped && (
                                    <span className="badge mini ml-1">стоп</span>
                                  )}
                                </span>
                              ))}
                            </span>
                          </div>
                          {/* Стоп — по объёму. Пока объём один, кнопка ведёт
                              себя как раньше; при нескольких их столько же. */}
                          <span className="inline tight">
                            {p.variants.map((v) => (
                              <button
                                key={v.id}
                                className={"btn sm" + (v.is_stopped ? " danger" : " ghost")}
                                disabled={busy !== null}
                                title={
                                  v.label
                                    ? `Временно закончился объём ${v.label}`
                                    : "Временно закончилось"
                                }
                                onClick={() => toggleStop(p, v)}
                              >
                                {v.label || "стоп"}
                              </button>
                            ))}
                          </span>
                          {photosOn && (
                          <button
                            className="icon-btn"
                            aria-label="Фото нейросетью"
                            title="Сгенерировать фото блюда"
                            onClick={() =>
                              setStudio({ title: p.name, products: [p] })
                            }
                          >
                            <Icon name="spark" size={16} />
                          </button>
                          )}
                          <button
                            className="icon-btn"
                            aria-label="Изменить блюдо"
                            title="Изменить блюдо"
                            onClick={() => setPDraft(draftFrom(p))}
                          >
                            <Icon name="edit" size={16} />
                          </button>
                          <button
                            className="icon-btn danger"
                            disabled={busy !== null}
                            aria-label="Удалить блюдо"
                            title="Удалить блюдо"
                            onClick={() => {
                              setDelProduct({ id: p.id, archive: Boolean(p.has_orders) });
                              setDelCategory(null);
                            }}
                          >
                            <Icon name="trash" size={16} />
                          </button>
                        </div>

                        {delProduct?.id === p.id && (
                          <div className="row indent">
                            <span className="muted" style={{ flex: 1, minWidth: 0 }}>
                              {delProduct.archive
                                ? p.has_orders
                                  ? `«${p.name}» есть в заказах. Архив скроет блюдо из меню и сохранит историю.`
                                  : `«${p.name}» используется в заказах или настройках. Отправить в архив?`
                                : `Удалить «${p.name}» навсегда?`}
                            </span>
                            <button
                              className="btn sm ghost"
                              disabled={busy !== null}
                              onClick={() => setDelProduct(null)}
                            >
                              Отмена
                            </button>
                            <button
                              className={delProduct.archive ? "btn sm" : "btn sm danger"}
                              disabled={busy !== null}
                              onClick={() =>
                                delProduct.archive ? setProductArchived(p.id, true) : removeProduct(p.id)
                              }
                            >
                              <Icon name={delProduct.archive ? "box" : "trash"} size={15} />
                              {delProduct.archive ? "В архив" : "Удалить"}
                            </button>
                          </div>
                        )}
                      </div>
                    ))}
                    <button
                      className="btn sm ghost indent"
                      style={{ alignSelf: "flex-start" }}
                      onClick={() => setPDraft(emptyProduct(c.id))}
                    >
                      <Icon name="plus" size={15} /> Блюдо в «{c.name}»
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>

      </>
      )}

      {pDraft && (
        <ProductForm
          draft={pDraft}
          cats={cats}
          saving={saving}
          onChange={setPDraft}
          onClose={() => setPDraft(null)}
          onSave={saveProduct}
        />
      )}

      {styleOpen && <PhotoStyle onClose={() => setStyleOpen(false)} />}

      {studio && (
        <PhotoStudio
          title={studio.title}
          products={studio.products}
          onClose={() => setStudio(null)}
          onApplied={load}
        />
      )}

      {cDraft && (
        <CategoryForm
          tree={tree}
          draft={cDraft}
          saving={saving}
          onChange={setCDraft}
          onClose={() => setCDraft(null)}
          onSave={saveCategory}
        />
      )}
    </>
  );
}

function ProductForm({
  draft, cats, saving, onChange, onClose, onSave,
}: {
  draft: ProductDraft;
  cats: Category[];
  saving: boolean;
  onChange: (d: ProductDraft) => void;
  onClose: () => void;
  onSave: () => void;
}) {
  const set = <K extends keyof ProductDraft>(k: K, v: ProductDraft[K]) =>
    onChange({ ...draft, [k]: v });
  const categoryOptions = useMemo(() => categoryTree(cats), [cats]);
  // выбранный файл показываем сразу, до сохранения
  const preview = draft.imageFile ? URL.createObjectURL(draft.imageFile) : draft.image;

  /** Объёмов больше одного — показываем названия и кнопку «убрать». */
  const multi = draft.variants.length > 1;

  const setVariant = (idx: number, patch: Partial<VariantDraft>) =>
    set(
      "variants",
      draft.variants.map((v, i) => (i === idx ? { ...v, ...patch } : v))
    );

  const dropVariant = (idx: number) =>
    set("variants", draft.variants.filter((_, i) => i !== idx));

  return (
    <Modal
      onClose={onClose}
      head={
        <div className="between">
          <strong className="title lg">{draft.id ? "Блюдо" : "Новое блюдо"}</strong>
          <button className="icon-btn" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" size={18} />
          </button>
        </div>
      }
    >
      <label className="field">
        <span className="label">Название</span>
        <input
          className="input"
          value={draft.name}
          onChange={(e) => set("name", e.target.value)}
          placeholder="Латте"
          maxLength={200}
          autoFocus
        />
      </label>

      <div className="grid cols-2">
        <label className="field">
          <span className="label">Категория</span>
          <select
            className="input"
            value={draft.category}
            onChange={(e) => set("category", Number(e.target.value))}
          >
            {categoryOptions.ordered.map((c) => (
              <option key={c.id} value={c.id}>{categoryOptions.label(c.id)}</option>
            ))}
          </select>
        </label>
      </div>

      <label className="field">
        <span className="label">Описание</span>
        <textarea
          className="input"
          rows={2}
          value={draft.description}
          onChange={(e) => set("description", e.target.value)}
          placeholder="Что внутри — гость читает это в меню"
        />
      </label>

      {/* ——— объёмы ———
          У каждого своя цена и своя тех карта. Пока объём один, название
          пустое и гость никакого выбора не видит — карточка как раньше. */}
      <div className="field">
        <span className="label">
          {multi ? "Объёмы и цены" : "Цена"}
        </span>
        <div className="stack tight">
          {draft.variants.map((v, idx) => (
            <div className="variant-row" key={v.id ?? `new-${idx}`}>
              {multi && (
                <input
                  className="input"
                  value={v.label}
                  onChange={(e) => setVariant(idx, { label: e.target.value })}
                  placeholder="0,33 л"
                  aria-label="Название объёма"
                />
              )}
              <input
                className="input"
                value={v.price}
                onChange={(e) => setVariant(idx, { price: decimalInput(e.target.value) })}
                inputMode="decimal"
                placeholder="цена, ₽"
                aria-label="Цена"
              />
              <input
                className="input"
                value={v.weight_grams}
                onChange={(e) =>
                  setVariant(idx, { weight_grams: e.target.value.replace(/\D/g, "") })
                }
                inputMode="numeric"
                placeholder="вес, г"
                aria-label="Вес"
              />
              <input
                className="input"
                value={v.prep_minutes}
                onChange={(e) =>
                  setVariant(idx, { prep_minutes: e.target.value.replace(/\D/g, "") })
                }
                inputMode="numeric"
                placeholder="мин"
                aria-label="Время приготовления"
              />
              <button
                className={"btn sm" + (v.is_stopped ? " danger" : " ghost")}
                onClick={() => setVariant(idx, { is_stopped: !v.is_stopped })}
                title="Временно закончилось"
              >
                стоп
              </button>
              {multi && (
                <button
                  className="icon-btn danger"
                  onClick={() => dropVariant(idx)}
                  aria-label="Убрать объём"
                >
                  <Icon name="trash" size={16} />
                </button>
              )}
            </div>
          ))}
        </div>
        <button
          className="btn sm ghost mt-2"
          onClick={() => set("variants", [...draft.variants, emptyVariant()])}
        >
          <Icon name="plus" size={15} /> Объём
        </button>
        {multi && (
          <p className="muted sm mt-2">
            Тех карта у каждого объёма своя — заполните её в разделе «Склад».
          </p>
        )}
      </div>

      <div className="field">
        <span className="label">Фото</span>
        <div className="wrap" style={{ alignItems: "center" }}>
          {preview && (
            <img
              src={preview}
              alt=""
              style={{ width: 56, height: 56, borderRadius: "var(--radius-sm)", objectFit: "cover" }}
            />
          )}
          <input
            type="file"
            accept="image/*"
            className="input grow"
            onChange={(e) =>
              onChange({
                ...draft,
                imageFile: e.target.files?.[0] ?? null,
                dropImage: false,
              })
            }
          />
          {preview && (
            <button
              className="icon-btn danger"
              aria-label="Убрать фото"
              title="Убрать фото"
              onClick={() =>
                onChange({ ...draft, imageFile: null, image: null, dropImage: true })
              }
            >
              <Icon name="trash" size={16} />
            </button>
          )}
        </div>
      </div>

      <div className="wrap mt-2">
        <button
          className={"btn sm" + (draft.is_available ? "" : " ghost")}
          onClick={() => set("is_available", !draft.is_available)}
        >
          <Icon name={draft.is_available ? "check" : "close"} size={15} /> В меню
        </button>
      </div>
      <p className="muted sm mt-2">
        «В меню» — показывать блюдо гостю. «Стоп» ставится на объём: видно, но
        заказать нельзя — временно закончилось.
      </p>

      <button className="btn block mt-3" disabled={saving} onClick={onSave}>
        <Icon name="check" size={17} /> Сохранить
      </button>
    </Modal>
  );
}

function CategoryForm({
  tree, draft, saving, onChange, onClose, onSave,
}: {
  tree: CategoryTree;
  draft: CategoryDraft;
  saving: boolean;
  onChange: (d: CategoryDraft) => void;
  onClose: () => void;
  onSave: () => void;
}) {
  const [filter, setFilter] = useState("");
  const canParent = tree.ordered.filter(c =>
    (!draft.id || !tree.within(c.id, draft.id)) && !draft.children.some(id => tree.within(c.id, id)));
  const canAttach = tree.ordered.filter(c =>
    c.id !== draft.id && !(draft.parent && tree.within(draft.parent, c.id)) &&
    tree.label(c.id).toLowerCase().includes(filter.trim().toLowerCase()));
  const set = <K extends keyof CategoryDraft>(k: K, v: CategoryDraft[K]) =>
    onChange({ ...draft, [k]: v });

  return (
    <Modal
      onClose={onClose}
      head={
        <div className="between">
          <strong className="title lg">
            {draft.id ? "Категория" : "Новая категория"}
          </strong>
          <button className="icon-btn" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" size={18} />
          </button>
        </div>
      }
    >
      <label className="field">
        <span className="label">Название</span>
        <input
          className="input"
          value={draft.name}
          onChange={(e) => set("name", e.target.value)}
          placeholder="Завтраки"
          maxLength={100}
          autoFocus
        />
      </label>

      <label className="field">
        <span className="label">Родительская категория</span>
        <select className="input" value={draft.parent ?? ""}
          onChange={e => set("parent", Number(e.target.value) || null)}>
          <option value="">Верхний уровень</option>
          {canParent.map(c => <option key={c.id} value={c.id}>{tree.label(c.id)}</option>)}
        </select>
      </label>
      {tree.ordered.some(c => c.id !== draft.id) && (
        <details className="field">
          <summary className="label" style={{ cursor: "pointer", display: "list-item" }}>
            Подкатегории из каталога · {draft.children.length}
          </summary>
          <p className="muted sm">Отметьте категории для переноса вместе с блюдами и вложенными разделами.
            Если снять отметку, подкатегория вернётся на верхний уровень.</p>
          <input className="input" value={filter} onChange={e => setFilter(e.target.value)}
            aria-label="Поиск подкатегорий" placeholder="Поиск по названию" />
          <div style={{ maxHeight: 224, overflowY: "auto", marginTop: 6 }}>
            {canAttach.map(c => {
              const selected = draft.children.includes(c.id);
              const included = !selected && draft.children.some(id => tree.within(c.id, id));
              return (
                <label key={c.id} style={{ display: "flex", gap: 10, alignItems: "center", padding: "9px 3px" }}>
                  <input type="checkbox" checked={selected || included} disabled={included}
                    onChange={() => set("children", selected ? draft.children.filter(id => id !== c.id)
                      : [...draft.children.filter(id => !tree.within(id, c.id)), c.id])} />
                  <span className={included ? "muted" : ""}>{tree.label(c.id)}</span>
                </label>
              );
            })}
            {!canAttach.length && <p className="muted sm">Нет подходящих категорий</p>}
          </div>
        </details>
      )}

      <div className="field">
        <span className="label">Куда уходят заказы</span>
        <div className="wrap">
          {(["kitchen", "bar"] as const).map((st) => (
            <button
              key={st}
              className={"btn sm" + (draft.station === st ? "" : " ghost")}
              onClick={() => set("station", st)}
            >
              <Icon name={st === "kitchen" ? "sandwich" : "coffee"} size={15} />
              {st === "kitchen" ? "Кухня" : "Бар"}
            </button>
          ))}
        </div>
        <p className="muted sm mt-2 m-0">
          Станция действует только для блюд самой категории. Подкатегории сохраняют свои станции.
        </p>
      </div>

      <div className="grid cols-2">
        <label className="field">
          <span className="label">Порядок</span>
          <input
            className="input"
            value={draft.sort_order}
            onChange={(e) => set("sort_order", e.target.value.replace(/\D/g, ""))}
            inputMode="numeric"
          />
        </label>
        <div className="field">
          <span className="label">Показывать</span>
          <button
            className={"btn sm" + (draft.is_active ? "" : " ghost")}
            onClick={() => set("is_active", !draft.is_active)}
          >
            <Icon name={draft.is_active ? "check" : "close"} size={15} />
            {draft.is_active ? "В меню" : "Скрыта"}
          </button>
        </div>
      </div>

      {!draft.is_active && draft.children.length > 0 && (
        <p className="muted sm">Скрытие категории уберёт из меню всю ветку.</p>
      )}
      <button className="btn block mt-3" disabled={saving} onClick={onSave}>
        <Icon name="check" size={17} /> Сохранить
      </button>
    </Modal>
  );
}
