# Wingbox hosted code graph

Inspect the code graph of an uploaded source snapshot: what a change touches,
where definitions live, who uses them, and how modules depend on each other.
This OpenAI package is named `wingbox-hosted`, displayed as **Wingbox**, and
connects to https://wingbox.aileron-tech.com/mcp. The full local `wingbox`
package remains separate.

## Connect and upload

The service requires the shared Aileron API key in `X-Api-Key`. Manage the
account and key at https://platform.aileron-tech.com. Never paste a key into a
conversation. The package declares custom-header API-key authentication; the
current OpenAI portal requires provider assistance to complete that setup.

Open https://platform.aileron-tech.com/console, select Wingbox in the MCP
playground, provide the account key, choose a source ZIP, and upload it. The
service accepts 10 MiB compressed, 50 MiB expanded and at most 2,000 entries.
Leave out `.git`, `.wingbox`, symbolic links and credentials. Uploading source
sends it to Aileron's hosted service. Snapshots belong to the authenticated
account; the latest successful upload is selected for subsequent queries.

## Tools and limits

The 13 tools are `build_graph`, `analyze_impact`, `describe_module`, `list_files`,
`read_source`, `search_source`, `find_definitions`, `find_usages`,
`list_dependencies`, `trace_calls`, `list_layers`, `check_boundaries`, and
`query_graph`. Start with a module or impact query, then read the relevant source.

ZIP uploads do not preserve Git history. `list_changes` is unavailable and
`diff-functions` queries return a capability error. The hosted graph does not
sync local edits; upload another ZIP to analyze a newer source snapshot.

The full local plugin in `plugins/wingbox` and the local CLI retain their
existing behavior. This hosted package installs no executable, hook or local MCP.

[Privacy](https://platform.aileron-tech.com/privacy) |
[Support](https://github.com/aileron-tech/wingbox/issues)

## OpenAI package setup

The hosted OpenAI package is named `wingbox-hosted` with display name **Wingbox**.
OpenAI does not allow an existing local MCP entry to change to remote HTTP; the
separate package keeps the local `wingbox` package available. The Claude plugin
keeps its existing `wingbox` identity.

The hosted OpenAI archive declares `api_key` authentication with the custom
header `X-Api-Key`; it contains no credential and no literal request headers.
The OpenAI submission portal currently has no API-key connection form. Contact
OpenAI to complete that setup; uploading the archive alone does not publish a
working MCP connection. See the [documented authentication limitation](https://developers.openai.com/plugins/deploy/submission#authentication-limitations).
