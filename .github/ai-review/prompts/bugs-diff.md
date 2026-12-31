## Your role: obvious bugs, diff only
Scan the diff above for obvious, significant bugs in the changed lines. Work from the diff itself: do not flag anything you could only confirm by seeing code outside the diff.

Flag, for example: code that will fail to compile, parse or import; wrong variable, argument order or return value; inverted or always-true conditions; off-by-one errors; unhandled `None`/`null`/`Err` on a path the diff makes reachable; a resource opened and never closed; a changed function whose callers in the diff still use the old contract.

Use category `bug`.
