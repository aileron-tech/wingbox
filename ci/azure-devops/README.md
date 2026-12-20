# Wingbox Quality Gate Extension for Azure DevOps

Official Azure Pipelines extension for **Visual Studio Marketplace** and **air-gapped Azure DevOps Server (on-prem)** environments (including Avionics, aerospace, and enterprise SDV self-hosted build agents).

## Capabilities

- 100% offline, deterministic code-graph evaluation across 9 rule families and 42 rules (`ARCH001`--`ARCH007`, `SURF001`--`SURF005`, `COV001`--`COV003`, `INSP001`/`INSP002`/`INSP004`, `RISK001`--`RISK006`, `TEST001`--`TEST003`, `SEC001`--`SEC007`, `INFRA001`--`INFRA004`, `COMP001`/`COMP002`/`DUP001`/`DEAD001`): never executes project code and makes zero outbound network calls (`offlineMode: true` by default).
- Emits native Azure Pipelines logging commands (`##vso[task.logissue type=warning|error;sourcepath=...;linenumber=...;code=...]`) so findings appear directly in build summaries and PR checks.
- Uploads a structured Markdown quality gate summary (`##vso[task.uploadsummary]`) and optional SARIF 2.1.0 report (`sarifFile`).
- Consumes standard Azure Pipelines coverage artifacts via `coverageReports`: Cobertura XML (`coverage.xml`), LCOV (`gcov`/`lcov`), Go `cover.out`, Jest/Vitest JSON, and Python `coverage.py` JSON.
- Covers C/C++, C#/.NET, Python, TypeScript/JS, Go, Rust, Java, Ruby, PHP, and Dart.

## YAML Pipeline Usage

```yaml
trigger:
  - main

pr:
  - main

pool:
  name: Avionics-SelfHosted-Linux

steps:
  - checkout: self
    fetchDepth: 0

  - script: |
      ctest --output-on-failure
      gcovr -r . --cobertura -o $(Build.ArtifactStagingDirectory)/coverage.xml
    displayName: "Run unit tests and generate Cobertura coverage"

  - task: WingboxQualityGate@0
    displayName: "Wingbox Quality Gate"
    inputs:
      root: "$(Build.SourcesDirectory)"
      checks: "arch,surfaces,coverage,wiring,risk,test-integrity,security"
      coverageReports: "$(Build.ArtifactStagingDirectory)/coverage.xml"
      depth: "2"
      includeSurfaces: true
      strict: true
      format: "azure"
      sarifFile: "$(Build.ArtifactStagingDirectory)/wingbox.sarif"
      wingboxExecutable: "/opt/wingbox/bin/wingbox"
      offlineMode: true
```

## Packaging Offline `.vsix` for Air-Gapped Azure DevOps Server

Build the `.vsix` extension bundle once on a connected build machine and transfer it into the air-gapped network:

```bash
npm install -g tfx-cli
cd ci/azure-devops
chmod +x task/run.sh
tfx extension create --manifest-globs vss-extension.json
```

Install the generated `aileron-tech.wingbox-quality-gate-0.25.0.vsix` into your on-premises Azure DevOps Server via **Organization Settings -> Extensions -> Browse local extensions -> Upload extension**.

## Self-Hosted Air-Gapped Agent Preparation

Pre-install Wingbox into an isolated virtualenv on the build agent using an offline wheelhouse:

```bash
# On a connected staging machine:
pip download --dest wheelhouse wingbox==0.25.0

# On the air-gapped build agent:
python3.11 -m venv /opt/wingbox
/opt/wingbox/bin/pip install --no-index --find-links wheelhouse wingbox==0.25.0
/opt/wingbox/bin/wingbox --version
```

Set `offlineMode: true` and `wingboxExecutable: "/opt/wingbox/bin/wingbox"` in your pipeline YAML to guarantee zero network activity during builds.
