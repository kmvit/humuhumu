import { useState } from "react";
import type { ProfitReport } from "../../types";
import Icon from "../../components/Icon";
import { rub } from "./ExpenseForms";
import "./profitability.css";

type Ratios = {food:number|null; labor:number|null; prime:number|null; food_amount:string; prime_amount:string};
const metrics = {revenue:"Выручка",contribution:"Вклад",qty:"Количество"};
const groups = {dishes:"Блюда",categories:"Категории",channels:"Каналы продаж"};
type Metric = keyof typeof metrics;
type Group = keyof typeof groups;
type Row = {
  id:number|string; name:string; category:string; qty:number; revenue:string; sales:string;
  refunds:string; bonuses:string; cogs:string|null; contribution:string|null; margin:number|null;
  missing:number; estimated:boolean; variants:Row[];
  abc?:Partial<Record<Metric,{grade:string;share:number}>>;
};
type Economics = {fixed:string;variable:string;unclassified:string;break_even:string|null;
  hours:string|null; payroll_hour:string|null; revenue_hour:string|null};
type Period = ProfitReport & {ratios:Ratios};
export type Analysis = {
  today:string;
  current:Period & {menu:Record<Group,Row[]> & {delivery_fees:string;unallocated:string}; economics:Economics};
  previous:Period;
};
const fmt=(n:number)=>n.toLocaleString("ru",{maximumFractionDigits:1});
const pct=(n:number|null)=>n===null?"—":fmt(n)+"%";
const amount=(v:string|null)=>v===null?"—":rub(v);
const change=(a:number|null,b:number|null)=>{
  if(a===null || b===null)return "Нет сравнения";
  const diff=Math.round((a-b)*10)/10;
  return diff===0?"Без изменений":(diff>0?"+":"")+fmt(diff)+" п. п.";
};

function Indicators({current:r,previous:p}:Analysis) {
  const ratios = [
    ["food","Food Cost","Продукты и списания",r.ratios.food_amount],
    ["labor","Labor Cost","Начисленная зарплата",r.payroll],
    ["prime","Prime Cost","Продукты и зарплата",r.ratios.prime_amount],
  ] as const;
  const econ=r.economics;
  const missing=r.cost_missing_lines>0 || r.write_offs_unpriced>0;
  return <>
    <section className="card pa-cost">
      <h2>Доля затрат в выручке</h2>
      <div className="pa-indicators">
        {ratios.map(([k,title,label,value])=><div key={k}>
          <b>{title}</b>
          <div><strong>{k!=="labor" && r.is_estimate && r.ratios[k]!==null?"≈ ":""}{pct(r.ratios[k])}</strong>
            <small>{change(r.ratios[k],p.ratios[k])}</small></div>
          <span>{label}</span><b>{missing && k!=="labor"?"Нет полной суммы":rub(value)}</b>
        </div>)}
      </div>
      {r.ratios.prime!==null && <div className="pa-strip" aria-hidden>
        <i style={{width:Math.max(0,r.ratios.food || 0)+"%"}}/>
        <i style={{width:Math.max(0,r.ratios.labor || 0)+"%"}}/>
      </div>}
      <small>{+r.revenue<=0?"При нулевой или отрицательной выручке доли не рассчитываются.":
        missing?"Доли продуктов и основных затрат появятся при полной себестоимости и оценке списаний.":
        "Prime Cost объединяет затраты на продукты и персонал. Изменения показаны в процентных пунктах."}</small>
    </section>
    <div className="pa-pair">
      <section className="card">
        <h2>Точка безубыточности</h2>
        {econ.break_even!==null ? <>
          <strong className="pa-number">{rub(econ.break_even)}</strong>
          <p className={+r.revenue>=+econ.break_even?"fin-good":"fin-bad"}>
            {+r.revenue===+econ.break_even ? "Выручка равна порогу" :
              (+r.revenue>+econ.break_even?"Выручка выше порога на ":"До порога не хватает ")+rub(Math.abs(+r.revenue - +econ.break_even))}</p>
        </> : <p className="muted">{+econ.unclassified>0
          ? "Укажите тип расходов на "+rub(econ.unclassified)+" в разделе «Расходы»."
          : r.is_estimate?"Для расчёта нужна подтверждённая себестоимость и цены списаний.":
            "Для расчёта выручка должна превышать переменные затраты."}</p>}
        <details><summary>Как считается порог</summary><small>Оценка для выбранного периода при неизменной структуре продаж.
          Постоянные расходы вместе с зарплатой ({rub(econ.fixed)}) делим на долю выручки, оставшуюся после переменных затрат.
          В переменные ({rub(econ.variable)}) входят себестоимость, списания и расходы с этим типом.</small></details>
      </section>
      <section className="card">
        <h2>Списания, скидки и возвраты</h2>
        <div className="pa-info"><span>Списано со склада</span><b>{rub(r.write_offs)}</b></div>
        <div className="pa-info"><span>Скидки за бонусы</span><b>{rub(r.bonuses_spent)}</b></div>
        <div className="pa-info"><span>Возвращено гостям</span><b>{rub(r.refunds)}</b></div>
        <details><summary>Причины списаний</summary>
          {r.write_offs_by_reason.map(x=><div className="pa-info" key={x.reason}><span>{x.reason}</span><b>{rub(x.amount)}</b></div>)}
          {!r.write_offs_by_reason.length && <small>Списаний с известной стоимостью нет.</small>}
          {r.write_offs_unpriced>0 && <small>Без цены · {r.write_offs_unpriced}</small>}
        </details>
      </section>
    </div>
    {econ.hours!==null && +econ.hours>0 && <div className="card pa-hours">
      <span>Человеко-часы <b>{fmt(+econ.hours)}</b></span>
      <span>Выручка за час <b>{amount(econ.revenue_hour)}</b></span>
      <span>Зарплата за час <b>{amount(econ.payroll_hour)}</b></span>
    </div>}
  </>;
}

function Figures({row:r}:{row:Row}) {
  return <>
    <span data-label="Продано">{fmt(r.qty)} шт.</span>
    <span data-label="Выручка">{rub(r.revenue)}</span>
    <span data-label="Продукты">{amount(r.cogs)}</span>
    <b data-label="Вклад" className={r.contribution!==null && +r.contribution<0?"fin-bad":""}>{amount(r.contribution)}</b>
    <span data-label="Маржа">{pct(r.margin)}</span>
  </>;
}

function Details({row:r,metric,group}:{row:Row;metric:Metric;group:Group}) {
  const abc=r.abc?.[metric];
  return <details className="pa-line">
    <summary className="pa-row">
      <div className="pa-name"><Icon name="chevronRight" size={15}/>
        {group==="dishes" && <b className={"pa-grade pa-"+(abc?.grade||"none")}>{abc?.grade || "—"}</b>}
        <div><b>{r.name}</b><small>{r.category}{abc && " · "+pct(abc.share)}</small>
          {r.missing>0?<small className="fin-bad">Нет себестоимости</small>:r.estimated?<small>Оценка</small>:null}</div>
      </div>
      <Figures row={r}/>
    </summary>
    <div className="pa-more">
      <div className="pa-info"><span>Продажи после скидок</span><b>{rub(r.sales)}</b></div>
      <div className="pa-info"><span>Учтено бонусов</span><b>{rub(r.bonuses)}</b></div>
      <div className="pa-info"><span>Возвраты</span><b>{rub(r.refunds)}</b></div>
      {r.missing>0 && <small>Строк без полной себестоимости · {r.missing}. Вклад и маржу посчитать нельзя.</small>}
      {r.variants.map(v=><div className="pa-row" key={v.id}>
        <div>{v.name}{v.estimated?" · оценка":""}{v.missing?" · нет цены":""}</div><Figures row={v}/>
      </div>)}
    </div>
  </details>;
}

function Menu({current:{menu}}:Analysis) {
  const [group,setGroup]=useState<Group>("dishes");
  const [metric,setMetric]=useState<Metric>("revenue");
  const [grade,setGrade]=useState("");
  const [query,setQuery]=useState("");
  const [issues,setIssues]=useState("");
  const all=menu[group];
  const rows=all.filter(r=>(!grade || r.abc?.[metric]?.grade===grade) &&
    (!issues || (issues==="loss"?r.contribution!==null && +r.contribution<0:r.missing>0)) &&
    [r.name,r.category,...r.variants.map(v=>v.name)].join(" ").toLowerCase().includes(query.trim().toLowerCase()))
    .sort((a,b)=>Number(b[metric]??-Infinity)-Number(a[metric]??-Infinity));
  const positive=all.reduce((s,r)=>s+Math.max(0,Number(r[metric])),0);
  return <section className="card pa-menu">
    <div className="pa-top">
      <h2>Вклад в прибыль</h2>
      <div>{(Object.keys(groups) as Group[]).map(key=><button key={key} aria-pressed={key===group}
        onClick={()=>{setGroup(key);setQuery("");setGrade("");setIssues("");}}>{groups[key]}</button>)}</div>
    </div>
    <small>Вклад — выручка после бонусов и возвратов за вычетом продуктов. Общие списания, зарплата, доставка курьером и прочие расходы не распределены.</small>
    <div className="pa-filters">
      <input className="input sm" type="search" value={query} aria-label="Поиск в аналитике"
        placeholder={group==="dishes"?"Блюдо, вариант или категория":"Поиск"} onChange={e=>setQuery(e.target.value)}/>
      <select className="input sm" aria-label="Критерий анализа" value={metric} onChange={e=>{setMetric(e.target.value as Metric);setGrade("");}}>
        {(Object.keys(metrics) as Metric[]).map(key=><option key={key} value={key}>{group==="dishes"?"ABC · ":""}{metrics[key]}</option>)}
      </select>
      <select className="input sm" aria-label="Отбор позиций" value={issues} onChange={e=>{setIssues(e.target.value);setGrade("");}}>
        <option value="">Все позиции</option><option value="loss">Отрицательный вклад</option><option value="missing">Без себестоимости</option>
      </select>
    </div>
    {group==="dishes" && !!all.length && <>
      <div className="pa-classes">
        {["A","B","C"].map(g=>{
          const subset=all.filter(r=>r.abc?.[metric]?.grade===g);
          const share=positive?100*subset.reduce((s,r)=>s+Number(r[metric]),0)/positive:0;
          return <button key={g} aria-pressed={grade===g} disabled={!subset.length} onClick={()=>{
            setGrade(grade===g?"":g);setIssues("");
          }}>
            <b className={"pa-grade pa-"+g}>{g}</b><span>{subset.length} поз.</span><b>{fmt(share)}%</b>
          </button>;
        })}
      </div>
      <details><summary>Как читать ABC-анализ</summary>
        <small>Сортируем блюда по убыванию выбранного показателя. В A входят лидеры до достижения 80% суммы, в B — следующие до 95%, остальные в C. Позиции на границе завершают группу. Равные значения относятся к одному классу. Учитываются только положительные известные значения. Фильтры не меняют классы. Количество — продажи до возвратов.</small>
      </details>
    </>}
    <div className="pa-row pa-head"><span>{groups[group]} · {rows.length}</span>
      <span>Продано</span><span>Выручка</span><span>Продукты</span><span>Вклад</span><span>Маржа</span></div>
    {rows.map(row=><Details key={group+row.id} row={row} metric={metric} group={group}/>)}
    {!rows.length && <p className="muted">{all.length?"Нет позиций по выбранным условиям.":"За этот период операций нет."}</p>}
    {+menu.delivery_fees!==0 && <small>Плата за доставку {rub(menu.delivery_fees)} включена только в канал доставки.</small>}
    {+menu.unallocated!==0 && <small>Без привязки к блюдам · {rub(menu.unallocated)}</small>}
    <small>Скидки распределены пропорционально стоимости позиций с опциями. Названия и категории взяты из текущего меню.</small>
  </section>;
}

export default function Profitability(props:Analysis) {
  return <div className="pa"><Indicators {...props}/><Menu {...props}/></div>;
}
