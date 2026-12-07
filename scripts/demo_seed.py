"""Fictional interview data. Only the isolated demo launcher calls this module."""
import asyncio
import json
import os
from pathlib import Path
from datetime import time, timedelta
from secrets import token_urlsafe
from uuid import uuid4

from backend.app.agents import AgentInput, save
from backend.app.auth import hash_password
from backend.app.database import now, open_database
from backend.app.integrations import CredentialStore
from backend.app.models import (Agent, Appointment, AvailabilityRule, Integration, KnowledgeChunk, KnowledgeSource,
                                Membership, MockNumber, Organization, SchedulingSettings, TOOL_NAMES, User)
from backend.app.workflow_templates import TEMPLATES, n8n_workflow, workflow_path

BUSINESSES = (
    ("Moonfern Dental", "Avery", "4101", "Dental checkups take 30 minutes. The clinic offers checkups and cleanings."),
    ("Paper Kite Cycles", "Rowan", "4201", "Bicycle safety inspections take 30 minutes. The shop services commuter bicycles."),
)


async def seed(email, password, n8n_origin, api_origin):
    workflows = []
    engine, factory = open_database()
    try:
        async with factory.begin() as db:
            user = User(email=email, name="Demo interviewer", password_hash=hash_password(password))
            db.add(user)
            await db.flush()
            for business, name, number, facts in BUSINESSES:
                org = Organization(name=business)
                db.add(org)
                await db.flush()
                user.last_organization_id = user.last_organization_id or org.id
                db.add(Membership(organization_id=org.id, user_id=user.id, role="owner"))
                source = KnowledgeSource(organization_id=org.id, name="Services and hours", filename="services.txt",
                                         kind="txt", size_bytes=len(facts.encode()))
                db.add(source)
                await db.flush()
                db.add(KnowledgeChunk(source_id=source.id, revision=1, position=0, content=facts))
                agent = Agent(id=uuid4(), organization_id=org.id)
                db.add(agent)
                with db.no_autoflush:
                    await save(db, agent, AgentInput(
                        name=name, organization=business, greeting=f"Hello, this is {name} at {business}. How can I help?",
                        system_prompt=f"You are the receptionist at {business}. Answer briefly and help callers book.",
                        voice="en_US-lessac-medium", knowledge_ids=[source.id], tools=list(TOOL_NAMES)))
                db.add(MockNumber(organization_id=org.id, number=number, agent_id=agent.id))
                await db.flush()
                scheduling = await db.get(SchedulingSettings, agent.id)
                scheduling.timezone = "Asia/Kolkata"
                scheduling.min_notice_minutes = 0
                db.add_all([AvailabilityRule(agent_id=agent.id, weekday=day, start_time=time(9), end_time=time(17))
                            for day in range(7)])
                start = (now() + timedelta(days=2)).replace(hour=6, minute=0, second=0, microsecond=0)
                db.add(Appointment(organization_id=org.id, agent_id=agent.id, starts_at=start,
                                   ends_at=start + timedelta(minutes=30), timezone="Asia/Kolkata",
                                   caller_name="Morgan Example", caller_email="morgan@example.test",
                                   source="dashboard", idempotency_key="demo-seed-appointment"))
                store = CredentialStore()
                for key, template in TEMPLATES.items():
                    workflow_id = uuid4()
                    db.add(Integration(id=workflow_id, organization_id=org.id, name=template.name, kind="n8n",
                                       workflow_template=key, url=f"{n8n_origin}/webhook/{workflow_path(workflow_id)}",
                                       events=[template.event], active=True))
                    store.put(workflow_id, signing=token_urlsafe(32))
                    definition = n8n_workflow(workflow_id, template.name, template, api_origin)
                    definition["id"] = workflow_id.hex[:16]
                    workflows.append(definition)
    finally:
        await engine.dispose()
    return workflows


if __name__ == "__main__":
    folder = Path(os.environ["DEMO_FOLDER"])
    definitions = asyncio.run(seed(os.environ["DEMO_EMAIL"], os.environ["DEMO_PASSWORD"],
                                   os.environ["CALLPILOT_N8N_ORIGIN"], os.environ["CALLPILOT_N8N_RECEIVER_ORIGIN"]))
    for definition in definitions:
        (folder / (definition["id"] + ".json")).write_text(json.dumps(definition))
