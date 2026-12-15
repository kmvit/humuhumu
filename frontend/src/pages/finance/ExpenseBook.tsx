import { useEffect, useState } from "react";
import { del, get, getFile, patch, post } from "../../api";
import type { Expense, ExpenseCategory, Expenses } from "../../types";
import { useToast } from "../../components/ui/Toast";
import Icon from "../../components/Icon";
import { base, categories, CategoryForm, categoryName, errorMessage, ExpenseForm,
  frequencies, kinds, rub, shortDate } from "./ExpenseForms";
import "./expenses.css";

type Editor = {type:"category"; item?:ExpenseCategory} | {type:"expense"; item?:Expense};
type Snapshot = Record<string,string | number | null>;
type Change = {id:number; actor:string; action:string; changed_at:string; expense_id:number;
  before:Snapshot|null; after:Snapshot|null};
const actions:Record<string,string> = {create:"Создан",update:"Изменён",delete:"Удалён",schedule:"Запланирован",document:"Изменён документ"};
const labels: Record<string,string> = {date:"Дата",category:"Статья",amount:"Сумма",account:"Счёт",
  status:"Статус",paid_on:"Оплата",counterparty:"Контрагент",kind:"Тип",document:"Документ",comment:"Комментарий",rule:"Повторение"};
const tabs = {rows:"Операции",cats:"Статьи и лимиты",rules:"Повторения",history:"История"};

function History({id,clear}:{id?:number;clear:()=>void}) {
  const [page,setPage] = useState(0);
  const [result,setResult] = useState<{rows:Change[];more:boolean}>();
  const [error,setError] = useState("");
  useEffect(()=>{
    let active=true;
    setResult(undefined);setError("");
    get<{rows:Change[];more:boolean}>(base+"history/?offset="+page*50+(id?"&expense="+id:""))
      .then(r=>{if(active)setResult(r);}).catch(e=>{if(active)setError(errorMessage(e));});
    return ()=>{active=false;};
  },[page,id]);
  const value = (k:string,v:Snapshot[string]) => !v ? "—" : k==="amount" ? rub(v) :
    k==="date" || k==="paid_on" ? shortDate(String(v)) : v;
  return <section className="card ex-log">
    <div className="ex-bar"><h2>{id ? "Расход №"+id : "История за всё время"}</h2>
      {id && <button className="btn sm ghost" onClick={clear}>Все расходы</button>}</div>
    {error || (!result ? "Загружаем…" : !result.rows.length && "Записей пока нет.")}
    {result?.rows.map(row=>{
      const fields = row.after || row.before || {};
      return <details key={row.id}>
        <summary><b>{actions[row.action]} · №{row.expense_id} · {fields.category} · {rub(fields.amount || 0)}</b>
          <small>{new Date(row.changed_at).toLocaleString("ru")} · {row.actor}</small></summary>
        {Object.keys(labels).filter(k => row.before && row.after
          ? row.before[k]!==row.after[k] || (k==="document" && row.action==="document") : !!fields[k])
          .map(k=><div key={k}>{labels[k]} · {row.before && row.after && <>{value(k,row.before[k])} → </>}
            {value(k,fields[k])}</div>)}
      </details>;
    })}
    <div className="ex-tools">
      {page>0 && <button className="btn sm ghost" onClick={()=>setPage(page-1)}>Новее</button>}
      {result?.more && <button className="btn sm ghost" onClick={()=>setPage(page+1)}>Старее</button>}
    </div>
  </section>;
}

export default function ExpenseBook({month}:{month:string}) {
  const toast = useToast();
  const [tab,setTab] = useState<keyof typeof tabs>("rows");
  const [state,setState] = useState<{data:Expenses;cats:ExpenseCategory[]}>();
  const [editor,setEditor] = useState<Editor>();
  const [error,setError] = useState("");
  const [refresh,setRefresh] = useState(0);
  const [busy,setBusy] = useState(false);
  const [history,setHistory] = useState<number>();
  const [search,setSearch] = useState("");
  const [status,setStatus] = useState("");
  const [kind,setKind] = useState("");
  const [category,setCategory] = useState("");
  useEffect(()=>{
    let active=true;
    setError("");
    Promise.all([get<Expenses>(base+"?month="+month),get<ExpenseCategory[]>(categories)])
      .then(([data,cats])=>{if(active)setState({data,cats});})
      .catch(e=>{if(active)setError(errorMessage(e));});
    return ()=>{active=false;};
  },[month,refresh]);
  const saved = (message:string) => {setEditor(undefined);toast(message,"ok");setRefresh(n=>n+1);};
  const run = async (work:()=>Promise<unknown>,message:string) => {
    if(busy)return;
    setBusy(true);
    try {await work();saved(message);} catch(e){toast(errorMessage(e),"bad");}
    finally {setBusy(false);}
  };
  async function download(row:Expense) {
    try {
      const blob=await getFile(base+row.id+"/document/");
      const link=document.createElement("a");
      link.download=row.document_name || "Чек";
      link.href=URL.createObjectURL(blob);
      link.click();
      window.setTimeout(()=>URL.revokeObjectURL(link.href),30000);
    }catch(e){toast(errorMessage(e),"bad");}
  }
  if(error)return <p role="alert">{error} <button className="btn sm ghost" onClick={()=>setRefresh(n=>n+1)}>Повторить</button></p>;
  if(!state)return <p role="status">Загружаем расходы…</p>;
  const {data,cats}=state;
  const parents = new Map(cats.map(c => [c.id,c.parent]));
  const matches = (row:Expense,id:number) => row.category===id || parents.get(row.category)===id;
  const rows = data.rows.filter(r=>(!status || (status==="plan")===r.planned) && (!kind || kind===r.kind)
    && (!category || matches(r,+category)) && [r.comment,r.category_name,r.counterparty,r.account]
      .join(" ").toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  // Считаем в копейках. В итог родителя входит каждая подстатья один раз.
  const totals = new Map<number,number>();
  for (const row of data.rows) {
    for (const id of [row.category,parents.get(row.category)]) {
      if (id) totals.set(id,(totals.get(id) || 0) + Math.round(+row.amount*100));
    }
  }
  const spent = (id:number) => (totals.get(id) || 0)/100;
  const exceeded = cats.filter(c=>c.monthly_limit && spent(c.id)>Number(c.monthly_limit));
  const canAdd=cats.some(c=>c.is_active);
  const pay = (r:Expense) => {
    if (!r.account) {
      setEditor({type:"expense",item:{...r,planned:false,paid_on:data.today}});
      return;
    }
    if(window.confirm(`Отметить оплату ${rub(r.amount)} со счёта «${r.account}» сегодня? Это запись в учёте, без отправки денег в банк.`))
      run(()=>patch(base+r.id+"/",{planned:false,paid_on:data.today}),"Оплата отмечена");
  };
  const badge = (r:Expense) => !r.planned ? "Оплачено" : r.date<data.today ? "Просрочено" :
    r.date===data.today ? "Сегодня" : "В плане";
  const ordered = cats.flatMap(c=>c.parent ? [] : [c,...cats.filter(s=>s.parent===c.id)]);
  return <div className="ex-book">
    <section className="card ex-overview">
      <div><small>Оплачено за месяц</small><strong>{rub(data.total)}</strong></div>
      <div><small>Осталось по плану</small><strong>{rub(data.planned_total)}</strong></div>
      <button className="btn" onClick={()=>setEditor(canAdd?{type:"expense"}:{type:"category"})}>
        <Icon name="plus" size={16}/>{canAdd?"Добавить расход":"Создать статью"}</button>
    </section>
    <div className="ex-tools">
      {(Object.keys(tabs) as (keyof typeof tabs)[]).map(key=><button key={key} aria-pressed={tab===key}
        className={"navlink"+(tab===key?" active":"")} onClick={()=>{setTab(key);setHistory(undefined);}}>
        {tabs[key]}{key==="rules" && data.rules.length>0 ? " · "+data.rules.length : ""}
      </button>)}
    </div>
    {tab==="rows" && <>
      {exceeded.length>0 && <div className="card note-warn ex-bar">
        <span>С учётом плана превышен лимит по статьям — {exceeded.map(c=>c.name).join(", ")}.</span>
        <button className="btn ghost sm" onClick={()=>setTab("cats")}>К лимитам</button>
      </div>}
      {data.upcoming.length>0 && <details className="card ex-due" open>
        <summary>Просроченные платежи и план на 7 дней · {data.upcoming.length}</summary>
        {data.upcoming.map(r=><div key={r.id} className="ex-bar">
          <div><b>{[r.category_name,r.counterparty].filter(Boolean).join(" · ")}</b>
            <small className={r.date<data.today?"fin-bad":""}>{badge(r)} · {shortDate(r.date)}</small></div>
          <div className="ex-tools"><b>{rub(r.amount)}</b>
            <button className="btn sm ghost" disabled={busy} onClick={()=>pay(r)}>Отметить оплату</button></div>
        </div>)}
      </details>}
      <section className="card">
        <div className="ex-filters">
          <input type="search" aria-label="Поиск расходов" className="input sm" placeholder="Поиск по расходам" value={search} onChange={e=>setSearch(e.target.value)}/>
          <select className="input sm" aria-label="Статья" value={category} onChange={e=>setCategory(e.target.value)}>
            <option value="">Все статьи</option>
            {ordered.map(c=><option key={c.id} value={c.id}>{categoryName(c,cats)}</option>)}
          </select>
          <select className="input sm" aria-label="Оплата" value={status} onChange={e=>setStatus(e.target.value)}>
            <option value="">Все статусы</option><option value="paid">Оплачено</option><option value="plan">В плане</option>
          </select>
          <select className="input sm" aria-label="Тип расхода" value={kind} onChange={e=>setKind(e.target.value)}>
            <option value="">Все типы</option>{Object.entries(kinds).map(([k,v])=><option key={k} value={k}>{v}</option>)}
          </select>
        </div>
        <div className="ex-bar"><small>Операций · {rows.length}</small><b>Всего {rub(rows.reduce((sum,r)=>sum+Number(r.amount),0))}</b></div>
        {!rows.length && <p className="muted">{data.rows.length?"Нет расходов по этим условиям.":
          canAdd?"В этом месяце расходов пока нет.":"Сначала создайте статью, например «Аренда»."}</p>}
        {rows.map(r=><article className="ex-item" key={r.id}>
          <div>
            <b>{r.category_name}</b>
            <small>{[shortDate(r.date),r.counterparty,r.account,r.kind!=="unknown" && kinds[r.kind],r.rule && "Повторение"].filter(Boolean).join(" · ")}</small>
            {r.comment && <div>{r.comment}</div>}
          </div>
          <div className="ex-value"><b>{rub(r.amount)}</b>
            <small className={!r.planned?"fin-good":r.date<data.today?"fin-bad":""}>{badge(r)}
              {!r.planned && r.paid_on && r.date!==r.paid_on && " "+shortDate(r.paid_on)}</small></div>
          <div className="ex-tools">
            {r.planned && <button className="btn ghost sm" disabled={busy} onClick={()=>pay(r)}>Отметить оплату</button>}
            {r.document_name && <button className="ex-link" title={r.document_name} onClick={()=>download(r)}>Скачать документ</button>}
            <button className="ex-link" onClick={()=>setEditor({type:"expense",item:r})}>Изменить</button>
            <button className="ex-link" onClick={()=>{setHistory(r.id);setTab("history");}}>История</button>
            <button className="icon-btn" aria-label="Удалить расход" disabled={busy} onClick={()=>{
              if(window.confirm(`Удалить расход «${r.category_name}» на ${rub(r.amount)}${r.document_name?" вместе с документом":""}?`))
                run(()=>del(base+r.id+"/"),"Расход удалён");
            }}><Icon name="trash" size={16}/></button>
          </div>
        </article>)}
      </section>
    </>}
    {tab==="cats" && <section className="card">
      <div className="ex-bar"><h2>Статьи и лимиты</h2>
        <button className="btn sm" onClick={()=>setEditor({type:"category"})}>Новая статья</button></div>
      <p className="muted sm">В лимит входят оплаченные и запланированные расходы за выбранный месяц.</p>
      {ordered.map(c=>{
        const total=spent(c.id), limit=Number(c.monthly_limit);
        return <div key={c.id} className={"ex-bar ex-category"+(c.parent?" ex-sub":"")}>
          <div><b>{c.name}</b>
            <small>{[!c.is_active && "В архиве",c.is_tax && "Налоги",rub(total)+(limit?" из "+rub(limit):" · без лимита")].filter(Boolean).join(" · ")}</small>
            {!!limit && <progress aria-label={c.name} value={Math.min(total,limit)} max={limit}/>}
            {!!limit && total>limit && <small className="fin-bad">Превышение на {rub(total-limit)}</small>}
          </div>
          <div className="ex-tools"><button className="ex-link" onClick={()=>setEditor({type:"category",item:c})}>Изменить</button>
            <button className="ex-link" disabled={busy} onClick={()=>run(()=>patch(categories+c.id+"/",{is_active:!c.is_active}),
              c.is_active?"Статья в архиве":"Статья восстановлена")}>{c.is_active?"В архив":"Вернуть"}</button></div>
        </div>;
      })}
    </section>}
    {tab==="rules" && <section className="card"><h2>Регулярные платежи</h2>
      <p className="muted sm">Выберите повторение при добавлении расхода. План формируется до конца следующего месяца, без автоматической оплаты.</p>
      {!data.rules.length && <p>Активных повторений пока нет.</p>}
      {data.rules.map(rule=><div key={rule.id} className="ex-bar ex-category">
        <div><b>{rule.category_name} · {rub(rule.amount)}</b>
          <small>{frequencies[rule.frequency]} с {shortDate(rule.start)} · {rule.counterparty || rule.comment}</small>
          <small>Следующий платёж вне плана — {shortDate(rule.next_date)}</small></div>
        <button className="btn sm ghost" disabled={busy} onClick={()=>{
          if(window.confirm("Остановить повторение? Уже созданные платежи останутся в плане."))
            run(()=>post(base+"rules/"+rule.id+"/stop/",{}),"Повторение остановлено");
        }}>Остановить</button>
      </div>)}
    </section>}
    {tab==="history" && <History key={history || 0} id={history} clear={()=>setHistory(undefined)}/>}
    {editor?.type==="category" && <CategoryForm cats={cats} item={editor.item} close={()=>setEditor(undefined)} saved={saved}/>}
    {editor?.type==="expense" && <ExpenseForm cats={ordered} data={data} item={editor.item} close={()=>setEditor(undefined)} saved={saved}/>}
  </div>;
}
