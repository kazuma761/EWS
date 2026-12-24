class InvoiceError(Exception):
    """A failure whose message can be shown to the user as it is."""


class UnsupportedDocument(InvoiceError):
    """The file is not one that can be read."""


class ModelUnavailable(InvoiceError):
    """llama-server could not be reached."""


class ModelError(InvoiceError):
    """llama-server answered with an error."""
