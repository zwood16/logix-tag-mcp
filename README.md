# logix-tag-mcp

> Read (and, when explicitly enabled, write) live tag values in Rockwell Logix controllers

## What it is

This is a Model Context Protocol (MCP) server that lets coding agents (Claude Code, VS Code Copilot Chat, etc.) look at tag values inside a running ControlLogix, CompactLogix or GuardLogix controller over EtherNet/IP using [pycomm3](https://github.com/ottowayi/pycomm3).

It is meant to be used next to [l5x-mcp](https://github.com/zwood16/l5x-mcp) so that your coding agent can read the logic offline with l5x-mcp and then check the live values here while debugging online. Tag names can be passed exactly as l5x-mcp shows them (a bare program tag name plus its program).

**Read-only by default.** The write tool does not exist unless the server is started with writes enabled (see [Writing tags](#writing-tags)).

**Related Projects**

- [l5x-mcp](https://github.com/zwood16/l5x-mcp): read and edit Studio 5000 `.L5X` project exports
- [Studio 5000 Docs MCP](https://github.com/zwood16/studio5000-docs-mcp): search the Studio 5000 help installed on your PC

## Requirements

- Python 3.12 or later
- [uv](https://github.com/astral-sh/uv)
- Network access to the controller (EtherNet/IP, TCP 44818)

## Install

There is no release yet; run it from a source checkout:

```bash
git clone https://github.com/zwood16/logix-tag-mcp.git
cd logix-tag-mcp
uv sync
```

## Claude Code configuration

Register the server with `claude mcp add`. Everything after `--` is the command Claude Code runs; environment variables go in `-e` options before `--`.

```bash
# Read-only, default controller at 192.168.1.10
claude mcp add logix-tags -s user -e LOGIX_TAG_MCP_HOST=192.168.1.10 -- \
  uv run --project /path/to/logix-tag-mcp --no-sync logix-tag-mcp
```

Without `-s user` the server is added to the current project only (`local` scope), which is a good fit when the controller address is specific to one machine.

Or add it to a project's `.mcp.json` (see [`.mcp.json.example`](.mcp.json.example)):

```json
{
    "mcpServers": {
        "logix-tags": {
            "command": "uv",
            "args": [
                "run",
                "--project",
                "/path/to/logix-tag-mcp",
                "--no-sync",
                "logix-tag-mcp"
            ],
            "env": { "LOGIX_TAG_MCP_HOST": "192.168.1.10" }
        }
    }
}
```

## Configuration

Every option can be set with an environment variable or a command-line flag (the flag wins).

| Environment variable            | Flag                | Default                | Meaning                                                                                                                     |
| ------------------------------- | ------------------- | ---------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `LOGIX_TAG_MCP_HOST`            | `--host`            | none                   | Default controller. `192.168.1.10`, or `192.168.1.10/1` for a processor in slot 1. Every tool also takes a `host` argument. |
| `LOGIX_TAG_MCP_TIMEOUT`         | `--timeout`         | `5`                    | Socket timeout in seconds.                                                                                                  |
| `LOGIX_TAG_MCP_ALLOWED_HOSTS`   | `--allowed-hosts`   | any                    | Comma-separated hosts the server may connect to; others are refused.                                                        |
| `LOGIX_TAG_MCP_LOG_DIR`         | `--log-dir`         | `./logix-tag-mcp-logs` | Where logger files and the write audit log go. Relative paths are relative to the directory Claude Code was started in.     |
| `LOGIX_TAG_MCP_ENABLE_WRITES`   | `--enable-writes`   | off                    | Registers the `write_tag` tool.                                                                                             |
| `LOGIX_TAG_MCP_WRITE_ALLOWLIST` | `--write-allowlist` | none                   | Comma-separated glob patterns; when set, only matching tags can be written.                                                 |

## Tools

### Discovery

| Tool               | Purpose                                                                                                    |
| ------------------ | ---------------------------------------------------------------------------------------------------------- |
| `controller_info`  | Controller name, product, firmware, serial, key switch, programs, tasks, modules, tag count and clock.     |
| `list_tags`        | Paginated tag list with filters (name/glob, program, data type). Returns full names usable in `read_tags`. |
| `get_data_type`    | Members of a UDT, AOI, module or built-in type.                                                            |
| `refresh_tag_list` | Re-upload tags and types after a download or online edit.                                                  |

### Reading

| Tool          | Purpose                                                                                                                                            |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `read_tags`   | Batched read of any number of tags, members, bits, array elements or whole arrays. Each tag succeeds or fails on its own.                          |
| `read_struct` | Reads a struct whole, or member by member (up to 3 levels) when the controller refuses the whole read. `members` filters large types such as axes. |
| `sample_tags` | Watches tags for up to 30 seconds and returns only the changes, with timestamps.                                                                   |

### Background logger

| Tool                 | Purpose                                                                                                                        |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `start_logger`       | Logs tags in the background (own thread and connection) to a JSONL file, on change or every sample, with an optional deadband. |
| `list_loggers`       | Status of all loggers.                                                                                                         |
| `get_logger_data`    | Logged rows, filtered by time and tag, paginated.                                                                              |
| `get_logger_summary` | Per tag: min/max/time-weighted mean for numbers, edges and time true/false for BOOLs, change counts otherwise. Comm outages.   |
| `export_logger_csv`  | Writes a wide, forward-filled CSV next to the JSONL for people to open in Excel.                                               |
| `stop_logger`        | Stops a logger.                                                                                                                |

Limits: 5 running loggers, 100 tags each, 50 ms minimum interval, 24 h maximum duration (1 h default). Loggers survive a lost connection and record `comm_error` / `comm_restored` events.

### Writing tags

`write_tag` is only registered when writes are enabled. It changes values in a running machine, which can start motion or change machine state. Enable it only when you mean to, and prefer an allowlist:

```bash
claude mcp add logix-tags -e LOGIX_TAG_MCP_HOST=192.168.1.10 \
  -e LOGIX_TAG_MCP_ENABLE_WRITES=1 \
  -e "LOGIX_TAG_MCP_WRITE_ALLOWLIST=Program:MainProgram.Setpoint*" -- \
  uv run --project /path/to/logix-tag-mcp --no-sync logix-tag-mcp
```

What `write_tag` does:

- Refuses tags outside the allowlist, Read Only tags, and whole structs or arrays (write members or elements).
- Checks the value against the tag type: BOOL takes only true/false or 0/1; integers are range-checked; REALs must be finite; strings are length-checked.
- Reads the current value first. With `expected_current`, it refuses if the value has changed (this is not atomic: logic can change the value between the check and the write).
- Sends the write once and never retries it. If the connection drops mid-write it says the write may or may not have been applied.
- Reads the value back and warns if it differs (logic may be overwriting the tag every scan).
- Appends every attempt, including refusals, to `writes.jsonl` in the log directory.

## Tag names and l5x-mcp

Online, program tags are named `Program:<program>.<tag>`. l5x-mcp shows them by bare name with a program scope. Pass the bare name with `program` and the server resolves it the way Logix does: program tag first, then controller tag.

```text
read_tags(tags=["Timer1.DN", "Motor1_Run"], program="MainProgram")
# Timer1.DN  -> Program:MainProgram.Timer1.DN
# Motor1_Run -> controller tag (no program tag with that name)
```

Fully qualified names (`Program:MainProgram.Timer1`, `Local:1:I.Pt00.Data`) pass through unchanged.

## Controller behavior worth knowing

- **External Access = None** tags are not visible over the network at all and read as "doesn't exist". l5x-mcp shows each tag's `external_access`.
- **AOI instances, axes and module I/O structs** (`Local:1:I`) are refused by the controller when read whole. `read_tags` and `read_struct` fall back to reading their members. AOI local tags (as opposed to parameters) cannot be read.
- **BOOL arrays** are stored as DWORDs. They are shown and read as BOOL arrays; `Tag[5]` is bit 5.
- **Controller clock** is reported as the controller holds it, without timezone conversion.
- **Disconnects:** a dropped connection is reconnected on the next call. While the controller is unreachable each call fails after about one timeout.

## Development

```bash
uv sync
uv run pytest
uv run ruff format .
uv run ruff check .
```

Unit tests use a fake driver and need no hardware. End to end testing with a PLC project is coming soon as the current tests can't be published at this time.
