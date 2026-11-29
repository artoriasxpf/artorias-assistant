from pydantic import BaseModel, Field, model_validator
from graphlib import TopologicalSorter


class UnitSpec(BaseModel):
    key: str = Field(min_length=1, max_length=64)
    goal: str = Field(min_length=1, max_length=2000)
    output: str = Field(min_length=1, max_length=1000)
    depends_on: list[str] = Field(default_factory=list)


class WorkProposal(BaseModel):
    units: list[UnitSpec] = Field(min_length=2,max_length=16)
    combine: str = Field(min_length=1,max_length=2000)

    @model_validator(mode="after")
    def validate_dependencies(self):
        graph = {unit.key:unit.depends_on for unit in self.units}
        if len(graph)!=len(self.units) or 'root' in graph:
            raise ValueError('子单元 key 必须唯一，root 为保留名称')
        if any(set(deps)-graph.keys() for deps in graph.values()):
            raise ValueError('未知依赖')
        list(TopologicalSorter(graph).static_order())
        return self
