# How to export your AI history

yourcontext works from the files you download from each AI service. This page walks you through getting them, one click at a time.

## Before you start: make ONE exports folder

1. Create a single folder called `AI-Exports` on your computer.
2. Every time you download an export below, drop the `.zip` file (or your notes) straight into that folder.
3. No need to unzip anything — yourcontext reads the `.zip` files directly.

> **Tip:** Put this folder somewhere that is **not** synced to the cloud (avoid OneDrive, Dropbox, iCloud Drive, Google Drive, Box, and MEGA folders). Your chat history is private.

When you have everything, point yourcontext at that one folder.

---

## Claude (claude.ai)

**Where:** <https://claude.ai/settings/data-privacy-controls>

**Steps:**

1. Open claude.ai in your web browser and sign in.
2. Click your name or initials in the bottom-left corner, then click **Settings**.
3. Open the **Privacy** section.
4. Click **Export data**, then confirm.
5. Wait for the email from Anthropic (usually a few minutes, sometimes longer).
6. Click the download link in the email. The link expires after about 24 hours.
7. Move the downloaded `.zip` file into your `AI-Exports` folder.

**What you'll get:** claude-export.zip (contains conversations.json, projects.json, memories.json)

> **Tip:** Keep the .zip as-is — no need to unzip it. Drop it into your single exports folder.

---

## ChatGPT

**Where:** <https://chatgpt.com/#settings/DataControls>

**Steps:**

1. Open chatgpt.com in your web browser and sign in.
2. Click your profile picture (top-right or bottom-left), then click **Settings**.
3. Open **Data controls**.
4. Next to **Export data**, click **Export**, then click **Confirm export**.
5. Wait for the email from OpenAI (usually a few minutes, sometimes longer).
6. Click **Download data export** in the email. The link expires after about 24 hours.
7. Move the downloaded `.zip` file into your `AI-Exports` folder.

**What you'll get:** chatgpt-export.zip (contains conversations.json and chat.html)

> **Tip:** Keep the .zip as-is — no need to unzip it. Drop it into your single exports folder.

---

## Gemini (via Google Takeout)

**Where:** <https://takeout.google.com/>

**Steps:**

1. Open takeout.google.com (Google Takeout) in your web browser and sign in.
2. Click **Deselect all** near the top of the list.
3. Scroll down to **My Activity** and tick its checkbox.
4. Click **All activity data included**, click **Deselect all**, tick **Gemini Apps**, then click **OK**.
5. Scroll to the bottom and click **Next step**.
6. Choose **Send download link via email**, **Export once**, and file type **.zip**, then click **Create export**.
7. Wait for the email from Google, then click **Download your files**.
8. Move the downloaded `.zip` file into your `AI-Exports` folder.

**What you'll get:** `takeout-<date>.zip` (contains Takeout/My Activity/Gemini Apps with your chats)

> **Tip:** Only tick Gemini Apps — exporting everything from Google can take hours and produce huge files. Keep the .zip as-is.

---

## Claude Code

**Steps:**

1. Claude Code keeps its history on your own computer, so there is nothing to download — you just copy a folder.
2. Open your home folder (Windows: `%USERPROFILE%`; macOS/Linux: `~`).
3. Show hidden files if you can't see `.claude` (Windows File Explorer: **View > Show > Hidden items**; macOS Finder: press **Cmd + Shift + .**).
4. Open the `.claude` folder and find the `projects` folder and any `CLAUDE.md` file.
5. Copy them (don't move them) into your `AI-Exports` folder. Zipping them first is fine too.
6. Optional: also copy any `CLAUDE.md` files that live inside your own project folders.

**What you'll get:** A copy of your `.claude` folder: session transcripts (`projects/**/*.jsonl`), `CLAUDE.md`, and `memory/*.md` notes

> **Tip:** Always copy, never move — Claude Code still needs its original files to keep working.

---

## Your own notes and documents

**Steps:**

1. Gather notes, write-ups, or documents you want yourcontext to learn from.
2. Supported files include Markdown (`.md`), plain text (`.txt`), PDF (`.pdf`), and Word (`.docx`).
3. Copy them into your `AI-Exports` folder. Sub-folders are fine.

**What you'll get:** Any .md, .txt, .pdf, or .docx files (loose or inside a .zip)

> **Tip:** Copy rather than move, so your originals stay where they are. Skip anything containing passwords or other secrets.
