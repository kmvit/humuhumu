import { useEffect, useMemo, useState } from "react";
import { useAuth } from "../../auth";
import Cashflow from "./Cashflow";
import PaymentCalendar from "./PaymentCalendar";
import ExpenseBook from "./ExpenseBook";
import Overview from "./Overview";
import Outlook from "./Outlook";
import { payParts } from "../shifts/pay";
import { get, post, ApiError } from "../../api";
import type {
  Statement,
  StatementDay,
  StatementRow,
} from "../../types";
import Icon from "../../components/Icon";
import { useToast } from "../../components/ui/Toast";

function fmtMoney(v: string | number | null | undefined): string {
  return Number(v ?? 0).toLocaleString("ru", { maximumFractionDigits: 2 });
}

function fmtDays(n: number): string {
  const ten = n % 100;
  const one = n % 10;
  if (ten >= 11 && ten <= 14) return `${n} смен`;
  if (one === 1) return `${n} смена`;
  if (one >= 2 && one <= 4) return `${n} смены`;
  return `${n} смен`;
}

function fmtDay(iso: string): string {
  return new Date(iso).toLocaleDateString("ru", {
    weekday: "short",
    day: "2-digit",
    month: "2-digit",
  });
}

/** «2026-08» для запроса; месяц храним как первое число. */
function monthKey(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function monthTitle(key: string): string {
  const [y, m] = key.split("-").map(Number);
  return new Date(y, m - 1, 1).toLocaleDateString("ru", {
    month: "long",
    year: "numeric",
  });
}

function shiftMonth(key: string, delta: number): string {
  const [y, m] = key.split("-").map(Number);
  return monthKey(new Date(y, m - 1 + delta, 1));
}

export default function Finance() {
  const toast = useToast();
  const { user } = useAuth();
  const thisMonth = useMemo(() => monthKey(new Date()), []);
  const [month, setMonth] = useState(thisMonth);
  const [tab, setTab] = useState<"overview" | "report" | "payroll" | "expenses" | "money" | "calendar" | "analysis" | "outlook">("overview");
  const [analysisMonth, setAnalysisMonth] = useState("");
  const [data, setData] = useState<Statement | null>(null);
  const [loading, setLoading] = useState(true);

  const analytics = tab === "overview" || tab === "report" || tab === "analysis";

  // раскрытая расшифровка по дням + черновик суммы выплаты
  const [openUser, setOpenUser] = useState<number | null>(null);
  const [days, setDays] = useState<StatementDay[]>([]);
  const [payFor, setPayFor] = useState<number | null>(null);
  const [accounts, setAccounts] = useState<string[]>([]);
  const [account, setAccount] = useState("");
  const [amount, setAmount] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (tab !== "payroll") return;
    let active = true;
    setOpenUser(null);
    setPayFor(null);
    setData(null);
    setLoading(true);
    get<string[]>("/finance/money/names/").then(names => active && setAccounts(names))
      .catch(() => active && toast("Не удалось загрузить счета"));
    get<Statement>(`/finance/payroll/?month=${month}`)
      .then(st => active && setData(st))
      .catch(() => active && toast("Не удалось загрузить данные за месяц"))
      .finally(() => active && setLoading(false));
    return () => { active = false; };
  }, [month, tab, toast]);

  async function toggleDays(row: StatementRow) {
    if (openUser === row.user) {
      setOpenUser(null);
      return;
    }
    setOpenUser(row.user);
    setDays([]);
    const res = await get<{ days: StatementDay[] }>(
      `/finance/payroll/days/?user=${row.user}&month=${month}`
    );
    setDays(res.days);
  }

  function startPay(row: StatementRow) {
    setPayFor(payFor === row.user ? null : row.user);
    setAccount("");
    setAmount(row.left);
  }

  async function submitPay(row: StatementRow) {
    setBusy(true);
    try {
      const res = await post<Statement>("/finance/payroll/pay/", {
        user: row.user,
        amount,
        account,
        month,
      });
      setData(res);
      setPayFor(null);
      toast(`Выплата ${fmtMoney(amount)} ₽ отмечена`);
    } catch (e) {
      toast(e instanceof ApiError ? e.message : "Не удалось отметить выплату");
    } finally {
      setBusy(false);
    }
  }

  async function undoPay(row: StatementRow) {
    setBusy(true);
    try {
      setData(await post<Statement>("/finance/payroll/unpay/", { user: row.user, month }));
      toast("Последняя выплата отменена");
    } catch {
      toast("Не удалось отменить");
    } finally {
      setBusy(false);
    }
  }

  const totals = data?.totals;

  return (
    <>
      <h1 className="h1">Финансы</h1>
      {!analytics && tab !== "money" && tab !== "calendar" && tab !== "outlook" && <p className="muted subtitle">
        {tab === "payroll"
          ? "Начисления считаются по сменам, здесь — сколько выплачено и сколько осталось."
          : "Управляйте платежами и лимитами. Зарплата и закупки учитываются отдельно."}
      </p>}

      <div className="tabs fin-tabs">
        <button className={"navlink" + (tab === "overview" ? " active" : "")}
          onClick={() => setTab("overview")}>
          <Icon name="chart" size={16} /> Обзор
        </button>
        <button
          className={"navlink" + (tab === "report" ? " active" : "")}
          onClick={() => setTab("report")}
        >
          Прибыли и убытки
        </button>
        {user?.role === "admin" && <button className={"navlink" + (tab === "analysis" ? " active" : "")}
          onClick={() => {setAnalysisMonth("");setTab("analysis");}}>Аналитика</button>}
        {user?.role === "admin" && <button className={"navlink" + (tab === "outlook" ? " active" : "")}
          onClick={() => setTab("outlook")}>Прогноз</button>}
        {user?.role === "admin" && <button className={"navlink" + (tab === "money" ? " active" : "")}
          onClick={() => {if (month > thisMonth) setMonth(thisMonth); setTab("money");}}>
          <Icon name="cash" size={16} /> Деньги
        </button>}
        {user?.role === "admin" && <button className={"navlink" + (tab === "calendar" ? " active" : "")}
          onClick={() => setTab("calendar")}>Календарь</button>}
        <button
          className={"navlink" + (tab === "payroll" ? " active" : "")}
          onClick={() => { if (month > thisMonth) setMonth(thisMonth); setTab("payroll"); }}
        >
          <Icon name="wallet" size={16} /> Ведомость
        </button>
        <button
          className={"navlink" + (tab === "expenses" ? " active" : "")}
          onClick={() => setTab("expenses")}
        >
          <Icon name="receipt" size={16} /> Расходы
        </button>
      </div>

      {tab === "calendar" && user?.role === "admin" ? <PaymentCalendar
        navigate={(section, day) => {setMonth(day.slice(0,7));setTab(section);}}
      /> : analytics ? <Overview initialMonth={tab === "analysis" ? analysisMonth : ""} analysis={tab === "analysis"} report={tab === "report"} showReport={() => setTab("report")} /> :
      <div className="card mt-3">
        <div className="cal-head">
          <button
            className="icon-btn"
            aria-label="Предыдущий месяц"
            onClick={() => setMonth(shiftMonth(month, -1))}
          >
            <Icon name="chevronLeft" size={16} />
          </button>
          <span className="cal-month">{monthTitle(month)}</span>
          <button
            className="icon-btn"
            aria-label="Следующий месяц"
            disabled={tab !== "expenses" && tab !== "outlook" && month >= thisMonth}
            onClick={() => setMonth(shiftMonth(month, 1))}
          >
            <Icon name="chevronRight" size={16} />
          </button>
        </div>
      </div>}

      {tab === "outlook" && user?.role === "admin" && <Outlook key={month} month={month}
        navigate={section=>{setAnalysisMonth(month < thisMonth ? month : "");setTab(section);}}/>}
      {tab === "money" && user?.role === "admin" && <Cashflow key={month} month={month} />}

      {/* ——— итог по заведению ——— */}
      {tab === "payroll" && totals && (
        <div className="card mt-3">
          <div className="row">
            <span className="tx-icon"><Icon name="chart" size={17} /></span>
            <div className="row-body">
              <strong>Начислено за месяц</strong>
              <span className="muted">
                {totals.people ? `${totals.people} чел. · ${fmtDays(totals.shifts)}` : "смен не было"}
              </span>
            </div>
            <strong className="num lg">{fmtMoney(totals.accrued)} ₽</strong>
          </div>
          <div className="row">
            <span className="tx-icon"><Icon name="check" size={17} /></span>
            <div className="row-body"><strong>Выплачено</strong></div>
            <strong className="num">{fmtMoney(totals.paid)} ₽</strong>
          </div>
          <div className="row">
            <span className="tx-icon"><Icon name="wallet" size={17} /></span>
            <div className="row-body"><strong>Осталось выплатить</strong></div>
            <strong className="num lg text-brand">{fmtMoney(totals.left)} ₽</strong>
          </div>
        </div>
      )}

      {/* ——— строки по людям ——— */}
      {tab === "payroll" && (
      <div className="stack loose mt-4">
        {data?.rows.map((r) => (
          <div className="card" key={r.user}>
            <div className="row">
              <span className="tx-icon"><Icon name="user" size={17} /></span>
              <div className="row-body">
                <strong>{r.name}</strong>
                <span className="muted">
                  {r.role_display} · {fmtDays(r.days)} · {payParts(r)}
                </span>
              </div>
              <div style={{ textAlign: "right" }}>
                <strong className="num lg">{fmtMoney(r.accrued)} ₽</strong>
                <div className="muted sm">
                  {r.settled ? (
                    <span className="badge ready">выплачено</span>
                  ) : (
                    <>осталось <span className="num">{fmtMoney(r.left)} ₽</span></>
                  )}
                </div>
              </div>
            </div>

            <div className="wrap mt-2">
              <button className="btn sm ghost" onClick={() => toggleDays(r)}>
                <Icon name="spark" size={15} />
                {openUser === r.user ? "Скрыть дни" : "По дням"}
              </button>
              {!r.settled && (
                <button className="btn sm" onClick={() => startPay(r)}>
                  <Icon name="cash" size={15} /> Выплатить
                </button>
              )}
              {Number(r.paid) > 0 && (
                <button className="btn sm ghost" disabled={busy} onClick={() => undoPay(r)}>
                  Отменить последнюю
                </button>
              )}
            </div>

            {/* форма выплаты: сумма подставлена как остаток, можно дать аванс */}
            {payFor === r.user && (
              <div className="wrap mt-2">
                <input
                  className="input"
                  style={{ width: 140 }}
                  type="number"
                  min="0"
                  step="0.01"
                  value={amount}
                  onChange={(e) => setAmount(e.target.value)}
                  aria-label="Сумма выплаты"
                />
                <select className="input" aria-label="Счёт выплаты" value={account}
                  style={{width:220}} onChange={e=>setAccount(e.target.value)}>
                  <option value="">Счёт выплаты</option>
                  {accounts.map(name=><option key={name}>{name}</option>)}
                </select>
                <button className="btn sm" disabled={busy || !account} onClick={() => submitPay(r)}>
                  <Icon name="check" size={15} /> Отметить
                </button>
                <button className="btn sm ghost" onClick={() => setPayFor(null)}>
                  Отмена
                </button>
              </div>
            )}

            {/* расшифровка: из чего сложилась сумма */}
            {openUser === r.user && (
              <ul className="stack tight list mt-3">
                {days.map((d) => (
                  <li key={d.date} className="between" style={{ alignItems: "flex-start" }}>
                    {/* Дата сверху, расшифровка под ней, сумма справа: в строку
                        с суммой длинная расшифровка не влезала и рвалась. */}
                    <span className="stack tight">
                      <span className="muted">
                        {fmtDay(d.date)}
                        {d.shift_type_name ? ` · ${d.shift_type_name}` : ""}
                        {d.hours ? `, ${fmtMoney(d.hours)} ч` : ""}
                        {d.kpi != null ? ` · КПД ${fmtMoney(d.kpi)} ₽/ч` : ""} ·{" "}
                        {d.members_count} чел. в смене
                      </span>
                      <span className="muted sm">
                        {payParts({
                          base: d.daily_rate,
                          bonus: d.bonus_share,
                          kpi_bonus: d.kpi_bonus,
                          focus_bonus: d.focus_bonus,
                          upsell_bonus: d.upsell_bonus,
                          senior_bonus: d.senior_bonus,
                          penalty: Number(d.penalty_share) + Number(d.manual_penalty_share),
                          paid_hours: d.paid_hours,
                          hourly: d.hourly,
                        })}
                      </span>
                    </span>
                    <strong className="num" style={{ whiteSpace: "nowrap" }}>
                      {fmtMoney(d.payout)} ₽
                    </strong>
                  </li>
                ))}
                {days.length === 0 && <li className="muted sm">Загружаем…</li>}
              </ul>
            )}
          </div>
        ))}

        {!loading && !data?.rows.length && (
          <p className="muted center mt-5">В этом месяце смен не было.</p>
        )}
      </div>
      )}

      {tab === "expenses" && <ExpenseBook key={month} month={month} />}
    </>
  );
}
