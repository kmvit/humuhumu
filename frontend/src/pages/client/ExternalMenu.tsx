import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { get } from "../../api";
import type { Basket } from "../../cart";
import Footer from "../../components/Footer";
import MenuHeader from "../../components/MenuHeader";
import { useTrackedOrder } from "../../orderTrack";
import OrderStatus from "./OrderStatus";
import type { Category, Product } from "../../types";
import { ExternalOrder, useExternalTerms } from "./ExternalOrder";
import { GuestDeliveryStatus, useGuestDelivery } from "./GuestDelivery";
import Menu from "./Menu";
import MenuReels from "./MenuReels";

export type ExternalMenuControls = {
  categories: Category[];
  products: Product[];
  loading: boolean;
  openCart: () => void;
};

export default function ExternalMenu({ basket }: { basket: Basket }) {
  const [params] = useSearchParams();
  const photos = params.get("view") === "photos";
  const [categories, setCategories] = useState<Category[]>([]);
  const [products, setProducts] = useState<Product[]>([]);
  const [loading, setLoading] = useState(true);
  const [cartOpen, setCartOpen] = useState(false);
  const [conditionsOpen, setConditionsOpen] = useState(false);
  const guestDelivery = useGuestDelivery(true);
  const tracked = useTrackedOrder(true, true);
  const terms = useExternalTerms();

  useEffect(() => {
    let active = true;
    Promise.all([get<Category[]>("/categories/"), get<Product[]>("/products/")])
      .then(([nextCategories, nextProducts]) => {
        if (!active) return;
        setCategories(nextCategories);
        setProducts(nextProducts);
      })
      .catch(() => {})
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, []);

  const outside = { categories, products, loading, openCart: () => setCartOpen(true) };
  return (
    <>
      {tracked.token ? (
        <>
          <MenuHeader mode="list" external />
          <main className="container">
            {tracked.order ? (
              <OrderStatus order={tracked.order} token={tracked.token} onReload={tracked.reload} onForget={tracked.forget} />
            ) : <p role="status">Загружаем ваш заказ…</p>}
          </main>
          <Footer />
        </>
      ) : guestDelivery.token ? (
        <>
          <MenuHeader mode="list" external />
          <main className="container"><GuestDeliveryStatus tracking={guestDelivery} /></main>
          <Footer />
        </>
      ) : photos ? (
        <MenuReels basket={basket} outside={outside} />
      ) : (
        <>
          <MenuHeader mode="list" external />
          <main className="container">
            <button type="button" className="order-conditions-link" onClick={() => setConditionsOpen(true)}>
              Условия доставки
            </button>
            <Menu basket={basket} outside={outside} />
          </main>
          <Footer />
        </>
      )}
      <ExternalOrder
        basket={basket}
        products={products}
        termsState={terms}
        open={cartOpen || conditionsOpen}
        conditionsOnly={conditionsOpen}
        onClose={() => { setCartOpen(false); setConditionsOpen(false); }}
        onLivePlaced={(order) => {
          tracked.track(order);
          basket[1]({});
          setCartOpen(false);
          window.scrollTo(0, 0);
        }}
        onPlaced={(order) => {
          guestDelivery.track(order);
          basket[1]({});
          setCartOpen(false);
          window.scrollTo(0, 0);
        }}
      />
    </>
  );
}
