"""Run a reviewer target beside Harbor, with Robin owning the work sandbox."""

import asyncio
import json
import os
from pathlib import Path
from typing import ClassVar, Never

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext


class ReviewerEnvironment(BaseEnvironment):
    """Keep Harbor from provisioning a second sandbox for the same PR."""

    @staticmethod
    def type() -> str:
        return "robin-reviewer"

    def _validate_definition(self) -> None:
        pass

    async def start(self, force_build: bool) -> None:
        pass

    async def stop(self, delete: bool) -> None:
        pass

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        pass

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        pass

    async def upload_file(self, source_path: Path | str, target_path: str) -> Never:
        raise NotImplementedError

    async def download_file(self, source_path: str, target_path: Path | str) -> Never:
        raise NotImplementedError

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> Never:
        raise NotImplementedError


class ReviewerAgent(BaseAgent):
    _launch_gate: ClassVar[asyncio.Lock] = asyncio.Lock()
    _next_launch: ClassVar[float] = 0.0

    @classmethod
    async def _pace_launch(cls) -> None:
        async with cls._launch_gate:
            loop = asyncio.get_running_loop()
            if (delay := cls._next_launch - loop.time()) > 0:
                await asyncio.sleep(delay)
            cls._next_launch = loop.time() + 3

    @staticmethod
    def name() -> str:
        return "robin-reviewer"

    def version(self) -> None:
        return None

    async def setup(self, environment: BaseEnvironment) -> None:
        if not isinstance(environment, ReviewerEnvironment):
            raise ValueError("ReviewerAgent requires ReviewerEnvironment")

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        output = self.logs_dir / "review.json"
        project = Path(__file__).resolve().parents[2]
        env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
        with (self.logs_dir / "review.log").open("wb") as log:
            await self._pace_launch()
            child = await asyncio.create_subprocess_exec(
                "uv",
                "run",
                "--no-sync",
                "--project",
                str(project),
                "python",
                "-m",
                "evals.reviewer.harbor_batch",
                str(output),
                cwd=project,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=log,
                stderr=log,
            )
            try:
                await child.communicate(instruction.encode())
            except asyncio.CancelledError:
                if child.returncode is None:
                    child.terminate()
                    try:
                        await asyncio.wait_for(child.wait(), timeout=30)
                    except TimeoutError:
                        child.kill()
                        await child.wait()
                raise
        if child.returncode != 0:
            raise RuntimeError(f"Reviewer worker exited {child.returncode}; see review.log")
        context.metadata = {"review": json.loads(output.read_text())}
