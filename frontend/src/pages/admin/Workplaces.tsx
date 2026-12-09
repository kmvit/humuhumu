import { useEffect, useState, type FormEvent } from "react";
import { get, post } from "../../api";
import { useFeature } from "../../site";

const PURPOSES = {
  orders: "Заказы и расчёт",
  kitchen: "Кухня",
  bar: "Бар",
} as const;
type Purpose = keyof typeof PURPOSES;
const STATES = {
  waiting: "Ожидает подключения",
  expired: "Код истёк",
  connected: "Привязано",
  disconnected: "Отключено",
} as const;
type Workplace = { id: number; name: string; purpose: Purpose; state: keyof typeof STATES };
type Invite = { workplace: Workplace; code: string; expires_at: string; qr: string };
const RESOURCE = "/pos/workplaces/";

export default function Workplaces() {
  const stations = useFeature("stations");
  const [rows, setRows] = useState<Workplace[] | null>(null);
  const [invite, setInvite] = useState<Invite | null>(null);
  const [name, setName] = useState("");
  const [purpose, setPurpose] = useState<Purpose>("orders");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const invitedId = invite?.workplace.id;

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    async function refresh() {
      try {
        const next = await get<Workplace[]>(RESOURCE);
        if (!active) return;
        setRows(next);
        if (invitedId != null && !next.some((row) => row.id === invitedId && row.state === "waiting")) {
          setInvite(null);
          return;
        }
      } catch (e) {
        if (active) setError(e instanceof Error ? e.message : "Не удалось загрузить рабочие места.");
      }
      if (active && invitedId != null) timer = window.setTimeout(refresh, 3000);
    }
    void refresh();
    return () => { active = false; window.clearTimeout(timer); };
  }, [invitedId, revision]);

  async function change(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await action();
      setRevision((value) => value + 1);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось сохранить изменение.");
    } finally {
      setBusy(false);
    }
  }

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void change(async () => {
      setInvite(await post<Invite>(RESOURCE, { name: name.trim(), purpose }));
      setName("");
    });
  }

  return (
    <div className="stack loose">
      <h2 className="section-title">Рабочие места</h2>
      {error && <p className="danger" role="alert">{error}</p>}
      {rows === null ? (
        error ? <button className="btn ghost" onClick={() => { setError(""); setRevision((v) => v + 1); }}>Повторить</button>
          : <p className="muted" role="status">Загружаем рабочие места…</p>
      ) : (
        <>
          {rows.length === 0 && <p className="muted">Добавьте первый планшет кафе.</p>}
          {rows.map((row) => (
            <div className="card inline wrap" key={row.id}>
              <div className="row-body">
                <strong>{row.name}</strong>
                <div className="muted sm">{PURPOSES[row.purpose]} · {STATES[row.state]}</div>
              </div>
              {row.state === "waiting" || row.state === "expired" ? (
                <button className="btn sm ghost" disabled={busy}
                  onClick={() => change(async () => setInvite(await post<Invite>(`${RESOURCE}${row.id}/invite/`, {})))}>
                  Новый код
                </button>
              ) : null}
              {row.state !== "disconnected" && (
                <button className="btn sm ghost" disabled={busy} onClick={() => {
                  if (window.confirm(`Отключить «${row.name}»?`)) {
                    void change(async () => {
                      await post(`${RESOURCE}${row.id}/disconnect/`, {});
                      setInvite((current) => current?.workplace.id === row.id ? null : current);
                    });
                  }
                }}>Отключить</button>
              )}
            </div>
          ))}
          {invite && (
            <section className="card stack" aria-label="Подключение планшета">
              <h3 className="title">{invite.workplace.name}</h3>
              <p>Откройте «Подключить рабочее место» на планшете. Отсканируйте QR-код или введите код вручную.</p>
              <div className="inline wrap">
                <img width={160} height={160} src={`data:image/png;base64,${invite.qr}`} alt="QR-код подключения планшета" />
                <div>
                  <strong className="title num">{invite.code.match(/.{4}/g)?.join(" ")}</strong>
                  <div className="muted sm">Действует до {new Date(invite.expires_at).toLocaleTimeString("ru-RU", {
                    hour: "2-digit", minute: "2-digit",
                  })}</div>
                </div>
              </div>
            </section>
          )}
          <form onSubmit={create} className="card stack">
            <h3 className="title">Добавить планшет</h3>
            <label>Название
              <input className="input" value={name} onChange={(e) => setName(e.target.value)}
                maxLength={60} required placeholder="Например, место кассира" />
            </label>
            <label>Назначение
              <select className="input" value={purpose} onChange={(e) => setPurpose(e.target.value as Purpose)}>
                <option value="orders">{PURPOSES.orders}</option>
                {stations && <>
                  <option value="kitchen">{PURPOSES.kitchen}</option>
                  <option value="bar">{PURPOSES.bar}</option>
                </>}
              </select>
            </label>
            <button type="submit" className="btn" disabled={busy || !name.trim()}>Получить код подключения</button>
          </form>
        </>
      )}
    </div>
  );
}
