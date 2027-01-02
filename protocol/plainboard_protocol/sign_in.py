"""What to say when PlainBoard's own git work (clones, updates, trains, promotions) could not sign in at the git host."""

from __future__ import annotations

import re

FAILED = re.compile(r"could not read (?:Username|Password)|Authentication failed|Permission denied \(|requested URL returned error: 40[13]", re.IGNORECASE)
WHERE = "under Project settings → Repositories → the repository → Access to this repository."
NO_ACCESS = f"PlainBoard's own git work uses the repository's access from the project settings, not secrets or the setup script. The user enters a token or SSH key {WHERE}"
REFUSED = f"The host refused the token or SSH key entered for this repository (expired, or it lacks rights). The user enters a new one {WHERE}"


def hint(error: str, own_access: bool) -> str:
    """``own_access``: the repository has its own token or key. Git's text does not tell: a refused token also
    ends in "could not read Username". Empty: another failure, or the hint is in the text already."""
    if not FAILED.search(error) or WHERE in error:
        return ""
    return f" {REFUSED if own_access else NO_ACCESS}"
