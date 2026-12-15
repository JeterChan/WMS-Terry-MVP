class UsernameTaken(ValueError):
    pass


class ReportFormatError(ValueError):
    """The uploaded EC report cannot be read (message is shown to the user)."""


class NotFound(LookupError):
    """The requested item, document or line does not exist (or is the wrong kind)."""


class GtinConflict(ValueError):
    """A GTIN and an item code must pair one-to-one; one side is already bound elsewhere."""


class InvalidInput(ValueError):
    """An input value is out of range or malformed (message is shown to the user)."""


class ReasonRequired(ValueError):
    """The operation needs a non-empty reason (message is shown to the user)."""


class AlreadySubmitted(ValueError):
    """A submitted document is locked; it cannot be edited or submitted again."""


class EmptyDocument(ValueError):
    """A document without any line cannot be submitted."""
