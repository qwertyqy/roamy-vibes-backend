from sqlalchemy.orm import Session

from app.exceptions.errors import BadRequestError, ConflictError, NotFoundError
from app.models import Departure, Destination, Package, Region, TourTag
from app.models.category import PackageCategory
from app.models.enums import PackageStatus
from app.repositories.destination_repository import DestinationRepository
from app.repositories.package_repository import PackageRepository
from app.schemas.package import DepartureIn, DepartureOut, PackageIn, PackageUpdate, QuoteIn, WizardIn
from app.services import pricing_service
from app.utils.helpers import slugify


class PackageService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = PackageRepository(db)
        self.destinations = DestinationRepository(db)

    def _sync_category_and_region(self, data_dict: dict, pkg: Package | None = None) -> dict:
        """Keep string category and category_id in sync; resolve region_id if omitted."""
        cat_id = data_dict.get("category_id")
        cat_str = data_dict.get("category")

        if cat_id:
            cat_obj = self.db.get(PackageCategory, cat_id)
            if not cat_obj:
                raise BadRequestError(f"PackageCategory ID {cat_id} does not exist")
            data_dict["category"] = cat_obj.slug
        elif cat_str:
            cat_obj = self.db.query(PackageCategory).filter_by(slug=cat_str).first()
            if cat_obj:
                data_dict["category_id"] = cat_obj.id

        dest_id = data_dict.get("destination_id")
        if dest_id is not None:
            dest_obj = self.db.get(Destination, dest_id)
            if not dest_obj:
                raise BadRequestError(f"Destination ID {dest_id} does not exist")

        reg_id = data_dict.get("region_id")
        if reg_id:
            reg_obj = self.db.get(Region, reg_id)
            if not reg_obj:
                raise BadRequestError(f"Region ID {reg_id} does not exist")
        elif dest_id and not reg_id:
            # Auto-infer region from destination tree if omitted
            curr = dest_id
            visited = set()
            while curr and curr not in visited:
                visited.add(curr)
                reg_row = self.db.query(Region).join(Destination, Destination.slug == Region.slug).filter(Destination.id == curr).first()
                if reg_row:
                    data_dict["region_id"] = reg_row.id
                    break
                dest_row = self.db.get(Destination, curr)
                curr = dest_row.parent_id if dest_row else None

        return data_dict

    def _resolve_tag_objects(self, tag_ids: list[int]) -> list[TourTag]:
        if not tag_ids:
            return []
        unique_ids: list[int] = []
        seen: set[int] = set()
        for tid in tag_ids:
            try:
                val = int(tid)
            except (TypeError, ValueError):
                continue
            if val not in seen:
                seen.add(val)
                unique_ids.append(val)
        if not unique_ids:
            return []
        rows = self.db.query(TourTag).filter(TourTag.id.in_(unique_ids)).all()
        by_id = {row.id: row for row in rows}
        return [by_id[tid] for tid in unique_ids if tid in by_id]

    def create(self, data: PackageIn) -> Package:
        slug = slugify(data.slug or data.title)
        if not slug:
            raise BadRequestError("Package title or slug cannot be empty")
        if self.repo.get_by_slug(slug):
            raise ConflictError("A package with this slug already exists")

        payload = data.model_dump(exclude={"slug"})
        tag_ids = payload.pop("tag_ids", [])
        payload = self._sync_category_and_region(payload)
        pkg = Package(slug=slug, **payload)
        if tag_ids:
            pkg.tag_objects = self._resolve_tag_objects(tag_ids)
        return self.repo.add(pkg)

    def update(self, package_id: int, data: PackageUpdate | PackageIn) -> Package:
        pkg = self._get(package_id)
        if data.slug:
            new_slug = slugify(data.slug)
            existing = self.repo.get_by_slug(new_slug)
            if existing and existing.id != package_id:
                raise ConflictError(f"Slug '{new_slug}' is already taken by another package")
            pkg.slug = new_slug

        payload = data.model_dump(exclude={"slug"}, exclude_unset=True)
        has_tag_ids = "tag_ids" in payload
        tag_ids = payload.pop("tag_ids", None)
        payload = self._sync_category_and_region(payload, pkg)
        for k, v in payload.items():
            setattr(pkg, k, v)
        if has_tag_ids:
            pkg.tag_objects = self._resolve_tag_objects(tag_ids or [])
        return self.repo.save(pkg)

    def set_status(self, package_id: int, status: str) -> Package:
        pkg = self._get(package_id)
        if status == PackageStatus.PUBLISHED and not pkg.base_price:
            raise ConflictError("Add a price before publishing")
        pkg.status = status
        return self.repo.save(pkg)

    def delete(self, package_id: int) -> None:
        pkg = self._get(package_id)
        from app.models.booking import Booking
        linked_bookings = self.db.query(Booking).filter(Booking.package_id == package_id).count()
        if linked_bookings > 0:
            raise BadRequestError(
                f"Cannot delete package '{pkg.title}': {linked_bookings} booking(s) exist for it. "
                "Please archive or unpublish the package instead."
            )
        self.db.delete(pkg)
        self.db.commit()

    def _get(self, package_id: int) -> Package:
        pkg = self.repo.get(package_id)
        if not pkg:
            raise NotFoundError("Package not found")
        return pkg

    def quote(self, package_id: int, data: QuoteIn) -> dict:
        pkg = self._get(package_id)
        dep = self.repo.get_departure(data.departure_id) if data.departure_id else None
        return pricing_service.quote(
            pkg,
            adults=data.adults,
            children=data.children,
            departure=dep,
            room_type=data.room_type,
            children_with_bed=data.children_with_bed,
            children_no_bed=data.children_no_bed,
            single_rooms=data.single_rooms,
        )

    def add_departure(self, package_id: int, data: DepartureIn) -> Departure:
        self._get(package_id)
        if data.start_date and data.end_date and data.end_date <= data.start_date:
            raise BadRequestError("end_date must be strictly after start_date")
        dep = Departure(package_id=package_id, **data.model_dump())
        self.db.add(dep)
        self.db.commit()
        self.db.refresh(dep)
        return dep

    # ---------- "Find Your Perfect Holiday" wizard ----------
    _EXPERIENCE_KEYWORDS = {
        "beach": ("beach", "coast", "island", "sea", "backwater", "ocean"),
        "hills": ("hill", "mountain", "alpine", "valley", "himalaya", "snow", "peak", "munnar", "ooty", "coorg", "thekkady", "plantation", "mist"),
        "culture": ("culture", "heritage", "fort", "palace", "history", "museum"),
        "adventure": ("adventure", "trek", "safari", "rafting", "thrill", "surf"),
        "spiritual": ("spiritual", "temple", "divine", "sacred", "holy", "yoga", "meditation", "ganges"),
        "wildlife": ("wildlife", "safari", "jungle", "forest", "sanctuary"),
        "luxury": ("luxury", "wellness", "resort", "overwater", "spa", "chalet", "villa"),
        "shopping": ("shopping", "city", "modern", "nightlife", "marvel"),
    }

    _EXPERIENCE_LABELS = {
        "beach": "Beach & Coast",
        "hills": "Hills & Mountains",
        "culture": "Culture & Heritage",
        "adventure": "Adventure & Thrill",
        "spiritual": "Spiritual & Temples",
        "wildlife": "Wildlife & Safari",
        "luxury": "Luxury & Wellness",
        "shopping": "Shopping & Cities",
    }

    def recommend(self, w: WizardIn, limit: int = 3) -> dict:
        exact_matches: list[tuple[int, object, list[str], list[str]]] = []
        close_matches: list[tuple[int, object, list[str], list[str]]] = []

        target_dest = (w.destination or "").strip().lower()
        target_kind = (w.kind or "").strip().lower()
        target_trav = (w.traveller_type or "").strip().lower()

        b_min = w.budget_min if w.budget_min is not None else 0
        b_max = w.budget_max if w.budget_max is not None else w.budget_per_person

        d_min = w.days_min if w.days_min is not None else w.days
        d_max = w.days_max if w.days_max is not None else w.days

        for p in self.repo.published():
            dest = p.destination
            path_text = self.destinations.build_path_string(dest).lower() if dest else ""
            root_slug = path_text.split("/")[0].lower() if path_text else ""
            dest_kind = (
                getattr(dest, "kind", None)
                or ("domestic" if root_slug == "india" else "international" if root_slug else None)
            ) if dest else None

            # 1. HARD FILTER: Destination (when user selected a specific destination)
            if target_dest:
                dest_haystack = " ".join([
                    (dest.name if dest else ""),
                    (dest.slug if dest else ""),
                    path_text,
                    (p.region.name if p.region else ""),
                ]).lower()
                if target_dest not in dest_haystack:
                    continue
            elif target_kind and dest_kind != target_kind:
                continue

            # 2. HARD FILTER: Companion compatibility
            pkg_cat = (p.category or "").strip().lower()
            suitable = [str(s).strip().lower() for s in (p.suitable_for or [])]
            title_slug = f"{p.title} {p.slug}".lower()
            is_couple_only = (
                pkg_cat in {"couple", "honeymoon"}
                or "honeymoon" in title_slug
                or "romance" in title_slug
            ) and (target_trav not in suitable)

            if target_trav and is_couple_only and target_trav in {"family", "solo", "seniors", "friends"}:
                continue

            score = 0
            reasons: list[str] = []
            mismatch_notes: list[str] = []

            if target_dest and dest:
                score += 4
                reasons.append(f"Matches {dest.name}")
            elif target_kind and dest_kind == target_kind:
                score += 2
                reasons.append(f"{target_kind.title()} getaway")

            # Companion exact vs close
            if target_trav:
                if suitable:
                    if target_trav in suitable:
                        score += 2
                        reasons.append(f"Suitable for {target_trav}")
                    else:
                        mismatch_notes.append(f"Best suited for {', '.join(p.suitable_for)}")
                elif pkg_cat in {"family", "couple", "friends", "solo", "seniors"}:
                    if pkg_cat == target_trav:
                        score += 2
                        reasons.append(f"Curated for {target_trav}")
                    else:
                        mismatch_notes.append(f"Curated for {pkg_cat.title()}")
                else:
                    score += 1

            # 3. BUDGET RANGE CHECK (both min and max)
            price = p.base_price / 100
            if b_max is not None or b_min > 0:
                in_min = price >= b_min
                in_max = (b_max is None) or (price <= b_max)
                if in_min and in_max:
                    score += 3
                    reasons.append("Within your budget")
                elif not in_min:
                    min_k = b_min // 1000
                    mismatch_notes.append(f"Budget-friendly (below ₹{min_k}k)")
                elif b_max is not None and price <= b_max * 1.25:
                    over_amt = int(round(price - b_max))
                    max_k = b_max // 1000
                    mismatch_notes.append(f"₹{over_amt:,} above ₹{max_k}k budget")
                else:
                    # Way over budget: do not show even as a close match
                    continue

            # 4. DURATION RANGE CHECK
            if d_min is not None or d_max is not None:
                in_d_min = (d_min is None) or (p.duration_days >= d_min)
                in_d_max = (d_max is None) or (p.duration_days <= d_max)
                if in_d_min and in_d_max:
                    score += 2
                    reasons.append(f"{p.duration_days} Days fits your plan")
                elif d_max is not None and 0 < (p.duration_days - d_max) <= 2:
                    diff = p.duration_days - d_max
                    mismatch_notes.append(f"{p.duration_days} Days (+{diff} day{'s' if diff > 1 else ''} from preference)")
                elif d_min is not None and 0 < (d_min - p.duration_days) <= 2:
                    diff = d_min - p.duration_days
                    mismatch_notes.append(f"{p.duration_days} Days (-{diff} day{'s' if diff > 1 else ''} from preference)")
                else:
                    # Too far from requested duration
                    continue

            # 5. EXPERIENCES / THEMES MATCHING
            if w.experiences:
                pkg_themes = {str(t).strip().lower() for t in (p.themes or [])}
                places_text = " ".join(
                    f"{pl.get('name', '')} {pl.get('description', '')}"
                    for pl in (getattr(p, "places", None) or [])
                    if isinstance(pl, dict)
                )
                itin_text = " ".join(
                    f"{d.get('title', '')} {d.get('description', '')}"
                    for d in (getattr(p, "itinerary", None) or [])
                    if isinstance(d, dict)
                )
                pkg_text = " ".join([
                    p.title or "",
                    p.summary or "",
                    p.description or "",
                    p.category or "",
                    " ".join(str(h) for h in (p.highlights or [])),
                    places_text,
                    itin_text,
                ]).lower()
                for exp in w.experiences:
                    exp_l = exp.strip().lower()
                    label = self._EXPERIENCE_LABELS.get(exp_l, exp_l.title())
                    kws = self._EXPERIENCE_KEYWORDS.get(exp_l, (exp_l,))
                    if exp_l in pkg_themes or any(kw in pkg_text for kw in kws):
                        score += 2
                        reasons.append(label)
                    else:
                        mismatch_notes.append(f"No {label} focus")

            if w.month and dest and w.month in (getattr(dest, "best_months", None) or []):
                score += 1
                reasons.append("Great weather for your month")

            if not mismatch_notes:
                exact_matches.append((score, p, reasons, mismatch_notes))
            else:
                close_matches.append((score, p, reasons, mismatch_notes))

        exact_matches.sort(key=lambda r: (r[0], float(r[1].rating or 0)), reverse=True)
        close_matches.sort(key=lambda r: (len(r[3]), -r[0], -float(r[1].rating or 0)))

        def _serialize(item, tier: str) -> dict:
            sc, p, rs, mm = item
            return {
                "package_id": p.id,
                "slug": p.slug,
                "title": p.title,
                "days": p.duration_days,
                "duration_days": p.duration_days,
                "duration_nights": p.duration_nights,
                "price_from": p.base_price,
                "cover_image": p.cover_image,
                "category": p.category,
                "summary": p.summary,
                "destination_name": p.destination.name if p.destination else None,
                "score": sc,
                "match_tier": tier,
                "reasons": rs,
                "mismatch_notes": mm,
            }

        exact_out = [_serialize(item, "exact") for item in exact_matches[:limit]]
        remaining_slots = max(0, limit - len(exact_out))
        close_out = [_serialize(item, "close") for item in close_matches[:remaining_slots]] if remaining_slots > 0 else []

        tier = "exact" if exact_out else ("close" if close_out else "empty")
        return {
            "exact_matches": exact_out,
            "close_matches": close_out,
            "tier": tier,
            "destination": w.destination,
            "is_surprise": w.is_surprise,
        }
