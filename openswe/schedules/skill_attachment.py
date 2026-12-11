"""An owner-approved snapshot of one automation's skill instructions."""

from hashlib import sha256
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from openswe.input_messages import SystemIdentity, dynamic_context_hash, system_introduction
from openswe.skill_store.store import MAX_SKILL_NAME_CHARS, HubSkills


class SkillRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=MAX_SKILL_NAME_CHARS, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    async def snapshot(self, owner_id: UUID) -> SkillAttachment:
        async with HubSkills.open(owner_id) as skills:
            skill = await skills.get(self.name)
        if skill is None:
            raise HTTPException(404, "Personal skill not found")
        content = skill.get("content")
        if not isinstance(content, str) or sha256(content.encode()).hexdigest() != self.sha256:
            raise HTTPException(
                409, "The skill changed. Review the latest version before attaching it."
            )
        attachment = SkillAttachment(revision=self, content=content)
        if (
            dynamic_context_hash(system_introduction(attachment.run_context("preview"))["content"])
            is None
        ):
            raise HTTPException(
                422, "The skill contains characters that cannot be included in a run."
            )
        return attachment


class SkillAttachment(BaseModel):
    revision: SkillRevision
    content: str

    def run_context(self, schedule_id: str) -> SystemIdentity:
        return {
            "id": f"system:schedule:{schedule_id}:attached-skill",
            "display_name": f"Owner-approved automation skill: {self.revision.name}",
            "content": self.content,
        }
