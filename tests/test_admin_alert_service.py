"""Unit tests for the admin alert helpers — dedup + resolve lifecycle."""
import pytest

from app import create_app
from common.database import db


@pytest.fixture
def app():
    application = create_app("testing")
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()


def test_raise_alert_persists_row(app):
    from services.admin_alert_service import raise_alert
    from models.admin_alert import AdminAlert
    with app.app_context():
        a = raise_alert(
            alert_type="test_type",
            subject="hello",
            message="world",
            severity="warning",
        )
        assert a.alert_id is not None
        assert AdminAlert.query.count() == 1
        assert a.resolved is False


def test_dedup_skips_duplicate_unresolved_alert(app):
    """Two consecutive raises for the same entity must collapse to one row."""
    from services.admin_alert_service import raise_alert
    from models.admin_alert import AdminAlert
    with app.app_context():
        raise_alert(
            alert_type="settlement_negative_carry_forward",
            subject="first", message="m1",
            related_entity_type="settlement", related_entity_id="42",
        )
        raise_alert(
            alert_type="settlement_negative_carry_forward",
            subject="second", message="m2",
            related_entity_type="settlement", related_entity_id="42",
        )
        assert AdminAlert.query.count() == 1


def test_dedup_ignored_once_resolved(app):
    """After resolve, a NEW raise is allowed — that's the signal the issue came back."""
    from services.admin_alert_service import raise_alert, resolve_alert
    from models.admin_alert import AdminAlert
    with app.app_context():
        a1 = raise_alert(
            alert_type="x",
            subject="s", message="m",
            related_entity_type="e", related_entity_id="1",
        )
        resolve_alert(a1.alert_id, user_id=99, notes="fixed")
        raise_alert(
            alert_type="x",
            subject="s2", message="m2",
            related_entity_type="e", related_entity_id="1",
        )
        assert AdminAlert.query.count() == 2


def test_resolve_marks_timestamps_and_user(app):
    from services.admin_alert_service import raise_alert, resolve_alert
    with app.app_context():
        a = raise_alert(alert_type="x", subject="s", message="m")
        resolved = resolve_alert(a.alert_id, user_id=7, notes="ok")
        assert resolved.resolved is True
        assert resolved.resolved_at is not None
        assert resolved.resolved_by_user_id == 7
        assert resolved.resolution_notes == "ok"


def test_resolve_is_idempotent(app):
    from services.admin_alert_service import raise_alert, resolve_alert
    with app.app_context():
        a = raise_alert(alert_type="x", subject="s", message="m")
        r1 = resolve_alert(a.alert_id, user_id=7)
        r2 = resolve_alert(a.alert_id, user_id=8)
        assert r1.resolved_at == r2.resolved_at
        assert r2.resolved_by_user_id == 7  # didn't overwrite


def test_resolve_missing_alert_raises(app):
    from services.admin_alert_service import resolve_alert
    with app.app_context():
        with pytest.raises(ValueError, match="not found"):
            resolve_alert(99999, user_id=1)


def test_list_unresolved_filters_by_type(app):
    from services.admin_alert_service import raise_alert, list_unresolved
    with app.app_context():
        raise_alert(alert_type="type_a", subject="a1", message="m")
        raise_alert(alert_type="type_b", subject="b1", message="m")
        raise_alert(alert_type="type_a", subject="a2", message="m",
                    related_entity_id="2")

        all_rows = list_unresolved()
        type_a = list_unresolved(alert_type="type_a")

        assert len(all_rows) == 3
        assert len(type_a) == 2
        assert all(r.alert_type == "type_a" for r in type_a)
