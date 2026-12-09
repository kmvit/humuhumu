import { useEffect, useRef, useState, type ReactNode } from "react";
import { get, post } from "../api";
import type { Table, Order } from "../types";
import "./Hall.css";

type Place = Pick<Table, "id" | "name"> & {
  angle?: number;
  x: number;
  y: number;
  width?: number;
  height?: number;
  seats: number;
  round: boolean;
  turned: boolean;
};
const palette = {
  wall: ["Стена", 200, 12],
  window: ["Окно", 130, 10],
  door: ["Вход", 100, 36],
  bar: ["Бар", 200, 65],
  sofa: ["Диван", 156, 52],
  plant: ["Растение", 52, 52],
  column: ["Колонна", 46, 46],
  label: ["Подпись", 150, 36],
} as const;
type Kind = keyof typeof palette;
type Interior = {
  kind: Kind;
  label: string;
  angle?: number;
  x: number;
  y: number;
  width: number;
  height: number;
};
type Zone = {
  width_cm?: number;
  height_cm?: number;
  name: string;
  tables: Place[];
  interior?: Interior[];
};
function size(t: Place) {
  const width = t.width ?? (t.round ? 118 : t.seats > 4 ? 174 : 138);
  const height = t.height ?? (t.round ? 118 : 98);
  return t.turned ? { width: height, height: width } : { width, height };
}
function rotate(x: number, y: number, degrees: number) {
  const rad = (degrees * Math.PI) / 180;
  return {
    x: x * Math.cos(rad) - y * Math.sin(rad),
    y: x * Math.sin(rad) + y * Math.cos(rad),
  };
}
function bounds(w: number, h: number, degrees: number) {
  const a = rotate(w, 0, degrees),
    b = rotate(0, h, degrees);
  return {
    x: Math.ceil((Math.abs(a.x) + Math.abs(b.x)) / 2 - 1e-8),
    y: Math.ceil((Math.abs(a.y) + Math.abs(b.y)) / 2 - 1e-8),
  };
}
function Numeric({
  label,
  value,
  commit,
  unit = 100,
}: {
  label: string;
  value: number;
  commit: (n: number) => void;
  unit?: number;
}) {
  return (
    <label>
      {label}
      <input
        type="number"
        step={0.01}
        key={value}
        defaultValue={value / unit}
        onKeyDown={(e) => {
          if (e.key === "Enter") e.currentTarget.blur();
        }}
        onBlur={(e) => {
          const n = e.target.valueAsNumber;
          e.target.value = String(value / unit);
          if (Number.isFinite(n) && Math.round(n * unit) !== value)
            commit(Math.round(n * unit));
        }}
      />
    </label>
  );
}
type Plan = { zones: Zone[]; draft: Zone[]; revision: number };
const url = "/hall-plan/";

export default function Hall({
  edit = false,
  orders = {},
  select,
  children,
}: {
  edit?: boolean;
  orders?: Record<string, Order[]>;
  select?: (name: string) => void;
  children?: ReactNode;
}) {
  const [zones, setZones] = useState<Zone[]>([]);
  const [tableName, setTableName] = useState("");
  const [tableMessage, setTableMessage] = useState("");
  const [registry, setRegistry] = useState<Table[]>([]);
  const [revision, setRevision] = useState<number>();
  const [zone, setZone] = useState(0);
  const [id, pick] = useState<number>();
  const [list, setList] = useState(false);
  const [message, tell] = useState("");
  const [busy, setBusy] = useState(false);
  const drag = useRef<{
    id: number;
    dx: number;
    dy: number;
    resize?: boolean;
  }>();
  useEffect(() => {
    let live = true;
    async function load() {
      try {
        const [plan, tables] = await Promise.all([
          get<Plan>(url + (edit ? "?edit=1" : "")),
          edit ? get<Table[]>("/tables/") : Promise.resolve([]),
        ]);
        if (!live) return;
        setZones(
          edit
            ? plan.draft.length
              ? plan.draft
              : [{ name: "Основной зал", tables: [] }]
            : plan.zones,
        );
        setRegistry(tables);
        setRevision(plan.revision);
      } catch {
        if (live) tell("Не удалось загрузить схему. Обновите страницу.");
      }
    }
    load();
    const timer = edit ? undefined : setInterval(load, 15000);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [edit]);
  const index = zones[zone] ? zone : 0;
  const active = zones[index];
  const W = active?.width_cm ?? 1000,
    H = active?.height_cm ?? 680;
  const left = (x: number) => (100 * x) / W + "%",
    top = (y: number) => (100 * y) / H + "%";
  const selected = active?.tables.find((t) => t.id === id);
  const decor = active?.interior ?? [];
  const item = id && id < 0 ? decor[-id - 1] : undefined;
  const object = selected ?? item;
  const dimensions = selected ? size(selected) : item;
  function decorate(part: Partial<Interior>, target = id) {
    change({
      interior: decor.map((obj, i) =>
        -i - 1 === target ? { ...obj, ...part } : obj,
      ),
    });
  }
  function addInterior(kind: Kind) {
    const [name, rawWidth, rawHeight] = palette[kind];
    const width = Math.min(W - 2, rawWidth),
      height = Math.min(H - 2, rawHeight);
    const label = ["bar", "door", "label"].includes(kind) ? name : "";
    change({
      interior: [
        ...decor,
        {
          kind,
          width,
          height,
          x: Math.floor(W / 2),
          y: Math.floor(H / 2),
          label,
        },
      ],
    });
    pick(-decor.length - 1);
  }
  const angle = object?.angle ?? 0;
  const corner = dimensions
    ? rotate(dimensions.width / 2, dimensions.height / 2, angle)
    : { x: 0, y: 0 };
  function transform(
    w: number,
    h: number,
    degrees = angle,
    x = object?.x ?? 0,
    y = object?.y ?? 0,
  ) {
    if (!object) return;
    const min = selected ? 40 : 1;
    if (w < min || h < min || Math.max(w, h) > (selected ? 1000 : 14143)) {
      tell("Проверьте размеры объекта");
      return;
    }
    const edge = bounds(w, h, degrees);
    if (edge.x * 2 > W || edge.y * 2 > H) {
      tell("Объект не помещается в зал при таком угле");
      return;
    }
    const pos = {
      angle: degrees,
      x: Math.max(edge.x, Math.min(W - edge.x, x)),
      y: Math.max(edge.y, Math.min(H - edge.y, y)),
    };
    if (selected) modify({ ...pos, turned: false, width: w, height: h });
    else decorate({ ...pos, width: w, height: h });
  }
  function resizeRoom(w: number, h: number) {
    if (Math.min(w, h) < 100 || Math.max(w, h) > 10000) {
      tell("Размеры зоны от 1 до 100 м");
      return;
    }
    for (const obj of [...active.tables, ...decor]) {
      const { width, height } = "seats" in obj ? size(obj) : obj;
      const edge = bounds(width, height, obj.angle ?? 0);
      if (obj.x + edge.x > w || obj.y + edge.y > h) {
        tell("Сначала переместите объекты за границей нового размера");
        return;
      }
    }
    change({ width_cm: w, height_cm: h });
  }
  function turn(deg: number) {
    if (dimensions)
      transform(dimensions.width, dimensions.height, ((deg % 360) + 360) % 360);
  }
  function start(
    e: React.PointerEvent<HTMLButtonElement>,
    target: number,
    obj: { x: number; y: number },
  ) {
    if (!edit) return;
    const r = e.currentTarget.parentElement!.getBoundingClientRect();
    drag.current = {
      id: target,
      dx: ((e.clientX - r.left) * W) / r.width - obj.x,
      dy: ((e.clientY - r.top) * H) / r.height - obj.y,
    };
    e.currentTarget.setPointerCapture(e.pointerId);
    pick(target);
  }
  const free = registry.filter(
    (t) => !zones.some((z) => z.tables.some((p) => p.id === t.id)),
  );
  function update(next: Zone[]) {
    setZones(next);
    tell("Есть несохранённые изменения");
  }
  function change(part: Partial<Zone>) {
    update(zones.map((z, i) => (i === index ? { ...z, ...part } : z)));
  }
  function modify(part: Partial<Place>, target = id) {
    change({
      tables: active.tables.map((t) =>
        t.id === target ? { ...t, ...part } : t,
      ),
    });
  }
  async function createTable() {
    const name = tableName.trim();
    if (!name || busy) return;
    setBusy(true);
    setTableMessage("");
    try {
      const table = await post<Table>("/tables/", { name });
      setRegistry((rows) => [...rows, table]);
      setTableName("");
      place(table);
      setTableMessage("Стол добавлен в список. Опубликуйте схему, чтобы показать его на карте.");
    } catch (error) {
      setTableMessage(error instanceof Error ? error.message : "Не удалось создать стол.");
    } finally {
      setBusy(false);
    }
  }
  function place(t: Table) {
    const row = {
      id: t.id,
      name: t.name,
      x: 150,
      y: 140,
      seats: 4,
      turned: false,
      round: false,
    };
    for (let i = 0; i < 12; i++) {
      row.x = Math.min(W - 70, 150 + 230 * (i % 4));
      row.y = Math.min(H - 50, 140 + 200 * Math.floor(i / 4));
      if (
        !active.tables.some(
          (p) => Math.abs(p.x - row.x) < 150 && Math.abs(p.y - row.y) < 140,
        )
      )
        break;
    }
    if (W < 140) {
      Object.assign(row, { width: W - 2, height: 98, x: Math.floor(W / 2) });
    }
    setZones((current) => current.map((z) =>
      z === active ? { ...z, tables: [...z.tables, row] } : z
    ));
    tell("Есть несохранённые изменения");
    pick(t.id);
  }
  async function save(publish: boolean) {
    if (zones.some((z) => z.tables.some((t) => t.seats < 1 || t.seats > 12))) {
      tell("Укажите от 1 до 12 мест");
      return;
    }
    setBusy(true);
    try {
      const result = await post<Plan>(url, { revision, zones, publish });
      setRevision(result.revision);
      if (publish) setTableMessage("");
      tell(publish ? "Схема опубликована" : "Черновик сохранён");
    } catch (error) {
      tell(error instanceof Error ? error.message : "Ошибка сохранения");
    } finally {
      setBusy(false);
    }
  }
  if (!edit && list && zones.some((z) => z.tables.length))
    return (
      <>
        <button className="btn sm ghost mt-3" onClick={() => setList(false)}>
          Схема зала
        </button>
        {children}
      </>
    );
  if (!edit && !zones.some((z) => z.tables.length)) return <>{children}</>;
  if (!active) return <p>{message || "Загрузка схемы…"}</p>;
  return (
    <section className="hall">
      <div className="hall-line">
        {edit && <h1 className="h1">Схема зала</h1>}
        {zones.map((z, i) => (
          <button
            key={i}
            className={index === i ? "chosen" : ""}
            onClick={() => {
              setZone(i);
              pick(undefined);
              setList(false);
            }}
          >
            {z.name || "Зона"}
          </button>
        ))}
        {edit && (
          <button
            onClick={() => {
              update([
                ...zones,
                { name: "Зона " + (zones.length + 1), tables: [] },
              ]);
              setZone(zones.length);
              pick(undefined);
            }}
          >
            + Зона
          </button>
        )}
        <span style={{ flex: 1 }} />
        {edit ? (
          <>
            <button disabled={busy} onClick={() => save(false)}>
              Сохранить черновик
            </button>
            <button
              className="publish"
              disabled={busy}
              onClick={() => save(true)}
            >
              Опубликовать
            </button>
          </>
        ) : (
          <button onClick={() => setList(true)}>Все столы списком</button>
        )}
      </div>
      {edit && (
        <div className="hall-line palette">
          {(Object.keys(palette) as Kind[]).map((k) => (
            <button key={k} onClick={() => addInterior(k)}>
              + {palette[k][0]}
            </button>
          ))}
        </div>
      )}
      {message && <p role="status">{message}</p>}
      <div className="hall-body">
        <div className="hall-scroll">
          <div
            className={
              "hall-floor" +
              (decor.some((o) => o.kind === "wall") ? " manual-walls" : "")
            }
            style={{
              aspectRatio: W + "/" + H,
              minWidth: Math.max(680, W * 0.76) + "px",
              backgroundSize: 10000 / W + "% " + 10000 / H + "%",
            }}
            onPointerMove={(e) => {
              const d = drag.current;
              if (!d) return;
              const r = e.currentTarget.getBoundingClientRect();
              const x = ((e.clientX - r.left) * W) / r.width - d.dx,
                y = ((e.clientY - r.top) * H) / r.height - d.dy;
              if (d.resize) {
                const local = rotate(x, y, -angle);
                transform(Math.round(2 * local.x), Math.round(2 * local.y));
              } else if (dimensions)
                transform(
                  dimensions.width,
                  dimensions.height,
                  angle,
                  Math.round(x),
                  Math.round(y),
                );
            }}
            onLostPointerCapture={() => (drag.current = undefined)}
          >
            {decor.map((obj, i) => (
              <button
                key={-i - 1}
                aria-label={palette[obj.kind][0]}
                tabIndex={edit ? 0 : -1}
                className={
                  "furnishing furniture-" +
                  obj.kind +
                  (edit && id === -i - 1 ? " focused" : "")
                }
                style={{
                  transform:
                    "translate(-50%,-50%) rotate(" + (obj.angle ?? 0) + "deg)",
                  left: left(obj.x),
                  top: top(obj.y),
                  width: left(obj.width),
                  height: top(obj.height),
                  pointerEvents: edit ? "auto" : "none",
                }}
                onPointerDown={(e) => start(e, -i - 1, obj)}
                onClick={() => edit && pick(-i - 1)}
              >
                {obj.label}
              </button>
            ))}
            {active.tables.map((t) => {
              const os = orders[t.name] || [];
              const ready = os.length && os.every((o) => o.is_ready);
              const state = ready
                ? "Готов"
                : os.length
                  ? "Готовится"
                  : "Свободен";
              const total = os.reduce((n, o) => n + Number(o.total), 0);
              const { width, height } = size(t);

              return (
                <button
                  key={t.id}
                  className={
                    "hall-table " +
                    (edit
                      ? t.id === id
                        ? "chosen"
                        : ""
                      : ready
                        ? "ready"
                        : os.length
                          ? "occupied"
                          : "available")
                  }
                  style={{
                    touchAction: edit ? "none" : "auto",
                    transform:
                      "translate(-50%,-50%) rotate(" + (t.angle ?? 0) + "deg)",
                    left: left(t.x),
                    top: top(t.y),
                    width: left(width),
                    height: top(height),
                    borderRadius: t.round ? "50%" : "16px",
                  }}
                  onPointerDown={(e) => start(e, t.id, t)}
                  onClick={() => (edit ? pick(t.id) : select?.(t.name))}
                >
                  <span
                    className="hall-caption"
                    style={{ transform: "rotate(" + -(t.angle ?? 0) + "deg)" }}
                  >
                    <strong>{t.name}</strong>
                    <small>{edit ? "Мест · " + t.seats : state}</small>
                    {!edit && os.length > 0 && (
                      <b>{total.toLocaleString("ru")} ₽</b>
                    )}
                  </span>
                </button>
              );
            })}
            {edit && object && dimensions && id !== undefined && (
              <button
                className="resize-grip"
                aria-label="Изменить размер"
                title="Потяните, чтобы изменить размер"
                style={{
                  left: left(object.x + corner.x),
                  top: top(object.y + corner.y),
                }}
                onPointerDown={(e) => {
                  drag.current = {
                    id,
                    dx: object.x,
                    dy: object.y,
                    resize: true,
                  };
                  e.currentTarget.setPointerCapture(e.pointerId);
                }}
              >
                ⤡
              </button>
            )}
          </div>
        </div>
        {edit && (
          <aside>
            <form className="hall-line" onSubmit={(event) => {
              event.preventDefault();
              void createTable();
            }}>
              <label>
                Номер или название стола
                <input value={tableName} maxLength={32} placeholder="Например, 12"
                  disabled={busy} onChange={(e) => setTableName(e.target.value)} />
              </label>
              <button type="submit" className="publish" disabled={busy || !tableName.trim()}>
                + Добавить стол
              </button>
              {tableMessage && <small role="status">{tableMessage}</small>}
            </form>
            <label>
              Название зоны
              <input
                value={active.name}
                maxLength={40}
                onChange={(e) => change({ name: e.target.value })}
              />
            </label>
            <div className="hall-line">
              <Numeric
                label="Зал, ширина · м"
                value={W}
                commit={(v) => resizeRoom(v, H)}
              />
              <Numeric
                label="Длина · м"
                value={H}
                commit={(v) => resizeRoom(W, v)}
              />
            </div>
            {zones.length > 1 && !active.tables.length && !decor.length && (
              <button
                onClick={() => {
                  update(zones.filter((_, i) => i !== index));
                  setZone(0);
                }}
              >
                Удалить пустую зону
              </button>
            )}
            {item && (
              <>
                <h2>{palette[item.kind][0]}</h2>
                <label>
                  Текст
                  <input
                    maxLength={40}
                    value={item.label}
                    onChange={(e) => decorate({ label: e.target.value })}
                  />
                </label>
                <button
                  onClick={() => {
                    change({ interior: decor.filter((_, i) => -i - 1 !== id) });
                    pick(undefined);
                  }}
                >
                  Удалить объект
                </button>
              </>
            )}
            {selected && <h2>Стол {selected.name}</h2>}
            {dimensions && object && (
              <>
                <div className="hall-line">
                  <Numeric
                    label="Ширина · м"
                    value={dimensions.width}
                    commit={(v) => transform(v, dimensions.height)}
                  />
                  <Numeric
                    label="Высота · м"
                    value={dimensions.height}
                    commit={(v) => transform(dimensions.width, v)}
                  />
                </div>
                <div className="hall-line">
                  <Numeric
                    label="X · м"
                    value={object.x}
                    commit={(v) =>
                      transform(
                        dimensions.width,
                        dimensions.height,
                        angle,
                        v,
                        object.y,
                      )
                    }
                  />
                  <Numeric
                    label="Y · м"
                    value={object.y}
                    commit={(v) =>
                      transform(
                        dimensions.width,
                        dimensions.height,
                        angle,
                        object.x,
                        v,
                      )
                    }
                  />
                </div>
                <div className="hall-line">
                  <Numeric
                    label="Угол · °"
                    value={Math.round(angle * 100)}
                    commit={(v) => turn(v / 100)}
                  />
                  <button onClick={() => turn(angle + 90)}>+90°</button>
                </div>
                <input
                  aria-label="Поворот"
                  type="range"
                  min="0"
                  max="359.99"
                  step="0.01"
                  value={angle}
                  onChange={(e) => turn(Number(e.target.value))}
                />
              </>
            )}
            {selected && (
              <>
                <div className="hall-line">
                  <button
                    className={!selected.round ? "chosen" : ""}
                    onClick={() => modify({ round: false })}
                  >
                    Прямой
                  </button>
                  <button
                    className={selected.round ? "chosen" : ""}
                    onClick={() => modify({ round: true })}
                  >
                    Круглый
                  </button>
                </div>
                <Numeric
                  label="Мест"
                  value={selected.seats}
                  unit={1}
                  commit={(v) => modify({ seats: v })}
                />
                <button
                  onClick={() => {
                    change({
                      tables: active.tables.filter((t) => t.id !== id),
                    });
                    pick(undefined);
                  }}
                >
                  Снять со схемы
                </button>
              </>
            )}
            {decor.length > 0 && (
              <details>
                <summary>Интерьер · {decor.length}</summary>
                <div className="hall-line">
                  {decor.map((o, i) => (
                    <button key={i} onClick={() => pick(-i - 1)}>
                      {o.label || palette[o.kind][0]} · {i + 1}
                    </button>
                  ))}
                </div>
              </details>
            )}
            <b>Без размещения · {free.length}</b>
            <div className="hall-line">
              {free.map((t) => (
                <button key={t.id} onClick={() => place(t)}>
                  + {t.name}
                </button>
              ))}
            </div>
          </aside>
        )}
      </div>
    </section>
  );
}
