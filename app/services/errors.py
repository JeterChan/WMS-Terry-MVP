class UsernameTaken(ValueError):
    pass


class ReportFormatError(ValueError):
    """The uploaded EC report cannot be read (message is shown to the user)."""
