import { useEffect, useState } from "react";
import { del, get, patch, post, put } from "../../api";
import { useToast } from "../../components/ui/Toast";
import type { ExpenseCategory } from "../../types";
import Icon from "../../components/Icon";
import { base as expenseUrl, categories, categoryName, Editor, errorMessage, rub, shortDate } from "./ExpenseForms";
import "./calendar.css";

const base = "/finance/calendar/";
const types = {expense:"Расход", repeat:"Повторение", supplier:"Поставщик", payroll:"Зарплата", income:"Поступление"};
type Event = {
  id:number|null; kind:keyof typeof types; title:string; due:string|null; amount:string;
  overdue:boolean; account?:string; note?:string; document_date?:string;
  period?:string; estimate?:string; accrued_due?:string;
};
type Day = {date:string; income:string; outgoing:string; balance:string; conservative:string; events:Event[]};
type Result = {first_gap:string|null; minimum:string; minimum_date:string; shortfall:string; closing:string};
type Calendar = {
  today:string; end:string; opening:string; pending:string; accounts:string[]; unassigned:boolean;
  income:string; outgoing:string; balance:Result; conservative:Result; days:Day[];
  undated:Event[]; late_income:Event[]; overdue_total:string; undated_total:string;
};
type Dialog = {mode:"expense"|"income"|"deadline"|"payroll"|"pay"; event?:Event};
type Navigate = (section:"expenses"|"money"|"payroll",date:string)=>void;
const local = (day:string) => new Date(day+"T12:00");
const title = (day:string) => local(day).toLocaleDateString("ru",{day:"numeric",month:"long"});
const weekdays = ["Пн","Вт","Ср","Чт","Пт","Сб","Вс"];
const compact = (s:string) => Number(s).toLocaleString("ru",{notation:"compact",maximumFractionDigits:1});

function PlanEditor({dialog,cal,date,close,done}:{
  dialog:Dialog; cal:Calendar; date:string; close:()=>void; done:(message:string,day:string)=>void;
}) {
  const {mode,event:e}=dialog;
  const [cats,setCats] = useState<ExpenseCategory[]>();
  const [error,setError] = useState("");
  const [requestId] = useState(()=>crypto.randomUUID());
  useEffect(()=>{
    if(mode==="expense")get<ExpenseCategory[]>(categories).then(setCats).catch(err=>setError(errorMessage(err)));
  },[mode]);
  const payroll = mode==="payroll" || e?.kind==="payroll";
  const initial = e?.due && e.due>=cal.today ? e.due : date;
  const captions = {expense:"Запланировать расход",income:e?"Изменить поступление":"Ожидаемое поступление",
    payroll:"План зарплаты",deadline:"Срок оплаты",pay:"Отметить оплату"};
  return <Editor title={captions[mode]} close={close} action={mode==="pay"?"Отметить":"Сохранить"}
    submit={async form=>{
      const day = String(form.get("date") || cal.today);
      const amount = form.get("amount");
      if(mode==="income"){
        const data={title:form.get("title"),date:day,amount};
        if(e)await put(base+e.id+"/",data);
        else await post(base,data);
      }else if(mode==="expense"){
        await post(expenseUrl,{date:day,amount,planned:true,category:Number(form.get("category")),
          account:form.get("account"),comment:form.get("comment")});
      }else if(mode==="pay" && e){
        const account=form.get("account");
        if(e.kind==="supplier")await post("/finance/money/",{kind:"supplier",request_id:requestId,
          date:day,bill:e.id,source:account,amount});
        else await patch(expenseUrl+e.id+"/",{account,planned:false,paid_on:day});
      }else{
        await post(base+"deadline/",payroll ? {kind:"payroll",period:String(form.get("period"))+"-01",
          date:day,estimate:amount || null} : {kind:e?.kind,id:e?.id,date:day});
      }
      done(mode==="pay"?"Оплата отражена в учёте":"План обновлён",day);
    }}>
    {e && mode!=="income" && <div className="ex-wide"><b>{e.title} · {rub(e.amount)}</b><small>{e.note}</small></div>}
    {mode==="income" && <label className="ex-wide">Назначение
      <input className="input" name="title" required maxLength={160} defaultValue={e?.title}
        placeholder="Например, оплата банкета"/></label>}
    {payroll && <label className="ex-wide">Месяц начисления
      <input className="input" type="month" name="period" required defaultValue={e?.period?.slice(0,7) || cal.today.slice(0,7)}
        readOnly={!!e}/></label>}
    {mode==="expense" && <label className="ex-wide">Статья расхода
      <select className="input" name="category" required defaultValue="">
        <option value="" disabled>Выберите статью</option>
        {cats?.filter(c=>c.is_active).map(c=><option value={c.id} key={c.id}>{categoryName(c,cats)}</option>)}
      </select>
      {error || (cats && !cats.some(c=>c.is_active) && "Сначала создайте статью в расходах.")}
    </label>}
    {mode!=="pay" && <label>{mode==="income"?"Дата поступления":"Оплатить до"}
      <input type="date" className="input" name="date" min={cal.today} max={cal.end} required defaultValue={initial}/></label>}
    {(payroll || mode==="income" || mode==="expense" || (mode==="pay" && e?.kind==="supplier")) &&
      <label>{payroll?"План за месяц, ₽":"Сумма, ₽"}
        <input type="number" name="amount" className="input" min="0.01" step="0.01" required={!payroll}
          max={mode==="pay"?e?.amount:undefined} defaultValue={payroll?e?.estimate:e?.amount}
          placeholder={payroll?"По начислениям":"0,00"}/></label>}
    {(mode==="pay" || mode==="expense") && <label className="ex-wide">Счёт списания
      <select className="input" required={mode==="pay"} name="account" defaultValue={e?.account || ""}>
        <option value="">{mode==="pay"?"Выберите счёт":"Указать позже"}</option>
        {cal.accounts.map(a=><option key={a}>{a}</option>)}
      </select></label>}
    {mode==="expense" && <label className="ex-wide">Комментарий<input className="input" name="comment" maxLength={200}/></label>}
    {payroll && <small className="ex-wide">Для месяца сохраняется один срок. В расчёт идёт большая из двух сумм — остаток плана после выплат или долг по начислениям. Для расчёта только по сменам оставьте поле суммы пустым.</small>}
    {mode==="income" && <small className="ex-wide">Только для прогноза. После фактического поступления уберите его из плана, чтобы не учесть деньги дважды.</small>}
    {mode==="pay" && <small className="ex-wide">Запишем оплату за сегодня, {shortDate(cal.today)}. Перевод через банк не выполняется.</small>}
  </Editor>;
}

function DateGrid({days,selected,select,scenario}:{
  days:Day[]; selected:string; select:(value:string)=>void; scenario:"balance"|"conservative";
}) {
  const months=Array.from(new Set(days.map(d=>d.date.slice(0,7))));
  const active=months.indexOf(selected.slice(0,7));
  const visible=days.length<=7 ? days : days.filter(d=>d.date.startsWith(months[active]));
  const move=(step:number)=>select(days.find(d=>d.date.startsWith(months[active+step]))!.date);
  const shift=(local(visible[0].date).getDay()+6)%7;
  return <section className="card pc-month">
    <div className="pc-heading">
      <button className="icon-btn" aria-label="Назад по календарю" disabled={active===0 || days.length<=7} onClick={()=>move(-1)}>
        <Icon name="chevronLeft" size={16}/></button>
      <h2>{days.length<=7 ? title(days[0].date)+" — "+title(days[days.length-1].date) :
        local(selected).toLocaleDateString("ru",{month:"long",year:"numeric"})}</h2>
      <button className="icon-btn" aria-label="Вперёд по календарю" disabled={active+1===months.length || days.length<=7}
        onClick={()=>move(1)}><Icon name="chevronRight" size={16}/></button>
    </div>
    <div className="pc-days">
      {weekdays.map(w=><span key={w}>{w}</span>)}
      {visible.map((d,i)=><button key={d.date} style={!i?{gridColumnStart:shift+1}:undefined}
        aria-pressed={selected===d.date} onClick={()=>select(d.date)}
        className={+d[scenario]<0?"pc-negative":""}
        aria-label={shortDate(d.date)+", остаток "+rub(d[scenario])+", операций "+d.events.length}>
        <b>{+d.date.slice(-2)}</b>
        <span>{compact(d[scenario])}</span>
        <div>{+d.outgoing>0 && <i/>}{scenario==="balance" && +d.income>0 && <i className="pc-in"/>}</div>
      </button>)}
    </div>
    <div className="pc-key"><span><i/> Платежи</span><span><i className="pc-in"/> Поступления</span>
      <span className="fin-bad">Дефицит</span></div>
    <small>Выберите дату, чтобы увидеть платежи и остаток на конец дня.</small>
  </section>;
}

export default function PaymentCalendar({navigate}:{navigate:Navigate}) {
  const [period,setPeriod]=useState(30);
  const [income,toggle]=useState(true);
  const [state,setState]=useState<Calendar>();
  const [error,setError]=useState("");
  const [version,reload]=useState(0);
  const [selected,select]=useState("");
  const [dialog,open]=useState<Dialog>();
  const toast=useToast();
  useEffect(()=>{
    let active=true;
    setError("");
    get<Calendar>(base+"?days="+period).then(cal=>{
      if(!active)return;
      setState(cal);
      select(s=>cal.days.some(d=>d.date===s)?s:cal.balance.first_gap ||
        cal.days.find(d=>d.events.length)?.date || cal.today);
    }).catch(e=>{if(active)setError(errorMessage(e));});
    return ()=>{active=false;};
  },[period,version]);
  const refresh=()=>reload(n=>n+1);
  useEffect(()=>{
    const update=()=>{if(!document.hidden)reload(n=>n+1);};
    document.addEventListener("visibilitychange",update);
    return ()=>document.removeEventListener("visibilitychange",update);
  },[]);
  const done=(message:string,day:string)=>{
    open(undefined);toast(message,"ok");select(day);refresh();
  };
  if(error)return <p role="alert">{error} <button className="btn sm ghost" onClick={refresh}>Повторить</button></p>;
  if(!state || state.days.length!==period)return <p role="status">Считаем план платежей…</p>;
  const cal=state;
  const scenario=income?"balance":"conservative";
  const result=cal[scenario];
  const day=cal.days.find(d=>d.date===selected) || cal.days[0];
  function showDay(value:string) {
    select(value);
    document.querySelector(".pc-grid")?.scrollIntoView({block:"nearest"});
  }
  const events=cal.days.flatMap(d=>d.events);
  const overdue=events.filter(e=>e.overdue);
  async function remove(e:Event){
    if(!window.confirm(e.kind==="income"?"Убрать поступление из прогноза? Остатки на счетах не изменятся.":"Убрать срок из календаря? Долг останется."))return;
    try {
      if(e.kind==="income")await del(base+e.id+"/");
      else await post(base+"deadline/",{kind:e.kind,period:e.period,id:e.id,date:null});
      refresh();
    }catch(err){toast(errorMessage(err),"bad");}
  }
  function entry(e:Event,i:number) {
    const incoming=e.kind==="income";
    const planned=e.kind==="expense" || e.kind==="supplier";
    return <article className="pc-event" key={e.kind+"-"+e.id+"-"+i}>
      <div><b>{e.title}</b><strong className={incoming?"fin-good":""}>{incoming?"+":"−"}{rub(e.amount)}</strong></div>
      <small>{[types[e.kind],e.account,e.note].filter(Boolean).join(" · ")}</small>
      {e.overdue && e.due && <small className="fin-bad">Срок прошёл {shortDate(e.due)}</small>}
      {incoming && !income && <small>Исключено из расчёта</small>}
      {e.kind==="repeat" && <small>По графику повторений. Запись появится в расходах ближе к дате.</small>}
      {e.kind==="payroll" && <small>Долг по сменам {rub(e.accrued_due || 0)}</small>}
      <div className="ex-tools">
        {planned && <button className="ex-link" onClick={()=>open({mode:"pay",event:e})}>Отметить оплату</button>}
        {e.kind==="payroll" && e.period && e.period<=cal.today && <button className="ex-link"
          onClick={()=>navigate("payroll",e.period!)}>В ведомость</button>}
        {e.kind!=="repeat" && <button className="ex-link" onClick={()=>open({mode:incoming?"income":"deadline",event:e})}>
          {incoming?"Изменить":e.due?"Перенести":"Назначить срок"}</button>}
        {e.due && (incoming || e.kind==="payroll" || e.kind==="supplier") &&
          <button className="ex-link" onClick={()=>remove(e)}>{incoming?"Убрать из плана":"Убрать срок"}</button>}
      </div>
    </article>;
  }
  return <div className="ex-book pc">
    <div className="pc-toolbar">
      <div className="ex-tools">{[7,30,90].map(n=><button className={"navlink"+(n===period?" active":"")}
        key={n} onClick={()=>{if(period!==n){select("");setPeriod(n);}}}>{n} дней</button>)}</div>
      <div className="ex-tools">
        <button className="btn sm ghost" onClick={()=>open({mode:"payroll"})}>Зарплата</button>
        <button className="btn sm ghost" onClick={()=>open({mode:"income"})}>+ Поступление</button>
        <button className="btn sm" onClick={()=>open({mode:"expense"})}>+ Расход</button>
      </div>
    </div>
    <div className="pc-toolbar">
      <strong>{shortDate(cal.today)} — {shortDate(cal.end)}</strong>
      <label><input type="checkbox" checked={income} onChange={e=>toggle(e.target.checked)}/> Учитывать ожидаемые поступления</label>
    </div>
    <section className="card pc-summary">
      <div><small>Доступно сейчас</small><b>{rub(cal.opening)}</b></div>
      <div><small>Поступления</small><b>{rub(income?cal.income:0)}</b></div>
      <div><small>К оплате</small><b>{rub(cal.outgoing)}</b></div>
      <div><small>Останется к {title(cal.end)}</small><b className={+result.closing<0?"fin-bad":"fin-good"}>{rub(result.closing)}</b></div>
    </section>
    <section className={"card pc-risk"+(result.first_gap?" note-warn":"")}>
      <div>{result.first_gap ? <>
        <b className="fin-bad">Первый кассовый разрыв — {title(result.first_gap)}</b>
        <small>Максимальная нехватка {rub(result.shortfall)} к {title(result.minimum_date)}.</small>
      </> : <><b className="fin-good">На платежи с датой денег хватает</b>
        <small>Минимальный остаток {rub(result.minimum)} на {title(result.minimum_date)}.</small></>}</div>
      <button className="btn ghost sm" onClick={()=>showDay(result.first_gap || result.minimum_date)}>Показать день</button>
    </section>
    {income && !result.first_gap && cal.conservative.first_gap &&
      <small>Если поступления задержатся, с {title(cal.conservative.first_gap)} возможен дефицит до {rub(cal.conservative.shortfall)}.</small>}
    {cal.unassigned && <small className="fin-bad">Есть операции без счёта или на сверке. Проверьте начальные остатки в разделе «Деньги».</small>}
    {(overdue.length>0 || cal.undated.length>0 || cal.late_income.length>0) && <section className="card pc-exceptions">
      {overdue.length>0 && <button className="ex-link" onClick={()=>showDay(cal.today)}>Просрочено на {rub(cal.overdue_total)} · учтено сегодня</button>}
      {!!cal.undated.length && <details><summary>Без срока · {rub(cal.undated_total)} вне прогноза</summary>{cal.undated.map(entry)}</details>}
      {!!cal.late_income.length && <details><summary>Задержанные поступления · {cal.late_income.length} — исключены из расчёта</summary>{cal.late_income.map(entry)}</details>}
    </section>}
    <div className="pc-grid">
      <DateGrid days={cal.days} scenario={scenario} selected={day.date} select={select}/>
      <section className="card pc-selected">
        <h2>{title(day.date)}</h2>
        <small>Остаток к концу дня</small>
        <strong className={+day[scenario]<0?"fin-bad":""}>{rub(day[scenario])}</strong>
        {day.events.length ? day.events.map(entry) : <p className="muted">На этот день платежей нет.</p>}
      </section>
    </div>
    <details className="card pc-agenda">
      <summary>Все операции периода · {events.length}</summary>
      {cal.days.filter(d=>d.events.length).map(d=><div key={d.date}>
        <h3>{shortDate(d.date)}</h3>{d.events.map(entry)}
      </div>)}
    </details>
    <small>Расчёт по всем доступным счетам на конец каждого дня. Эквайринг в пути ({rub(cal.pending)}) и будущие продажи автоматически не прибавляются. Укажите ожидаемые поступления вручную. Зарплата без срока показана за текущий и предыдущий месяцы. Для других месяцев задайте срок через «Зарплата».</small>
    {dialog && <PlanEditor dialog={dialog} date={day.date} cal={cal} close={()=>open(undefined)} done={done}/>}
  </div>;
}
