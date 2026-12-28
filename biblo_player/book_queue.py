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

    def reconcile(self, loans):
        """Drop returned loans and tell the player if the next book changed."""
        # Only a successful refresh establishes which editions are still loans.
        kept = [b for b in self.items if loans.get(b["id"], {}).get("edition") == b["edition"]]
        if len(kept) == len(self.items):
            return False
        changed = not kept or kept[0] is not self.items[0]
        if not kept:
            self.failed = False
        self.items = kept
        self.version += 1
        return changed

    def selected(self, book):
        self.failed = False
        if book and not book["sample"]:
            self.edit("remove", book["id"])

    def edit(self, action, book_id, loan=None, *, target=None):
        index = next((i for i, b in enumerate(self.items) if b["id"] == book_id), None)
        if action == "add" and index is None and loan:
            self.items.append({key: loan[key] for key in ("id", "edition", "title")})
        elif action == "remove" and index is not None:
            self.items.pop(index)
        elif action == "move" and index is not None:
            # One drop is one versioned edit, however many rows it crosses.
            if type(target) is not int or not 0 <= target < len(self.items) or target == index:
                return False
            self.items.insert(target, self.items.pop(index))
        else:
            return False
        self.version += 1
        # If playback stopped at a failed handoff, the next loan still needs
        # a manual start even after removing or moving the first item.
        if not self.items:
            self.failed = False
        return True
