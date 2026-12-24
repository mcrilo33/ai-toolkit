---
description: "Python decisions that the linter and type checker do not settle: annotations, Google-style docstrings, verb-first function names, data classes, keyword-only parameters, line length"
paths:
  - '**/*.py'
---
# Python Code Style

Where the project configures them, Ruff and pyright settle import order, outdated syntax, bare `except`, mutable defaults and similar idioms. This file holds only the decisions they do not check.

- Write for Python 3.10 or later: built-in generics (`list[str]`), `X | None`, f-strings. `%s` placeholders stay in logging calls, where formatting is lazy.
- Annotate every parameter and the return type of each function you write: pyright checks only the annotations that exist.
- Public functions, classes and modules have a Google-style docstring: a one-line imperative summary ending with a period, then `Args:`, `Returns:` and `Raises:` as they apply. Private helpers (`_name`) and obvious one-liners need none.
- Name a new function after what it does, verb first, so that a call reads as a statement: `build_`/`create_` for a new object, `load_`/`fetch_`/`get_` for existing data, `extract_`/`parse_`/`compute_` for a value derived from an input, `save_` to persist (`write_` only for raw bytes or streams), `record_`/`log_`/`emit_` for an event; then the noun it acts on (`record_run_started`, not `record_started`). Not verb-first: predicates returning `bool` (`is_ready`, `has_input`, `can_retry`), converters and alternative constructors (`from_dict`, `to_json`), and properties, named as the noun they expose (`display_name`, never `get_display_name`).
- A plain data container is a `@dataclass(slots=True)`, so that a mistyped attribute fails instead of creating a field (leave `slots` out only where inheritance needs it), with `frozen=True` when its values do not change after creation.
- A function with more than three parameters puts the secondary ones after `*` (keyword-only), so call sites stay readable.
- Line length is 100. The rest of the layout is what `ruff format` produces, not a matter of taste.
