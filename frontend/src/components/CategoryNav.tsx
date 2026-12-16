import type { CategoryTree } from "../categoryTree";
import Icon, { categoryIcon } from "./Icon";

export default function CategoryNav({ tree, active, select }: {
  tree: CategoryTree;
  active: number | null;
  select: (id: number | null) => void;
}) {
  const path = active ? tree.path(active) : [];
  const selected = path[path.length - 1];
  const leaf = selected && !tree.visible.some(c => c.parent === selected.id);
  const trail = leaf ? path.slice(0, -1) : path;
  const branch = trail[trail.length - 1];
  const options = tree.visible.filter(c => (c.parent ?? null) === (branch?.id ?? null));
  return (
    <nav aria-label="Категории меню" className="my-4">
      {!!trail.length && (
        <div className="scroll-x">
          <button className="navlink" onClick={() => select(null)}>Все категории</button>
          {trail.map(c => (
            <button key={c.id} className="navlink" onClick={() => select(c.id)}>› {c.name}</button>
          ))}
        </div>
      )}
      <div className="scroll-x" key={branch?.id ?? "root"}>
        <button className={"navlink" + (!leaf ? " active" : "")} onClick={() => select(branch?.id ?? null)}>
          <Icon name="spark" size={16} /> Все
        </button>
        {options.map(c => (
          <button key={c.id} className={"navlink" + (active === c.id ? " active" : "")}
            onClick={() => select(c.id)}>
            <Icon name={categoryIcon(c.name)} size={16} /> {c.name}
            {tree.children.get(c.id)?.length ? " ›" : ""}
          </button>
        ))}
      </div>
    </nav>
  );
}
