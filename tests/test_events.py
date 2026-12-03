import json

from reporting_system_api.app import run_response


def test_accepted_event_excludes_private_record_details(capsys):
    record = {"run_id": "00000000-0000-4000-8000-000000000001", "status": "blocked", "reason": "sensitive workbook"}
    reply = run_response((record, "sensitive-pin"), "resume_accepted")
    assert reply.status_code == 202
    assert json.loads(capsys.readouterr().out) == {
        "component": "api",
        "event": "resume_accepted",
        "run_id": record["run_id"],
        "status": "blocked",
    }


def test_legacy_run_name_remains_in_response_only(capsys):
    record = {"run_id": "private workbook", "status": "queued"}
    reply = run_response((record, "pin"), "resume_accepted")
    assert json.loads(reply.body)["run_id"] == record["run_id"]
    assert json.loads(capsys.readouterr().out)["run_id"] == "f7d410f6-8902-5d92-9596-f85acf56a946"
