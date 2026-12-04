"""Lead Pipeline: lead acquisition built into Dograh (formerly dograh_caller).

Flow: leads in (streamer pull, upload, API) -> number verifier -> Gemini
qualification -> one Dograh campaign per service -> call results reconciled
from Dograh's own run records. See README.md in this folder.
"""
