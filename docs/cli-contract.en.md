# CLI and automation contract

[简体中文](cli-contract.md) · [Configuration and operation](usage.en.md) · [Project declarations](project-config.en.md)

This contract applies from 0.5.0. Commands, exit codes and JSON outputs are public interfaces. Python modules, worker entrypoints and local state files are not APIs for third-party callers.

## Automatic builds and instance identity

`build NAME --pause|--resume --json` keeps `action=build` and returns the boolean `build_paused`. The same field appears in `status` and project list entries. Successful resume allows monitoring to continue. Query `status` to check whether the latest changes are active.

Running services with safe hot restart or readiness files expose opaque `instance` and `generation` strings. Relaunching creates a new instance ID while the same staged copy retains its generation. After successful fallback, `recovery.rollback.<service>` contains `failed_generation` and `restored_generation`. Check service `ready` and project `recovery` separately. The restored service can be available while the latest build still needs attention.

## Reason summaries and diagnostics

Project statuses and list entries add `summary` (string or null) and `diagnostics` (up to 32 facts). Each diagnostic includes stable `code`, `stage`, `severity=error|warning|info`, optional `service` and allowlisted `evidence` such as `http_status/exit_code/check`. Full raw logs, response bodies, environment variables and unfiltered exception arguments are excluded. Optional clue messages contain bounded, redacted exception first sentences. Summaries use the caller's language; automation should use codes. Failed `start/prepare/restart/build` documents add these fields without changing exit codes or the existing `error` object.

Evidence may also include redacted target, integer errno, exception/command and Compose container/state/health. log.message identifies an attempt-associated exception clue; log.tail identifies tail evidence with unverified event time. Neither asserts a root cause. Service log_diagnostics use the same fact structure as project diagnostics. Status and operation-failure text show these clues without including full raw logs.

Statuses also add `desired_running` (boolean or null), `expected_workers` and `recovery_progress` (object or null). Progress includes `state=waiting|running|failed|unknown` and `stage/service/task/attempt/last_progress_at/retry_in_seconds`; missing metadata from old workers is null. Times are Unix seconds and countdowns are presentation only; queries never write state. Service entries may include `diagnostics/updated_at/last_failure/restart_count`. Existing health, readiness and optional-service aggregation semantics remain unchanged.

Project `status` and `list` entries add `state`. Values include `unexpected-stop` when required services have stopped despite a running intent, `monitor-down` when running services lack a required monitor, and `unprepared` before initial preparation. `updating` and `recovering` indicate preparation or build progress within the past 120 seconds on the first attempt or a retry, respectively. A wait, failure or unknown progress yields `recovery-pending`. Use `ready` and diagnostics for automation. `last_started_at` and `last_failure_at` are recorded startup success and failure times in Unix seconds, null if unknown. Older targets may omit them. If every selected service was removed, `selection_empty=true`, `ready=false`, and diagnostics include `selection.empty`.

`restart [project] [--service service]` retains the current-environment default and existing exit codes. When Windows lists WSL projects, `windows_access.checks[].skipped_families` identifies a family skipped or cancelled after the other succeeded (`ipv4` or `ipv6`), or is empty otherwise. `attempts` contains only completed probes. Detailed status still checks both families.

## Commands and output

Pass `-e win|wsl` before or after the command to select its target explicitly. Named `start` and `stop` without `-e` perform read-only lookups in the Windows registry of projects and in the configured WSL distribution. A single registration selects its environment. If the name exists on both sides or either lookup is inconclusive, the command exits `1` and asks for `-e`. If neither side has a registration, the project is reported as unregistered. The lookup checks registration only. The action keeps its existing timeout rules.

Other commands, `start --all`, and lifecycle commands without a project name default to the current platform. An omitted project name requires a unique source or workspace match in the selected environment. Cross-platform execution reads target-side configuration. The caller's `--config` stays local. Windows hosts actions support win only. `list --all` cannot be combined with an explicit environment option.

Running `dev-tools ssh|hosts|ports|which|net` alone displays the corresponding help, equivalent to `-h` or `--help`, and exits 0. An explicit `-e` queries the target's help. The command catalog applies this rule to all toolbox commands; required arguments for specific subcommands are still validated.

`--json` selects output format only. `scan` reads declarations; `check` inspects the complete preparation plan read-only; `init` creates missing configuration; `prepare` and `start` execute preparation. There is no public `--dry-run`.

`check --json` includes `stale_builds`, an array of service names requiring structural builds, possibly empty; `tasks` contains the planned tasks. State without a build fingerprint is also included. `ready` means the plan has no unresolved issues; it does not mean `stale_builds` is empty or services are running.

Commands supporting JSON write one UTF-8 JSON object to stdout. Progress and third-party output use stderr. Capture streams separately; do not parse `2>&1` merged output as JSON. Cross-platform calls also validate a single JSON object from the target. Log following and long-running preparation, lifecycle and build operations do not use the list query's 30-second timeout, for either text or JSON output.

`logs [PROJECT] [SERVICE]` always interprets one positional argument as the project. Omitting the service combines logs with `[service]` labels; selecting a service preserves raw output. Use `logs --service SERVICE` to select a service with an inferred project. `--task` combines or selects task logs; a positional service and `--service` are mutually exclusive. Logs has no JSON mode. Arguments after `--` are not interpreted as controller options. `config edit --json`, `self update --json`, `self upgrade --json` and `ssh edit/connect --json` are argument errors. Language comes only from local configuration, defaulting to Chinese. Keys, error codes, state identifiers and numbers do not change with language. Descriptions, diagnostics and third-party text are unsuitable for machine matching.

## Exit codes

| Exit code | Meaning |
|---|---|
| `0` | Query or execution completed; does not imply every service is ready or no software updates exist |
| `1` | Runtime failure, invalid configuration, blocked scan/initialization/preparation check, or partial query results |
| `2` | Usage or argument error, including unknown commands, invalid environments and invalid option combinations |
| `130` | User interruption |

Unresolved `scan`, `init` and `check` results exit `1`. Successful `status` queries exit `0` even when `ready=false`. `list --all` retains other results and exits `1` when an environment query fails; an individual project's `error` does not mean the registration list query failed. Queries of missing states, such as an undeployed WSL backend in `self status`, can also succeed and exit `0`.

`ssh connect` is a native client entrypoint and preserves client/session exit codes (such as 7, or 255 for connection failure), mapping Ctrl+C to 130. Raw output is not wrapped in JSON.

`report` retains its complete payload. It exits `1` for explicit collector states `failed`, `timeout`, `partial`, `parse-error`, any `discovery_issues`, or repositories explicitly recording fetch failure, `worktree=error` or `tracking=tracking-error`. Optional tools marked `missing`, disabled entries marked `skipped`, and normal update findings marked `updates` do not themselves make the exit code nonzero.

## Format versions

| Interface | Current version | Meaning |
|---|---|---|
| Project JSON and common error documents | `schema_version=3` | Public CLI format version, independent of the tool release version |
| Local registration JSON | `schema_version=3` | Binding storage format; changing the CLI version does not automatically upgrade or invalidate it |
| `dev-tools.toml` | `schema=1` | Project declaration format; must be the integer `1` |
| Successful `self status` JSON | `schema_version=1` | Selected target deployment state, independent of project JSON |
| Local `config.toml` | No version field | Known fields, types and ranges are strictly validated |

`dev-tools --version` reports the tool release. Internal workers, preparation fingerprints, recovery progress and cache records are not supported for external editing or long-term parsing. This change preserves registration storage version numbers and does not migrate registrations.

Successful `config`, `sysinfo` and `report` outputs retain their existing command-specific shapes without imposing the project `schema_version`. `self status` now uses its own `schema_version=1`, replacing the previous controller_version/wsl shape. Parse fields according to the command invoked. Ignore unknown fields and do not depend on key order, indentation, unspecified array order or human wording. New fields may extend the format; removing fields or changing existing types or meanings requires an explicit format-version and contract update.

## Main result fields

Project JSON uses `environment=windows|wsl`. `list --all` uses top-level `all`, retaining each project's environment. CLI `win` does not change the existing JSON identifier `windows`. Local paths are native to the corresponding platform.

| Command | Main fields and meanings |
|---|---|
| `scan` | `action=scan`; `tools` maps tool names to version evidence; `conflicts/unresolved/diagnostics` are arrays |
| `init` | `action` retains the mise configuration outcome, such as `created/preserved/unresolved`; `project_config.action/path` separately describe project configuration without renaming the top-level action to `init` |
| `check` | `action=check`; boolean `ready` means the plan has no unresolved items; `unresolved/tasks/resolution_tasks` are arrays; this does not imply installation or startup |
| `prepare/start/stop/restart/build/unregister/rename` | Successful results contain the corresponding `action`, `name` and `completed=true`; rename uses the new registration name |
| `register/show` | Include `binding`; show also includes the shared declaration `project` |
| `status` | Boolean `prepared/ready`; boolean-or-null `healthy`; object `services/workers`; diagnostic-or-null `recovery/maintenance_error` |
| `list` | Array `projects` contains statuses or individual project error records; `--all` additionally includes boolean `complete` and array `errors` |

`status.ready` includes a valid preparation fingerprint, ready services, running monitors and no pending recovery. `healthy=null` means at least one required service has unknown health; otherwise the current aggregate equals project readiness. Read `services.<name>.health` for an individual probe result: `healthy|unhealthy|unknown`. Service `phase` is `starting|running|restarting|stopped|failed`; `pid/exit_code` may be null. Recovery and error details are diagnostic data; do not depend on human template text.

WSL statuses add `health_scope=wsl-local` and `access_targets`. Windows queries of WSL list/status use `health_scope=windows-to-wsl`; failed or unchecked access also prevents readiness, with original values in `runtime_ready/runtime_healthy`. `windows_access.state` is `reachable|unreachable|unknown|not-applicable`; `checks` contains service, target, reachable, optional peer/http_status or stage/code, and IPv4/IPv6 attempts. Invalid or missing metadata from older targets yields unknown with `ready=false, healthy=null`. Service phase/health always describes native WSL runtime state. Stopped services are not probed from Windows.

Windows HTTP access probes use `GET`, read only response headers, and close the connection. They retain timeouts and do not follow redirects or use proxies. GET-only health endpoints are not misclassified for lacking HEAD support; 5xx responses still indicate failed access. General `net check` probes continue to use `HEAD`.

Main auxiliary fields: config provides `path/state/settings/origins/errors`, with state `loaded|missing|invalid`; sysinfo provides `system/config_state/sections/directories/tools/commands`; report provides `collected_at/platform/repositories/discovery_issues/collectors`; self status provides `schema_version=1/environment/controller_version/deployment`, with environment `windows|wsl`. Deployment includes `state/version`, a target-native `path` when installed, and `distro` for WSL. State is `installed|missing|unavailable`; controller_version is null when missing or unavailable. These status queries still exit 0.

`scan/init/check` also include a `scope` object: `scopes` is an array of `{path,reasons}` with `root/workflow/workspace/discovery/scan.roots` reason identifiers; `files` lists project metadata paths and `truncated` lists directories omitted at the fallback depth limit. Paths are relative to the source root with `/` separators. `check.warnings` contains diagnostic text. Depth truncation is exposed through warnings and `scope.truncated` and does not independently make ready=false. Scanning does not read `.gitignore`; both environments apply the same rules with target workflow overrides.

Service status adds boolean required for the services and dependencies that must be ready within the current start selection. Missing values default to true. Closing an optional client does not block project ready/healthy or make list report partial operation; status retains its stopped/failed phase and optional label. Windows-to-WSL access aggregation uses required service checks while retaining optional results in checks. Explicit start returns 1 on optional startup failure, preserving shared services and monitors without creating project-level recovery blockage.

health.json matches an HTTP response field subset by type and value, permitting extra fields and reading at most 64 KiB without redirects or proxies. scan/init/check scope.reasons also supports tauri for src-tauri metadata belonging to a participating frontend.

## Toolbox results

`ssh list --edit` and `hosts list --edit` are interactive write operations and reject `--json`; ordinary list remains read-only. Interactive keys are not a machine interface; configuration is not written without save confirmation. SSH hosts add `field_sources`: hostname/user/port/proxy map to `{source,line}` or null (built-in defaults), separately from alias declaration source/line.

`ssh list [KEYWORD] --json` uses `schema_version=3`, `action=ssh`, `operation=list` and `environment=windows|wsl`; omitting the environment queries only the current side. Results contain arrays `hosts/files/warnings` and boolean `complete`. Host fields are `name/hostname/user/port/proxy_jump/proxy_command/source/line/unresolved_fields/conditional`; port is an integer or null, `proxy_command` is boolean or null, and `conditional` is boolean. Values that cannot be determined statically are null and named in `unresolved_fields` (`hostname|user|port|proxy`). `source/line` identify the alias declaration; warnings have stable `code/source/line`. Complete reads exit 0; partial reads retain results and exit 1. Conditional configuration alone is not a read failure.

`ssh show <ALIAS> --json` uses the same schema_version/action/environment, operation=show, a single host object instead of the hosts array, and files/warnings/complete. Host fields match list. Show reads static configuration without executing ssh -G or Match exec. Edit opens the declaration file with the target editor; connect invokes native SSH on the target. Both reject JSON; unsupported target commands fail explicitly before the operation.

`hosts` JSON uses `schema_version=3`, `action=hosts`, `operation=list|profiles|backups|use|off|restore`, `environment=windows` and native `path`. `list` provides `entries/profile/invalid_lines/conflicts/complete`; entries have `address/names/enabled/comment/line/profile`; conflicts have `domain/version/addresses/lines`. `profiles` contains records with `name/path/entries/status`, where status is `active|inactive|modified|invalid`. `backups` contains transaction records `id/before/after/operation/can_restore`, with SHA-256 checksums. Writes return boolean `changed`, string-or-null `backup` and boolean-or-null `dns_flushed`. `hosts edit --json` is an argument error. Queries are read-only; write validation failures exit 1, while conflict or incomplete diagnostics remain available in inventory results.

`ports`, `which` and `net` use `schema_version=3`, the corresponding `action`, `environment=windows|wsl`, boolean `complete` and a string-code `warnings` array. Native execution and bidirectional `-e` calls are supported. Unsupported older targets return `target_command_unsupported` without automatic deployment.

`ports list|show PORT --json` provides `operation/port/protocol/entries`; list uses port=null and protocol is `all|tcp|udp`. Entries contain `protocol/family/address/port/pid/process/executable/projects`, with family `ipv4|ipv6`; pid, process and executable may be null. Projects is an array of `{project,service}`. An empty complete inventory succeeds; partial reads exit 1.

`which COMMAND --json` provides `command/scope/found/candidates`, with scope fixed to `path`. Candidates contain `path/resolved/origin/selected`; resolved may be null and only the first candidate is selected. Static origin markers include `mise|mise-shim|scoop|scoop-shim|venv|windows-app-alias|path`. The final shell or dynamic-shim execution target is not promised. Missing commands and partial reads exit 1.

`net info --json` provides `hostname/dns_servers/proxies/proxy_scope/wsl_networking_mode/wsl_configuration`, with proxy_scope fixed to `environment`. Unknown effective modes are null; Windows declarations are stored separately in wsl_configuration. Proxy entries contain `variable/valid`; valid entries also include `scheme/host/port/credentials`, with nullable port and boolean credentials. Usernames and passwords are never emitted.

`net check TARGET --json` provides `target/host/port/connection_mode/timeout/proxies/stages/healthy`, with connection_mode fixed to `direct` and URL query parameters omitted from target. Stages form the executed protocol-dependent prefix of `dns/tcp/tls/http`. Each has `stage/status/code/duration_ms`, status=`ok|failed`; successful DNS may include addresses, TCP peer, TLS version, and HTTP http_status. Failure skips subsequent stages. Completeness and health are distinct: a failed probe has complete=true, healthy=false and exit 1. Stage codes are `ok|timeout|certificate_invalid|connection_refused|probe_failed|http_status`.

## Error documents

Runtime errors, argument errors and configuration errors occurring before parsing emit this shape when JSON was explicitly requested. `action` is null when the command cannot be identified; otherwise it is the top-level command name, such as `self`. `message` is safe localized human text. It does not serialize complete command arguments, arbitrary exception text or exception stdout/stderr.

```json
{
  "schema_version": 3,
  "action": "status",
  "error": {
    "code": "project_not_registered",
    "message": "Project is not registered; run dev-tools register",
    "details": {}
  }
}
```

| error.code | Meaning | Optional details |
|---|---|---|
| `invalid_arguments` | Invalid command usage or arguments | None |
| `invalid_config` | Invalid local configuration or recognized TOML configuration | None |
| `project_not_registered` | Specified project is unregistered, or the current directory matches no registration | None |
| `project_environment_ambiguous` | Named lifecycle action without `-e` matches a registration on both sides | None |
| `project_environment_unconfirmed` | Named lifecycle action without `-e` could not complete the registration lookup | None |
| `timeout` | Subprocess, read-only query or service-readiness timeout | Numeric `timeout_seconds`, when known |
| `preparation_failed` | Failed prepare/start project operation | Integer `returncode`, when known |
| `operation_failed` | Other runtime error or invalid JSON from the target environment | Integer `returncode`, when known |
| `target_unavailable` | Missing controller or failed connection check | `environment/controller_version/target_version/returncode` (when known) |
| `target_version_mismatch` | Incompatible execution contract | `environment/controller_version/target_version/returncode` (when known) |
| `target_command_unsupported` | Unsupported command or parameter in target version | `environment/controller_version/target_version/returncode` (when known) |
| `target_response_invalid` | Invalid target JSON or protocol | `environment/controller_version/target_version/returncode` (when known) |
| `interrupted` | User interruption | None |

`details` is always an object and is `{}` when no safe facts are available. Scripts should branch on code rather than parse message. Raw third-party progress can still appear on stderr and should be handled as logs.

Failed Windows probes may add `reason` to `target_unavailable` details: `powershell_missing`, `interop_unavailable`, `probe_timeout`, `entrypoint_invalid` or `entrypoint_failed` (with returncode). Human output preserves the specific cause, including root/sudo PATH issues, instead of implying that the deployment is missing.

Blocked scans, initialization and checks, and partial lists/reports retain their diagnostic payloads instead of becoming error documents. Invalid `config --json` / `config check --json` outputs retain configuration fields and add `schema_version/action/error`. A nonzero exit code therefore does not imply an error-only result. Handle the command's payload and inspect error fields, `ready`, `complete` or collector statuses as appropriate.

The source checkout's `tests/test_cli_contract.py` centrally verifies these contracts. Functional tests separately cover execution and read-only boundaries.

`list` defaults to the current environment; explicit `-e` selects one target, and only `list --all` queries both. Project entries add integer-array `ports` and string-array `types`, derived from explicit health checks, root mise and task/service tool declarations. Unknown values use empty arrays and display `-`.

`start --all` operates only on the current or selected environment and rejects a project name or `--service`. JSON includes `projects` and boolean `complete`; entries contain `name/status` (`started|skipped|failed`). Individual failures do not prevent later projects from starting, and return overall exit `1`. Projects with active workers are skipped without preparation or restart.
