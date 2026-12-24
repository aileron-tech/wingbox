# Wingbox 0.32.0

### Changes

- `wingbox inspect --check behavior` traces TypeScript state reads and writes across local calls. It shows which branches control a call, write or return and flags recursive paths with unknown depth.
- The inspector links consecutive direct awaits in one block with `happens-before` edges. These describe source order along that path. They cannot establish that an external operation succeeded.
- `wingbox build` indexes direct TypeScript dependencies. `wingbox watch --ndjson` reads local execution records and separates current observations from historical or invalid ones. A recorded chain can stay current after an unrelated edit.

### Fixes

- The TypeScript parser handles tagged calls with type arguments without shifting the positions of later calls.
