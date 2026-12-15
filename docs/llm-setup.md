# How to set up a 100% local AI (Optional)

yourcontext organizes and archives all your exports with **no AI at all**. Adding a free local AI lets yourcontext also read your conversations privately on your own computer and distill them into `CLAUDE.md`, `AGENTS.md`, and `context-bundle.md`.

> **Privacy:** Everything runs on `127.0.0.1` (this computer only). No cloud API key, no subscription, and zero data leaves your machine.

## Which model fits my computer?

| Computer | Memory / VRAM | Recommended model | Ollama command | Context |
| --- | --- | --- | --- | ---: |
| **Everyday laptop** | 8 GB GPU VRAM or 16 GB Apple Silicon unified RAM | Qwen3 8B Instruct (Q4_K_M) | `ollama pull qwen3:8b` | `8192` |
| **Mid-range desktop / Mac** | 12-16 GB GPU VRAM or 24-32 GB Apple Silicon unified RAM | Qwen3 14B Instruct (Q4_K_M) | `ollama pull qwen3:14b` | `16384` |
| **Workstation / high-RAM Mac** | 24 GB+ GPU VRAM or 48 GB+ Apple Silicon unified RAM | Qwen3 30B-A3B or Gemma 3 27B (Q4_K_M) | `ollama pull qwen3:30b-a3b` | `32768` |

---

## LM Studio (Recommended — point-and-click app)

**Download:** <https://lmstudio.ai/>  
**Best for:** Non-technical users on Windows, macOS, or Linux who want a visual app.  
**Default local address:** `http://127.0.0.1:1234/v1`

**Steps:**

1. Download and install LM Studio from lmstudio.ai (free for personal use).
2. Open LM Studio, click the **Discover** (magnifying glass) tab, and search for a recommended model from the table below (for example `Qwen3-8B` or `Qwen3-14B`).
3. Download a `Q4_K_M` GGUF version (good balance of speed and quality).
4. Load the model at the top of LM Studio and set **Context Length** to `16384` (or `8192` on an 8 GB machine).
5. Open the **Developer** (terminal icon) tab and flip the **Local Server** switch ON (it listens on `http://127.0.0.1:1234/v1` — this computer only).
6. Return to yourcontext and click **Check if Local AI is running** (or run `yourcontext doctor`).

> **Tip:** If the model has a 'Thinking' toggle, prefer standard instruct / non-thinking mode for faster, cleaner extraction.

---

## Ollama (Simple lightweight background runner)

**Download:** <https://ollama.com/>  
**Best for:** Mac Apple Silicon or Windows/Linux users comfortable pasting two commands.  
**Default local address:** `http://127.0.0.1:11434/v1`

**Steps:**

1. Download and install Ollama from ollama.com.
2. Open a terminal and download a model, for example: `ollama pull qwen3:8b` (or `ollama pull qwen3:14b` on a 12+ GB GPU / 16+ GB Apple Silicon Mac).
3. Raise Ollama's context window before starting the server so long chats fit cleanly: `OLLAMA_CONTEXT_LENGTH=16384 ollama serve` (Windows PowerShell: `$env:OLLAMA_CONTEXT_LENGTH='16384'; ollama serve`).
4. Return to yourcontext and click **Check if Local AI is running** — yourcontext auto-detects `http://127.0.0.1:11434/v1`.

> **Tip:** Ollama's default context length can be too small for long conversations — setting `OLLAMA_CONTEXT_LENGTH=16384` prevents truncation.

---

## llama-server (Open-source llama.cpp)

**Download:** <https://github.com/ggml-org/llama.cpp/releases>  
**Best for:** Power users who prefer pure open-source CLI binaries with full control.  
**Default local address:** `http://127.0.0.1:8080/v1`

**Steps:**

1. Install `llama.cpp` or download a release binary containing `llama-server`.
2. Start the server bound strictly to loopback (`--host 127.0.0.1`): `llama-server -m ./your-model-Q4_K_M.gguf -c 16384 -ngl 99 --host 127.0.0.1 --port 8080`.
3. Return to yourcontext and click **Check if Local AI is running** — yourcontext auto-detects `http://127.0.0.1:8080/v1`.

> **Tip:** Always pass `--host 127.0.0.1` so the server is only reachable from this machine.
