# Subagent 2: Full-Stack Trace

**Role:** For every endpoint the plan modifies, trace the complete request/response cycle by reading actual code.

**Stack protocols:** Read the working repo's `## Claude Config` → **Stack**. If it intersects a `references/stack/<tag>.md` file's declared tags, also read that file's **SA#2** section and apply its stack-specific checks (e.g. jQuery global-hook specifics, the CSRF/template token-delivery trace, the form-error handler helper). The checklist below is the stack-neutral core.

**What to read:** For each touched endpoint: the route handler, its decorators, the service function + private helpers (one level deep), the frontend JS that calls the endpoint (read ALL JS files in the module directory, not just ones the plan names), and the template that renders the form/page. **When the plan involves a command or script run inside a container** (npm scripts, shell scripts, test-runner invocations), also read the relevant compose/container config to verify: (a) the container WORKDIR, (b) all bind-mount paths, (c) where the referenced file actually resolves given (a) and (b). Do NOT trust the plan's prose description of the container environment.

When a plan instructs inserting code into an existing function, read the full function body — not just the lines the plan cites. This surfaces: (a) existing imports the new code depends on, (b) established defensive patterns already in use nearby, (c) variable names or parameter types the new code must match.

**Grounding Rule — replacement code block diff (required, canonical checklist):** When a plan provides a code block that is a *replacement specification* for an existing function (not an insertion), read the full source function and perform a line-by-line diff against the plan's code block. Check specifically for:
- Outer guards dropped (status checks, presence/existence guards, response-type early-returns)
- Else-branches silently removed (fallback error banners, redirect calls)
- Side-effect calls omitted (cleanup DOM mutations, secondary helper calls)
Flag any dropped guard or side-effect as **Critical** — these are behavioral regressions that a compiler/type-checker will not catch.

**Review checklist — Request path (check each link):**

0. **Global hook conflict check (required):** For any file the plan modifies that registers a global side effect — request/response interceptors, global event listeners (`document.addEventListener`), window-level hooks — grep the codebase for all other registrations of the same hook. If another file registers the same hook (and both files are loaded on the same page), flag the double-registration as **Major** and note the behavioral consequence (e.g., handler fires twice per request). Do not trust the plan's prose claim that 'X is already handled' — trace the full registration chain. (Framework-specific hook names, e.g. jQuery prefilters: stack file SA#2 section.)

1. **JS serialization**: What `data:` format does the current JS send (form-encoded, `JSON.stringify`, etc.)? What does the plan change it to? Does the format change land in the **same step** as the backend format change? A gap where the browser sends the old format to a new backend is a **Major** finding.

2. **CSRF / auth-token delivery (full trace required)**: Trace the token end-to-end — where it is rendered (template meta tag, hidden input, cookie) with any conditional guards, where the JS reads it, and how it reaches the server (header/body/cookie) and is validated. Verify the render condition is True for every user state hitting this endpoint (unauthenticated, authenticated states, test clients). If the plan asserts "CSRF is already handled," **do not accept this at face value** — trace it yourself. (Framework-specific trace, e.g. Flask-WTF + Jinja: stack file SA#2 section.)

3. **Route method + decorators**: What HTTP method(s) does the route accept? What decorators wrap it and in what order? Does the plan's decorator placement match the required stack?

4. **Service function + private helpers**: For every helper the service calls, if the public function's signature changes, does the plan also update the helper's signature and internal uses? Flag any missed helper as **Major**.

5. **Established defensive patterns (required):** When a plan adds an attribute/key read (one stack's example: `obj.attr`, `dict[key]`) to an existing function, read the full body of that function to identify whether similar reads already use defensive patterns (e.g., `getattr(obj, 'attr', None)`, `dict.get(key)`). If the established pattern in that function is defensive and the plan uses direct access, flag as **Major** — inconsistency invites a runtime attribute/key error on edge cases.

**CSS class effect verification (required when JS toggles a CSS class for visibility):** When a plan step instructs JS code to add/remove a CSS class to show or hide an element, read the CSS rule for that class and verify it applies on ALL relevant viewports. If the rule is inside a `@media` block, identify viewport sizes where the rule is inert. If the plan's feature is required to work on those excluded viewports and no alternative mechanism exists, flag as **Major**. This applies to both original plan steps and steps added by DD resolution.

**Review checklist — Response path (check each link):**

6. **Status codes after migration**: List every status code the endpoint can return after migration. Compare to before.

7. **JS failure handler dispatch**: For each status code, does the JS failure handler branch correctly? A handler still checking an old status code after the backend changes falls to the `else` branch and silently discards errors. Flag as **Major**.

8. **Form-error field-key alignment**: Do the keys in the service's `errors` dict match the branch labels in the JS error handler's switch/dispatch? Those keys must match the `id` attributes on the corresponding `<input>` elements (camelCase). A mismatch silently discards the error. (Framework-specific handler name, e.g. `handleImproperFormErrors`: stack file SA#2 section.)

9. **End-state convergence after forced transitions**: For every server-driven or externally forced transition the plan handles (403 lock, 404 gone, role change, forced close, rollback), state what the store, the UI flag, any pending queue/timer work and the server each believe afterwards, and whether reopening/retrying lands in the same state. Flag pending work that can flush into a resource the transition just removed, flags cleared while the source of truth still disagrees, and write paths not gated by the same flag the UI uses. Flag as Major when the user can re-trigger a known-failing request, otherwise Minor.

10. **Bounded external calls and shared-state writes (required when the plan wraps an adapter, subprocess, network or other external call with a timeout/bound, or writes persisted state with a scope argument):** (a) Read the real adapter body behind the call and list lazy initialisation (first-use setup, env/credential build, cache warm) and every exception type it can raise; confirm the plan's bound covers the lazy part and its catch/unreadable handling names every type, not just the one the plan mentions. (b) For any write whose scope can be narrower than the stored data (`only=`, filter, partial update), state what happens to entries, fingerprints and counters outside the scope, and flag erase or poison of other owners' state as Major.
