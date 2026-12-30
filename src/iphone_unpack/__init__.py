"""iPhone Unpack: turn an iPhone or iPad backup into ordinary folders."""

__version__ = "0.1.0"


class Problem(Exception):
    """Something the user can understand and act on. The text is shown as it is."""


class Cancelled(Exception):
    """The user pressed cancel."""
