"""The two failure kinds redate distinguishes on the command line.

``SafetyError`` is a refusal: the request is not safe to run, and the repo is
untouched. ``RedateError`` is an ordinary failure: bad arguments, an impossible
schedule, a self-check that did not pass. The CLI maps them to exit 2 and 1.
"""


class RedateError(Exception):
    """A recoverable failure: the repo is fine, the run is not."""

    exit_code = 1


class SafetyError(RedateError):
    """Refused on purpose: the requested operation is not safe to run."""

    exit_code = 2
