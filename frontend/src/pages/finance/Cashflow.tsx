import { useEffect, useState } from "react";
import { get, post } from "../../api";
import { useToast } from "../../components/ui/Toast";
import Icon from "../../components/Icon";
import { Editor, errorMessage, rub, shortDate } from "./ExpenseForms";
import "./cashflow.css";

const base = "/finance/money/";
const operations = {
  transfer:"Перевод", collection:"Инкассация", settlement:"Зачисление эквайринга",
  deposit:"Внесение владельца", withdrawal:"Изъятие владельца", adjustment:"Сверка остатка",
  supplier:"Оплата поставщику",
};
type Operation = keyof typeof operations;
const labels = {sale:"Оплата заказа", refund:"Возврат", expense:"Расход", payroll:"Зарплата", ...operations};
type Account = {name:string; opening:string; balance:string; type:"account" | "pending" | "unknown"};
type Entry = {id:number; date:string; kind:keyof typeof labels; label:string; source:string; destination:string;
  amount:string; actor:string; voided_by:string; comment:string};
type Book = {
  from:string; to:string; today:string; accounts:Account[]; rows:Entry[]; count:number;
  totals:Record<"opening"|"incoming"|"outgoing"|"closing"|"pending"|"available"|"adjustment"|"internal",string>;
};
type Bill = {id:number; date:string; due:string|null; supplier:string; amount:string; left:string; paid:string;
  receipt:number|null; comment:string};
type Receipt = {id:number; supplier:string; amount:string; date:string; incomplete:boolean};
type Suppliers = {bills:Bill[]; receipts:Receipt[]};
type Dialog = {mode:"account"} | {mode:"bill"} | {mode:"movement"; kind:Operation; account?:Account; bill?:Bill};
type Controls = {close:()=>void; saved:(message:string)=>void};

function Movement({book,dialog,close,saved}:Controls & {book:Book;dialog:Extract<Dialog,{mode:"movement"}>}) {
  const [kind,setKind] = useState(dialog.kind);
  const [requestId] = useState(()=>crypto.randomUUID());
  const cash = book.accounts.filter(a=>a.type==="account");
  const pending = book.accounts.filter(a=>a.type==="pending");
  const banks = cash.filter(a=>!["Касса","Сейф"].includes(a.name));
  const sources = kind==="settlement" ? pending : kind==="collection" ? cash.filter(a=>!banks.includes(a)) : cash;
  const targets = kind==="adjustment" ? [...cash,...pending] : kind==="settlement" || kind==="collection" ? banks : cash;
  const [from,setFrom] = useState(dialog.account?.name || "");
  const [to,setTo] = useState(dialog.account?.name || "");
  const hasSource = !["deposit","adjustment"].includes(kind);
  const hasTarget = !["withdrawal","supplier"].includes(kind);
  const source = hasSource ? sources.find(a=>a.name===from) || sources[0] : undefined;
  const options = targets.filter(a=>a!==source);
  const target = hasTarget ? options.find(a=>a.name===to) || options[0] : undefined;
  const [date,setDate] = useState(dialog.bill ? book.today : book.to);
  const adjustment = kind==="adjustment";
  const accountOptions = (list:Account[])=>list.map(a=><option value={a.name} key={a.name}>{a.name} · {rub(a.balance)}</option>);
  return <Editor close={close} title={dialog.bill?"Оплата поставщику":"Денежная операция"} action="Записать"
    submit={async form=>{
      await post(base,{kind, date:adjustment ? book.today : date, request_id:requestId,
        amount:form.get("amount"),comment:form.get("comment"),bill:dialog.bill?.id,
        source:source?.name,destination:target?.name});
      saved("Операция записана");
    }}>
    {dialog.bill ? <div className="ex-wide"><b>{dialog.bill.supplier} · №{dialog.bill.id}</b>
      <small>Осталось оплатить {rub(dialog.bill.left)}</small></div> :
      <label className="ex-wide">Операция<select className="input" value={kind} onChange={e=>{
        setKind(e.target.value as Operation);setFrom("");setTo("");
      }}>
        {Object.entries(operations).filter(([key])=>key!=="supplier" && (key!=="adjustment" || book.to===book.today))
          .map(([key,name])=><option key={key} value={key}>{name}</option>)}
      </select></label>}
    {source && <label className="ex-wide">Откуда<select className="input" value={source.name}
      onChange={e=>setFrom(e.target.value)}>{accountOptions(sources)}</select></label>}
    {target && <label className="ex-wide">{adjustment?"Счёт":"Куда"}<select className="input" value={target.name}
      onChange={e=>setTo(e.target.value)}>{accountOptions(options)}</select></label>}
    <label>{adjustment?"Фактический остаток, ₽":"Сумма, ₽"}
      <input key={kind+(source?.name || "")} className="input" name="amount" type="number" required step="0.01"
        min={adjustment?undefined:"0.01"} max={dialog.bill?.left} placeholder="0,00"
        defaultValue={dialog.bill?.left || (kind==="settlement" && source && +source.balance>0 ? source.balance : "")}/></label>
    <label>Дата<input type="date" className="input" required disabled={adjustment}
      min={dialog.bill?.date || book.from} max={dialog.bill ? book.today : book.to}
      value={adjustment?book.today:date} onChange={e=>setDate(e.target.value)}/></label>
    <label className="ex-wide">{adjustment?"Причина сверки":"Комментарий"}
      <input name="comment" className="input" maxLength={200} required={adjustment}/></label>
    {adjustment && <small className="ex-wide">Запишем разницу между учётным и фактическим остатком на сегодня. Прибыль не изменится.</small>}
    {kind==="settlement" && <small className="ex-wide">Укажите сумму до комиссии. Комиссию внесите отдельным расходом с банковского счёта.</small>}
    <small className="ex-wide">Операция меняет только учёт в «Падаче». Банковский перевод не выполняется.</small>
  </Editor>;
}

function NewBill({today,close,saved,receipts}:Controls & {today:string;receipts:Receipt[]}) {
  const [receipt,select] = useState<Receipt>();
  const [number,setNumber] = useState("");
  const [error,setError] = useState("");
  async function lookup() {
    try {
      const data = await get<Suppliers>(base+"suppliers/?receipt="+encodeURIComponent(number));
      if (!data.receipts.length) return setError("Приход не найден или уже привязан.");
      select(data.receipts[0]);setError("");
    } catch(e){setError(errorMessage(e));}
  }
  const list = receipt && !receipts.some(r=>r.id===receipt.id) ? [receipt,...receipts] : receipts;
  return <Editor title="Новый долг поставщику" action="Сохранить" close={close}
    submit={async form=>{
      await post(base+"bill/",{receipt:receipt?.id,supplier:form.get("supplier"),amount:form.get("amount"),
        date:form.get("date"),due:form.get("due") || null,comment:form.get("comment")});
      saved("Долг добавлен");
    }}>
    <label className="ex-wide">Приход на склад
      <select className="input" value={receipt?.id || ""} onChange={e=>{
        select(list.find(r=>r.id===+e.target.value));setError("");
      }}>
        <option value="">Без привязки</option>
        {list.map(r=><option key={r.id} value={r.id}>№{r.id} · {r.supplier} · {shortDate(r.date)}</option>)}
      </select>
    </label>
    <input type="text" className="input" placeholder="Номер прихода" aria-label="Номер прихода"
      value={number} onChange={e=>setNumber(e.target.value)}/>
    <button type="button" className="btn ghost sm" disabled={!number} onClick={lookup}>Найти приход</button>
    {error && <small className="ex-wide fin-bad">{error}</small>}
    {receipt?.incomplete && <div className="ex-wide fin-bad">В приходе есть позиции без цены. Укажите точную сумму по документу.</div>}
    <label className="ex-wide">Поставщик<input key={receipt?.id} className="input" required name="supplier"
      maxLength={200} defaultValue={receipt?.supplier}/></label>
    <label>Сумма долга, ₽<input key={receipt?.id} type="number" className="input" name="amount" required
      min="0.01" step="0.01" defaultValue={receipt?.incomplete ? "" : receipt?.amount}/></label>
    <label>Дата документа<input key={receipt?.id} className="input" type="date" name="date" required
      defaultValue={receipt?.date || today} max={today}/></label>
    <label className="ex-wide">Оплатить до<input type="date" name="due" className="input"/></label>
    <label className="ex-wide">Комментарий<input className="input" name="comment" maxLength={200}/></label>
    <small className="ex-wide">Для закупок, которые ещё не оплачены. При создании долга остатки денег и прибыль не меняются.</small>
  </Editor>;
}

function SupplierList({data,today,open,run}: {data:Suppliers;today:string;open:(d:Dialog)=>void;
  run:(path:string,message:string)=>void}) {
  const [showPaid,toggle] = useState(false);
  const [filter,setFilter] = useState("");
  const bills = data.bills.filter(b=>!filter || b.supplier===filter);
  const due = bills.filter(b=>+b.left>0);
  const late = due.filter(b=>b.due && b.due<today);
  const sum = (list:Bill[])=>rub(list.reduce((s,b)=>s+Number(b.left),0));
  return <section className="card">
    <div className="ex-bar"><h2>Расчёты с поставщиками</h2>
      <button className="btn sm" onClick={()=>open({mode:"bill"})}>Добавить долг</button></div>
    <p className="muted sm">Долги на сегодня за все периоды. Приходы со склада добавляются после подтверждения суммы.</p>
    <div className="ex-tools">
      <select className="input sm" aria-label="Поставщик" value={filter} onChange={e=>setFilter(e.target.value)}>
        <option value="">Все поставщики</option>
        {Array.from(new Set(data.bills.map(b=>b.supplier))).map(n=><option key={n}>{n}</option>)}
      </select>
      <label><input type="checkbox" checked={showPaid} onChange={e=>toggle(e.target.checked)}/> Показать оплаченные</label>
    </div>
    <div className="ex-bar"><strong>К оплате {sum(due)}</strong>
      {!!late.length && <b className="fin-bad">Просрочено {sum(late)}</b>}</div>
    {(showPaid?bills:due).map(b=><div className="cf-bill" key={b.id}>
      <div><b>{b.supplier} · №{b.id}</b>
        <small>{shortDate(b.date)}{b.receipt && " · Приход №"+b.receipt}</small>
        {b.due && +b.left>0 && <small className={b.due<today?"fin-bad":""}>Оплатить до {shortDate(b.due)}</small>}
        {b.comment && <small>{b.comment}</small>}</div>
      <div><strong>{+b.left ? rub(b.left) : "Оплачено"}</strong><small>Выплачено {rub(b.paid)} из {rub(b.amount)}</small></div>
      <div className="ex-tools">
        {+b.left>0 && <button className="btn sm ghost" onClick={()=>open({mode:"movement",kind:"supplier",bill:b})}>Отметить оплату</button>}
        {+b.paid===0 && <button className="ex-link" onClick={()=>run(base+"bills/"+b.id+"/cancel/","Отменить долг №"+b.id+"?")}>Отменить</button>}
      </div>
    </div>)}
    {!(showPaid?bills:due).length && <p className="muted">Нет обязательств по выбранным условиям.</p>}
  </section>;
}

export default function Cashflow({month}:{month:string}) {
  const toast = useToast();
  const [book,setBook] = useState<Book>();
  const [supplierData,setSuppliers] = useState<Suppliers>();
  const [suppliers,switchTab] = useState(false);
  const [error,setError] = useState("");
  const [revision,update] = useState(0);
  const [account,setAccount] = useState("");
  const [kind,setKind] = useState("");
  const [offset,setOffset] = useState(0);
  const [dialog,open] = useState<Dialog>();
  const [loading,setLoading] = useState(true);
  const reload = () => update(n=>n+1);
  useEffect(()=>{
    let active = true;
    setLoading(true);setError("");
    const params = new URLSearchParams({month,account,kind,offset:String(offset)});
    Promise.all([get<Book>(base+"?"+params),suppliers ? get<Suppliers>(base+"suppliers/") : undefined])
      .then(([data,bills])=>{if(active){setBook(data);setSuppliers(bills);}})
      .catch(e=>{if(active)setError(errorMessage(e));})
      .finally(()=>{if(active)setLoading(false);});
    return ()=>{active=false;};
  },[month,revision,account,kind,offset,suppliers]);
  const saved = (message:string) => { open(undefined);toast(message,"ok");setOffset(0);reload(); };
  async function run(path:string,message:string) {
    if (!window.confirm(message)) return;
    try {await post(path,{});saved("Отменено");} catch(e){toast(errorMessage(e),"bad");}
  }
  if(error)return <p role="alert">{error} <button className="btn sm ghost" onClick={reload}>Повторить</button></p>;
  if(!book)return <p role="status">Считаем остатки…</p>;
  const totals=book.totals, current=book.to===book.today;
  const choose = (value:string) => {setAccount(value);setOffset(0);switchTab(false);};
  const controls = {close:()=>open(undefined),saved};
  return <div className="ex-book cf">
    <div className="ex-bar">
      <div className="ex-tools">
        <button className={"navlink"+(!suppliers?" active":"")} onClick={()=>switchTab(false)}>Счета и журнал</button>
        <button className={"navlink"+(suppliers?" active":"")} onClick={()=>switchTab(true)}>Поставщики</button>
      </div>
      {!suppliers && <button className="btn sm" onClick={()=>open({mode:"movement",kind:"transfer"})}>
        <Icon name="plus" size={16}/>Операция</button>}
    </div>
    {suppliers ? supplierData && <SupplierList data={supplierData} today={book.today} run={run} open={open}/> : <>
      <section className="card cf-balances">
        <div className="cf-lead"><div><small>На счетах на {shortDate(book.to)}</small>
          <strong>{rub(totals.available)}</strong></div>
          <div><small>Ожидает зачисления</small><strong>{rub(totals.pending)}</strong></div>
          <button className="btn sm ghost" onClick={()=>open({mode:"account"})}>Добавить счёт</button>
        </div>
        {book.accounts.filter(a=>a.type!=="unknown" || +a.balance || +a.opening).map(a=>
          <div key={a.name} className="cf-account">
            <button className="cf-name" aria-pressed={account===a.name} onClick={()=>choose(account===a.name?"":a.name)}>
              <Icon name={a.type==="pending"?"card":"wallet"} size={18}/>
              <span>{a.name}<small>На начало {rub(a.opening)}</small></span>
            </button>
            <b className={+a.balance<0?"fin-bad":""}>{rub(a.balance)}</b>
            <div className="ex-tools">
              {a.type==="pending" && +a.balance>0 && <button className="ex-link"
                onClick={()=>open({mode:"movement",kind:"settlement",account:a})}>Зачислить</button>}
              {current && a.type!=="unknown" && <button className="ex-link"
                onClick={()=>open({mode:"movement",kind:"adjustment",account:a})}>Сверить</button>}
            </div>
          </div>)}
        <small>Остатки рассчитаны по зарегистрированным операциям. Для начала учёта сверьте их с кассой и банковской выпиской.</small>
        {book.accounts.some(a=>a.type==="unknown" && +a.balance!==0) &&
          <p className="fin-bad sm">Суммы без счёта и на сверке входят в общий итог, но не в доступный остаток.</p>}
      </section>
      <section className="card">
        <h2>Движение денег за месяц</h2>
        <div className="cf-flow">{([["opening","На начало"],["incoming","Поступило"],["outgoing","Выбыло"],
          ["adjustment","Корректировки"],["closing","На конец"]] as const).map(([key,label])=>
          <div key={key}><small>{label}</small><b>{rub(totals[key])}</b></div>)}</div>
        <small>Внутренние переводы на {rub(totals.internal)} не меняют общий итог.</small>
      </section>
      <section className="card cf-log" aria-busy={loading}>
        <div className="ex-bar"><h2>Журнал операций</h2><small>Записей · {book.count}</small></div>
        <div className="cf-filters">
          <select className="input sm" value={account} aria-label="Фильтр по счёту" onChange={e=>choose(e.target.value)}>
            <option value="">Все счета</option>{book.accounts.map(a=><option key={a.name}>{a.name}</option>)}
          </select>
          <select className="input sm" value={kind} aria-label="Вид операции" onChange={e=>{setKind(e.target.value);setOffset(0);}}>
            <option value="">Все операции</option>{Object.entries(labels).map(([key,name])=><option value={key} key={key}>{name}</option>)}
          </select>
        </div>
        {loading ? <p role="status">Загружаем…</p> : book.rows.map(row=>{
          const internal = row.source && row.destination;
          const out = account ? row.source===account : !!row.source;
          const neutral = internal && !account;
          return <div key={row.kind+row.id} className={"cf-entry"+(row.voided_by?" cf-void":"")}>
            <div><b>{row.label}</b>
              <small>{shortDate(row.date)} · {[row.source,row.destination].filter(Boolean).join(" → ")}</small>
              {row.comment && <small>{row.comment}</small>}
              {row.actor && <small>Записал сотрудник · {row.actor}</small>}
              {row.voided_by && <small>Отмена · {row.voided_by}</small>}
            </div>
            <div><b className={neutral?"":out?"fin-bad":"fin-good"}>{neutral?"":out?"−":"+"}{rub(row.amount)}</b>
              {row.kind in operations && !row.voided_by &&
                <button className="ex-link" onClick={()=>run(base+row.id+"/void/",`Отменить операцию «${row.label}» на ${rub(row.amount)}? Остатки пересчитаются.`)}>Отменить</button>}
            </div>
          </div>;
        })}
        {!loading && !book.rows.length && <p className="muted">За этот период нет подходящих операций.</p>}
        <div className="ex-tools">
          {offset>0 && <button className="btn sm ghost" onClick={()=>setOffset(offset-50)}>Назад</button>}
          {offset+50<book.count && <button className="btn sm ghost" onClick={()=>setOffset(offset+50)}>Далее</button>}
        </div>
      </section>
    </>}
    {dialog?.mode==="account" && <Editor {...controls} title="Новый счёт" action="Создать" submit={async form=>{
      await post(base+"account/",{name:form.get("name")});saved("Счёт создан");
    }}><label className="ex-wide">Название счёта<input name="name" className="input" required maxLength={100} autoFocus
      placeholder="Например, Банк 2"/></label><small className="ex-wide">Название используется в истории операций. После создания его нельзя изменить.</small></Editor>}
    {dialog?.mode==="movement" && <Movement {...controls} book={book} dialog={dialog}/>}
    {dialog?.mode==="bill" && supplierData && <NewBill {...controls} receipts={supplierData.receipts} today={book.today}/>}
  </div>;
}
