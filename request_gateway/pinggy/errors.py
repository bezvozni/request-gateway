"""The solver entry's one exception.

``EntryError`` carries a snake_case ``code`` and the HTTP ``status`` the refusal answers
with: the API sends ``{"error": code}``, the entry refuses the connection with the status.
"""


class EntryError(Exception):
    def __init__(self, code, status=503):
        super().__init__(code)
        self.code, self.status = code, status
