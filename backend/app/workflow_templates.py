"""Importable n8n workflows made from the same locked-down template."""
from dataclasses import dataclass
from uuid import UUID, NAMESPACE_URL, uuid5


@dataclass(frozen=True)
class Template:
    name: str
    event: str
    destination: str


TEMPLATES = {
    "lead-capture": Template("Lead captured", "lead.captured", "mock-crm"),
    "appointment-booked": Template("Appointment booked", "appointment.booked", "mock-notifications"),
    "appointment-cancelled": Template("Appointment cancelled", "appointment.cancelled", "mock-notifications"),
    "call-completed": Template("Call completed", "call.ended", "mock-notifications"),
    "summary-ready": Template("Summary ready", "summary.ready", "mock-crm"),
}

FORWARDED_HEADERS = ("X-CallPilot-Timestamp", "X-CallPilot-Signature", "Idempotency-Key")


def workflow_path(integration_id: UUID) -> str:
    return f"callpilot-{integration_id}"


def n8n_workflow(integration_id: UUID, name: str, template: Template, receiver_base: str) -> dict:
    path = workflow_path(integration_id)
    trigger, destination = "CallPilot signed event", f"Verify and write {template.destination}"
    headers = [{"name": name, "value": "={{ $json.headers['" + name.lower() + "'] }}"} for name in FORWARDED_HEADERS]
    headers += [
        {"name": "Content-Type", "value": "application/json"},
        {"name": "X-CallPilot-Execution-Id", "value": "={{ $execution.id }}"},
    ]
    return {
        "name": f"CallPilot · {name} · {integration_id}",
        "nodes": [
            {"id": str(uuid5(NAMESPACE_URL, path + "/trigger")), "name": trigger,
             "type": "n8n-nodes-base.webhook", "typeVersion": 2, "position": [0, 0], "webhookId": str(integration_id),
             "parameters": {"httpMethod": "POST", "path": path, "responseMode": "lastNode",
                            "options": {"rawBody": True}}},
            {"id": str(uuid5(NAMESPACE_URL, path + "/destination")), "name": destination,
             "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "position": [260, 0],
             "parameters": {
                 "method": "POST", "url": f"{receiver_base}/api/webhooks/workflows/{integration_id}",
                 "sendHeaders": True, "headerParameters": {"parameters": headers},
                 "sendBody": True, "contentType": "binaryData", "inputDataFieldName": "data",
                 "options": {"timeout": 3500, "redirect": {"redirect": {"followRedirects": False}}},
             }},
        ],
        "connections": {trigger: {"main": [[{"node": destination, "type": "main", "index": 0}]]}},
        "settings": {
            "executionOrder": "v1", "saveDataSuccessExecution": "none", "saveDataErrorExecution": "none",
            "saveManualExecutions": False, "saveExecutionProgress": False,
        },
    }
