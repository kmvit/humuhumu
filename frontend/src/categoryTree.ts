import type { Category } from "./types";

export function categoryTree(rows: Category[]) {
  const children = new Map<number | null, Category[]>();
  const byId = new Map(rows.map(c => [c.id, c]));
  for (const c of rows) {
    const parent = c.parent && byId.has(c.parent) ? c.parent : null;
    const siblings = children.get(parent) ?? [];
    siblings.push(c);
    children.set(parent, siblings);
  }
  const paths = new Map<number, Category[]>();
  const ordered: Category[] = [];
  const stack = [...(children.get(null) ?? [])].reverse();
  while (stack.length) {
    const c = stack.pop()!;
    if (paths.has(c.id)) continue;
    paths.set(c.id, [...(paths.get(c.parent ?? -1) ?? []), c]);
    ordered.push(c);
    stack.push(...[...(children.get(c.id) ?? [])].reverse());
  }
  const path = (id: number) => paths.get(id) ?? [];
  const label = (id: number) => path(id).map(c => c.name).join(" › ");
  const within = (id: number, root?: number | null) => root == null || path(id).some(c => c.id === root);
  const visible = ordered.filter(c => path(c.id).every(p => p.is_active));
  return { ordered, visible, children, byId, path, label, within };
}

export type CategoryTree = ReturnType<typeof categoryTree>;
