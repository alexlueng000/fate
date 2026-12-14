# app/services/profile_service.py
"""
用户档案服务
负责创建、更新、查询用户命盘档案
"""
from app.i18n import message as localized_message
from datetime import date, datetime, time
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.models import User, UserProfile
from app.schemas.profile import ProfileCreateRequest, ProfileUpdateRequest
from app.routers.bazi import PaipanIn, calc_bazi
from app.bazi_engine.enrichment import enrich_chart


class ProfileService:
    """用户档案服务"""

    @staticmethod
    def get_user_profile(db: Session, user_id: int) -> Optional[UserProfile]:
        """获取用户档案"""
        profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        if profile is None or enrich_chart(profile.bazi_chart) is profile.bazi_chart:
            return profile

        # Re-read under a row lock so a concurrent birth-data edit is preserved.
        profile = (
            db.query(UserProfile)
            .filter(UserProfile.user_id == user_id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if profile is not None:
            enriched = enrich_chart(profile.bazi_chart)
            if enriched is not profile.bazi_chart:
                profile.bazi_chart = enriched
        db.commit()
        if profile is not None:
            db.refresh(profile)
        return profile

    @staticmethod
    def create_profile(
        db: Session,
        user_id: int,
        data: ProfileCreateRequest
    ) -> UserProfile:
        """
        创建用户档案并计算命盘

        Args:
            db: 数据库会话
            user_id: 用户ID
            data: 档案数据

        Returns:
            创建的档案对象

        Raises:
            ValueError: 如果用户已有档案
        """
        # 检查用户是否已有档案
        existing = ProfileService.get_user_profile(db, user_id)
        if existing:
            raise ValueError("用户已有档案，请使用更新接口")

        # 计算命盘
        bazi_chart = ProfileService._calculate_bazi_chart(
            gender=data.gender,
            calendar_type=data.calendar_type,
            birth_date=data.birth_date,
            birth_time=data.birth_time,
            birth_location=data.birth_location,
            city_id=data.city_id, fold=data.fold,
            use_true_solar=data.use_true_solar, equation_of_time=data.equation_of_time, leap_month=data.leap_month,
        )
        if "error" in bazi_chart:
            raise ValueError(bazi_chart["error"])
        context = bazi_chart["mingpan"]["birth_context"]

        # 创建档案
        profile = UserProfile(
            user_id=user_id,
            gender=data.gender,
            calendar_type=data.calendar_type,
            # SQL DATE stores the local civil date. Keep the original lunar
            # components (including leap month) in the immutable chart context.
            birth_date=datetime.fromisoformat(context["local_time"]).date(),
            birth_time=data.birth_time,
            birth_location=data.birth_location,
            birth_longitude=context["longitude"],
            birth_latitude=context["latitude"],
            bazi_chart=bazi_chart,
        )

        try:
            db.add(profile)
            db.commit()
            db.refresh(profile)
            return profile
        except IntegrityError as e:
            db.rollback()
            raise ValueError("创建档案失败，用户可能已有档案") from e

    @staticmethod
    def update_profile(
        db: Session,
        user_id: int,
        data: ProfileUpdateRequest
    ) -> UserProfile:
        """
        更新用户档案并重新计算命盘

        Args:
            db: 数据库会话
            user_id: 用户ID
            data: 更新数据（只更新提供的字段）

        Returns:
            更新后的档案对象

        Raises:
            ValueError: 如果用户没有档案
        """
        profile = ProfileService.get_user_profile(db, user_id)
        if not profile:
            raise ValueError("用户没有档案，请先创建")

        chart = (profile.bazi_chart or {}).get("mingpan", {})
        context = chart.get("birth_context", {})
        settings = dict(city_id=context.get("city_id"), fold=context.get("fold"),
                        leap_month=context.get("leap_month", False),
                        equation_of_time=chart.get("time_correction_method") == "apparent_solar",
                        use_true_solar=chart.get("time_correction_method") != "none")
        updates = data.model_dump(exclude_unset=True)
        if updates.get("birth_location", profile.birth_location) != profile.birth_location:
            settings.update(city_id=None, fold=None)
        options = {k: updates.pop(k) for k in settings if k in updates}
        current = {k: getattr(profile, k) for k in ("gender", "calendar_type", "birth_time", "birth_location")}
        current["birth_date"] = profile.input_birth_date
        if updates.get("birth_date") is not None:
            updates["birth_date"] = str(updates["birth_date"])
        if options.get("use_true_solar") is False:
            options.setdefault("equation_of_time", False)
        if updates.get("calendar_type") == "solar" and "leap_month" not in options:
            options["leap_month"] = False
        changes = {k: v for k, v in updates.items() if v is not None and
                   k in current and current[k] != v}
        if changes or any(settings[k] != v for k, v in options.items()):
            settings.update(options)
            fields = {**current, **changes}
            bazi_chart = ProfileService._calculate_bazi_chart(**fields, **settings)
            if "error" in bazi_chart:
                raise ValueError(bazi_chart["error"])
            context = bazi_chart["mingpan"]["birth_context"]
            changes["birth_date"] = datetime.fromisoformat(context["local_time"]).date()
            for field, value in changes.items():
                setattr(profile, field, value)
            profile.birth_longitude = context["longitude"]
            profile.birth_latitude = context["latitude"]
            profile.bazi_chart = bazi_chart
            profile.ai_report = None

        db.commit()
        db.refresh(profile)
        return profile

    @staticmethod
    def delete_profile(db: Session, user_id: int) -> bool:
        """
        删除用户档案

        Args:
            db: 数据库会话
            user_id: 用户ID

        Returns:
            是否删除成功
        """
        profile = ProfileService.get_user_profile(db, user_id)
        if not profile:
            return False

        db.delete(profile)
        db.commit()
        return True

    @staticmethod
    def _calculate_bazi_chart(
        gender: str,
        calendar_type: str,
        birth_date: date | str,
        birth_time: time,
        birth_location: str,
        city_id: int | None = None,
        fold: int | None = None,
        use_true_solar: bool = True,
        equation_of_time: bool = False,
        leap_month: bool = False,
    ) -> dict:
        return calc_bazi(PaipanIn(
            gender="男" if gender == "male" else "女",
            calendar="gregorian" if calendar_type == "solar" else "lunar",
            birth_date=str(birth_date),
            birth_time=birth_time.strftime("%H:%M"),
            birthplace=birth_location, city_id=city_id, fold=fold,
            use_true_solar=use_true_solar, equation_of_time=equation_of_time, leap_month=leap_month,
        ))
