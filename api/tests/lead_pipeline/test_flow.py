"""Lead Pipeline flow with an in-memory stand-in for the DB client: ingestion,
batch processing (score-only, so no campaign or call is possible), call
context, exports and the dograh_caller importer. No database, no network."""

import json
from types import SimpleNamespace

from openpyxl import Workbook, load_workbook

from api.services.lead_pipeline.call_context import (
    call_context,
    used_template_variables,
)
from api.services.lead_pipeline.decision_maker import Decision, Service
from api.services.lead_pipeline.exporter import build_xlsx
from api.services.lead_pipeline.ingestion import (
    create_batch,
    parse_upload,
    source_identity,
)
from api.services.lead_pipeline.legacy_importer import import_caller_folder
from api.services.lead_pipeline.processor import BatchProcessor

ORG = 7


class FakeDB:
    def __init__(self):
        self.batches = {}
        self.items = {}
        self.blocked = set()
        self._ids = 0

    def _id(self):
        self._ids += 1
        return self._ids

    async def create_lead_batch_with_items(self, organization_id, batch_fields, items):
        fields = dict(
            lease_token=None,
            lease_until=None,
            cancel_requested=False,
            source_meta={},
            settings_snapshot={},
            score_only=False,
            is_legacy=False,
            created_by=None,
        )
        fields.update({k: v for k, v in batch_fields.items() if v is not None})
        batch = SimpleNamespace(
            id=self._id(),
            organization_id=organization_id,
            total_leads=len(items),
            **fields,
        )
        self.batches[batch.id] = batch
        for pos, data in enumerate(items):
            defaults = dict(
                stage="incoming",
                is_final=False,
                verification_result=None,
                decision_result=None,
                phone_e164=None,
                campaign_id=None,
                call_attempts=0,
                blocks_redial=False,
                legacy_call=None,
                workflow_run_id=None,
                times_processed=1,
                position=pos,
            )
            item = SimpleNamespace(
                id=self._id(),
                organization_id=organization_id,
                batch_id=batch.id,
                **{**defaults, **data},
            )
            self.items[item.id] = item
        return batch

    async def get_lead_batch(self, batch_id, organization_id):
        b = self.batches.get(batch_id)
        return b if b and b.organization_id == organization_id else None

    async def get_lead_batch_by_key(self, organization_id, key):
        return next((b for b in self.batches.values() if b.batch_key == key), None)

    async def claim_lead_batch(self, batch_id, organization_id, token, lease_seconds):
        b = await self.get_lead_batch(batch_id, organization_id)
        b.lease_token = token
        return b

    async def renew_lead_batch_lease(self, batch_id, token, lease_seconds):
        return self.batches[batch_id].lease_token == token

    async def release_lead_batch_lease(self, batch_id, token, **fields):
        b = self.batches[batch_id]
        b.lease_token = None
        for k, v in fields.items():
            setattr(b, k, v)

    async def update_lead_batch(self, batch_id, organization_id, **fields):
        b = self.batches[batch_id]
        for k, v in fields.items():
            setattr(b, k, v)
        return b

    async def list_lead_items_for_batch(
        self, batch_id, organization_id, *, stages=None, assigned_service_id=None
    ):
        return [
            i
            for i in self.items.values()
            if i.batch_id == batch_id and (stages is None or i.stage in stages)
        ]

    async def update_lead_items(self, organization_id, updates):
        for item_id, fields in updates:
            for k, v in fields.items():
                setattr(self.items[item_id], k, v)

    async def get_blocked_numbers(self, organization_id, numbers):
        return self.blocked & set(numbers)

    async def get_numbers_in_flight(self, organization_id, numbers, exclude_batch_id):
        return set()

    async def interrupt_unfinished_lead_items(self, batch_id, organization_id, reason):
        return 0

    async def list_lead_services(self, organization_id, enabled_only=False):
        return [SimpleNamespace(id=1, service_key="draftliner", name="Draftliner")]

    async def get_workflow_run_ids_in_org(self, organization_id, run_ids):
        return set()


class FakeMaker:
    """Qualifies leads whose company contains 'Architects'."""

    def __init__(self):
        self.seen = []
        self.service = Service("draftliner", "Draftliner", "d", "g", "n", db_id=1)

    async def decide(self, lead):
        self.seen.append(lead.get("company"))
        good = "Architects" in str(lead.get("company"))
        return Decision(
            probabilities={"draftliner": 0.95 if good else 0.1},
            service=self.service if good else None,
            probability=0.95 if good else 0.1,
            best_service=self.service,
            summary="s",
            verdict="v",
            threshold=0.8,
            model="fake",
        )


def leads():
    return [
        {"lead_id": "a1", "company": "Fictional Architects", "phone": "(828) 555-0102"},
        {"lead_id": "a2", "company": "Fictional Taco", "phone": "(602) 555-0105"},
        {"lead_id": "a3", "company": "Fictional Maple", "phone": "+1 416 555 0107"},
        {
            "lead_id": "a4",
            "company": "Fictional Called Before",
            "phone": "(512) 555-0199",
        },
        {
            "lead_id": "a5",
            "company": "Fictional Architects Dup",
            "phone": "828-555-0102",
        },
    ]


async def test_score_only_batch_verifies_scores_and_never_dispatches():
    db = FakeDB()
    db.blocked = {"+15125550199"}
    batch = await create_batch(
        db, ORG, leads(), source_type="api", settings_snapshot={}, score_only=True
    )
    batch.score_only = True
    maker = FakeMaker()
    status = await BatchProcessor(db, batch.id, ORG, decision_maker=maker).run()
    assert status == "completed"
    by_company = {i.business: i for i in db.items.values()}
    assert by_company["Fictional Architects"].stage == "scored_qualified"
    assert by_company["Fictional Taco"].stage == "non_qualified"
    assert by_company["Fictional Maple"].verification_reason.startswith(
        "dropped_not_us"
    )
    assert (
        by_company["Fictional Called Before"].verification_reason
        == "dropped_already_called"
    )
    assert (
        by_company["Fictional Architects Dup"].verification_reason
        == "dropped_duplicate"
    )
    # Only the two leads that passed verification were sent to Gemini
    assert sorted(maker.seen) == ["Fictional Architects", "Fictional Taco"]
    assert all(i.is_final for i in db.items.values())


async def test_resumed_batch_never_rescores_decided_leads():
    db = FakeDB()
    batch = await create_batch(
        db, ORG, leads()[:2], source_type="api", settings_snapshot={}, score_only=True
    )
    batch.score_only = True
    maker = FakeMaker()
    await BatchProcessor(db, batch.id, ORG, decision_maker=maker).run()
    batch.status = "scoring"
    again = FakeMaker()
    await BatchProcessor(db, batch.id, ORG, decision_maker=again).run()
    assert again.seen == []


async def test_gemini_failure_is_decision_error_not_a_low_score():
    class Broken(FakeMaker):
        async def decide(self, lead):
            raise RuntimeError("503 from Gemini")

    db = FakeDB()
    batch = await create_batch(
        db, ORG, leads()[:1], source_type="api", settings_snapshot={}, score_only=True
    )
    batch.score_only = True
    await BatchProcessor(db, batch.id, ORG, decision_maker=Broken()).run()
    item = next(iter(db.items.values()))
    assert item.stage == "decision_error" and item.decision_result == "error"


def test_upload_parsing_xlsx_csv_json(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.append(["Company", "Phone(s)", "Notes"])
    ws.append(["Fictional Framing", 15125550125.0, "  bids weekly "])
    ws.append([None, None, None])
    path = tmp_path / "leads.xlsx"
    wb.save(path)
    kind, rows = parse_upload("leads.xlsx", path.read_bytes())
    assert kind == "xlsx_upload" and rows == [
        {
            "Company": "Fictional Framing",
            "Phone(s)": 15125550125,
            "Notes": "bids weekly",
        }
    ]
    kind, rows = parse_upload(
        "x.csv", "company,phone\nFictional,512-555-0101\n".encode()
    )
    assert kind == "csv_upload" and rows[0]["phone"] == "512-555-0101"
    kind, rows = parse_upload(
        "x.json", json.dumps({"leads": [{"company": "F"}]}).encode()
    )
    assert kind == "json_upload" and rows == [{"company": "F"}]


def test_source_identity_matches_dograh_caller():
    assert source_identity({"Lead ID": "abc"}) == ("lead:abc", "abc")
    key, lead_id = source_identity({"company": "x"})
    assert key.startswith("hash:") and len(key) == 21 and lead_id is None


def test_call_context_sends_only_used_fields_and_own_keys():
    used = used_template_variables(
        {
            "nodes": [
                {
                    "data": {
                        "prompt": "Hi {{company}} in {{city | your city}} {{current_time_America/Chicago}}"
                    }
                }
            ]
        }
    )
    assert used == {"company", "city"}
    ctx = call_context(
        {
            "Company": "Fictional",
            "City": "Austin",
            "secret_notes": "x",
            "phone_number": "spoof",
            "provider": "evil",
        },
        "+15125550101",
        "Draftliner",
        fields=used,
        time_zone="America/Chicago",
    )
    assert ctx["company"] == "Fictional" and ctx["city"] == "Austin"
    assert "secret_notes" not in ctx and "provider" not in ctx
    assert (
        ctx["phone_number"] == "+15125550101"
        and ctx["interested_service"] == "Draftliner"
    )
    assert ctx["lead_timezone"] == "America/Chicago"


def test_xlsx_export_never_writes_formulas(tmp_path):
    data = build_xlsx(["a", "b"], [['=HYPERLINK("x")', 1]])
    path = tmp_path / "e.xlsx"
    path.write_bytes(data)
    cell = load_workbook(path).active["A2"]
    assert cell.data_type == "s" and cell.value == '=HYPERLINK("x")'


def _tracker(path, rows, header):
    wb = Workbook()
    ws = wb.active
    ws.title = "leads"
    ws.append(header)
    for r in rows:
        ws.append([r.get(h) for h in header])
    wb.save(path)


async def test_importer_keeps_dialed_leads_finished_and_blocked(tmp_path):
    header = [
        "lead_id",
        "source_key",
        "source_lead_id",
        "business",
        "stage",
        "status",
        "phone_e164",
        "call_status",
        "dograh_run_id",
        "call_disposition",
        "campaign_id",
        "lead_json",
        "lead_json_2",
        "transcript_url",
        "assigned_service_id",
    ]
    lead_a = {"lead_id": "u1", "company": "Fictional A", "phone": "512-555-0101"}
    text = json.dumps(lead_a)
    rows = [
        # dialed, but the tracker says interrupted: must not be resumable
        {
            "lead_id": "L000001",
            "source_lead_id": "u1",
            "stage": "interrupted",
            "status": "interrupted",
            "phone_e164": "+15125550101",
            "call_status": "called",
            "dograh_run_id": 2446,
            "campaign_id": 40,
            "lead_json": text[:10],
            "lead_json_2": text[10:],
            "transcript_url": "transcripts/2446.txt",
            "assigned_service_id": "draftliner",
        },
        # reached nobody: does not block
        {
            "lead_id": "L000002",
            "source_lead_id": "u2",
            "stage": "call_finished",
            "status": "call_failed",
            "phone_e164": "+15125550102",
            "call_status": "call_failed",
            "dograh_run_id": 2447,
            "call_disposition": "no-answer",
            "lead_json": "{}",
        },
        {
            "lead_id": "L000003",
            "source_lead_id": "u3",
            "stage": "non_qualified",
            "status": "not_interested",
            "lead_json": "{}",
        },
    ]
    out = tmp_path / "output"
    (out / "pulled_batches").mkdir(parents=True)
    _tracker(out / "pipeline_tracker.xlsx", rows, header)
    (out / "pulled_batches" / "batch_1_3.pending.json").write_text(
        json.dumps(
            {
                "count": 4,
                "leads": [
                    lead_a,
                    {"lead_id": "u2"},
                    {"lead_id": "u3"},
                    {"lead_id": "u4", "company": "Unseen", "phone": "512-555-0104"},
                ],
            }
        )
    )
    db = FakeDB()
    report = await import_caller_folder(db, ORG, out, "dc")
    assert report.batches_created == ["legacy_dc_batch_1_3"]
    assert report.unseen_pending_leads == 1
    assert report.blocked_numbers == {"+15125550101"}
    items = {i.lead_ref: i for i in db.items.values()}
    first = items["leg_dc_L000001"]
    assert first.stage == "call_finished" and first.blocks_redial is True
    assert first.raw_payload == lead_a
    assert first.legacy_call["run_id"] == 2446 and first.assigned_service_id == 1
    assert items["leg_dc_L000002"].blocks_redial is False
    unseen = [i for i in db.items.values() if i.stage == "incoming"]
    assert len(unseen) == 1 and unseen[0].raw_payload["company"] == "Unseen"
    batch = next(iter(db.batches.values()))
    assert batch.status == "waiting" and batch.is_legacy is True
    # Importing again creates nothing new
    again = await import_caller_folder(db, ORG, out, "dc")
    assert again.batches_skipped == ["legacy_dc_batch_1_3"] and len(db.batches) == 1
