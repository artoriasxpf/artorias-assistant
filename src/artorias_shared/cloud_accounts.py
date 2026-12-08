"""Request forms for first-party Cloud accounts."""
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
                                            pattern=r'^[\w.-]+$')]
Password = Annotated[str, Field(min_length=1, max_length=256, repr=False)]


class Registration(BaseModel):
    username: Username
    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=254,
                                            pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')]
    password: Password


class Login(BaseModel):
    identifier: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=254)]
    password: Password
