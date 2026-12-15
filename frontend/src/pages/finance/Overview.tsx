import { useEffect, useState } from "react";
import { api, ApiError } from "../../api";
import type { ProfitReport } from "../../types";
import Icon from "../../components/Icon";
import Profitability, { type Analysis } from "./Profitability";
import "./overview.css";

type Point = { date: string; revenue: string; costs: string; profit: string };
type Row = { label: string; amount: string; entries?: {date: string; title: string; amount: string}[] };
type Report = ProfitReport & { days: Point[]; groups: Partial<Record<keyof ProfitReport, Row[]>> };
type Comparison = { current: Report; previous: ProfitReport; today: string };

function isAnalysis(data:Comparison | Analysis):data is Analysis {
  return "menu" in data.current;
}

const presets = [["today", "Сегодня"], ["week", "7 дней"], ["month", "Этот месяц"], ["last", "Прошлый месяц"]];
const costs = [
  ["cogs", "Себестоимость"], ["payroll", "Зарплата"], ["operating_expenses", "Прочие расходы"],
  ["write_offs", "Списания"], ["taxes", "Налоги и взносы"],
] as const;
const series = [["revenue", "Выручка"], ["costs", "Затраты"], ["profit", "Прибыль"]] as const;
const number = (n: number | string) => Number(n).toLocaleString("ru", { maximumFractionDigits: 2 });
const rub = (n: number | string) => number(n) + " ₽";
const day = (iso: string, year = false) => new Date(iso + "T12:00").toLocaleDateString("ru", {
  day: "numeric", month: "short", year: year ? "numeric" : undefined,
});
const dates = (r: ProfitReport) => r.from === r.to ? day(r.to, true)
  : day(r.from, r.from.slice(0, 4) !== r.to.slice(0, 4)) + " — " + day(r.to, true);

function Delta({ now, before, expense = false, points = false }: {
  now: number | null; before: number | null; expense?: boolean; points?: boolean;
}) {
  if (before == null || now == null) return <span className="muted">—</span>;
  const diff = Math.round((now - before) * 100) / 100;
  const label = points ? number(diff) + " п. п." : before <= 0 || now < 0
    ? rub(diff) : number(Math.round(diff / before * 1000) / 10) + "%";
  return <span className={diff === 0 ? "muted" : (diff > 0) !== expense ? "fin-good" : "fin-bad"}>
    {diff === 0 ? "Без изменений" : (diff > 0 ? "+" : "") + label}
  </span>;
}

function Trend({ days }: { days: Point[] }) {
  const [selected, select] = useState(days.length - 1);
  const values = days.flatMap(p => series.map(([k]) => Number(p[k])));
  const min = Math.min(0, ...values), max = Math.max(0, ...values);
  const span = max - min || 1;
  const x = (i: number) => days.length === 1 ? 300 : 600 * i / (days.length - 1);
  const y = (v: number) => 190 - 180 * (v - min) / span;
  const point = days[selected];
  const axis = (v: number) => v.toLocaleString("ru", { notation: "compact", maximumFractionDigits: 1 });
  if (days.length === 1) return <section className="card fin-chart">
    <h2>Итоги за {day(point.date, true)}</h2>
    {series.map(([key,label]) => <div key={key} className="fin-day">
      <div><b>{label}</b><b>{rub(point[key])}</b></div>
      <div className="fin-track">
        <i className={+point[key] < 0 ? "fin-bad" : "fin-" + key}
          style={{left: (Math.min(0,+point[key])-min)*100/span+"%", width: Math.abs(+point[key])*100/span+"%"}} />
        <span style={{left: -min*100/span+"%"}} />
      </div>
    </div>)}
  </section>;
  return <section className="card fin-chart">
    <h2>Динамика по дням</h2>
    {max === min ? <p className="muted">За этот период нет выручки и затрат.</p> :
      <>
        <div className="fin-plot">
          {[max, ...(min < 0 && max > 0 ? [0] : [(max + min) / 2]), min].map(v =>
            <span key={v} style={{top: y(v) / 2 + "%"}}>{axis(v)}</span>)}
          <svg viewBox="0 0 600 200" preserveAspectRatio="none" aria-hidden="true">
            {[max, (max + min) / 2, min, 0].map((v,i) =>
              <path key={i} d={`M0 ${y(v)}H600`} stroke={v === 0 ? "var(--rule)" : "var(--border)"} />)}
            <path d={`M${x(selected)} 0V200`} stroke="var(--muted)" strokeDasharray="3 4" />
            {series.map(([key]) => <g key={key} className={"fin-" + key}>
              <polyline fill="none" stroke="currentColor" strokeWidth="2.5" vectorEffect="non-scaling-stroke"
                strokeLinejoin="round" points={days.map((p,i) => x(i) + "," + y(Number(p[key]))).join(" ")} />
            </g>)}
          </svg>
          {series.map(([key]) => <i key={key} className={"fin-" + key}
            style={{ left: x(selected)/6 + "%", top: y(Number(point[key]))/2 + "%" }} />)}
          <input type="range" min="0" max={days.length-1} value={selected}
            aria-label="День на графике" aria-valuetext={day(point.date, true)}
            onChange={e => select(+e.target.value)}
            onPointerMove={e => {
              if (e.pointerType !== "mouse") return;
              const box = e.currentTarget.getBoundingClientRect();
              select(Math.min(days.length-1, Math.max(0, Math.round((e.clientX-box.left)/box.width*(days.length-1)))));
            }} />
        </div>
        <div className="fin-axis"><span>{day(days[0].date)}</span>
          {days.length > 1 && <span>{day(days[days.length-1].date)}</span>}</div>
        <strong>{day(point.date, true)}</strong>
        <div className="fin-legend" aria-live="polite">
          {series.map(([key,label]) => <div key={key}>
            <span><i className={"fin-" + key} />{label}</span><b>{rub(point[key])}</b>
          </div>)}
        </div>
      </>}
  </section>;
}

function Summary({ current: r, previous: p, showReport }: Comparison & { showReport: () => void }) {
  const parts = costs.map(([key,label]) => ({label, value:Number(r[key])}))
    .sort((a,b) => b.value-a.value);
  return <>
    <section className="fin-kpi card">
      {series.map(([key,label]) => <div key={key}>
        <span>{label}</span><strong className={key === "profit" ? +r.profit < 0 ? "fin-bad" : "fin-good" : ""}>{rub(r[key])}</strong>
        <Delta now={+r[key]} before={+p[key]} expense={key === "costs"}/>
      </div>)}
      <div><span>Рентабельность</span><strong>{r.profit_margin == null ? "—" : number(r.profit_margin) + "%"}</strong>
        <Delta now={r.profit_margin} before={p.profit_margin} points /></div>
    </section>
    <div className="fin-grid">
      <Trend key={r.from + r.to} days={r.days} />
      <section className="card fin-costs">
        <h2>Структура затрат</h2>
        {parts.map(({label,value}) => {
          const share = +r.costs > 0 ? 100 * value / +r.costs : 0;
          return <div key={label}><div><span>{label}</span><b>{rub(value)}</b></div>
            <div><progress value={Math.max(0,share)} max="100" aria-label={label} />
              <small>{number(Math.round(share*10)/10)}%</small></div></div>;
        })}
        <button type="button" onClick={showReport}>Разобрать прибыль <Icon name="chevronRight" size={16}/></button>
      </section>
    </div>
    <section className="card fin-detail">
      <h2>Сравнение показателей</h2>
      <Header />
      {([...series, ...costs, ["gross", "Валовая прибыль"], ["avg_check", "Средний чек"]] as const)
        .map(([key,label]) => <div className="fin-row" key={key}><span>{label}</span>
          <b>{rub(r[key])}</b><span>{rub(p[key])}</span>
          <Delta now={+r[key]} before={+p[key]} expense={key === "costs" || costs.some(([k]) => k === key)} /></div>)}
      <div className="fin-row"><span>Чеков</span><b>{number(r.checks)}</b><span>{number(p.checks)}</span>
        <span>{r.checks > p.checks ? "+" : ""}{number(r.checks-p.checks)}</span></div>
    </section>
  </>;
}

function Header() {
  return <div className="fin-row fin-head"><span>Показатель</span><span>За период</span><span>Ранее</span><span>Изменение</span></div>;
}

function Statement({ current: r, previous: p, inspect }: Comparison & {inspect: (date:string) => void}) {
  const lines = [
    ["sales","Продажи",1], ["refunds","Возвраты",-1], ["revenue","Выручка",0],
    ["cogs","Себестоимость проданного",-1], ["write_offs","Списания",-1],
    ["gross","Валовая прибыль",0], ["payroll","Зарплата",-1],
    ["operating_expenses","Прочие расходы",-1], ["operating_profit","Операционная прибыль",0],
    ["taxes","Налоги и взносы",-1], ["profit","Прибыль после налогов",0],
  ] as const;
  const format = (value: string, sign: number) => rub(Number(value)*(sign || 1) || 0);
  return <section className="card fin-detail">
    <h2>Прибыли и убытки</h2>
    <Header />
    {lines.map(([key,label,sign]) => {
      const rows = r.groups[key];
      const row = <div className={"fin-row" + (!sign ? " fin-total" : "")}>
        <span>{rows?.length ? <Icon name="chevronRight" size={15} /> : null}{label}</span>
        <b>{format(r[key],sign)}</b><span>{format(p[key],sign)}</span>
        <Delta now={+r[key]} before={+p[key]} expense={sign < 0}/>
      </div>;
      return rows?.length ? <details key={key}><summary>{row}</summary>
        <div className="fin-rows">{rows.map(({label,amount,entries}) => {
          const group = <><span>{label}</span><b>{format(amount,sign)}</b></>;
          return entries?.length ? <details key={label}>
            <summary>{group}</summary>
            {entries.map((entry,i) => <div key={i} className="fin-entry">
              <span>{day(entry.date, true)} · {entry.title}</span>
              <b>{format(entry.amount,sign)}</b>
              {key === "sales" && r.from !== r.to &&
                <button onClick={() => inspect(entry.date)}>Чеки за день</button>}
            </div>)}
          </details> : <div key={label}>{group}</div>;
        })}</div>
      </details> : <div key={key}>{row}</div>;
    })}
    <div className="fin-row"><span>Рентабельность</span>
      <b>{r.profit_margin == null ? "—" : number(r.profit_margin) + "%"}</b>
      <span>{p.profit_margin == null ? "—" : number(p.profit_margin) + "%"}</span>
      <Delta now={r.profit_margin} before={p.profit_margin} points /></div>
    {r.from !== r.to && <p className="muted sm">Для расшифровки себестоимости по чекам выберите один день.</p>}
    <p className="muted sm">Учитываются только внесённые расходы и налоги. Зарплата отражена по начислениям за смены.</p>
    <h2>Поступления до возвратов</h2>
    <div className="fin-rows">
      {([["cash","Наличные"], ["card","Карта на месте"], ["online","Онлайн"]] as const).map(([key,label]) =>
        <div key={key}><span>{label}</span><b>{rub(r[key])}</b></div>)}
    </div>
    <p className="muted sm">Скидки бонусами на {rub(r.bonuses_spent)} уже вычтены из продаж.
      Закупки на {rub(r.purchases)} показаны справочно. В прибыль входит себестоимость проданного.</p>
    <p className="muted sm">Валовая маржинальность {+r.revenue > 0 && r.cost_coverage > 0 ? number(r.margin) + "%" : "—"}.
      Себестоимость рассчитана для {number(r.cost_coverage)}% товарооборота.</p>
  </section>;
}

export default function Overview({ initialMonth, analysis, report, showReport }: { initialMonth: string; analysis: boolean; report: boolean; showReport: () => void }) {
  const [query,setQuery] = useState(() => {
    if (!initialMonth) return "period=month";
    const [year,month] = initialMonth.split("-").map(Number);
    return `period=custom&from=${initialMonth}-01&to=${initialMonth}-${new Date(year,month,0).getDate()}`;
  });
  const [custom,setCustom] = useState(!!initialMonth);
  const [result,setResult] = useState<Comparison | Analysis>();
  const [error,setError] = useState("");
  const [attempt,retry] = useState(0);
  const [from,setFrom] = useState("");
  const [to,setTo] = useState("");
  const [today,setToday] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    setResult(undefined);
    api<Comparison | Analysis>("/finance/payroll/overview/?" + query + (analysis ? "&analysis=1" : ""), {signal:controller.signal}).then(data => {
      if (controller.signal.aborted) return;
      setResult(data);
      setToday(data.today);
      setFrom(data.current.from);
      setTo(data.current.to);
    }).catch(e => {
      if (!controller.signal.aborted) setError(e instanceof ApiError && e.status === 400
        ? e.message : "Не удалось загрузить финансовый отчёт.");
    });
    return () => controller.abort();
  },[query,attempt,analysis]);
  const r = result?.current;
  function inspect(date: string) {
    setCustom(true);
    setFrom(date);
    setTo(date);
    setQuery(`period=custom&from=${date}&to=${date}`);
  }
  return <div className="fin">
    <div className="fin-presets">
      {presets.map(([key,label]) => <button key={key} aria-pressed={!custom && query === "period="+key}
        onClick={() => {setCustom(false);setQuery("period="+key);}}>{label}</button>)}
      <button aria-pressed={custom} onClick={() => setCustom(true)}>Свой период</button>
    </div>
    {custom && <form onSubmit={e => {e.preventDefault();setQuery(`period=custom&from=${from}&to=${to}`);}}>
      <label>С <input type="date" value={from} required max={to || today} onChange={e => setFrom(e.target.value)} /></label>
      <label>По <input type="date" value={to} required min={from} max={today} onChange={e => setTo(e.target.value)} /></label>
      <button className="navlink active">Применить</button>
    </form>}
    {error ? <p role="alert">{error} <button className="navlink" onClick={() => retry(n => n+1)}>Повторить</button></p>
      : !result || !r || analysis !== ("menu" in r) ? <p role="status">Считаем показатели…</p> : <>
        <div className="fin-dates"><strong>{dates(r)}</strong><span>Сравнение с периодом {dates(result.previous)}</span></div>
        {(r.is_estimate || result.previous.is_estimate) && <aside className="card note-warn">
          {r.is_estimate && <><b>Прибыль рассчитана приблизительно. </b>
            {r.cost_missing_lines > 0 && `Позиций без себестоимости — ${r.cost_missing_lines}. Проверьте техкарты и цены закупки. `}
            {r.cost_estimated_lines > 0 && `Позиций с восстановленной себестоимостью — ${r.cost_estimated_lines}. Использованы цены на дату операции и техкарты на момент восстановления. `}
            {r.write_offs_unpriced > 0 && `Не учтены строки списаний без цены (${r.write_offs_unpriced}). `}</>}
          {result.previous.is_estimate && "За период сравнения прибыль приблизительная."}
        </aside>}
        {isAnalysis(result) ? <Profitability key={r.from+r.to} {...result}/> :
          report ? <Statement {...result} inspect={inspect}/> : <Summary {...result} showReport={showReport}/>}
      </>}
  </div>;
}
