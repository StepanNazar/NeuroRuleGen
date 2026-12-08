"""Repository abstractions and SQLAlchemy implementation for rule management."""

from abc import ABC, abstractmethod
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from neurorulegen.rule_management.models import DeterministicRule, RuleState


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
