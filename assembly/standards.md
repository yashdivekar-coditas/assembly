# Engineering standards

The repo's own docs (AGENTS.md, CLAUDE.md, CONTRIBUTING.md, README.md) override anything below.

## Smallest complete change
- Solve the whole ticket with the least new code. No option, abstraction, wrapper or config nobody asked for.
- Reuse before writing: a helper or component already in the repo, then the standard library or framework,
  then an installed dependency. Never add a dependency for a few lines.
- Keep the structure the repo already has: its layers, folders, naming and error handling.
- Finish every place the change must reach: callers, types, tests, fixtures, exports, README.

## Tests (red, then green)
- Work in vertical slices: one failing test for one acceptance criterion, then just enough code to pass it, repeat.
- Test behaviour through public interfaces (HTTP routes, exported functions, what a user sees in the browser),
  never private helpers or internal calls.
- Expected values come from the spec or a worked example, never recomputed the way the code computes them.
- Cover the happy path, invalid or missing input, the error path and boundary values.
- Never weaken, skip or delete an existing test to make it pass.

## Clean code
- Names say what a thing does or holds. Functions are verb phrases; booleans read as is/has/can/should.
- One function, one job; keep functions short (about 30 lines) with early returns instead of deep nesting.
- No magic numbers or repeated string literals in logic: name them once.
- Never swallow an error silently; add context when you rethrow.
- Comment only the why the code cannot show. No commented-out code, no TODOs.
- Delete dead code, unused imports and variables you created.

## Quality bar before the gate
- Re-read your diff as a reviewer would: names, function size, nesting, duplication, error paths, tests.
- No function over about 30 lines, no nesting deeper than three levels, no duplicated logic you wrote.
- Every new behaviour has a test, and every error the spec lists is returned with its exact status and message.
- README or API docs describe any new endpoint, option or behaviour.

## Safety
- Validate input at every trust boundary (HTTP handlers, CLI args, public functions) with the repo's
  validation library.
- Parameterised queries only, never SQL built from strings. No secrets in code or commits.
- Strict types: no `any` in TypeScript, full annotations in Python.

## Commits (atomic, Conventional Commits 1.0)
- One logical change per commit, and every commit leaves the build working: a test goes in the same commit
  as the code it proves. Never one bulk commit for work that spans several concerns.
- Split a ticket into commits in this order, skipping groups that don't apply: the core change with its
  tests; schema or config; wiring it into existing code (one commit per area); cleanup; docs and README.
- Title: `<type>(<scope>): <summary>`, at most 60 characters including the prefix, lowercase except
  acronyms, imperative mood ("add", not "added" or "adds"), no full stop.
- Types: feat, fix, refactor (no behaviour change), test, docs, chore, perf, build, ci, style.
- Scope: the module or feature folder touched, e.g. `(tasks)`, `(projects)`; leave it out when the change
  has no single home (`chore: regenerate lockfile`).
- Body: wrap at 72 characters and say why (the problem and the effect), not a repeat of the title.
- A breaking change of an API or behaviour gets `!` before the colon (`feat(api)!: ...`) and a
  `BREAKING CHANGE: <what breaks>` footer.
- The last line is `Refs #<ticket>`.
- Never: vague titles ("fix issue", "update files", "WIP"), `Co-Authored-By` trailers, or any mention of an
  agent, AI, model or tool in a commit.
- Stage files by name (`git add <files>`), not everything at once; never commit build output,
  dependencies or `.env` files.
- Never push, rebase, amend or switch branches: the factory does that.
