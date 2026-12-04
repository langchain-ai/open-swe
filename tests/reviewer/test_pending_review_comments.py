from typing import Any

import pytest
from fastapi import HTTPException

from openswe.review.reviews import PendingReview

VIEWER = "alice"
PENDING_REVIEW = 11
SUBMITTED_REVIEW = 12
TEAMMATE_REVIEW = 13


@pytest.mark.parametrize(
    ("name", "comment_id", "has_pending_review", "want_deleted"),
    [
        ("own pending comment is deleted", 101, True, True),
        ("own submitted comment is refused", 102, True, False),
        ("teammate's submitted comment is refused", 103, True, False),
        ("unknown comment is refused", 999, True, False),
        ("no pending review refuses every comment", 101, False, False),
    ],
)
async def test_delete_comment_only_touches_the_viewers_pending_review(
    name: str, comment_id: int, has_pending_review: bool, want_deleted: bool
) -> None:
    pull = _FakePull(has_pending_review=has_pending_review)
    repository = _FakeRepository(pull)

    if not want_deleted:
        with pytest.raises(HTTPException) as refused:
            await PendingReview.delete_comment(repository, pull, comment_id, login=VIEWER)
        assert refused.value.status_code == 404, name
        assert repository.deleted == [], name
        return

    remaining = await PendingReview.delete_comment(repository, pull, comment_id, login=VIEWER)
    assert repository.deleted == [comment_id], name
    assert remaining is not None
    assert [comment.id for comment in remaining.comments] == [], name


class _FakePull:
    def __init__(self, *, has_pending_review: bool) -> None:
        self.has_pending_review = has_pending_review
        self.comments = [
            _comment(101, PENDING_REVIEW),
            _comment(102, SUBMITTED_REVIEW),
            _comment(103, TEAMMATE_REVIEW),
        ]

    async def reviews(self) -> list[dict[str, Any]]:
        reviews = [
            {
                "id": SUBMITTED_REVIEW,
                "node_id": "R2",
                "state": "COMMENTED",
                "user": {"login": VIEWER},
            },
            {
                "id": TEAMMATE_REVIEW,
                "node_id": "R3",
                "state": "COMMENTED",
                "user": {"login": "bob"},
            },
        ]
        if self.has_pending_review:
            reviews.append(
                {
                    "id": PENDING_REVIEW,
                    "node_id": "R1",
                    "state": "PENDING",
                    "user": {"login": VIEWER},
                }
            )
        return reviews

    async def review_threads(self) -> list[dict[str, Any]]:
        return [
            {"path": "README.md", "line": 1, "diffSide": "RIGHT", "comments": {"nodes": [comment]}}
            for comment in self.comments
        ]


class _FakeRepository:
    def __init__(self, pull: _FakePull) -> None:
        self.pull = pull
        self.deleted: list[int] = []

    async def delete_review_comment(self, comment_id: int) -> None:
        self.deleted.append(comment_id)
        self.pull.comments = [
            c for c in self.pull.comments if c["fullDatabaseId"] != str(comment_id)
        ]


def _comment(comment_id: int, review_id: int) -> dict[str, Any]:
    return {
        "id": f"C{comment_id}",
        "fullDatabaseId": str(comment_id),
        "body": "Typo.",
        "pullRequestReview": {"fullDatabaseId": str(review_id)},
    }
