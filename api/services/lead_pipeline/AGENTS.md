# Lead Pipeline Module

- This folder (`api/services/lead_pipeline/`) plus `api/db/lead_pipeline/` and
  `api/tests/lead_pipeline/` is the whole Lead Pipeline backend;
  `ui/src/components/lead-pipeline/` is the UI.
- Core Dograh may only use the entry points in `api/tests/lead_pipeline/test_module_boundary.py`
  (`hooks.py`, `routes.py`, `tasks.py`, `campaign_source.py`, and
  `api/db/lead_pipeline/`). Add a new core interaction by adding a function to
  `hooks.py` and one call in core, then add it to the guard test's allow list.
- Database code (models, queries) goes in `api/db/lead_pipeline/`; Dograh's
  `api/tests/test_db_layer_boundary.py` forbids SQLAlchemy anywhere else.
- Schema changes need an Alembic migration in `api/alembic/versions/`.
- Every query is organization-scoped (`api/AGENTS.md`, "Organization Scoping").
