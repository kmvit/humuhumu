"""One tenant's menu hierarchy. Products always belong to their original category."""
from django.core.exceptions import ValidationError


class CategoryTree:
    def __init__(self, categories):
        self.rows = {c.pk: c for c in categories}
        self.paths = {}
        for pk in self.rows:
            branch = []
            seen = set()
            cursor = pk
            while cursor is not None and cursor not in self.paths:
                if cursor in seen or cursor not in self.rows:
                    raise ValidationError("Категория не может быть вложена в себя или в свою подкатегорию.")
                seen.add(cursor)
                branch.append(cursor)
                cursor = self.rows[cursor].parent_id
            path = self.paths.get(cursor, ())
            for item in reversed(branch):
                path = (*path, item)
                self.paths[item] = path

    def visible(self):
        return [pk for pk, path in self.paths.items() if all(self.rows[i].is_active for i in path)]

    def descendants(self, pk):
        return [key for key, path in self.paths.items() if pk in path]

    def labels(self, pk):
        return [{"id": i, "name": self.rows[i].name, "is_active": self.rows[i].is_active,
                 "sort_order": self.rows[i].sort_order} for i in self.paths.get(pk, ())]
