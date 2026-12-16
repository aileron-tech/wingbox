from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Mapping

from ..interface import FileResult

_SDK_BASE_USINGS: tuple[str, ...] = (
    "System",
    "System.Collections.Generic",
    "System.IO",
    "System.Linq",
    "System.Net.Http",
    "System.Threading",
    "System.Threading.Tasks",
)
_SDK_WORKER_EXTRA: tuple[str, ...] = (
    "Microsoft.Extensions.Configuration",
    "Microsoft.Extensions.DependencyInjection",
    "Microsoft.Extensions.Hosting",
    "Microsoft.Extensions.Logging",
)
_SDK_WEB_EXTRA: tuple[str, ...] = (
    "System.Net.Http.Json",
    "Microsoft.AspNetCore.Builder",
    "Microsoft.AspNetCore.Hosting",
    "Microsoft.AspNetCore.Http",
    "Microsoft.AspNetCore.Routing",
    *_SDK_WORKER_EXTRA,
)
_SDK_IMPLICIT_USINGS: Mapping[str, tuple[str, ...]] = {
    "microsoft.net.sdk": _SDK_BASE_USINGS,
    "microsoft.net.sdk.worker": (*_SDK_BASE_USINGS, *_SDK_WORKER_EXTRA),
    "microsoft.net.sdk.web": (*_SDK_BASE_USINGS, *_SDK_WEB_EXTRA),
    "microsoft.net.sdk.razor": (*_SDK_BASE_USINGS, *_SDK_WEB_EXTRA),
}


def _xml_tag(tag: str) -> str:
    """Local XML tag name without namespace prefix."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _split_msbuild_items(value: str) -> list[str]:
    return [item.strip() for item in value.split(";") if item.strip()]


def _parse_msbuild_file(path: str) -> tuple[str | None, bool | None, list[tuple[str, str]]]:
    """Parse one `.csproj` or `Directory.Build.props` file.

    Returns `(sdk_name_or_None, implicit_usings_or_None, ops)` where each op is
    `("include", namespace)` or `("remove", namespace)`.
    """
    try:
        tree = ET.parse(path)
    except (OSError, ET.ParseError):
        return None, None, []
    root = tree.getroot()
    if _xml_tag(root.tag) != "Project":
        return None, None, []

    sdk: str | None = None
    sdk_attr = root.attrib.get("Sdk", "").strip()
    if sdk_attr:
        first_sdk = _split_msbuild_items(sdk_attr)[0]
        sdk = first_sdk.split("/", 1)[0].strip()

    implicit: bool | None = None
    ops: list[tuple[str, str]] = []

    for child in root:
        tag = _xml_tag(child.tag)
        if tag == "Sdk" and sdk is None:
            name = child.attrib.get("Name", "").strip()
            if name:
                sdk = name.split("/", 1)[0].strip()
        elif tag == "PropertyGroup":
            for prop in child:
                if _xml_tag(prop.tag) == "ImplicitUsings" and prop.text:
                    val = prop.text.strip().lower()
                    if val in ("enable", "true"):
                        implicit = True
                    elif val in ("disable", "false"):
                        implicit = False
        elif tag == "ItemGroup":
            for item in child:
                if _xml_tag(item.tag) != "Using":
                    continue
                if item.attrib.get("Alias") or item.attrib.get("Static", "").strip().lower() == "true":
                    continue
                include_val = item.attrib.get("Include", "").strip()
                if include_val:
                    for ns in _split_msbuild_items(include_val):
                        ops.append(("include", ns))
                remove_val = item.attrib.get("Remove", "").strip()
                if remove_val:
                    for ns in _split_msbuild_items(remove_val):
                        ops.append(("remove", ns))
    return sdk, implicit, ops


def _ancestor_props(folder: str, root: str) -> list[str]:
    """`Directory.Build.props` files from `root` down to `folder` (outermost first)."""
    norm_root = os.path.normpath(root) if root else ""
    start = os.path.normpath(folder) if folder else norm_root
    if not start:
        return []
    chain: list[str] = []
    cur = start
    while True:
        props = os.path.join(cur, "Directory.Build.props")
        if os.path.isfile(props):
            chain.append(props)
        parent = os.path.dirname(cur)
        if not norm_root or cur == norm_root or parent == cur:
            break
        cur = parent
    chain.reverse()
    return chain


def _msbuild_project_usings(project_folders: set[str], root: str) -> dict[str, tuple[str, ...]]:
    """Global usings contributed by `Directory.Build.props`, `*.csproj` `<Using Include/Remove>`,
    and SDK `<ImplicitUsings>enable</ImplicitUsings>` for each project folder."""
    result: dict[str, tuple[str, ...]] = {}
    for folder in sorted(project_folders):
        props_files = _ancestor_props(folder, root)
        csproj_files: list[str] = []
        if folder and os.path.isdir(folder):
            try:
                csproj_files = sorted(
                    os.path.join(folder, name)
                    for name in os.listdir(folder)
                    if name.endswith(".csproj")
                )
            except OSError:
                csproj_files = []
        sdk: str | None = None
        implicit: bool | None = None
        ops: list[tuple[str, str]] = []
        for cfg in [*props_files, *csproj_files]:
            cfg_sdk, cfg_implicit, cfg_ops = _parse_msbuild_file(cfg)
            if cfg_sdk is not None:
                sdk = cfg_sdk
            if cfg_implicit is not None:
                implicit = cfg_implicit
            ops.extend(cfg_ops)
        namespaces: list[str] = []
        if implicit:
            sdk_key = (sdk or "Microsoft.NET.Sdk").lower()
            for ns in _SDK_IMPLICIT_USINGS.get(sdk_key, _SDK_BASE_USINGS):
                if ns not in namespaces:
                    namespaces.append(ns)
        for kind, ns in ops:
            if kind == "include":
                if ns not in namespaces:
                    namespaces.append(ns)
            elif kind == "remove":
                if ns in namespaces:
                    namespaces.remove(ns)
        if namespaces:
            result[folder] = tuple(namespaces)
    return result


def _project_folders(paths: list[str], root: str) -> dict[str, str]:
    """For every path, the nearest folder above it, not above root, that holds a project file (*.csproj);
    "" when there is none. The files of one project folder are compiled together."""
    root = os.path.normpath(root) if root else ""
    holds_project: dict[str, bool] = {}
    folder_of: dict[str, str] = {}
    projects: dict[str, str] = {}
    for path in paths:
        visited: list[str] = []
        folder = os.path.dirname(path)
        found = ""
        while True:
            if folder in folder_of:
                found = folder_of[folder]
                break
            visited.append(folder)
            if folder not in holds_project:
                try:
                    holds_project[folder] = any(name.endswith(".csproj") for name in os.listdir(folder))
                except OSError:
                    holds_project[folder] = False
            if holds_project[folder]:
                found = folder
                break
            parent = os.path.dirname(folder)
            if not root or folder == root or parent == folder:
                break
            folder = parent
        for visited_folder in visited:
            folder_of[visited_folder] = found
        projects[path] = found
    return projects


@dataclass(frozen=True)
class BoundCSharpLanguage:
    # full type name -> (node id, every declaration of the file is `partial`, project folder) per declaring file
    declarations: Mapping[str, tuple[tuple[str, bool, str], ...]]
    projects: Mapping[str, str]   # path -> project folder
    # path -> simple name -> the full type names it binds to in that file; () for a name two namespaces of
    # one level declare (the compiler rejects it as ambiguous)
    bindings: Mapping[str, Mapping[str, tuple[str, ...]]]
    namespaces: Mapping[str, frozenset[str]]   # path -> the namespaces searched for its simple names
    explicit: Mapping[str, frozenset[str]]   # path -> the targets of its alias, static usings, and qualified refs
    # path -> ordered namespace levels (including global & MSBuild usings) for on-demand symbol resolution
    levels: Mapping[str, tuple[tuple[str, ...], ...]]
    ordered: Mapping[str, bool]
    simple_names: Mapping[str, frozenset[str]]   # simple type name -> all declared full names
    # (namespace, method_name) -> ((node_id, class_name, project_folder), ...)
    extension_methods: Mapping[tuple[str, str], tuple[tuple[str, str, str], ...]]
    # path -> method_name -> (target_node_id, (call_lines...))
    extension_bindings: Mapping[str, Mapping[str, tuple[str, tuple[int, ...]]]]
    # path -> extra qualified targets resolved via global/MSBuild/enclosing usings
    qualified_targets: Mapping[str, tuple[str, ...]]

    @classmethod
    def create(cls, path_to_id: Mapping[str, str], root: str = "") -> BoundCSharpLanguage:
        from .parser import CSharpFileScope, csharp_file_scope

        scopes: dict[str, CSharpFileScope] = {}
        for path in sorted(path_to_id):
            if not path.endswith(".cs"):
                continue
            try:
                with open(path, "r", encoding="utf-8-sig", errors="replace") as source:
                    content = source.read()
                scopes[path] = csharp_file_scope(content)
            except (OSError, RecursionError) as error:
                print(
                    f"[code-graph] Cannot index C# declarations from {path}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        projects = _project_folders(list(scopes), root)
        msbuild_usings = _msbuild_project_usings(set(projects.values()), root)

        declared: dict[str, dict[str, tuple[bool, str]]] = {}
        simple_names: dict[str, set[str]] = {}
        global_usings: dict[str, list[str]] = {
            proj: list(ns_list) for proj, ns_list in msbuild_usings.items()
        }
        ext_methods_raw: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
        ext_names: set[str] = set()

        for path, scope in scopes.items():
            node_id = path_to_id[path]
            project = projects[path]
            for full_name, partial in scope.declared:
                by_file = declared.setdefault(full_name, {})
                was_partial = by_file.get(node_id, (True, ""))[0]
                by_file[node_id] = (was_partial and partial, project)
                simple_names.setdefault(full_name.rpartition(".")[2], set()).add(full_name)
            for namespace in scope.global_usings:
                if namespace not in global_usings.setdefault(project, []):
                    global_usings[project].append(namespace)
            for ns, cls_name, mname in scope.extension_methods:
                key = (ns, mname)
                entry = (node_id, cls_name, project)
                bucket = ext_methods_raw.setdefault(key, [])
                if entry not in bucket:
                    bucket.append(entry)
                ext_names.add(mname)

        declared_frozen = {
            full_name: tuple(sorted((nid, partial, proj) for nid, (partial, proj) in by_file.items()))
            for full_name, by_file in declared.items()
        }
        ext_methods = {
            key: tuple(sorted(entries))
            for key, entries in ext_methods_raw.items()
        }

        def pick_targets(full_name: str, project: str) -> tuple[str, ...]:
            decls = declared_frozen.get(full_name, ())
            if not decls:
                return ()
            own = [d for d in decls if d[2] == project]
            if not own and len({d[2] for d in decls}) > 1:
                return ()
            group = own or decls
            if len(group) == 1 or all(partial for _nid, partial, _proj in group):
                return tuple(nid for nid, _partial, _proj in group)
            return ()

        def pick_ext_target(
            method_name: str,
            file_levels: list[tuple[str, ...]],
            is_ordered: bool,
            project: str,
            self_id: str,
        ) -> str | None:
            level_hits: list[list[tuple[str, str, str]]] = []
            for level in file_levels:
                found: list[tuple[str, str, str]] = []
                seen_nids: set[str] = set()
                for ns in level:
                    for entry in ext_methods.get((ns, method_name), ()):
                        if entry[0] not in seen_nids:
                            seen_nids.add(entry[0])
                            found.append(entry)
                if found:
                    level_hits.append(found)
            if not level_hits:
                return None
            candidates = level_hits[0] if is_ordered else [
                e for group in level_hits for e in group
            ]
            # Deduplicate by node_id
            unique_by_id: dict[str, tuple[str, str, str]] = {}
            for entry in candidates:
                unique_by_id.setdefault(entry[0], entry)
            deduped = list(unique_by_id.values())
            own = [e for e in deduped if e[2] == project]
            group = own or deduped
            if not own and len({e[2] for e in group}) > 1:
                return None
            if len(group) == 1:
                return group[0][0] if group[0][0] != self_id else None
            return None

        bindings: dict[str, dict[str, tuple[str, ...]]] = {}
        namespaces: dict[str, frozenset[str]] = {}
        all_levels: dict[str, tuple[tuple[str, ...], ...]] = {}
        ordered_map: dict[str, bool] = {}
        ext_bindings: dict[str, dict[str, tuple[str, tuple[int, ...]]]] = {}
        qualified_targets: dict[str, tuple[str, ...]] = {}

        for path, scope in scopes.items():
            project = projects[path]
            self_id = path_to_id[path]
            file_levels = [level for level in (*scope.levels, tuple(global_usings.get(project, ()))) if level]
            all_levels[path] = tuple(file_levels)
            ordered_map[path] = scope.ordered
            namespaces[path] = frozenset(namespace for level in file_levels for namespace in level)

            bound: dict[str, tuple[str, ...]] = {}
            for name in scope.referenced & simple_names.keys():
                matches = [
                    sorted({
                        full_name
                        for namespace in level
                        if (full_name := f"{namespace}.{name}" if namespace else name) in simple_names[name]
                    })
                    for level in file_levels
                ]
                if scope.ordered:
                    first = next((found for found in matches if found), [])
                    if first:
                        bound[name] = tuple(first) if len(first) == 1 else ()
                elif any(matches):
                    bound[name] = tuple(sorted({full_name for found in matches for full_name in found}))
            bindings[path] = bound

            # Extension method bindings for invoked members in this file
            file_ext: dict[str, tuple[str, tuple[int, ...]]] = {}
            for mname, lines in scope.invoked_members:
                if mname not in ext_names:
                    continue
                target_id = pick_ext_target(mname, file_levels, scope.ordered, project, self_id)
                if target_id is not None:
                    file_ext[mname] = (target_id, lines)
            if file_ext:
                ext_bindings[path] = file_ext

            # Qualified references (including nested `Outer.Inner` via global/MSBuild usings)
            q_found: set[str] = set()
            for qname in scope.qualified:
                candidate = qname
                resolved_direct = ()
                while candidate:
                    resolved_direct = pick_targets(candidate, project)
                    if resolved_direct:
                        break
                    candidate, sep, _ = candidate.rpartition(".")
                    if not sep:
                        break
                if resolved_direct:
                    q_found.update(resolved_direct)
                    continue
                # Try relative to in-scope namespaces (e.g. `Outer.Inner` with `global using`)
                for level in file_levels:
                    hits: set[str] = set()
                    for ns in level:
                        cand = f"{ns}.{qname}" if ns else qname
                        while cand:
                            t = pick_targets(cand, project)
                            if t:
                                hits.update(t)
                                break
                            cand, sep, _ = cand.rpartition(".")
                            if not sep or cand == ns:
                                break
                    if hits:
                        q_found.update(hits)
                        if scope.ordered:
                            break
            q_found.discard(self_id)
            if q_found:
                qualified_targets[path] = tuple(sorted(q_found))

        return cls(
            declarations=declared_frozen,
            projects=projects,
            bindings=bindings,
            namespaces=namespaces,
            explicit={path: scope.explicit for path, scope in scopes.items()},
            levels=all_levels,
            ordered=ordered_map,
            simple_names={k: frozenset(v) for k, v in simple_names.items()},
            extension_methods=ext_methods,
            extension_bindings=ext_bindings,
            qualified_targets=qualified_targets,
        )

    def _targets(self, full_name: str, project: str) -> tuple[str, ...]:
        """The files that declare the type as the project of the reader sees it: one file, or every file
        when all declare it `partial`; none when the name stands for several types."""
        declarations = self.declarations.get(full_name, ())
        if not declarations:
            return ()
        own = [declaration for declaration in declarations if declaration[2] == project]
        if not own and len({declaration[2] for declaration in declarations}) > 1:
            return ()
        group = own or declarations
        if len(group) == 1 or all(partial for _node_id, partial, _project in group):
            return tuple(node_id for node_id, _partial, _project in group)
        return ()

    def _resolve_scope_name(self, name: str, source_path: str) -> str | None:
        """Resolve a simple C# type name in the scope of `source_path` (for SymbolIndex)."""
        project = self.projects.get(source_path, "")
        bound = self.bindings.get(source_path, {}).get(name)
        if bound is not None:
            for full_name in bound:
                targets = self._targets(full_name, project)
                if targets:
                    return targets[0]
            return None
        candidates = self.simple_names.get(name)
        if not candidates:
            return None
        file_levels = self.levels.get(source_path, ())
        is_ordered = self.ordered.get(source_path, True)
        matches = [
            sorted({
                full_name
                for ns in level
                if (full_name := f"{ns}.{name}" if ns else name) in candidates
            })
            for level in file_levels
        ]
        if is_ordered:
            first = next((found for found in matches if found), [])
            if len(first) == 1:
                targets = self._targets(first[0], project)
                return targets[0] if targets else None
            return None
        all_found = sorted({full_name for found in matches for full_name in found})
        if len(all_found) == 1:
            targets = self._targets(all_found[0], project)
            return targets[0] if targets else None
        return None

    def _resolve_type_path(self, dotted: str, source_path: str) -> str | None:
        """Resolve a dotted type name (fully-qualified or `Outer.Inner` in scope) for SymbolIndex."""
        project = self.projects.get(source_path, "")
        targets = self._targets(dotted, project)
        if targets:
            return targets[0]
        file_levels = self.levels.get(source_path, ())
        is_ordered = self.ordered.get(source_path, True)
        for level in file_levels:
            hits: list[str] = []
            for ns in level:
                cand = f"{ns}.{dotted}" if ns else dotted
                t = self._targets(cand, project)
                if t:
                    hits.extend(t)
            unique = sorted(set(hits))
            if unique:
                return unique[0] if len(unique) == 1 else None
            if is_ordered and hits:
                break
        return None

    def _resolve_extension(self, method_name: str, source_path: str) -> str | None:
        """Resolve an extension method name in the scope of `source_path` (for SymbolIndex)."""
        bound = self.extension_bindings.get(source_path, {}).get(method_name)
        if bound is not None:
            return bound[0]
        project = self.projects.get(source_path, "")
        file_levels = self.levels.get(source_path, ())
        is_ordered = self.ordered.get(source_path, True)
        for level in file_levels:
            entries: dict[str, tuple[str, str, str]] = {}
            for ns in level:
                for entry in self.extension_methods.get((ns, method_name), ()):
                    entries.setdefault(entry[0], entry)
            if not entries:
                continue
            deduped = list(entries.values())
            own = [e for e in deduped if e[2] == project]
            group = own or deduped
            if not own and len({e[2] for e in group}) > 1:
                return None
            if len(group) == 1:
                return group[0][0]
            if is_ordered:
                return None
        return None

    def _resolve(self, import_name: str, source_path: str) -> tuple[str, ...]:
        project = self.projects.get(source_path, "")
        if import_name not in self.explicit.get(source_path, frozenset()):
            namespace, _, name = import_name.rpartition(".")
            bound = self.bindings.get(source_path, {}).get(name)
            if (
                bound is not None
                and import_name not in bound
                and namespace in self.namespaces.get(source_path, frozenset())
            ):
                return ()   # the name binds to the type of a nearer namespace, or to none
        candidate = import_name
        while candidate:
            targets = self._targets(candidate, project)
            if targets:
                return targets
            candidate, separator, _ = candidate.rpartition(".")
            if not separator:
                break
        return ()

    def resolve_import(self, import_name: str, source_path: str) -> str | None:
        if import_name.startswith("@scope:"):
            return self._resolve_scope_name(import_name[7:], source_path)
        if import_name.startswith("@type:"):
            return self._resolve_type_path(import_name[6:], source_path)
        if import_name.startswith("@ext:"):
            return self._resolve_extension(import_name[5:], source_path)
        targets = self._resolve(import_name, source_path)
        return targets[0] if targets else None

    def resolve_additional_imports(self, result: FileResult) -> tuple[str, ...]:
        """The types and extension methods the file binds to that no single `using` states alone:
        types of enclosing/global/MSBuild namespaces, partial type files, qualified nested refs, and
        in-scope extension method declaring files."""
        project = self.projects.get(result.path, "")
        found: set[str] = set()
        for bound in self.bindings.get(result.path, {}).values():
            for full_name in bound:
                found.update(self._targets(full_name, project))
        for import_name in result.imports:
            targets = self._resolve(import_name, result.path)
            if len(targets) > 1:
                found.update(targets)
        for target_id, _lines in self.extension_bindings.get(result.path, {}).values():
            found.add(target_id)
        found.update(self.qualified_targets.get(result.path, ()))
        return tuple(sorted(found))

    def additional_import_lines(self, result: FileResult) -> dict[str, list[int]]:
        """Partial type files with their using lines, plus extension method declaring files with their call lines."""
        lines: dict[str, set[int]] = {}
        for import_name, stated in result.import_lines.items():
            targets = self._resolve(import_name, result.path)
            if len(targets) > 1:
                for node_id in targets:
                    lines.setdefault(node_id, set()).update(stated)
        for target_id, call_lines in self.extension_bindings.get(result.path, {}).values():
            if call_lines:
                lines.setdefault(target_id, set()).update(call_lines)
        return {node_id: sorted(found) for node_id, found in lines.items()}
