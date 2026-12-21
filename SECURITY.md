# Security & Privacy Policy

`yourcontext` processes some of the most sensitive data you own: years of AI chat history,
coding-agent transcripts, memories, and personal documents. This document describes the
threat model the tool is designed around, the guarantees it enforces in code, and what
remains **your** responsibility.

## Threat model at a glance

| Concern | What yourcontext does |
| --- | --- |
| Data leaving your machine over the network | Every HTTP call is hard-locked to loopback (`127.0.0.1`, `localhost`, `::1`) |
| Accidental use of cloud API keys / proxies | Environment variables and proxy settings are never inherited (`trust_env=False`) |
| Corrupting or deleting your original exports | Source inputs are opened strictly **read-only** |
| Malicious or malformed archives | Zip-slip and zip-bomb guards during triage and ingest |
| Accidentally sharing private details in a bug report | A separate, redacted, share-safe stats report is generated |
| Cloud sync / cloud coding agents reading your vault | Documented guidance: keep the vault outside those workspaces |

## 1. Loopback-only HTTP enforcement

The only network traffic yourcontext ever produces is to a **local** OpenAI-compatible LLM
server (LM Studio, Ollama, `llama-server`, etc.) during `doctor`, `extract`, and the
optional LLM-assisted mode of `synthesize`.

This is enforced in `src/yourcontext/security.py`:

- **Host allow-list.** Every endpoint URL is parsed and rejected unless its host is exactly
  `127.0.0.1`, `localhost`, or `::1`. Any other host — including LAN addresses — raises a
  `LoopbackError` and the command exits with code `2`.
- **No credentials, query strings, or fragments** are permitted in the endpoint URL, and only
  the `http` / `https` schemes are accepted.
- **Validated twice.** The URL is checked when `.yourcontext/config.toml` is loaded *and* again
  when the HTTP client is created, so a hand-edited config or a `--base-url` flag cannot
  bypass the guard.
- **No environment inheritance.** The HTTP client is constructed as
  `httpx.Client(base_url=..., trust_env=False)`. As a result yourcontext **ignores**:
  - `OPENAI_API_KEY`, `OPENAI_BASE_URL`
  - `ANTHROPIC_API_KEY`
  - `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`
  - `.netrc` files and system CA / proxy overrides picked up via environment variables

  Having a cloud API key in your shell cannot cause yourcontext to send your data to a cloud
  provider, and a configured proxy cannot silently relay loopback traffic elsewhere.

> **Note:** "loopback" guarantees the *yourcontext process* only talks to your own machine. It is
> your responsibility to make sure the local model server you run is itself local (for
> example, not a port-forward or tunnel to a remote GPU box).

## 2. Read-only handling of source inputs

`yourcontext triage` and `yourcontext ingest` treat everything you point them at as **read-only**:

- Source files and export archives are opened for reading only; nothing is renamed, moved,
  rewritten, or deleted.
- Zip archives are streamed member-by-member and are never unpacked next to your sources.
  (Very large members may be spooled through a short-lived file in your OS temp directory.)
- All derived output is written exclusively inside the vault directory.
- With the default `raw_mode = "hardlink"`, original binary assets are hard-linked into
  `00_raw/assets/`, falling back to a copy when a hardlink is not possible (for example
  across volumes or for zip members). Use `--raw-mode reference` if you prefer the vault to
  store only a path reference. Never edit files inside `00_raw/assets/`: a hardlink shares
  data with the original.

### Archive guards

| Guard | Behaviour |
| --- | --- |
| **Zip-slip** | Members with absolute paths, drive letters, or `..` components are refused and logged as `zip_slip` warnings. |
| **Zip-bomb (declared size)** | Archives whose declared uncompressed size exceeds `triage.max_zip_uncompressed_bytes` (default 20 GiB) or whose compression ratio exceeds `triage.max_zip_ratio` (default 100×) are skipped. |
| **Zip-bomb (streaming)** | While hashing, the number of bytes actually decompressed is counted, and the read is aborted if it exceeds the ratio budget. This catches archives that lie about their sizes. |
| **Member count** | Archives with more than `triage.max_zip_members` (default 50,000) entries are skipped. |
| **Nested / non-zip archives** | Reported for manual handling, never auto-extracted. |

All thresholds live in `.yourcontext/config.toml` under `[triage]`.

## 3. Share-safe reports vs. local-only reports

Stage 0 triage writes two reports to `90_review/`:

| File | Contents | Share it? |
| --- | --- | --- |
| `triage-report.md` | Full local report: file paths, filenames, per-file warnings. | **No.** Local-only. Never paste into a cloud chat, issue, or social post. |
| `triage-stats-safe.md` | Redacted aggregate stats only: counts, byte totals, adapter buckets, allow-listed extension categories, and a size histogram. Zero file paths, filenames, folder names, or file contents. | Yes, after a quick review. Intended for bug reports and benchmarks. |

When filing an issue, attach `triage-stats-safe.md` (and review it first). Never attach
`triage-report.md`, anything from `10_archive/`, `20_context/`, `30_exports/`, or the
`.yourcontext/` directory.

## 4. Where to keep your vault

yourcontext guarantees what *it* does on the network. It cannot stop *other* software from
reading the files it writes. We strongly recommend:

- **Keep your private vault outside cloud-synced folders** (OneDrive, iCloud Drive, Dropbox,
  Google Drive, etc.) unless you have deliberately decided to sync it.
- **Keep your private vault outside any workspace that a cloud-hosted coding agent or AI IDE
  can index.** Do not create the vault inside a repository or folder you open with a
  cloud-backed assistant, because that assistant may read and upload its contents.
- **Do not push the vault to a public Git remote.** The vault is a Git repository for local
  history and diffs. If you add a remote, make it private and self-controlled.
- `.yourcontext/` (SQLite manifests, `claims.jsonl`, logs) and `00_raw/assets/` are
  `.gitignore`d by default. Keep it that way.
- Consider full-disk encryption on the machine that hosts your vault.

## 5. Backups & disclaimer

yourcontext is a local tool provided under the MITNC-1.0 license (`LicenseRef-MITNC-1.0`, see `LICENSE`) **without warranty of any kind**.
Although source inputs are handled read-only, you are responsible for your own data:

- Keep an independent backup of your original exports before you run any tool on them.
- Back up your vault (it is a plain Git repository of Markdown files) using a method that
  matches the privacy guidance above.
- Review generated `CLAUDE.md` / `AGENTS.md` / `context-bundle.md` files before handing them
  to any AI assistant, especially a cloud-hosted one. Those exports are designed to be shared
  with an assistant, so treat them as something you are publishing to it.

## Reporting a vulnerability

If you find a way to make yourcontext send data off-host, modify a source input, escape the
vault directory, or bypass an archive guard, please report it privately:

1. Use GitHub's **"Report a vulnerability"** (private security advisory) on this repository.
2. Include a minimal reproduction using **synthetic data only**. Never send real exports,
   real transcripts, or `triage-report.md`.
3. We aim to acknowledge reports within 7 days.

Please do not open a public issue for security problems until a fix is available.
