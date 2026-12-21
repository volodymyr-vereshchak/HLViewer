"""What to tell the admin when the database refuses a create or an update.

The DAO raises DatabaseIntegrityError with the Postgres text in it. That text is
for a log: the endpoints answer 409 with the wording from here, which names the
row that is in the way. The rows are looked up after the rollback, so by then
the one in the way may already be gone.
"""

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.db.dao.custom_exceptions import DatabaseIntegrityError
from backend.db.models import GasVolumeCalc, GasVolumeCalcType, Line, Lumg
from backend.db.models.grmu_branch_model import GrmuBranch

_UNIQUE = "23505"
_FOREIGN_KEY = "23503"
_NOT_NULL = "23502"

DUPLICATE = "Запис з такими даними вже існує"
MISSING_REFERENCE = (
    "Вибраного пов'язаного запису не існує: можливо, його вже видалили. "
    "Оновіть сторінку й виберіть інший"
)
STILL_REFERENCED = "Запис не можна видалити: на нього посилаються інші записи"
EMPTY_FIELD = "Не заповнено обов'язкове поле"
REFUSED = "База даних не прийняла ці дані. Перевірте введені значення"
#: The row that was in the way has been removed or renumbered since.
TAKEN_A_MOMENT_AGO = (
    "Під час збереження це значення було зайняте іншим записом, "
    "але тепер воно вільне. Збережіть ще раз"
)


def _violation(exc: DatabaseIntegrityError) -> tuple[str | None, str]:
    """(SQLSTATE, constraint name) of the refusal; the DAO chains the driver's
    error as the cause."""
    orig = getattr(exc.__cause__, "orig", None)
    constraint = getattr(orig.__cause__, "constraint_name", None) if orig else None
    return getattr(orig, "sqlstate", None), constraint or ""


def message(exc: DatabaseIntegrityError, duplicate: str = DUPLICATE) -> str:
    """The refusal in words; `duplicate` is used for a taken unique value only."""
    return {
        _UNIQUE: duplicate,
        _FOREIGN_KEY: MISSING_REFERENCE,
        _NOT_NULL: EMPTY_FIELD,
    }.get(_violation(exc)[0], REFUSED)


async def _attempted(session: AsyncSession, model, data, item_id: int | None) -> dict:
    """The values the refused row would have had: what was sent, and for a
    partial update the rest from the row as it is stored."""
    values = {}
    if item_id is not None:
        row = (await session.execute(
            select(*model.__table__.columns).where(model.id == item_id)
        )).mappings().first()
        values.update(row or {})
    values.update(data.model_dump(exclude_unset=item_id is not None))
    return values


async def _in_the_way(session: AsyncSession, model, item_id: int | None, **key):
    """(id, name, …) of the other row holding `key`, or None if it is gone."""
    query = select(*model.__table__.columns).filter_by(**key)
    if item_id is not None:
        query = query.where(model.id != item_id)
    return (await session.execute(query)).mappings().first()


async def _name(session: AsyncSession, model, item_id: int) -> str:
    return (await session.execute(
        select(model.name).where(model.id == item_id)
    )).scalar_one_or_none() or f"id {item_id}"


async def line_message(
    session: AsyncSession, exc: DatabaseIntegrityError, data, line_id: int | None = None
) -> str:
    if _violation(exc)[1] != "line_gas_volume_line_constraint":
        return message(exc)
    values = await _attempted(session, Line, data, line_id)
    calc_id, number = values.get("gas_volume_calc_id"), values.get("line")
    other = await _in_the_way(
        session, Line, line_id, gas_volume_calc_id=calc_id, line=number)
    if other is None:
        return TAKEN_A_MOMENT_AGO
    return (
        f"На обчислювачі «{await _name(session, GasVolumeCalc, calc_id)}» "
        f"лінія № {number} вже існує: «{other['name']}» (id {other['id']}). "
        "Номер лінії в межах обчислювача має бути унікальним."
    )


async def lumg_message(
    session: AsyncSession, exc: DatabaseIntegrityError, data, lumg_id: int | None = None
) -> str:
    if _violation(exc)[1] != "uq_lumg_grmu_branch_name":
        return message(exc)
    values = await _attempted(session, Lumg, data, lumg_id)
    branch_id, name = values.get("branch_id"), values.get("name")
    other = await _in_the_way(session, Lumg, lumg_id, branch_id=branch_id, name=name)
    if other is None:
        return TAKEN_A_MOMENT_AGO
    return (
        f"У філії «{await _name(session, GrmuBranch, branch_id)}» "
        f"ЛУМГ «{name}» вже існує (id {other['id']}). "
        "Назва ЛУМГ у межах філії має бути унікальною."
    )


async def calc_message(
    session: AsyncSession, exc: DatabaseIntegrityError, data, calc_id: int | None = None
) -> str:
    constraint = _violation(exc)[1]
    if constraint not in ("lumg_adress_constraint", "uq_gvc_lumg_name"):
        return message(exc)
    values = await _attempted(session, GasVolumeCalc, data, calc_id)
    lumg_id = values.get("lumg_id")
    field = "address" if constraint == "lumg_adress_constraint" else "name"
    other = await _in_the_way(
        session, GasVolumeCalc, calc_id, lumg_id=lumg_id, **{field: values.get(field)})
    if other is None:
        return TAKEN_A_MOMENT_AGO
    lumg = await _name(session, Lumg, lumg_id)
    if field == "address":
        return (
            f"У ЛУМГ «{lumg}» обчислювач з адресою {other['address']} вже існує: "
            f"«{other['name']}» (id {other['id']}). "
            "Адреса обчислювача в межах ЛУМГ має бути унікальною."
        )
    return (
        f"У ЛУМГ «{lumg}» обчислювач «{other['name']}» вже існує "
        f"(id {other['id']}, адреса {other['address']}). "
        "Назва обчислювача в межах ЛУМГ має бути унікальною."
    )


async def calc_type_message(
    session: AsyncSession, exc: DatabaseIntegrityError, data, item_id: int | None = None
) -> str:
    # By the kind of refusal, not by name: the unique constraint on the code is
    # called differently in a migrated database and in one built from the models.
    if _violation(exc)[0] != _UNIQUE:
        return message(exc)
    code = (await _attempted(session, GasVolumeCalcType, data, item_id)).get("type_id")
    other = await _in_the_way(session, GasVolumeCalcType, item_id, type_id=code)
    if other is None:
        return TAKEN_A_MOMENT_AGO
    return (
        f"Тип обчислювача з кодом {code} вже існує: «{other['type_name']}» "
        f"(id {other['id']}). Код типу має бути унікальним."
    )
