"""Unit tests for deterministic Infrastructure Security Gates (INFRA001-INFRA004)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from scripts import infra_gates
from scripts.infra_gates import (
    INFRA_FAMILY,
    INFRA_RULE_CATALOG,
    GateFinding,
    evaluate_infra_gates,
)


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Contract, catalog, determinism & graceful fallback
# ---------------------------------------------------------------------------


def _case_rule_catalog_and_finding_contract(tmp_path: Path) -> None:
    assert set(INFRA_RULE_CATALOG.keys()) == {"INFRA001", "INFRA002", "INFRA003", "INFRA004", "INFRA005"}
    for meta in INFRA_RULE_CATALOG.values():
        assert meta["family"] == INFRA_FAMILY
        assert meta["severity"] in ("error", "warning")
        assert meta["title"]
        assert meta["description"]

    _write(
        tmp_path,
        "k8s/rbac.yaml",
        """apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: super-reader
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    verbs: ["get", "list", "watch"]
""",
    )
    findings = evaluate_infra_gates(tmp_path)
    assert len(findings) == 1
    f = findings[0]
    assert isinstance(f, GateFinding)
    d = f.to_dict()
    assert set(d.keys()) == {
        "rule_id",
        "family",
        "severity",
        "file",
        "line",
        "end_line",
        "symbol",
        "message",
        "hint",
        "fingerprint",
        "metadata",
    }
    assert len(f.fingerprint) == 32
    assert f.fingerprint == f.fingerprint.lower()
    # Deterministic across repeated runs
    assert evaluate_infra_gates(tmp_path) == findings


def _case_graceful_handling_of_missing_root_empty_scope_malformed_yaml_and_helm(tmp_path: Path) -> None:
    assert evaluate_infra_gates(tmp_path / "does-not-exist") == []
    assert evaluate_infra_gates(tmp_path) == []

    _write(tmp_path, "k8s/broken.yaml", "kind: Deployment\nmetadata:\n  name: [unterminated\n")
    _write(tmp_path, "charts/app/Chart.yaml", "apiVersion: v2\nname: app\nversion: 0.1.0\n")
    _write(
        tmp_path,
        "charts/app/templates/deployment.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ include "app.fullname" . }}
spec:
  template:
    spec:
      containers:
        - name: app
          image: {{ .Values.image.repository }}:{{ .Values.image.tag }}
""",
    )
    assert evaluate_infra_gates(tmp_path) == []
    assert evaluate_infra_gates(tmp_path, scoped_files=[]) == []


def _case_offline_fallback_yaml_parser_without_pyyaml(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "k8s/rbac.yaml",
        """apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: pod-exec-role
rules:
  - apiGroups: [""]
    resources: ["pods/exec"]
    verbs: ["create"]
""",
    )
    _write(
        tmp_path,
        "k8s/deploy.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
spec:
  template:
    spec:
      containers:
        - name: web
          image: nginx:1.25
          securityContext:
            runAsNonRoot: false
""",
    )
    with (
        mock.patch.object(infra_gates, "_HAS_YAML", False),
        mock.patch.object(infra_gates, "yaml", None),
        mock.patch.object(infra_gates, "_infra_topo", None),
    ):
        findings = evaluate_infra_gates(tmp_path)
        rule_ids = {f.rule_id for f in findings}
        assert "INFRA002" in rule_ids
        assert "INFRA003" in rule_ids
        assert any(f.rule_id == "INFRA002" and f.severity == "error" for f in findings)


# ---------------------------------------------------------------------------
# INFRA001: NetworkPolicy Overlay Parity
# ---------------------------------------------------------------------------


_NETPOL_YAML = """apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: browserless-network-policy
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: web-navigator-browserless
  policyTypes:
    - Ingress
    - Egress
"""


def _case_infra001_browserless_network_policy_dev_vs_prod_fr_repro(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".k8s/base/kustomization.yaml",
        "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: []\n",
    )
    _write(tmp_path, ".k8s/overlays/dev/browserless-network-policy.yaml", _NETPOL_YAML)
    _write(
        tmp_path,
        ".k8s/overlays/dev/kustomization.yaml",
        """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../../base
  - browserless-network-policy.yaml
""",
    )
    _write(
        tmp_path,
        ".k8s/overlays/prod-fr/kustomization.yaml",
        """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../../base
""",
    )
    # Local overlay should NOT trigger parity failures
    _write(
        tmp_path,
        ".k8s/overlays/local/kustomization.yaml",
        """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../../base
""",
    )

    findings = evaluate_infra_gates(tmp_path)
    infra001 = [f for f in findings if f.rule_id == "INFRA001"]
    assert len(infra001) == 1
    f = infra001[0]
    assert f.severity == "error"
    assert f.file == ".k8s/overlays/prod-fr/kustomization.yaml"
    assert "browserless-network-policy" in f.message
    assert "overlays/dev" in f.message
    assert "overlays/prod-fr" in f.message


def _case_infra001_multi_env_stage_prod_and_unwired_on_disk(tmp_path: Path) -> None:
    _write(tmp_path, "k8s/overlays/dev/browserless-network-policy.yaml", _NETPOL_YAML)
    _write(
        tmp_path,
        "k8s/overlays/dev/kustomization.yaml",
        "resources:\n  - browserless-network-policy.yaml\n",
    )
    # Stage has file AND wires it
    _write(tmp_path, "k8s/overlays/stage/browserless-network-policy.yaml", _NETPOL_YAML)
    _write(
        tmp_path,
        "k8s/overlays/stage/kustomization.yaml",
        "resources:\n  - browserless-network-policy.yaml\n",
    )
    # prod-fr has file on disk but forgot to include it in kustomization resources
    _write(tmp_path, "k8s/overlays/prod-fr/browserless-network-policy.yaml", _NETPOL_YAML)
    _write(tmp_path, "k8s/overlays/prod-fr/kustomization.yaml", "resources:\n  - ../../base\n")
    # prod-ru is missing the file completely
    _write(tmp_path, "k8s/overlays/prod-ru/kustomization.yaml", "resources:\n  - ../../base\n")

    infra001 = [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA001"]
    by_file = {f.file: f for f in infra001}
    assert set(by_file.keys()) == {
        "k8s/overlays/prod-fr/kustomization.yaml",
        "k8s/overlays/prod-ru/kustomization.yaml",
    }
    assert by_file["k8s/overlays/prod-fr/kustomization.yaml"].metadata["unwired_on_disk"] is True
    assert by_file["k8s/overlays/prod-ru/kustomization.yaml"].metadata["unwired_on_disk"] is False


def _case_infra001_satisfied_via_base_or_pod_selector_and_scoping(tmp_path: Path) -> None:
    # Base provides the policy -> dev and prod both inherit ../../base -> 0 findings
    _write(tmp_path, "k8s/base/browserless-network-policy.yaml", _NETPOL_YAML)
    _write(
        tmp_path,
        "k8s/base/kustomization.yaml",
        "resources:\n  - browserless-network-policy.yaml\n",
    )
    _write(tmp_path, "k8s/overlays/dev/kustomization.yaml", "resources:\n  - ../../base\n")
    _write(tmp_path, "k8s/overlays/prod/kustomization.yaml", "resources:\n  - ../../base\n")
    assert [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA001"] == []

    # Second overlay group with env-prefixed names but identical podSelector -> 0 findings
    _write(
        tmp_path,
        "svc/overlays/dev/dev-api-netpol.yaml",
        """apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: dev-api-netpol
spec:
  podSelector:
    matchLabels:
      app: api
""",
    )
    _write(
        tmp_path,
        "svc/overlays/prod/prod-api-netpol.yaml",
        """apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: prod-api-netpol
spec:
  podSelector:
    matchLabels:
      app: api
""",
    )
    assert [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA001"] == []

    # Third overlay group with real drift: verify scoping ignores unrelated edits
    _write(tmp_path, "drift/overlays/dev/browserless-network-policy.yaml", _NETPOL_YAML)
    _write(tmp_path, "drift/overlays/prod/kustomization.yaml", "resources: []\n")
    _write(tmp_path, "src/index.ts", "export const ok = true;\n")

    assert evaluate_infra_gates(tmp_path, scoped_files=["src/index.ts"]) == []
    scoped_hits = evaluate_infra_gates(
        tmp_path, scoped_files=["drift/overlays/dev/browserless-network-policy.yaml"]
    )
    assert any(f.rule_id == "INFRA001" for f in scoped_hits)

    # Exemption via config
    exempt_hits = evaluate_infra_gates(
        tmp_path,
        config={"infra": {"network_policy_exempt_overlays": ["prod"]}},
    )
    assert [f for f in exempt_hits if f.rule_id == "INFRA001"] == []


# ---------------------------------------------------------------------------
# INFRA002: Pod / Container securityContext Hardening
# ---------------------------------------------------------------------------


def _case_infra002_hardened_workload_and_custom_service_account_pass(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "k8s/base/api-deployment.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: api-gateway
spec:
  template:
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
      containers:
        - name: api
          image: ghcr.io/org/api:1.0.0
          securityContext:
            allowPrivilegeEscalation: false
            capabilities:
              drop:
                - ALL
""",
    )
    # Custom serviceAccountName exempts automountServiceAccountToken: false
    _write(
        tmp_path,
        "k8s/base/controller-deployment.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: k8s-controller
spec:
  template:
    spec:
      serviceAccountName: controller-sa
      containers:
        - name: controller
          image: ghcr.io/org/controller:1.0.0
          securityContext:
            runAsNonRoot: true
            allowPrivilegeEscalation: false
            capabilities:
              drop: ["ALL"]
""",
    )
    assert [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA002"] == []


def _case_infra002_flags_missing_and_explicitly_insecure_controls(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "k8s/base/insecure-deployment.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: web-navigator-api-gateway
spec:
  template:
    spec:
      serviceAccountName: default
      containers:
        - name: api
          image: upgraide/web-navigator-api-gateway:latest
          securityContext:
            runAsNonRoot: false
            allowPrivilegeEscalation: true
            capabilities:
              add: ["SYS_ADMIN"]
""",
    )
    _write(
        tmp_path,
        "k8s/base/unhardened-cronjob.yaml",
        """apiVersion: batch/v1
kind: CronJob
metadata:
  name: nightly-cleanup
spec:
  schedule: "0 2 * * *"
  jobTemplate:
    spec:
      template:
        spec:
          containers:
            - name: cleaner
              image: alpine:3.20
""",
    )

    infra002 = [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA002"]
    api_container = [f for f in infra002 if f.symbol == "Deployment/web-navigator-api-gateway:api"]
    assert len(api_container) == 1
    assert api_container[0].severity == "error"
    assert "runAsNonRoot: false" in api_container[0].message
    assert "allowPrivilegeEscalation: true" in api_container[0].message
    assert "SYS_ADMIN" in api_container[0].message
    assert "capabilities.drop missing 'ALL'" in api_container[0].message

    api_pod = [f for f in infra002 if f.symbol == "Deployment/web-navigator-api-gateway"]
    assert len(api_pod) == 1
    assert api_pod[0].severity == "warning"
    assert "automountServiceAccountToken" in api_pod[0].message

    cron_container = [f for f in infra002 if f.symbol == "CronJob/nightly-cleanup:cleaner"]
    assert len(cron_container) == 1
    assert cron_container[0].severity == "warning"
    assert "runAsNonRoot: true missing" in cron_container[0].message
    assert "allowPrivilegeEscalation: false missing" in cron_container[0].message
    assert "capabilities.drop missing 'ALL'" in cron_container[0].message


def _case_infra002_kustomize_patch_overlays_no_false_positives_but_catch_explicit_downgrade(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        ".k8s/overlays/prod/kustomization.yaml",
        """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ../../base
patches:
  - path: image-override.yaml
  - path: replicas-patch.yaml
  - path: vault-env-patch.yaml
  - path: insecure-override-patch.yaml
""",
    )
    # Image-only strategic-merge patch (not named *patch*, declared in kustomization patches)
    _write(
        tmp_path,
        ".k8s/overlays/prod/image-override.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
spec:
  template:
    spec:
      containers:
        - name: api
          image: ghcr.io/org/api:v2.1.0
""",
    )
    # Replicas-only strategic-merge patch
    _write(
        tmp_path,
        ".k8s/overlays/prod/replicas-patch.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
spec:
  replicas: 5
""",
    )
    # Env-only patch (like vault-api-patch.yaml)
    _write(
        tmp_path,
        ".k8s/overlays/prod/vault-env-patch.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
spec:
  template:
    spec:
      serviceAccountName: deploy-sa
      containers:
        - name: api
          env:
            - name: SECRETS_FILE
              value: /vault/secrets/config.env
""",
    )
    # Minimal image-only patch under overlays/ even without kustomization ref
    _write(
        tmp_path,
        ".k8s/overlays/stage/api-image.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
spec:
  template:
    spec:
      containers:
        - name: api
          image: ghcr.io/org/api:stage
""",
    )
    # Patch that EXPLICITLY weakens securityContext MUST still be flagged as error!
    _write(
        tmp_path,
        ".k8s/overlays/prod/insecure-override-patch.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: api
spec:
  template:
    spec:
      containers:
        - name: api
          securityContext:
            privileged: true
""",
    )

    infra002 = [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA002"]
    assert len(infra002) == 1
    assert infra002[0].file == ".k8s/overlays/prod/insecure-override-patch.yaml"
    assert infra002[0].severity == "error"
    assert "privileged: true" in infra002[0].message


# ---------------------------------------------------------------------------
# INFRA003: Dangerous RBAC (ClusterRole / Role)
# ---------------------------------------------------------------------------


def _case_infra003_flags_secrets_crud_cluster_read_and_pods_exec_attach(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "k8s/rbac-bad.yaml",
        """apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: secret-writer
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    verbs: ["get", "create", "patch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: cluster-secret-reader
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: debug-exec
rules:
  - apiGroups: [""]
    resources: ["pods/exec", "pods/attach"]
    verbs: ["create"]
""",
    )
    # Safe RBAC roles should NOT trigger findings
    _write(
        tmp_path,
        "k8s/rbac-safe.yaml",
        """apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: scoped-secret-reader
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["app-tls"]
    verbs: ["get"]
  - apiGroups: [""]
    resources: ["configmaps"]
    verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: custom-crd-manager
rules:
  - apiGroups: ["external-secrets.io"]
    resources: ["externalsecrets"]
    verbs: ["get", "list", "watch", "update"]
""",
    )

    infra003 = [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA003"]
    assert len(infra003) == 3
    assert all(f.severity == "error" for f in infra003)
    assert all(f.file == "k8s/rbac-bad.yaml" for f in infra003)

    by_sym = {f.symbol: f for f in infra003}
    assert set(by_sym.keys()) == {
        "Role/secret-writer",
        "ClusterRole/cluster-secret-reader",
        "Role/debug-exec",
    }
    assert "create" in by_sym["Role/secret-writer"].message
    assert "cluster-wide" in by_sym["ClusterRole/cluster-secret-reader"].message
    assert "pods/exec" in by_sym["Role/debug-exec"].message

    # Config exemption
    exempt = evaluate_infra_gates(
        tmp_path,
        config={"infra": {"rbac_exempt_roles": ["debug-exec"]}},
    )
    assert {f.symbol for f in exempt if f.rule_id == "INFRA003"} == {
        "Role/secret-writer",
        "ClusterRole/cluster-secret-reader",
    }


# ---------------------------------------------------------------------------
# INFRA004: Caddyfile Security Headers & CORS
# ---------------------------------------------------------------------------


def _case_infra004_caddyfile_headers_snippets_exempt_blocks_and_insecure_cors(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "gateway/Caddyfile",
        """{
    email admin@example.com
    auto_https disable_redirects
}

(security_headers) {
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"
        X-Content-Type-Options "nosniff"
        X-Frame-Options "DENY"
        Referrer-Policy "strict-origin-when-cross-origin"
    }
}

# Plain HTTP / :80 redirect & health block -> MUST be skipped
http:// {
    @health path /healthz
    respond @health 200
    redir https://{host}{uri} 308
}

:80 {
    redir https://{host}{uri} permanent
}

# Redirect-only HTTPS domain -> MUST be skipped
old.example.com {
    redir https://app.example.com{uri} permanent
}

# Internal health-only block -> MUST be skipped
health.internal.local {
    handle /healthz {
        respond 200
    }
}

# Properly hardened public site with HTTPS-only CORS -> 0 findings
app.example.com {
    import security_headers
    @valid_origin {
        header_regexp Origin "^https://([a-zA-Z0-9-]+\\.)*example\\.com$"
    }
    header @valid_origin {
        Access-Control-Allow-Origin "{http.request.header.Origin}"
        Access-Control-Allow-Credentials "true"
    }
    reverse_proxy app:3000
}

# Public site missing baseline security headers -> INFRA004 warning
admin.example.com {
    reverse_proxy admin:3000
}

# Public site with insecure https?:// CORS + Allow-Credentials: true -> INFRA004 error
iam.example.com {
    import security_headers
    @valid_origin {
        header_regexp Origin "^https?://([a-zA-Z0-9-]+\\.)*example\\.com$"
    }
    header @valid_origin {
        Access-Control-Allow-Origin "{http.request.header.Origin}"
        Access-Control-Allow-Credentials "true"
    }
    reverse_proxy iam:4000
}
""",
    )

    infra004 = [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA004"]
    assert len(infra004) == 2

    admin_findings = [f for f in infra004 if f.symbol == "admin.example.com"]
    assert len(admin_findings) == 1
    assert admin_findings[0].severity == "warning"
    for hdr in ("Strict-Transport-Security", "X-Frame-Options", "X-Content-Type-Options", "Referrer-Policy"):
        assert hdr in admin_findings[0].message

    iam_findings = [f for f in infra004 if f.symbol == "iam.example.com"]
    assert len(iam_findings) == 1
    assert iam_findings[0].severity == "error"
    assert "http://" in iam_findings[0].message
    assert "Access-Control-Allow-Credentials: true" in iam_findings[0].message


def _case_infra004_caddyfile_direct_http_cors_and_handle_scoped_cors(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "edge/api.caddy",
        """api.example.com {
    header {
        Strict-Transport-Security "max-age=31536000"
        X-Frame-Options "SAMEORIGIN"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "no-referrer"
        Access-Control-Allow-Origin "http://portal.example.com"
        Access-Control-Allow-Credentials "true"
    }
    reverse_proxy backend:8080
}

ws.example.com {
    header Strict-Transport-Security "max-age=31536000"
    header X-Frame-Options "DENY"
    header X-Content-Type-Options "nosniff"
    header Referrer-Policy "strict-origin"
    @cors {
        header_regexp Origin "^http://ws-client\\.example\\.com$"
    }
    handle @cors {
        header {
            Access-Control-Allow-Origin "{http.request.header.Origin}"
            Access-Control-Allow-Credentials "true"
        }
        reverse_proxy ws:9000
    }
}

# Plain http:// CORS WITHOUT Allow-Credentials: true -> should NOT emit CORS error
public-cdn.example.com {
    header Strict-Transport-Security "max-age=31536000"
    header X-Frame-Options "DENY"
    header X-Content-Type-Options "nosniff"
    header Referrer-Policy "strict-origin"
    header Access-Control-Allow-Origin "http://static.example.com"
    header Access-Control-Allow-Credentials "false"
    file_server
}
""",
    )

    infra004 = [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA004"]
    assert len(infra004) == 2
    assert {f.symbol for f in infra004} == {"api.example.com", "ws.example.com"}
    assert all(f.severity == "error" for f in infra004)


def _case_infra002_container_line_number_and_other_workload_kinds(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "k8s/same-name.yaml",
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: worker
spec:
  template:
    spec:
      automountServiceAccountToken: false
      initContainers:
        - name: migrate
          image: ghcr.io/org/migrate:1.0
      containers:
        - name: worker
          image: ghcr.io/org/worker:1.0
          securityContext:
            runAsNonRoot: false
            allowPrivilegeEscalation: false
            capabilities:
              drop: ["ALL"]
---
apiVersion: v1
kind: Pod
metadata:
  name: debug-pod
spec:
  automountServiceAccountToken: false
  containers:
    - name: shell
      image: busybox:1.36
      securityContext:
        runAsUser: 0
        runAsNonRoot: true
        allowPrivilegeEscalation: false
        capabilities:
          drop: ["ALL"]
""",
    )

    infra002 = [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA002"]
    by_sym = {f.symbol: f for f in infra002}
    assert set(by_sym.keys()) == {
        "Deployment/worker:worker",
        "Deployment/worker:migrate",
        "Pod/debug-pod:shell",
    }
    # Line number must point to container entry (line 13), not metadata.name (line 4)
    assert by_sym["Deployment/worker:worker"].line == 13
    assert by_sym["Deployment/worker:worker"].severity == "error"
    assert by_sym["Deployment/worker:migrate"].severity == "warning"
    assert by_sym["Pod/debug-pod:shell"].severity == "error"
    assert "runAsUser: 0" in by_sym["Pod/debug-pod:shell"].message


def _case_infra003_wildcard_and_clusterrole_resource_names_semantics(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "k8s/rbac-edge.yaml",
        """apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: cluster-admin-clone
rules:
  - apiGroups: ["*"]
    resources: ["*"]
    verbs: ["*"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: narrow-single-secret-get
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["tls-key"]
    verbs: ["get"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: broad-list-despite-resource-names
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["tls-key"]
    verbs: ["list"]
""",
    )

    infra003 = [f for f in evaluate_infra_gates(tmp_path) if f.rule_id == "INFRA003"]
    syms = {f.symbol for f in infra003}
    assert syms == {
        "ClusterRole/cluster-admin-clone",
        "ClusterRole/broad-list-despite-resource-names",
    }


def _case_infra004_header_deletion_and_scoped_filtering(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "edge/Caddyfile.prod",
        """portal.example.com {
    header {
        Strict-Transport-Security "max-age=31536000"
        -X-Frame-Options
        X-Content-Type-Options "nosniff"
        Referrer-Policy "strict-origin"
    }
    reverse_proxy portal:3000
}
""",
    )
    _write(
        tmp_path,
        "k8s/rbac.yaml",
        """apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: bad-exec
rules:
  - apiGroups: [""]
    resources: ["pods/exec"]
    verbs: ["create"]
""",
    )

    # Scoped to Caddyfile only -> INFRA004 fires for missing X-Frame-Options (deletion ignored), no INFRA003
    scoped_caddy = evaluate_infra_gates(tmp_path, scoped_files=["edge/Caddyfile.prod"])
    assert len(scoped_caddy) == 1
    assert scoped_caddy[0].rule_id == "INFRA004"
    assert scoped_caddy[0].severity == "warning"
    assert scoped_caddy[0].metadata["missing_headers"] == ["X-Frame-Options"]

    # Scoped to RBAC only -> INFRA003 only
    scoped_rbac = evaluate_infra_gates(tmp_path, scoped_files=["k8s/rbac.yaml"])
    assert [f.rule_id for f in scoped_rbac] == ["INFRA003"]


class InfraGatesTests(unittest.TestCase):
    def _run_case(self, fn: Any) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fn(Path(tmp))

    def test_rule_catalog_and_finding_contract(self) -> None:
        """/* REQ-OPS-004: all infrastructure rules publish severity, title and description. */"""
        self._run_case(_case_rule_catalog_and_finding_contract)

    def test_graceful_handling_of_missing_root_empty_scope_malformed_yaml_and_helm(self) -> None:
        self._run_case(_case_graceful_handling_of_missing_root_empty_scope_malformed_yaml_and_helm)

    def test_offline_fallback_yaml_parser_without_pyyaml(self) -> None:
        self._run_case(_case_offline_fallback_yaml_parser_without_pyyaml)

    def test_infra001_browserless_network_policy_dev_vs_prod_fr_repro(self) -> None:
        self._run_case(_case_infra001_browserless_network_policy_dev_vs_prod_fr_repro)

    def test_infra001_multi_env_stage_prod_and_unwired_on_disk(self) -> None:
        self._run_case(_case_infra001_multi_env_stage_prod_and_unwired_on_disk)

    def test_infra001_satisfied_via_base_or_pod_selector_and_scoping(self) -> None:
        self._run_case(_case_infra001_satisfied_via_base_or_pod_selector_and_scoping)

    def test_infra002_hardened_workload_and_custom_service_account_pass(self) -> None:
        self._run_case(_case_infra002_hardened_workload_and_custom_service_account_pass)

    def test_infra002_flags_missing_and_explicitly_insecure_controls(self) -> None:
        self._run_case(_case_infra002_flags_missing_and_explicitly_insecure_controls)

    def test_infra002_kustomize_patch_overlays_no_false_positives_but_catch_explicit_downgrade(self) -> None:
        self._run_case(_case_infra002_kustomize_patch_overlays_no_false_positives_but_catch_explicit_downgrade)

    def test_infra003_flags_secrets_crud_cluster_read_and_pods_exec_attach(self) -> None:
        self._run_case(_case_infra003_flags_secrets_crud_cluster_read_and_pods_exec_attach)

    def test_infra004_caddyfile_headers_snippets_exempt_blocks_and_insecure_cors(self) -> None:
        self._run_case(_case_infra004_caddyfile_headers_snippets_exempt_blocks_and_insecure_cors)

    def test_infra004_caddyfile_direct_http_cors_and_handle_scoped_cors(self) -> None:
        self._run_case(_case_infra004_caddyfile_direct_http_cors_and_handle_scoped_cors)

    def test_infra002_container_line_number_and_other_workload_kinds(self) -> None:
        self._run_case(_case_infra002_container_line_number_and_other_workload_kinds)

    def test_infra003_wildcard_and_clusterrole_resource_names_semantics(self) -> None:
        self._run_case(_case_infra003_wildcard_and_clusterrole_resource_names_semantics)

    def test_infra004_header_deletion_and_scoped_filtering(self) -> None:
        self._run_case(_case_infra004_header_deletion_and_scoped_filtering)


if __name__ == "__main__":
    unittest.main()


