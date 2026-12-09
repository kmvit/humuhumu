import { Link } from "react-router-dom";

/** Компактный переключатель между двумя гостевыми форматами меню. */
export default function MenuModeSwitch({ current, external = false }: { current: "list" | "photos"; external?: boolean }) {
  return (
    <nav className="menu-mode-switch" aria-label="Вид меню">
      {current === "list" ? (
        <span className="selected" aria-current="page">Списком</span>
      ) : (
        <Link to={external ? "/order" : "/menu"}>Списком</Link>
      )}
      {current === "photos" ? (
        <span className="selected" aria-current="page">Фото</span>
      ) : (
        <Link to={external ? "/order?view=photos" : "/reels"}>Фото</Link>
      )}
    </nav>
  );
}
