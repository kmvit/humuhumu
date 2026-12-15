import { useState, type ReactNode } from "react";
import { ApiError, patch, patchForm, post, postForm } from "../../api";
import Icon from "../../components/Icon";
import Modal from "../../components/ui/Modal";
import type { Expense, ExpenseCategory, Expenses } from "../../types";

export const base = "/finance/expenses/";
export const categories = "/finance/expense-categories/";
export const kinds = { fixed: "Постоянный", variable: "Переменный", unknown: "Не указан" };
export const frequencies = { week: "Каждую неделю", month: "Каждый месяц", year: "Каждый год" };
export const rub = (n: string | number) => Number(n).toLocaleString("ru", {maximumFractionDigits:2}) + " ₽";
export const shortDate = (iso: string) => new Date(iso+"T12:00").toLocaleDateString("ru", {
  day:"numeric", month:"short", year:"numeric",
});
export const categoryName = (cat: ExpenseCategory, cats: ExpenseCategory[]) => {
  const parent = cats.find(c => c.id === cat.parent);
  return parent ? parent.name + " / " + cat.name : cat.name;
};
export function errorMessage(error: unknown) {
  if (!(error instanceof ApiError)) return "Не удалось связаться с сервером. Повторите попытку.";
  return Object.values(error.body).flat().join(" ") || error.message;
}

type FormProps = {
  cats: ExpenseCategory[];
  close: () => void;
  saved: (message: string) => void;
};

export function Editor({ title, children, close, submit, action }: {
  title:string; children:ReactNode; close:()=>void; submit:(form:FormData)=>Promise<void>; action:string;
}) {
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const cancel = () => { if (!busy) close(); };
  return <Modal label={title} onClose={cancel} head={<div className="between">
    <h2>{title}</h2><button className="icon-btn" aria-label="Закрыть" onClick={cancel}><Icon name="close" /></button>
  </div>}>
    <form className="ex-form" onSubmit={async e => {
      e.preventDefault();
      if (busy) return;
      setBusy(true);
      setError("");
      try { await submit(new FormData(e.currentTarget)); }
      catch (err) { setError(errorMessage(err)); }
      finally { setBusy(false); }
    }}>
      {children}
      {error && <div role="alert" className="ex-wide fin-bad">{error}</div>}
      <div className="btn-row ex-wide">
        <button type="button" className="btn ghost" onClick={cancel} disabled={busy}>Отмена</button>
        <button className="btn" disabled={busy}>{busy ? "Сохраняем…" : action}</button>
      </div>
    </form>
  </Modal>;
}

export function CategoryForm({ cats, close, saved, item }: FormProps & {item?:ExpenseCategory}) {
  return <Editor title={item ? "Изменить статью" : "Новая статья"} close={close} action="Сохранить"
    submit={async form => {
      const body = {name:form.get("name"), parent:Number(form.get("parent")) || null,
        is_tax:form.has("tax"), monthly_limit:form.get("limit") || null};
      if (item) await patch(categories+item.id+"/",body);
      else await post(categories,body);
      saved("Статья сохранена");
    }}>
    <label className="ex-wide">Название<input className="input" name="name" required autoFocus maxLength={80}
      defaultValue={item?.name} placeholder="Например, интернет"/></label>
    <label className="ex-wide">Основная статья
      <select className="input" name="parent" defaultValue={item?.parent || ""}
        disabled={!!item && cats.some(c=>c.parent === item.id)}>
        <option value="">Самостоятельная статья</option>
        {cats.filter(c=>!c.parent && c.id!==item?.id && (c.is_active || c.id===item?.parent))
          .map(c=><option key={c.id} value={c.id}>{c.name}</option>)}
      </select>
    </label>
    <label className="ex-wide">Лимит на месяц, ₽
      <input className="input" type="number" name="limit" step="0.01" min="0.01" defaultValue={item?.monthly_limit || ""}
        placeholder="Без лимита" />
      <small>Лимит основной статьи включает подстатьи. Уведомление о превышении не блокирует оплату.</small>
    </label>
    <label className="ex-check ex-wide"><input type="checkbox" name="tax" defaultChecked={item?.is_tax}/>
      Учитывать эту статью в налогах и взносах</label>
    {item && <small className="ex-wide">Изменение статьи затронет и прошлые отчёты.</small>}
  </Editor>;
}

export function ExpenseForm({ cats, close, saved, item, data }: FormProps & {item?:Expense; data:Expenses}) {
  const initial = item?.date || (data.today >= data.from && data.today <= data.to ? data.today : data.from);
  const [date,setDate] = useState(initial);
  const [plan,setPlan] = useState(item?.planned ?? initial > data.today);
  const [repeat,setRepeat] = useState("");
  const [replace,setReplace] = useState(false);
  const active = cats.filter(c=>c.is_active || c.id === item?.category);
  return <Editor title={item ? "Изменить расход" : "Новый расход"} close={close}
    action={item ? "Сохранить" : plan ? "В план" : "Добавить"}
    submit={async form => {

      if (!(form.get("document") as File)?.size) form.delete("document");
      if (!repeat) form.delete("repeat");
      if (item) await patchForm(base+item.id+"/",form);
      else await postForm(base,form);
      saved(item ? "Изменения сохранены" : plan ? "Платёж запланирован" : "Расход добавлен");
    }}>
    <input type="hidden" name="planned" value={String(plan)}/>
    <input type="hidden" name="has_upload" value={String(replace)}/>
    <div className="ex-switch ex-wide">
      <button type="button" aria-pressed={!plan} onClick={()=>setPlan(false)}>Оплачено</button>
      <button type="button" aria-pressed={plan} onClick={()=>setPlan(true)}>В плане</button>
    </div>
    <label>Сумма, ₽<input className="input" type="number" name="amount" autoFocus required
      min="0.01" max="9999999999.99" step="0.01" placeholder="0,00" defaultValue={item?.amount}/></label>
    <label>{plan ? "Срок оплаты" : "Дата расхода"}
      <input className="input" type="date" required name="date" value={date} min={item && item.date<data.from ? item.date : data.from}
        max={item && item.date>data.to ? item.date : data.to}
        onChange={e=>{setDate(e.target.value);if(e.target.value>data.today) setPlan(true);}}/></label>
    <label className="ex-wide">Статья
      <select className="input" name="category" required defaultValue={item?.category || ""}>
        <option value="" disabled>Выберите статью</option>
        {active.map(c=><option key={c.id} value={c.id}>{categoryName(c,cats)}</option>)}
      </select>
    </label>
    <label>Тип расхода
      <select className="input" name="kind" defaultValue={item?.kind || "unknown"}>
        {Object.entries(kinds).map(([value,label])=><option key={value} value={value}>{label}</option>)}
      </select>
    </label>
    {!item && <label>Повторение
      <select className="input" name="repeat" value={repeat} onChange={e=>setRepeat(e.target.value)}>
        <option value="">Один раз</option>
        {Object.entries(frequencies).map(([value,label])=><option key={value} value={value}>{label}</option>)}
      </select>
    </label>}
    {!plan && <label>Дата оплаты
      <input type="date" className="input" name="paid_on" key={date} max={data.today} required
        defaultValue={item?.paid_on || (item?.planned || date>data.today ? data.today : date)}/></label>}
    <label>Счёт списания
      <select className="input" name="account" required={!plan}
        defaultValue={item?.account || ""}>
        <option value="">{plan ? "Выбрать позже" : "Выберите счёт"}</option>
        {data.accounts.map(name=><option key={name}>{name}</option>)}
      </select>
    </label>
    <label>Контрагент<input className="input" name="counterparty" list="ex-parties" maxLength={150}
      defaultValue={item?.counterparty} placeholder="Получатель"/>
      <datalist id="ex-parties">{data.counterparties.map(name=><option key={name} value={name}/>)}</datalist>
    </label>
    <label className="ex-wide">Комментарий<input className="input" name="comment" maxLength={200}
      defaultValue={item?.comment} placeholder="За что платим"/></label>
    <label className="ex-wide">{item?.document_name ? "Заменить документ" : "Чек или документ"}
      <input className="input sm" name="document" type="file" accept=".pdf,.jpeg,.jpg,.png,.webp"
        onChange={e=>setReplace(!!e.target.files?.length)}/>
      <small>PDF, JPEG, PNG или WebP до 5 МБ</small>
    </label>
    {item?.document_name && !replace && <label className="ex-check ex-wide">
      <input type="checkbox" name="remove_document"/>Удалить {item.document_name}</label>}
    {repeat && <small className="ex-wide">Следующие платежи появятся в плане автоматически. Оплату подтверждаете вы.</small>}
    {item?.rule && <small className="ex-wide">Изменится только этот платёж. Шаблон повторений останется прежним.</small>}
    <small className="ex-wide">{plan ? "Пока платёж в плане, он не уменьшает прибыль." :
      "В отчёте о прибыли расход учитывается по дате расхода."}</small>
  </Editor>;
}
