"""Repository abstractions and SQLAlchemy implementation for rule management."""

from abc import ABC, abstractmethod
from collections.abc import Sequence

from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from neurorulegen.ai_configuration.models import AIModel
from neurorulegen.common.enums import RunStatus
from neurorulegen.rule_management.models import (
    DeterministicRule,
    GenerationMode,
    RepositoryRuleAnalysis,
    RuleGeneration,
    RuleState,
)


class RuleRepository(ABC):
    @abstractmethod
    async def get_by_project_and_id(
        self, project_id: int, rule_id: int
    ) -> DeterministicRule | None:
        pass

    @abstractmethod
    async def get_by_project_and_name(
        self, project_id: int, name: str
    ) -> DeterministicRule | None:
        pass

    @abstractmethod
    async def list_by_project(
        self,
        project_id: int,
        state: RuleState | None = None,
        offset: int = 0,
        limit: int = 10,
    ) -> Sequence[DeterministicRule]:
        pass

    @abstractmethod
    async def count_by_project(
        self, project_id: int, state: RuleState | None = None
    ) -> int:
        pass

    @abstractmethod
    async def create(
        self,
        project_id: int,
        name: str,
        code: str,
        state: RuleState = RuleState.DRAFT,
    ) -> DeterministicRule:
        pass

    @abstractmethod
    def update_details(self, rule: DeterministicRule, name: str, code: str) -> None:
        pass

    @abstractmethod
    def update_state(self, rule: DeterministicRule, state: RuleState) -> None:
        pass

    @abstractmethod
    async def commit(self) -> None:
        pass


class RuleAnalysisRepository(ABC):
    @abstractmethod
    async def create(
        self, project_id: int, user_id: int, commit_sha: str
    ) -> RepositoryRuleAnalysis: ...

    @abstractmethod
    async def claim_next_pending(self) -> RepositoryRuleAnalysis | None: ...

    @abstractmethod
    async def get_by_id(self, analysis_id: int) -> RepositoryRuleAnalysis | None: ...

    @abstractmethod
    async def list_by_project(
        self, project_id: int, offset: int = 0, limit: int = 10
    ) -> Sequence[RepositoryRuleAnalysis]: ...

    @abstractmethod
    async def count_by_project(self, project_id: int) -> int: ...

    @abstractmethod
    async def update_result(
        self, analysis_id: int, status: RunStatus, log: str, error: str | None = None
    ) -> None: ...

    @abstractmethod
    async def recover_running(self) -> int: ...


class RuleGenerationRepository(ABC):
    @abstractmethod
    async def create(
        self,
        project_id: int,
        started_by_user_id: int,
        model_id: int,
        rule_name: str,
        initial_instruction: str,
        mode: GenerationMode,
        iteration_count: int | None,
        langgraph_thread_id: str,
    ) -> RuleGeneration: ...

    @abstractmethod
    async def claim_next_pending(self) -> RuleGeneration | None: ...

    @abstractmethod
    async def get_by_project_and_id(
        self, project_id: int, generation_id: int
    ) -> RuleGeneration | None: ...

    @abstractmethod
    async def list_by_project(
        self, project_id: int, offset: int = 0, limit: int = 10
    ) -> Sequence[RuleGeneration]: ...

    @abstractmethod
    async def count_by_project(self, project_id: int) -> int: ...

    @abstractmethod
    async def recover_running(self) -> int: ...

    @abstractmethod
    async def commit(self) -> None: ...


class SQLAlchemyRuleGenerationRepository(RuleGenerationRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        project_id: int,
        started_by_user_id: int,
        model_id: int,
        rule_name: str,
        initial_instruction: str,
        mode: GenerationMode,
        iteration_count: int | None,
        langgraph_thread_id: str,
    ) -> RuleGeneration:
        generation = RuleGeneration(
            project_id=project_id,
            started_by_user_id=started_by_user_id,
            model_id=model_id,
            rule_name=rule_name,
            initial_instruction=initial_instruction,
            mode=mode,
            iteration_count=iteration_count,
            langgraph_thread_id=langgraph_thread_id,
            status=RunStatus.PENDING,
        )
        self._session.add(generation)
        await self._session.flush()
        return generation

    async def claim_next_pending(self) -> RuleGeneration | None:
        pending_id = (
            select(RuleGeneration.id)
            .where(RuleGeneration.status == RunStatus.PENDING)
            .order_by(RuleGeneration.created_at.asc(), RuleGeneration.id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        result = await self._session.execute(
            update(RuleGeneration)
            .where(RuleGeneration.id == pending_id)
            .values(status=RunStatus.RUNNING)
            .returning(RuleGeneration.id)
        )
        generation_id = result.scalar_one_or_none()
        if generation_id is None:
            return None
        await self._session.commit()
        return await self.get_by_project_and_id_for_worker(generation_id)

    async def get_by_project_and_id(
        self, project_id: int, generation_id: int
    ) -> RuleGeneration | None:
        return await self._load_generation(
            RuleGeneration.project_id == project_id,
            RuleGeneration.id == generation_id,
        )

    async def list_by_project(
        self, project_id: int, offset: int = 0, limit: int = 10
    ) -> Sequence[RuleGeneration]:
        result = await self._session.execute(
            select(RuleGeneration)
            .options(
                selectinload(RuleGeneration.model).selectinload(AIModel.provider),
                selectinload(RuleGeneration.generated_rule),
            )
            .where(RuleGeneration.project_id == project_id)
            .order_by(desc(RuleGeneration.created_at), desc(RuleGeneration.id))
            .offset(offset)
            .limit(limit)
        )
        return result.scalars().all()

    async def count_by_project(self, project_id: int) -> int:
        result = await self._session.execute(
            select(func.count(RuleGeneration.id)).where(
                RuleGeneration.project_id == project_id
            )
        )
        return result.scalar_one()

    async def get_by_project_and_id_for_worker(
        self, generation_id: int
    ) -> RuleGeneration | None:
        return await self._load_generation(RuleGeneration.id == generation_id)

    async def _load_generation(self, *conditions) -> RuleGeneration | None:
        result = await self._session.execute(
            select(RuleGeneration)
            .options(
                selectinload(RuleGeneration.project),
                selectinload(RuleGeneration.model).selectinload(AIModel.provider),
                selectinload(RuleGeneration.started_by_user),
                selectinload(RuleGeneration.generated_rule),
                selectinload(RuleGeneration.forks),
            )
            .where(*conditions)
        )
        return result.scalars().first()

    async def recover_running(self) -> int:
        result = await self._session.execute(
            update(RuleGeneration)
            .where(RuleGeneration.status == RunStatus.RUNNING)
            .values(status=RunStatus.FAILED)
        )
        await self._session.commit()
        return result.rowcount or 0

    async def commit(self) -> None:
        await self._session.commit()


class SQLAlchemyRuleAnalysisRepository(RuleAnalysisRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self, project_id: int, user_id: int, commit_sha: str
    ) -> RepositoryRuleAnalysis:
        analysis = RepositoryRuleAnalysis(
            project_id=project_id,
            started_by_user_id=user_id,
            repository_commit_hash=commit_sha,
            status=RunStatus.PENDING,
        )
        self._session.add(analysis)
        await self._session.flush()
        await self._session.commit()
        return analysis

    async def claim_next_pending(self) -> RepositoryRuleAnalysis | None:
        subquery = (
            select(RepositoryRuleAnalysis.id)
            .where(RepositoryRuleAnalysis.status == RunStatus.PENDING)
            .order_by(RepositoryRuleAnalysis.created_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        result = await self._session.execute(
            update(RepositoryRuleAnalysis)
            .where(RepositoryRuleAnalysis.id == subquery)
            .values(status=RunStatus.RUNNING)
            .returning(RepositoryRuleAnalysis.id)
        )
        analysis_id = result.scalar_one_or_none()
        if analysis_id is None:
            return None
        await self._session.commit()
        return await self.get_by_id(analysis_id)

    async def get_by_id(self, analysis_id: int) -> RepositoryRuleAnalysis | None:
        result = await self._session.execute(
            select(RepositoryRuleAnalysis)
            .options(
                selectinload(RepositoryRuleAnalysis.project),
                selectinload(RepositoryRuleAnalysis.started_by_user),
            )
            .where(RepositoryRuleAnalysis.id == analysis_id)
        )
        return result.scalar_one_or_none()

    async def list_by_project(
        self, project_id: int, offset: int = 0, limit: int = 10
    ) -> Sequence[RepositoryRuleAnalysis]:
        result = await self._session.execute(
            select(RepositoryRuleAnalysis)
            .where(RepositoryRuleAnalysis.project_id == project_id)
            .order_by(
                desc(RepositoryRuleAnalysis.created_at),
                desc(RepositoryRuleAnalysis.id),
            )
            .offset(offset)
            .limit(limit)
        )
        return result.scalars().all()

    async def count_by_project(self, project_id: int) -> int:
        result = await self._session.execute(
            select(func.count(RepositoryRuleAnalysis.id)).where(
                RepositoryRuleAnalysis.project_id == project_id
            )
        )
        return result.scalar_one()

    async def update_result(
        self, analysis_id: int, status: RunStatus, log: str, error: str | None = None
    ) -> None:
        await self._session.execute(
            update(RepositoryRuleAnalysis)
            .where(RepositoryRuleAnalysis.id == analysis_id)
            .values(status=status, execution_log=log, error_message=error)
        )
        await self._session.commit()

    async def recover_running(self) -> int:
        result = await self._session.execute(
            update(RepositoryRuleAnalysis)
            .where(RepositoryRuleAnalysis.status == RunStatus.RUNNING)
            .values(status=RunStatus.FAILED, error_message="Execution interrupted due to worker restart or server termination.",)
        )
        await self._session.commit()
        return result.rowcount or 0


class SQLAlchemyRuleRepository(RuleRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_project_and_id(
        self, project_id: int, rule_id: int
    ) -> DeterministicRule | None:
        stmt = (
            select(DeterministicRule)
            .options(selectinload(DeterministicRule.generation))
            .where(
                DeterministicRule.project_id == project_id,
                DeterministicRule.id == rule_id,
            )
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_project_and_name(
        self, project_id: int, name: str
    ) -> DeterministicRule | None:
        stmt = select(DeterministicRule).where(
            DeterministicRule.project_id == project_id,
            DeterministicRule.name == name,
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_project(
        self,
        project_id: int,
        state: RuleState | None = None,
        offset: int = 0,
        limit: int = 10,
    ) -> Sequence[DeterministicRule]:
        stmt = (
            select(DeterministicRule)
            .options(selectinload(DeterministicRule.generation))
            .where(DeterministicRule.project_id == project_id)
            .order_by(DeterministicRule.id)
            .offset(offset)
            .limit(limit)
        )
        if state is not None:
            stmt = stmt.where(DeterministicRule.state == state)
        result = await self._session.execute(stmt)
        return result.scalars().all()

    async def count_by_project(
        self, project_id: int, state: RuleState | None = None
    ) -> int:
        stmt = select(func.count(DeterministicRule.id)).where(
            DeterministicRule.project_id == project_id
        )
        if state is not None:
            stmt = stmt.where(DeterministicRule.state == state)
        result = await self._session.execute(stmt)
        return result.scalar_one()

    async def create(
        self,
        project_id: int,
        name: str,
        code: str,
        state: RuleState = RuleState.DRAFT,
    ) -> DeterministicRule:
        rule = DeterministicRule(
            project_id=project_id,
            name=name,
            code=code,
            state=state,
        )
        self._session.add(rule)
        await self._session.flush()
        return rule

    def update_details(self, rule: DeterministicRule, name: str, code: str) -> None:
        rule.name = name
        rule.code = code

    def update_state(self, rule: DeterministicRule, state: RuleState) -> None:
        rule.state = state

    async def commit(self) -> None:
        await self._session.commit()
