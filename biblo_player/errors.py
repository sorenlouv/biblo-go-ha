"""Failures the shelf can explain."""


class ShelfError(Exception):
    """Only these short codes go to the client. Never echo an address or a reply."""

    def __init__(self, code="unavailable"):
        self.code = code
        super().__init__(code)
