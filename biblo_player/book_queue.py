"""One in-memory listening queue shared by the phones on this shelf."""


class BookQueue:
    def __init__(self):
        self.items = []
        self.version = 0
        self.failed = False

    def status(self):
        # Keep the borrowed edition on the server, even across a shelf refresh.
        return {"queue": [{"id": b["id"], "title": b["title"]} for b in self.items],
                "queueVersion": self.version, "queueError": self.failed}

    def clear(self):
        if self.items:
            self.items.clear()
            self.version += 1
        self.failed = False

    def selected(self, book):
        self.failed = False
        if book and not book["sample"]:
            self.edit("remove", book["id"])

    def edit(self, action, book_id, loan=None):
        index = next((i for i, b in enumerate(self.items) if b["id"] == book_id), None)
        if action == "add" and index is None and loan:
            self.items.append({key: loan[key] for key in ("id", "edition", "title")})
        elif action == "remove" and index is not None:
            self.items.pop(index)
        elif action in ("up", "down") and index is not None:
            target = index + (-1 if action == "up" else 1)
            if not 0 <= target < len(self.items):
                return False
            self.items.insert(target, self.items.pop(index))
        else:
            return False
        self.version += 1
        if not self.items or index == 0 or action == "up" and index == 1:
            self.failed = False
        return True
