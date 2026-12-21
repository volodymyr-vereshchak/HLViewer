import uuid
from datetime import datetime

from sqlalchemy import func, text, Column, Uuid
from sqlmodel import SQLModel
from sqlmodel import Field


# Convention: all datetimes are Europe/Kyiv local time (naive, no tzinfo).
# Server MUST run with TZ=Europe/Kyiv so that datetime.now() is consistent
# with archive period values read from gas meter binary files (local Ukraine time).
class HlBaseModel(SQLModel):
    created_at: datetime = Field(
        default_factory=datetime.now,
        nullable=False,
    )
    updated_at: datetime = Field(
        default_factory=datetime.now,
        nullable=False,
        sa_column_kwargs={"onupdate": func.now()},
    )


def export_uid_field():
    """`export_uid`: identity of a configuration row ACROSS installations.

    Minted once and carried in the config bundle, so a row renamed on one server
    is still the same row on another; `id` is local to one database and a name
    is free to change. Declare it on the table class only: the API schemas must
    not show it, nor accept it from a client.

    The server default covers rows inserted past the models.
    """
    return Field(
        default_factory=uuid.uuid4,
        sa_type=Uuid,
        nullable=False,
        sa_column_kwargs={"server_default": text("gen_random_uuid()")},
    )
