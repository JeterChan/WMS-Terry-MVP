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


class ExpiringSoon(ValueError):
    """A piece expiring within a year cannot be loaned out (message is shown)."""


class WrongSourceWarehouse(ValueError):
    """The lot is held by another company warehouse, not the loan's source (message is shown)."""

    def __init__(self, source: str, elsewhere: str):
        super().__init__(f"此材料不在 {source}，目前在 {elsewhere}")
        self.source = source
        self.elsewhere = elsewhere


class AlreadySubmitted(ValueError):
    """A submitted document is locked; it cannot be edited or submitted again."""

    @classmethod
    def of(cls, doc):
        """The refusal for a document that is no longer a draft."""
        if doc.status == "discarded":
            return cls("草稿已丟棄，不能再修改")
        return cls("單據已送出，不能再修改")


class StaleDraft(ValueError):
    """The stock a draft was built from has changed since (message is shown)."""


class EmptyDocument(ValueError):
    """A document without any line cannot be submitted."""


class TrayAtHospital(ValueError):
    """The 出貨盤 is still in a hospital warehouse and cannot be loaned out again (message is shown)."""

    def __init__(self, tray_no: str, hospital: str):
        super().__init__(f"出貨盤 {tray_no} 目前在 {hospital}")
        self.tray_no = tray_no
        self.hospital = hospital


class ReturnExists(ValueError):
    """A loan takes one return document only; it already has one (message is shown)."""


class NotSubmitted(ValueError):
    """The document is still a draft, so what it would produce (such as a replenishment list) does not exist yet."""


class PhotoTooLarge(ValueError):
    """An uploaded photo is over the size limit (message is shown to the user)."""


class AlreadyReversed(ValueError):
    """The movement was already reversed; one movement can be reversed once only (message is shown)."""
