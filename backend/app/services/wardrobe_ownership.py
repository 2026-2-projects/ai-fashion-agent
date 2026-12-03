"""Hold ownership of referenced wardrobe rows through the caller's transaction."""

from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.agent.contracts import FashionLook


class WardrobeChangedError(ValueError):
    def __init__(self) -> None:
        super().__init__("옷장 구성이 변경되었습니다. 다시 추천받아 주세요.")


def lock_owned_wardrobe_items(db: Session, user_id: int, looks: Iterable[FashionLook]) -> None:
    ids = sorted(
        {item.item_id for look in looks for item in look.items if item.item_id is not None}
    )
    if not ids:
        return
    # Acquire the parent before its items, as the save endpoint does.
    db.execute(text("SELECT id FROM users WHERE id = :uid FOR KEY SHARE"), {"uid": user_id})
    # FOR SHARE also blocks an update to user_id, which is not the row's primary key.
    found = (
        db.execute(
            text("""
        SELECT id FROM wardrobe_items
        WHERE user_id = :user_id AND id = ANY(CAST(:ids AS bigint[]))
        ORDER BY id FOR SHARE
    """),
            {"user_id": user_id, "ids": ids},
        )
        .scalars()
        .all()
    )
    if found != ids:
        raise WardrobeChangedError()
