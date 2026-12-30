"""
Verification tests for strict 3-tier Smart Holiday Planner matching (`PackageService.recommend`).
"""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.base import Base
from app.models.destination import Destination
from app.models.enums import PackageStatus
from app.models.package import Package
from app.schemas.package import WizardIn
from app.services.package_service import PackageService


def _make_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()

    india = Destination(id=1, parent_id=None, type="country", name="India", slug="india", is_active=True, status="ACTIVE")
    intl = Destination(id=2, parent_id=None, type="country", name="International", slug="international", is_active=True, status="ACTIVE")
    db.add_all([india, intl])
    db.flush()

    kerala = Destination(id=10, parent_id=1, type="state", name="Kerala", slug="kerala", is_active=True, status="ACTIVE")
    varanasi = Destination(id=11, parent_id=1, type="city", name="Varanasi", slug="varanasi", is_active=True, status="ACTIVE")
    bali = Destination(id=12, parent_id=2, type="country", name="Bali", slug="bali", is_active=True, status="ACTIVE")
    switz = Destination(id=13, parent_id=2, type="country", name="Switzerland", slug="switzerland", is_active=True, status="ACTIVE")
    db.add_all([kerala, varanasi, bali, switz])
    db.flush()

    db.add_all([
        Package(
            id=1, title="Kerala Honeymoon Escape", slug="kerala-honeymoon-escape", category="couple",
            destination_id=10, duration_days=5, duration_nights=4, base_price=1999900,
            summary="Backwaters romance", cover_image="https://res.cloudinary.com/demo/image/upload/v1/k1.jpg",
            status=PackageStatus.PUBLISHED, rating=4.8,
        ),
        Package(
            id=2, title="Kerala Family Holiday", slug="kerala-family-holiday", category="family",
            destination_id=10, duration_days=6, duration_nights=5, base_price=1699900,
            summary="Family resorts", cover_image="https://res.cloudinary.com/demo/image/upload/v1/k2.jpg",
            status=PackageStatus.PUBLISHED, rating=4.7,
        ),
        Package(
            id=3, title="Kashi Spiritual Journey", slug="kashi-spiritual-journey", category="spiritual",
            destination_id=11, duration_days=5, duration_nights=4, base_price=899900,
            summary="Varanasi ghats", cover_image="https://res.cloudinary.com/demo/image/upload/v1/v1.jpg",
            status=PackageStatus.PUBLISHED, rating=4.9,
        ),
        Package(
            id=4, title="Bali Squad Adventure", slug="bali-squad-adventure", category="friends",
            destination_id=12, duration_days=6, duration_nights=5, base_price=3999900,
            summary="Surf, temples and beaches", cover_image="https://res.cloudinary.com/demo/image/upload/v1/b1.jpg",
            status=PackageStatus.PUBLISHED, rating=4.8,
        ),
        Package(
            id=5, title="Swiss Alpine Escape", slug="swiss-alpine-escape", category="international",
            destination_id=13, duration_days=8, duration_nights=7, base_price=8899900,
            summary="Alpine luxury", cover_image="https://res.cloudinary.com/demo/image/upload/v1/s1.jpg",
            status=PackageStatus.PUBLISHED, rating=4.9,
        ),
    ])
    db.commit()
    return db, engine


def test_kerala_family_excludes_kashi_and_honeymoon():
    db, engine = _make_db()
    try:
        res = PackageService(db).recommend(
            WizardIn(
                destination="Kerala",
                kind="domestic",
                traveller_type="family",
                budget_min=25000,
                budget_max=50000,
                days_min=3,
                days_max=5,
                experiences=["beach"],
            )
        )
        all_slugs = [p["slug"] for p in res["exact_matches"] + res["close_matches"]]
        assert "kashi-spiritual-journey" not in all_slugs
        assert "kerala-honeymoon-escape" not in all_slugs
        assert res["exact_matches"] == []
        assert len(res["close_matches"]) == 1
        close = res["close_matches"][0]
        assert close["slug"] == "kerala-family-holiday"
        assert "Budget-friendly (below ₹25k)" in close["mismatch_notes"]
        assert "6 Days (+1 day from preference)" in close["mismatch_notes"]
        assert "Within your budget" not in close["reasons"]
    finally:
        db.close()
        engine.dispose()


def test_bali_couple_returns_only_bali():
    db, engine = _make_db()
    try:
        res = PackageService(db).recommend(
            WizardIn(
                destination="Bali",
                kind="international",
                traveller_type="couple",
                budget_min=25000,
                budget_max=50000,
                days_min=6,
                days_max=8,
            )
        )
        all_slugs = [p["slug"] for p in res["exact_matches"] + res["close_matches"]]
        assert all_slugs == ["bali-squad-adventure"]
        assert res["tier"] == "close"
        assert "Curated for Friends" in res["close_matches"][0]["mismatch_notes"]
    finally:
        db.close()
        engine.dispose()


def test_impossible_combo_returns_empty_state():
    db, engine = _make_db()
    try:
        res = PackageService(db).recommend(
            WizardIn(
                destination="Europe",
                kind="international",
                traveller_type="family",
                budget_min=0,
                budget_max=25000,
                days_min=3,
                days_max=5,
            )
        )
        assert res["exact_matches"] == []
        assert res["close_matches"] == []
        assert res["tier"] == "empty"
    finally:
        db.close()
        engine.dispose()


def test_surprise_mode_filters_by_kind_cleanly():
    db, engine = _make_db()
    try:
        res = PackageService(db).recommend(
            WizardIn(
                destination=None,
                kind="domestic",
                traveller_type="family",
                budget_min=0,
                budget_max=25000,
                days_min=3,
                days_max=5,
                is_surprise=True,
            )
        )
        slugs = [p["slug"] for p in res["exact_matches"] + res["close_matches"]]
        assert "swiss-alpine-escape" not in slugs
        assert "bali-squad-adventure" not in slugs
        assert "kerala-honeymoon-escape" not in slugs
        assert len(slugs) >= 1
    finally:
        db.close()
        engine.dispose()
