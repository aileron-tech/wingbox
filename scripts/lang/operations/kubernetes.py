"""Read local manifest structure. No template evaluation, remote dependencies or secret data."""
from collections.abc import Iterator
from pathlib import PurePosixPath
import re


from .compose import compose
from .model import Item, line_at

KUSTOMIZE = ("kustomization.yaml", "kustomization.yml", "kustomization")
_REF = {"configMapRef": "configmap", "configMapKeyRef": "configmap", "configMap": "configmap",
        "secretKeyRef": "secret", "secretRef": "secret", "service": "service"}


def _references(spec: object, namespace: str) -> Iterator[str]:
    seen = set()
    todo = [spec]
    while todo:
        node = todo.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, list):
            todo.extend(node)
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _REF and isinstance(value, dict) and isinstance(value.get("name"), str):
                    yield namespace + _REF[key] + "/" + value["name"]
                elif key in ("secretName", "serviceAccountName", "serviceName") and isinstance(value, str):
                    kind = {"secretName": "secret", "serviceAccountName": "serviceaccount", "serviceName": "service"}[key]
                    yield namespace + kind + "/" + value
                elif isinstance(value, (dict, list)):
                    todo.append(value)


def _paths(doc: dict) -> Iterator[str]:
    for k in ("resources", "bases", "components", "patches", "patchesStrategicMerge", "patchesJson6902"):
        values = doc.get(k)
        if isinstance(values, list):
            for value in values:
                item = value.get("path") if isinstance(value, dict) else value
                if isinstance(item, str) and "\n" not in item and "://" not in item:
                    yield item


def manifests(path: str, text: str) -> Iterator[Item]:
    path = PurePosixPath(path.replace("\\", "/"))
    base = path.name.lower()
    if "templates" in path.parts and ("{{" in text or base.endswith(".tpl")):
        parents = path.parts[::-1].index("templates")
        root = "../" * parents
        yield Item("helm-template", path.name, 1, paths=(root + "Chart.yaml", root + "values.yaml"))
        return
    if base.startswith("values") and base.endswith((".yaml", ".yml")):
        yield Item("helm-values", path.name, 1)
        return
    import yaml

    try:
        for doc in yaml.safe_load_all(text):
            if not isinstance(doc, dict):
                continue
            if base == "chart.yaml":
                deps = doc.get("dependencies")
                names = tuple(d["name"] for d in deps if isinstance(d, dict) and
                              isinstance(d.get("name"), str)) if isinstance(deps, list) else ()
                name = doc.get("name")
                if isinstance(name, str):
                    yield Item("helm-chart", name, 1, names, ("values.yaml", "templates/*.yaml", "templates/*.tpl") +
                               tuple("charts/" + n + "/Chart.yaml" for n in names), name)
            elif base in KUSTOMIZE or doc.get("kind") == "Kustomization":
                yield Item("kustomize", path.parent.name or path.name, 1, paths=tuple(_paths(doc)))
            elif "services" in doc:
                yield from compose(doc, text)
            elif "apiVersion" in doc and isinstance(doc.get("kind"), str):
                meta = doc.get("metadata")
                if not isinstance(meta, dict) or not isinstance(meta.get("name"), str):
                    continue
                namespace = str(meta.get("namespace", "default")) + "/"
                kind, name = doc["kind"].lower(), meta["name"]
                match = re.search(r"(?m)^[ \t]*name:\s*" + re.escape(name) + r"\s*$", text)
                yield Item("k8s-" + kind, name, line_at(text, match.start()) if match else 1,
                           tuple(sorted(set(_references(doc.get("spec"), namespace)))),
                           key=namespace + kind + "/" + name)
    except (yaml.YAMLError, RecursionError, ValueError):
        # The YAML parser can include source contents in errors. Do not copy them into the graph.
        raise ValueError("invalid or unsupported infrastructure YAML") from None
