# Wingbox 0.31.2

### Changes

- Wingbox 0.31.2 and all its current components are licensed under AGPL-3.0-only. NOTICE preserves the MIT notice for earlier releases.

### Fixes

- In C and C++, SEC002 locates external logging calls in the syntax tree. A comment or string containing a sink name no longer produces a finding.
- TypeScript method lookups now report the method's own lines. Callers and flow follow qualified calls through `this`, including calls in arrow callbacks. A fallback to module dependencies is marked incomplete.
- Symbol usage lookup now loads the Vue helpers from the installed package.
