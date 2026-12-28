# Public source snapshot

This public Windows Beta (`0.2.0-beta.7`, synced from internal baseline `q79`) is a local Wuthering Waves subtitle translation workbench for English, Japanese and Korean to Simplified Chinese. It supports source subtitle download or SRT upload, local Whisper transcription, translation, focused human review, inline clip preview, and gated NVENC delivery. The user supplies their own compatible model API Key.

This repository excludes local tasks, private reports, screenshots, personal translation memory, private benchmark corpora and corpus-seeding scripts. The glossary retains curated game terms (`VACUUM`ed to remove unused SQLite pages in this public copy). Private-corpus tests are explicitly skipped when local private fixtures are absent. No private development Git history is imported.

Project-authored source code and documentation are MIT licensed; see `LICENSE`. This grant does not relicense third-party runtime components, artwork, game assets or trademarks; see `THIRD-PARTY-NOTICES.md` and `ASSET-RIGHTS.json`.

The translation-memory file (`data/translation_memory.json`) is an empty schema (`schema_version: 2`, `entries: []`), not the owner's personal memory. See `docs/PUBLIC_SECURITY_PRIVACY_STATUS.md` for the current publication boundary.
