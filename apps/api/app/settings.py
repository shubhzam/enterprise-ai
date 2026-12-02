import os
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy import URL

NonEmpty = Annotated[str, StringConstraints(min_length=1)]


class DatabaseSettings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    user: NonEmpty = Field(validation_alias="POSTGRES_USER")
    password: SecretStr = Field(min_length=1, validation_alias="POSTGRES_PASSWORD")
    database: NonEmpty = Field(validation_alias="POSTGRES_DB")
    host: NonEmpty = Field(default="127.0.0.1", validation_alias="POSTGRES_HOST")
    port: int = Field(default=5432, ge=1, le=65535, validation_alias="POSTGRES_PORT")

    @classmethod
    def from_environment(cls) -> "DatabaseSettings":
        names = (
            "POSTGRES_USER",
            "POSTGRES_PASSWORD",
            "POSTGRES_DB",
            "POSTGRES_HOST",
            "POSTGRES_PORT",
        )
        return cls.model_validate({name: os.environ[name] for name in names if name in os.environ})

    def url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.user,
            password=self.password.get_secret_value(),
            host=self.host,
            port=self.port,
            database=self.database,
        )
