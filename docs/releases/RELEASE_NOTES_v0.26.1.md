# Wingbox v0.26.1

## Fixes

- **Generic ambient & namespace type detection in `wingbox dead` / `DEAD001`:** excludes exported PascalCase types, interfaces, and enums referenced in cross-file type positions (`: Type`, `<Type>`, `ns.Type`, `as Type`, `implements Type`, `extends Type`) across languages (TypeScript ambient globals / generated type namespaces, C# `global using`, Java/Go same-package types) while continuing to flag genuinely unused types.
