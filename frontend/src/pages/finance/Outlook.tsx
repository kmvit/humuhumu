import { useEffect, useState } from "react";
import { get, post } from "../../api";
import { useToast } from "../../components/ui/Toast";
import { Editor, errorMessage, rub, shortDate } from "./ExpenseForms";
import "./outlook.css";

const goals = {revenue:"Выручка",profit:"Прибыль",expenses:"Прочие расходы",food:"Food Cost",labor:"Labor Cost"};
const links = {expenses:"Расходы",payroll:"Ведомость",analysis:"Аналитика"};
const reasons = {
  history:"Для прогноза нужны минимум семь завершённых дней с первой продажи, продажи хотя бы в три дня и положительная выручка.",
  payroll:"Для прогноза прибыли задайте план зарплаты в календаре или заполните данные смен за последние 28 дней.",
  cost:"Для прогноза прибыли не хватает себестоимости, цен списаний или детализации продаж за месяц и предыдущие 28 дней.",
};
const impact = {fixed:"Расход прошлого месяца",weekday:"Зарплата по дням недели",budget:"Сверх лимита",portion:"Удорожание",loss:"Отрицательный вклад",plan:"Отклонение от плана",food:"Сверх цели",labor:"Сверх цели"};
type Key = keyof typeof goals;
type Target = Partial<Record<Key,string|null>>;
type Day = {date:string;revenue:string};
type Projection = {
  days:Day[]; sample:number; reason:keyof typeof reasons|null; estimated:boolean; wage_plan:boolean;
  revenue:string|null; profit:string|null; expenses:string|null; planned:string; products:string|null; payroll:string|null;
};
type Period = {
  month:string; today:string; end:string; target:Target;
  actual:({revenue:string;profit:string;expenses:string;food:number|null;labor:number|null;days:Day[];is_estimate:boolean})|null;
  projection:Projection|null;
  budgets:{name:string;amount:string;limit:string}[];
  recommendations:{kind:keyof typeof impact; label:string; amount:string; evidence:string; action:string; section:keyof typeof links}[];
};
const keys=Object.keys(goals) as Key[];
const ratio=(k:Key)=>k==="food" || k==="labor";
const display=(key:Key,n?:string|number|null)=>n==null?"—":ratio(key)?Number(n).toLocaleString("ru")+"%":rub(n);

function Trajectory({data}:{data:Period}) {
  const {actual,projection:p,target}=data;
  const [picked,pick]=useState((actual?.days.length || 1)-1);
  if(!actual)return null;
  let total=0;
  const past=[0,...actual.days.map(d=>total+=Math.round(+d.revenue*100))];
  const future=p?.revenue==null?[]:[total,...p.days.map(d=>total+=Math.round(+d.revenue*100))];
  const days=Number(data.end.slice(-2));
  const goal=Math.round(Number(target.revenue || 0)*100);
  const ceiling=Math.max(...past,...future,goal,1);
  const bottom=Math.min(...past,0);
  const y=(value:number)=>156-144*(value-bottom)/(ceiling-bottom);
  const x=(n:number)=>680*n/days;
  const today=actual.days.length;
  const split=future.length ? today-0.5 : today;
  const path=(values:number[],start:number)=>values.map((v,i)=>
    (i?"L":"M")+x(i===0?start:Math.min(start+i,split))+","+y(v)).join(" ");
  const predicted=future.map((v,i)=>(i?"L":"M")+x(i?today+i-1:split)+","+y(v)).join(" ");
  const predictionIndex=picked-today+1;
  const selected=actual.days[picked] || p?.days[predictionIndex];
  const indexLimit=future.length?days:today;
  const marker=picked+1===today?split:picked+1;
  const projected=predictionIndex>=0 && future.length>0;
  return <section className="card ol-chart">
    <div className="ex-bar">
      <h2>Выручка с начала месяца</h2>
      <div className="ol-key"><span>Факт</span>{!!future.length && <span>Прогноз</span>}
        {goal>0 && <span className="ol-goal">План {rub(goal/100)}</span>}</div>
    </div>
    <div className="ol-plot">
      <svg viewBox="0 0 680 166" preserveAspectRatio="none" aria-hidden="true">
        {[0,0.5,1].map(f=><path key={f} d={`M0 ${y(ceiling*f)} H680`} stroke="var(--border)"/>)}
        {goal>0 && <path d={`M0 ${y(goal)} H680`} stroke="var(--muted)" strokeDasharray="3 4"/>}
        <path d={path(past,0)+` L${x(split)},${y(0)} L0,${y(0)} Z`} fill="var(--brand-soft)"/>
        <path d={path(past,0)} stroke="var(--brand)" fill="none" strokeWidth="3" vectorEffect="non-scaling-stroke"/>
        <path d={predicted} stroke="var(--success)" strokeWidth="3" strokeDasharray="6 4" fill="none" vectorEffect="non-scaling-stroke"/>
        <path d={`M${x(marker)} 0V166`} stroke="var(--muted)" strokeDasharray="3 3"/>
      </svg>
      <i style={{left:marker/days*100+"%",top:y(past[picked+1]??future[predictionIndex+1])/166*100+"%"}}/>
      <input type="range" min={0} max={indexLimit-1} value={picked} aria-label="День прогноза" aria-valuetext={selected?.date}
        onChange={e=>pick(+e.target.value)} onPointerMove={e=>{
          if(e.pointerType!=="mouse")return;
          const box=e.currentTarget.getBoundingClientRect();
          pick(Math.min(indexLimit-1,Math.max(0,Math.round((e.clientX-box.left)*days/box.width)-1)));
        }}/>
    </div>
    <div className="ol-axis">{[1,7,14,21,days].map(n=><small style={{left:n/days*100+"%"}} key={n}>{n}</small>)}</div>
    {selected && <div className="ol-readout" aria-live="polite">
      <b>{shortDate(selected.date)}</b>
      <span>{actual.days[picked]?"Факт за день":"Ожидается за день"} · {rub(selected.revenue)}</span>
      <span>{projected?"К концу дня":"Накоплено"} · <b>{rub((projected?future[predictionIndex+1]:past[picked+1])/100)}</b></span>
    </div>}
  </section>;
}

export default function Outlook({month,navigate}:{month:string;navigate:(section:keyof typeof links)=>void}) {
  const [data,setData]=useState<Period>();
  const [error,setError]=useState("");
  const [editing,edit]=useState(false);
  const [version,update]=useState(0);
  const toast=useToast();
  const url="/finance/outlook/?month="+month;
  useEffect(()=>{
    let active=true;
    setError("");
    get<Period>(url).then(r=>{if(active)setData(r);}).catch(e=>{if(active)setError(errorMessage(e));});
    return ()=>{active=false;};
  },[url,version]);
  if(error)return <p role="alert">{error} <button className="btn sm ghost" onClick={()=>update(v=>v+1)}>Повторить</button></p>;
  if(!data)return <p role="status">Считаем показатели…</p>;
  const {projection:p,actual:a,target}=data;
  const configured=keys.some(k=>target[k]!=null);
  const remaining=target.revenue && a ? Math.max(0,+target.revenue-Number(a.revenue)):null;
  return <div className="ex-book ol">
    <div className="ex-bar">
      <h2>{p?"Прогноз на "+shortDate(data.end):a?"Итоги месяца":"Цели на месяц"}</h2>
      <button className="btn sm" onClick={()=>edit(true)}>{configured?"Изменить план":"Задать план"}</button>
    </div>
    {p && <section className="card ol-lead">
      {(["revenue","profit","expenses"] as const).map(key=><div key={key}>
        <small>{goals[key]}</small>
        <strong className={Number(p[key])<0?"fin-bad":""}>
          {key==="profit" && p.estimated && p.profit!==null?"≈ ":""}{display(key,p[key])}
        </strong>
        <small>Сейчас {display(key,a?.[key])}</small>
      </div>)}
    </section>}
    {p?.reason && <aside className="card note-warn">{reasons[p.reason]}</aside>}
    {(a?.is_estimate || p?.estimated) && <aside className="card note-warn">Часть себестоимости восстановлена или неизвестна. Прибыль и доли затрат могут быть неточными.</aside>}
    {a && <Trajectory key={version} data={data}/>}
    <section className="card ol-table">
      <h2>План и факт</h2>
      {!configured && <p className="muted sm">Задайте цели, чтобы увидеть отклонения в рублях и процентных пунктах.</p>}
      <div className="ol-row ol-header"><span>Показатель</span><span>План</span><span>Факт</span><span>Отклонение</span></div>
      {keys.map(key=>{
        const plan=target[key], fact=a?.[key];
        const diff=plan!=null && fact!=null?Math.round((Number(fact)-Number(plan))*100)/100:null;
        const good=key==="profit" || key==="revenue";
        return <div key={key} className="ol-row">
          <b>{goals[key]}</b><span data-label="План">{display(key,plan)}</span><b data-label="Факт">{display(key,fact)}</b>
          <span data-label="Отклонение" className={diff==null || !diff || p && !ratio(key)?"muted":(diff>0)===good?"fin-good":"fin-bad"}>
            {diff==null?"—":(diff>0?"+":"")+(ratio(key)?diff.toLocaleString("ru")+" п. п.":rub(diff))}
          </span>
        </div>;
      })}
      {p && <small>Сравниваем текущий факт с планом на полный месяц. Для долей затрат план задаёт верхнюю границу.</small>}
      {p && remaining!==null && remaining>0 && <p>До плана выручки осталось <b>{rub(remaining)}</b>. В среднем нужно ещё {rub(remaining/(+data.end.slice(-2)-Number(data.today.slice(-2))+1))} в день, включая сегодня.</p>}
      {p && <details>
        <summary>Как рассчитан прогноз</summary>
        <p>Берём до 28 завершённых дней, начиная с первой продажи в этом окне. Сейчас в расчёте {p.sample} дн. Для каждой даты используем среднюю выручку того же дня недели с учётом нулевых дней. Сегодня добавляем только остаток до среднего.</p>
        <p>Затраты на продукты и списания растут пропорционально ожидаемой выручке. Зарплата — {p.wage_plan?"по плану из календаря, не ниже начислений":"по начислениям и средним для каждого дня недели"}. Расходы из плана ({rub(p.planned)}) уже учтены. Для будущих переменных расходов берём большее из запланированной суммы и оценки по доле в выручке. Другие будущие расходы учитываем только по внесённым операциям.</p>
        {p.products!==null && <p>Продукты и списания · {rub(p.products)}. Зарплата · {rub(p.payroll!)}. Прочие расходы включают внесённые налоги.</p>}
        <p>Прогноз не учитывает будущие изменения цен, праздники и разовые события. Ожидаемые поступления из календаря не прибавляются к продажам.</p>
      </details>}
    </section>
    {a && <section className="card ol-alerts">
      <h2>Что проверить · {data.recommendations.length}</h2>
      {data.recommendations.length>0 ? <small>Суммы могут пересекаться. Не складывайте их между собой.</small> :
        <p className="muted">По доступным данным отклонений не найдено.</p>}
      {data.recommendations.map((item,i)=><article key={i}>
        <div><small>{impact[item.kind]}</small><b>{item.label}</b></div>
        <strong>{rub(item.amount)}</strong>
        <div>{item.evidence} {item.action}</div>
        <button className="ex-link" onClick={()=>navigate(item.section)}>{links[item.section]} →</button>
      </article>)}
    </section>}
    {!!data.budgets.length && <details className="card ol-budgets">
      <summary>Лимиты статей · {data.budgets.length}</summary>
      <small>Включены оплаченные и запланированные расходы. В основных статьях учтены подстатьи. Используются текущие лимиты.</small>
      {data.budgets.map(b=><div className="ex-bar" key={b.name}><span>{b.name}</span>
        <b className={+b.amount>+b.limit?"fin-bad":""}>{rub(b.amount)} из {rub(b.limit)}</b></div>)}
    </details>}
    {editing && <Editor title="План на месяц" action="Сохранить" close={()=>edit(false)} submit={async form=>{
      await post(url,Object.fromEntries(keys.map(k=>[k,form.get(k)||null])));
      edit(false);update(v=>v+1);toast("План сохранён","ok");
    }}>
      {keys.map(key=><label key={key} className={key==="expenses"?"ex-wide":""}>{goals[key]}, {ratio(key)?"%":"₽"}
        <input className="input" type="number" step="0.01" min={key==="profit"?undefined:0}
          max={ratio(key)?100:999999999999.99} name={key} defaultValue={target[key]??""} placeholder="Без цели"/>
      </label>)}
      <small className="ex-wide">Прочие расходы включают налоги. Food Cost включает списания, Labor Cost — начисленную зарплату. Оставьте поле пустым, чтобы снять цель.</small>
    </Editor>}
  </div>;
}
