---
description: "Test economy (when a test earns its place), test layout and names, assertions, mocking, async tests and the integration marker"
paths:
  - '**/test_*.py'
  - '**/tests/**/*.py'
  - '**/conftest.py'
---
# Pytest Conventions

## Test economy

A test earns its place only if it can fail for a reason that matters. Apply these before adding any test.

1. **Extend before adding.** A bug fix first finds the test that should have caught it and adds a case or parameter there. A new test function is for a new behavior.
2. **Name the defect.** Every test catches a defect you can name, in its name or docstring. If no plausible code change turns it red, delete it.
3. **Lowest level that proves it.** One end-to-end test per flow; variations go to the cheapest level that proves them (a parametrized unit case, not another end-to-end run).
4. **Deterministic or gone.** No sleeps, wall clocks or network. A flaky test is fixed or deleted in the same change (deleting needs evidence it is flaky on the base branch too), never retried or given a looser bound.
5. **Tests die with their code.** Removing a mechanism removes its tests in the same change, in their own `test:` commit.
6. **A time limit, no slow lane.** The suite lists a test over the project's per-test time limit and fails one far over it on CI, with no marker to opt out; a slow test is made fast or deleted.

A plan's test strategy lists the tests extended, the tests new, and the net change in test count.

## Conventions

- Follow the project's existing test layout. One test file per source module, named `test_<module>.py`: extend it before creating another, and a second file for the same module is justified only when the first is past the file limit (`code-quality`).
- Name a test `test_<unit>_<scenario>` so that the name states the behavior (`test_parse_handles_empty_string`), never a number. One behavior per test; several `assert` on the same result are fine.
- Test the failure modes that matter as well as the happy path (the error raised, its message, state left unchanged), each as a case at the lowest level that proves it.
- Assert the observable result against an exact expectation (`assert result == expected`, `pytest.raises(..., match=...)`, `pytest.approx` for floats), not truthiness and not internal state: a loose assertion stays green when the behavior breaks.
- Mock only what crosses the boundary of the code under test (network, clock, external service), with `autospec=True` so that a changed signature fails the test. A test that mocks the code's own functions passes whatever that code does.
- Async tests are plain `async def test_...` functions. Use the `asyncio_mode` the project's `pyproject.toml` already sets; when you configure `pytest-asyncio` yourself, set `asyncio_mode = "auto"` so that no test needs a marker.
- `@pytest.mark.integration` marks a test that crosses a real local boundary (filesystem, subprocess, database). Such tests run in the default suite and never use the network.
