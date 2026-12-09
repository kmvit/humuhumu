import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../auth";
import { useSite, workplaceEnabled } from "../site";
import { useTheme } from "../theme";
import Footer from "./Footer";
import Icon, { type IconName } from "./Icon";
import type { Feature } from "../types";
import InstallPWA from "./InstallPWA";
import LicenseGuard from "./LicenseGuard";
import MenuHeader from "./MenuHeader";

const NAV: Record<string, { to: string; label: string; icon: IconName }[]> = {
  client: [
    { to: "/client", label: "Меню", icon: "coffee" },
  ],
  waiter: [
    { to: "/waiter", label: "Столы", icon: "store" },
    { to: "/shifts", label: "Смены", icon: "user" },
  ],
  cook: [
    { to: "/kitchen", label: "Кухня", icon: "sandwich" },
    { to: "/shifts", label: "Смены", icon: "user" },
  ],
  bar: [
    { to: "/bar", label: "Бар", icon: "coffee" },
    { to: "/shifts", label: "Смены", icon: "user" },
  ],
  warehouse: [
    { to: "/warehouse", label: "Склад", icon: "box" },
    { to: "/shifts", label: "Смены", icon: "user" },
    { to: "/finance", label: "Финансы", icon: "wallet" },
  ],
  admin: [
    { to: "/admin", label: "Сводка", icon: "chart" },
    { to: "/orders", label: "Заказы", icon: "receipt" },
    { to: "/catalog", label: "Каталог", icon: "coffee" },
    { to: "/warehouse", label: "Склад", icon: "box" },
    { to: "/shifts", label: "Смены", icon: "user" },
    { to: "/finance", label: "Финансы", icon: "wallet" },
    { to: "/bonuses", label: "Бонусы", icon: "gift" },
    { to: "/hall", label: "Схема зала", icon: "sliders" },
    { to: "/settings", label: "Настройки", icon: "sliders" },
  ],
  guest: [
    // "/" — это лента во весь экран, она живёт без шапки; в шапке (юридические
    // страницы, меню списком) ведём на список, иначе ссылка «Меню» уводила бы
    // из Layout и никогда не подсвечивалась активной.
    { to: "/menu", label: "Меню", icon: "coffee" },
  ],
};

// У владельца разделов больше всех, и строка в шапке уже упиралась в края.
// На широком экране они живут в левой колонке, сгруппированные блоками;
// на телефоне и планшете — прежняя строка в шапке.
const SIDE_GROUPS: { title: string; paths: string[] }[] = [
  { title: "Работа", paths: ["/admin", "/orders", "/delivery-shift"] },
  { title: "Меню и склад", paths: ["/catalog", "/warehouse"] },
  { title: "Команда и деньги", paths: ["/shifts", "/finance", "/bonuses"] },
  { title: "Заведение", paths: ["/hall", "/settings"] },
];

// Какая фича тарифа открывает раздел. Раздел без записи доступен всем.
// Прячем только ссылку — сам запрет держат permissions на бэке.
const FEATURE_BY_PATH: Record<string, Feature> = {
  "/kitchen": "stations",
  "/bar": "stations",
  "/warehouse": "inventory",
  "/shifts": "shifts",
  "/finance": "finance",
  "/bonuses": "loyalty",
};

// Планшетные рабочие роли: у них шапка сжата в тонкую панель, а подвал убран,
// чтобы доска целиком помещалась на экран планшета.
// Кто работает в приложении, а не выбирает еду: им — тонкая рабочая шапка
// без витринного логотипа. Владелец тоже работает, и разделов у него
// больше всех — с центральным логотипом они переставали помещаться.
const STAFF_ROLES = ["waiter", "cook", "bar", "warehouse", "admin"];

export default function Layout() {
  const { user, logout } = useAuth();
  const { theme, toggle } = useTheme();
  const site = useSite();
  const navigate = useNavigate();
  const location = useLocation();
  const staff = !!user && STAFF_ROLES.includes(user.role);
  const counter = site?.service_mode === "counter";
  const feats = site?.features;
  const nav = NAV[user?.role ?? "guest"] ?? [];
  const canSeeDelivery = user?.role === "admin" || user?.role === "waiter";
  const links = [...nav, ...(canSeeDelivery
    ? [{ to: "/delivery-shift", label: "Доставка", icon: "truck" as const }] : [])]
    // разделы, которых нет в тарифе, из шапки убираем (пока /api/site/
    // не загрузился — показываем всё, чтобы навигация не мигала)
    .filter((l) => {
      if (l.to === "/waiter") return workplaceEnabled(site, "orders");
      if (l.to === "/kitchen") return workplaceEnabled(site, "kitchen");
      if (l.to === "/bar") return workplaceEnabled(site, "bar");
      if (l.to === "/hall") return site?.service_mode === "hall";
      const need = FEATURE_BY_PATH[l.to];
      return !need || !feats || feats.includes(need);
    })
    .map((l) =>
      // в режиме стойки у официанта не столы, а очередь заказов
      counter && l.to === "/waiter" ? { ...l, label: "Стойка", icon: "receipt" as const } : l
    );

  const side = user?.role === "admin";

  const themeBtn = (
    <button
      className="icon-btn"
      onClick={toggle}
      aria-label={theme === "dark" ? "Светлая тема" : "Тёмная тема"}
    >
      <Icon name={theme === "dark" ? "sun" : "moon"} size={18} />
    </button>
  );
  const authBtn = user ? (
    <button className="icon-btn" onClick={logout} aria-label="Выйти">
      <Icon name="logout" size={18} />
    </button>
  ) : (
    <button className="btn sm" onClick={() => navigate("/login")}>
      Войти
    </button>
  );

  const sidebar = side && (
    <aside className="side">
      <span className="brand side-brand">
        <span className="logo">
          {site?.logo ? <img src={site.logo} alt="" /> : <Icon name="coffee" size={20} />}
        </span>
        <span className="brand-name">{site?.name ?? "Кафе"}</span>
      </span>

      <nav className="side-nav">
        {SIDE_GROUPS.map((g) => {
          const items = links.filter((l) => g.paths.includes(l.to));
          if (!items.length) return null;
          return (
            <div className="side-group" key={g.title}>
              <div className="side-title">{g.title}</div>
              {items.map((l) => (
                <NavLink
                  key={l.to}
                  to={l.to}
                  className={({ isActive }) => "side-link" + (isActive ? " active" : "")}
                >
                  <span className="side-ico">
                    <Icon name={l.icon} size={18} />
                  </span>
                  {l.label}
                </NavLink>
              ))}
            </div>
          );
        })}
      </nav>

      <div className="side-foot">
        {user?.balance !== null && user?.balance !== undefined && (
          <span className="chip">
            <Icon name="spark" size={15} />
            <span className="num">{Number(user.balance).toLocaleString("ru")}</span>
          </span>
        )}
        <span className="side-foot-btns">
          {themeBtn}
          {authBtn}
        </span>
      </div>
    </aside>
  );

  return (
    <div className={side ? "shell" : undefined}>
      {sidebar}
      <div className={side ? "shell-main" : undefined}>
      {!user && location.pathname === "/menu" ? (
        <MenuHeader mode="list" />
      ) : <header className={"header" + (staff ? " slim" : "")}>
        <div className="header-inner">
          <nav>
            {links.map((l) => (
              <NavLink
                key={l.to}
                to={l.to}
                end={l.to === "/client" || l.to === "/"}
                className={({ isActive }) => "navlink" + (isActive ? " active" : "")}
              >
                <Icon name={l.icon} size={17} />
                <span className="hide-sm">{l.label}</span>
              </NavLink>
            ))}
          </nav>

          {/* логотип по центру — только в полной шапке, не на планшете персонала */}
          {!staff && (
            <span className="brand">
              <span className="logo">
                {site?.logo ? <img src={site.logo} alt="" /> : <Icon name="coffee" size={20} />}
              </span>
              <span className="brand-name hide-sm">{site?.name ?? "Кафе"}</span>
            </span>
          )}

          <div className="header-actions">
            {user?.balance !== null && user?.balance !== undefined && (
              <span className="chip">
                <Icon name="spark" size={15} />
                <span className="num">{Number(user.balance).toLocaleString("ru")}</span>
              </span>
            )}

            {!staff && <InstallPWA />}
            {themeBtn}
            {authBtn}
          </div>
        </div>
      </header>
      }
      <main className={"container" + (staff ? " staff" : "")}>
        {/* подписка касается только сотрудников: гость у меню ни при чём */}
        {user && user.role !== "client" ? (
          <LicenseGuard role={user.role}>
            <Outlet />
          </LicenseGuard>
        ) : (
          <Outlet />
        )}
      </main>
      {!staff && <Footer />}
      </div>
    </div>
  );
}
