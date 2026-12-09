import Hall from "./pages/Hall";
import { useEffect, useState } from "react";
import { get } from "./api";
import type { Site } from "./types";
import { Navigate, Route, Routes } from "react-router-dom";
import { useAuth } from "./auth";
import { useAppearance, useFeature, useSite, useUpdateSite, workplaceEnabled } from "./site";
import Layout from "./components/Layout";
import ExternalMenu from "./pages/client/ExternalMenu";
import type { Cart } from "./cart";
import { PaperBackdrop } from "./components/Ornaments";
import Login from "./pages/Login";
import Menu from "./pages/client/Menu";
import MenuReels from "./pages/client/MenuReels";
import Waiter from "./pages/waiter/Waiter";
import Counter from "./pages/counter/Counter";
import Kitchen from "./pages/kitchen/Kitchen";
import Bar from "./pages/bar/Bar";
import LiveDelivery from "./pages/board/LiveDelivery";
import DeliveryShift from "./pages/board/DeliveryShift";
import { courierShiftRoles } from "./courierDemo";
import Dashboard from "./pages/admin/Dashboard";
import Settings from "./pages/admin/Settings";
import Catalog from "./pages/admin/Catalog";
import Warehouse from "./pages/warehouse/Warehouse";
import Shifts from "./pages/shifts/Shifts";
import Finance from "./pages/finance/Finance";
import BonusesPage from "./pages/admin/BonusesPage";
import OrdersJournal from "./pages/orders/OrdersJournal";
import Offer from "./pages/legal/Offer";
import Privacy from "./pages/legal/Privacy";
import Payment from "./pages/legal/Payment";
import Contacts from "./pages/legal/Contacts";
import type { Feature, Role } from "./types";

// Экран вместо раздела, которого нет в тарифе заведения. Ссылки в шапке
// спрятаны, но прямой заход по адресу (или закладка) должен объяснить,
// а не зациклить редирект. Сам запрет держат permissions на бэке.
function PlanLocked({ what, need }: { what: string; need: string }) {
  return (
    <div style={{ textAlign: "center", padding: "56px 16px" }}>
      <h2 style={{ marginBottom: 8 }}>{what}</h2>
      <p style={{ opacity: 0.7 }}>Доступно на тарифе «{need}». Подключение — через «Падачу».</p>
    </div>
  );
}

function Gated({
  feature,
  what,
  need,
  children,
}: {
  feature: Feature;
  what: string;
  need: string;
  children: JSX.Element;
}) {
  return useFeature(feature) ? children : <PlanLocked what={what} need={need} />;
}

const HOME_BY_ROLE: Record<Role, string> = {
  client: "/client",
  waiter: "/waiter",
  cook: "/kitchen",
  bar: "/bar",
  warehouse: "/warehouse",
  admin: "/admin",
};

export default function App() {
  const { user, loading } = useAuth();
  const cafeCart = useState<Cart>({});
  const externalCart = useState<Cart>({});
  const { theme } = useAppearance();
  // Формат заведения: в «стойке» нет столов и официанта — заказ собирает
  // и выдаёт один человек, поэтому у роли официанта другой экран.
  const site = useSite();
  const updateSite = useUpdateSite();
  useEffect(() => {
    if (!user || !["waiter", "cook", "bar"].includes(user.role)) return;
    let active = true;
    let timer: number;
    async function refresh() {
      try {
        const next = await get<Site>("/site/");
        if (active) updateSite(next);
      } catch {
        // Keep the last confirmed settings while offline.
      } finally {
        if (active) timer = window.setTimeout(refresh, 15000);
      }
    }
    void refresh();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [user?.id, user?.role, updateSite]);
  const mode = site?.service_mode;
  const counter = mode === "counter";
  const disabled = counter ? <Navigate to="/shifts" replace /> : site ? <p className="muted">Рабочее место выключено. Обратитесь к владельцу заведения.</p> : null;

  // фирменный декор (штриховка, пальмы) — только в «Островной» теме
  const orbs = theme === "island" ? <PaperBackdrop /> : null;

  if (loading)
    return (
      <>
        {orbs}
        <div className="container">Загрузка…</div>
      </>
    );
  // гость без входа попадает сразу в меню
  const home = user ? HOME_BY_ROLE[user.role] : "/";

  return (
    <>
      {orbs}
      <Routes>
      <Route
        path="/login"
        element={user ? <Navigate to={home} replace /> : <Login />}
      />
      {/* Полноэкранная фотолента — главная для гостя; ?table из QR остаётся
          в URL до сохранения номера стола самим меню. */}
      <Route path="/reels" element={<MenuReels basket={cafeCart} />} />
      <Route path="/order" element={<ExternalMenu basket={externalCart} />} />
      {!user && <Route path="/" element={<MenuReels basket={cafeCart} />} />}
      <Route element={<Layout />}>
        {/* юридические страницы — открыты всем */}
        <Route path="/offer" element={<Offer />} />
        <Route path="/privacy" element={<Privacy />} />
        <Route path="/payment" element={<Payment />} />
        <Route path="/contacts" element={<Contacts />} />
        {!user && <Route path="/menu" element={<Menu basket={cafeCart} />} />}
        {user?.role === "client" && <Route path="/client" element={<Menu basket={cafeCart} />} />}
        {user?.role === "waiter" && (
          <Route path="/waiter" element={workplaceEnabled(site, "orders") ? (counter ? <Counter /> : <Waiter />) : disabled} />
        )}
        {(user?.role === "admin" || user?.role === "waiter") && (
          <Route path="/delivery-shift" element={<LiveDelivery />} />
        )}
        {import.meta.env.DEV && user && courierShiftRoles.includes(user.role) && (
          <Route path="/delivery-simulation" element={<DeliveryShift />} />
        )}
        {user?.role === "cook" && (
          <Route
            path="/kitchen"
            element={workplaceEnabled(site, "kitchen") ? <Kitchen /> : disabled}
          />
        )}
        {user?.role === "bar" && (
          <Route
            path="/bar"
            element={workplaceEnabled(site, "bar") ? <Bar /> : disabled}
          />
        )}
        {/* склад ведёт кладовщик, но владельцу он нужен не меньше:
            остатки и закуп — его деньги. Бэкенд обоих и так пускает. */}
        {(user?.role === "warehouse" || user?.role === "admin") && (
          <Route
            path="/warehouse"
            element={<Gated feature="inventory" what="Склад" need="Максимум"><Warehouse /></Gated>}
          />
        )}
        {user?.role === "admin" && !counter && <Route path="/hall" element={mode === "hall" ? <Hall edit /> : null} />}
        {user?.role === "admin" && <Route path="/admin" element={<Dashboard />} />}
        {user?.role === "admin" && <Route path="/settings/:section?" element={<Settings />} />}
        {user?.role === "admin" && <Route path="/catalog" element={<Catalog />} />}
        {/* заказы и платежи за день — выручка, видна только владельцу */}
        {user?.role === "admin" && <Route path="/orders" element={<OrdersJournal />} />}
        {/* смены — всем сотрудникам, клиентам не нужно */}
        {user && user.role !== "client" && (
          <Route
            path="/shifts"
            element={<Gated feature="shifts" what="Смены" need="Максимум"><Shifts /></Gated>}
          />
        )}
        {/* бонусы — настройки программы и гости, отдельной страницей владельца */}
        {user?.role === "admin" && (
          <Route
            path="/bonuses"
            element={<Gated feature="loyalty" what="Бонусы" need="Максимум"><BonusesPage /></Gated>}
          />
        )}
        {/* финансы — управленческий раздел: ведомость и деньги заведения */}
        {(user?.role === "warehouse" || user?.role === "admin") && (
          <Route
            path="/finance"
            element={<Gated feature="finance" what="Финансы" need="Максимум"><Finance /></Gated>}
          />
        )}
        <Route path="*" element={<Navigate to={home} replace />} />
      </Route>
      </Routes>
    </>
  );
}
